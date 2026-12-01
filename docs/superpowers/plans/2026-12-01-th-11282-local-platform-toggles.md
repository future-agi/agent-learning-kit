# TH-11282: local/platform execution and telemetry toggles: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task by task. Steps use checkbox (`- [ ]`) syntax for tracking. Coding is done by Codex (see "Execution model"); Claude reviews every task before the next one starts.

**Goal:** A user can run the same RL environment locally or on the Future AGI platform with one setting (`--on local|platform`), and separately control what a local run sends to Future AGI (`--telemetry auto|on|offline|off`, `--local-only`). The platform can run a bundle that was built locally.

**Architecture:**
- One resolver module in ALK (`fi/alk/_mode.py`) decides execution and telemetry once. Every ALK path that sends data asks it, instead of checking keys itself.
- `--on platform` is a new ALK client (`fi/alk/harness/submit.py`) built on the futureagi SDK. It uploads source (and, after phase E, a pre-built Bundle V2), uploads secrets, creates the job, waits, and downloads results into the local layout.
- The platform gets a `bundle` job source kind. The upload is checked cheaply in Django, then re-certified in the hosted sandbox. The sandbox copies the bundle instead of authoring one.

**Tech stack:**
- ALK: Python 3.11+, argparse CLI, pytest (`tests/`, markers in `pyproject.toml`).
- Platform: Django/DRF in `futureagi/`, pytest with `tfc.settings.test` (`make test` / `bin/test`); Playwright e2e in `e2e/` against the Compose stack with `mock-daytona` as the sandbox.
- SDK: `futureagi` 0.8.x (`fi.platform`), with operations generated from the platform OpenAPI.

**Spec:** Linear TH-11282 (https://linear.app/future-agi/issue/TH-11282), as of 2026-12-01 11:37 UTC. Pre-plan code checks: `/Users/atharva/FutureAGI/alk-research/t37-toggle-checks/` (`SUMMARY.md`, `A_switch_points.md`, `B_egress_audit.md`, `C_traces_and_bundle.md`).

**Worktrees and branches** (all created from `dev` on 2026-12-01):

| Repo | Worktree | Branch | Base |
|---|---|---|---|
| ALK | `/Users/atharva/FutureAGI/alk-research/worktrees/alk-th-11282` | `feat/TH-11282-local-platform-toggles` | `12537c81` |
| Platform | `/Users/atharva/FutureAGI/alk-research/worktrees/platform-th-11282` | `feat/TH-11282-bundle-upload` | `7d6a225b5` |
| SDK (phase F only) | `/Users/atharva/FutureAGI/alk-research/worktrees/sdk-th-11282` (create at phase F) | `feat/TH-11282-bundle-ops` | `dev` |

All paths below are relative to the worktree root of their repo. ALK source is under `src/fi/alk/`; platform backend is under `futureagi/`.

## Global Constraints

- The setting names are fixed by the ticket: `execution = local | platform`, `telemetry = auto | on | offline | off`.
  - Env vars: `ALK_EXECUTION`, `ALK_TELEMETRY`.
  - Flags: `--on local|platform`, `--telemetry auto|on|offline|off`, `--local-only` (= `--on local --telemetry off`).
  - The flag is `--on`, never `--target`, because `--target` already means agent transport.
- Precedence: flag or `configure()` argument → `ALK_*` env → legacy env → default (`local`, `auto`).
  - `AGENT_LEARNING_TELEMETRY=off` and `HARNESS_OBSERVABILITY=off` force `off`.
  - `AGENT_LEARNING_SYNC=local` maps to `offline`.
- Keys are a precondition, never a switch. No keys means nothing leaves the machine. `telemetry=on` and `execution=platform` without keys exit non-zero with a clear message.
- Judging follows execution: a local run is graded only by ALK's own judge. Local runs never call `run/platform_evals.py`.
- Never print a secret value, in any message, log or test output.
- Never upload these from `.env`: names starting `FI_`, `ALK_`, `AGENTCC_`, `FUTURE_AGI_`, `AGENT_LEARNING_`, `HARNESS_PLATFORM_`.
- Bundle V2 only. No new code path accepts or produces a V1 bundle.
- An uploaded bundle is untrusted. The sandbox always re-certifies it, and an uploaded `runtime-validation.json` is discarded.
- Telemetry notice text for keyed `auto` runs: `Reporting to {host} · use --local-only to stop`.
- Replace-secret message text: `{NAME} already exists on environment "{env}" with a different value. It will be replaced (creates agent version {n}). Use --keep-platform-secrets to keep the stored value.`

## Plan decisions that differ from the ticket (confirm before phase A)

The code read for this plan found three places where the ticket's wording would break working behaviour. The plan does the following instead; the ticket should be updated to match once these are confirmed.

1. **Gate, don't strip.** The ticket says `--local-only` strips `FI_*` from the process.
   - Problem: the same process environment feeds the agent under test (`_load_connection_env` puts repo `.env` values into `os.environ`, and runtimes read them). A traceAI agent would lose its own keys.
   - Plan instead: every ALK sending path asks `_mode`. The resolver also ignores keys that came from the agent repo's `.env` when deciding "keys present" (Task A3). The egress e2e test (Task A6) proves nothing leaves.
2. **Keep the one-key fallback in `config.py`.** `tests/test_config_and_facades.py:80` pins "an API key alone also fills the secret key" as public behaviour.
   - With reporting gated by the resolver and repo-`.env` keys ignored, the fallback no longer turns anything on by accident. The plan leaves it.
3. **Block user-set `authoring_object_key` / `simulation_only` on the platform.**
   - These job-metadata keys steer the sandbox to skip the build and to read an object from the upload bucket (`hosted_harness_gateway.py:6199-6215`), but `validate_metadata` (`serializers/harness_job.py:680-702`) does not reserve them.
   - Task E1 adds them, plus the new `provided_bundle`, to the reserved set. It also checks that no internal caller passes them through the serializer.
   - Verify whether this is exploitable today (a cross-workspace object read) and file it separately if so.

## Review Focus

These are the inputs most likely to bite a user that no single task's happy path covers. Each has a test in the owning task.

1. **The agent repo's `.env` contains `FI_API_KEY`/`FI_SECRET_KEY` and the user runs `--local-only`.** Nothing reaches Future AGI, and the agent process still receives its own `FI_*` values. Tests: A3 `test_repo_env_keys_do_not_enable_reporting`, A6 `test_local_only_egress_with_keys_in_shell_and_repo_env`.
2. **A user passes an unknown value**, e.g. `ALK_TELEMETRY=of` or `--on cloud`. The command exits 2 with `ALK_TELEMETRY must be one of auto, on, offline, off`. It never silently falls back to `auto`. Tests: A1 `test_invalid_env_value_raises`, A2 `test_cli_rejects_unknown_on_value`.
3. **The local bundle was built from older source** (the source digest differs), or with a different ALK version. ALK warns before uploading and offers a fresh build. The platform rebuilds or rejects; it never runs a mismatched bundle. Tests: F2 `test_stale_bundle_prompts_and_defaults_to_fresh_in_ci_when_digest_differs`, E3 `test_version_mismatch_requests_rebuild`.
4. **A self-certified fake bundle is uploaded** (valid hashes, a forged `runtime-validation.json` saying CERTIFIED). The sandbox discards the certificate and re-certifies. Tests: E4 `test_provided_bundle_never_copies_runtime_validation`, E6 Playwright `SIM-E2E-1128`.
5. **The network fails half-way through `--on platform`** (the upload succeeds, then job create fails). ALK exits non-zero, names the step that failed, and leaves no partial local result folder that looks complete. Test: D3 `test_submit_failure_after_upload_reports_step_and_writes_no_results`.

---

## Execution model (Codex codes, Claude reviews)

For each task:
1. **Claude** writes a Codex prompt containing:
   - the task text verbatim from this plan;
   - the Global Constraints;
   - the Interfaces of the tasks it consumes;
   - the worktree path;
   - "follow TDD: write the failing test, run it, implement, run it, commit".
2. **Codex** runs non-interactively in the worktree:
   ```bash
   codex exec -C <worktree> -s workspace-write -o /tmp/codex-<task>.md "<prompt>"
   ```
   Codex commits on the branch. It never pushes.
3. **Claude** reviews the task's diff (`git diff <before>..HEAD`) against the task, the ticket and the Review Focus. Claude reruns the task's tests itself, then approves or sends Codex a numbered fix list. The next task starts only after approval.
4. **At the end of each phase:**
   - Run the full affected test suites, in a Claude cloud VM (remote agent) when available, otherwise locally.
   - Do a whole-phase review.
   - Push the branch. Pushing and opening PRs happen only when the user asks.

Independent tasks can run in parallel Codex sessions only if they touch disjoint files:
- Phases A and E can run side by side.
- Within phase E, E1–E3 (Django) and E6 (Playwright) can overlap once E1's interfaces exist.

Test commands:

| Repo | Command |
|---|---|
| ALK, one test | `cd <alk wt> && uv run --extra harness-stores pytest -q tests/<path>::<name>` (or `python -m pytest` in a venv with `pip install -e '.[harness-stores]' pytest`) |
| ALK, phase gate | `uv run pytest -q tests/harness tests/telemetry tests/test_config_and_facades.py tests/test_harness.py` |
| Platform backend | `cd <plat wt>/futureagi && make test-unit` for the full suite (starts `docker-compose.test.yml`), or `bin/test -- simulate/tests/<file>.py -q` for one file |
| Platform e2e | `cd <plat wt>/e2e && yarn install && yarn e2e:up && yarn playwright test flows/simulate/<spec>` (stack commands per `e2e/README.md`) |
| Live (needs `AGENTCC_API_KEY`) | Runs only in a cloud VM or with an explicit key file. Tests carry `@pytest.mark.live_credentialed` and are skipped by default. |

---

## Phase A: one resolver, honest off switch (ALK)

### Task A1: `_mode` resolver

**Files:**
- Create: `src/fi/alk/_mode.py`
- Test: `tests/test_mode.py`

**Interfaces:**
- Produces:
  - `class Execution(str, Enum)`: `LOCAL = "local"`, `PLATFORM = "platform"`.
  - `class Telemetry(str, Enum)`: `AUTO = "auto"`, `ON = "on"`, `OFFLINE = "offline"`, `OFF = "off"`.
  - `@dataclass(frozen=True) class Mode`: `execution: Execution`, `telemetry: Telemetry`, `decided_by: dict[str, str]` (setting name → `"argument" | "ALK_EXECUTION" | "ALK_TELEMETRY" | "<legacy var>" | "default"`).
  - `class ModeError(ValueError)`.
  - `resolve(*, execution: str | None = None, telemetry: str | None = None, environ: Mapping[str, str] | None = None) -> Mode`.
  - `current(environ: Mapping[str, str] | None = None) -> Mode`, i.e. `resolve()` from the environment only.
  - `PLATFORM_KEY_NAMES: tuple[str, ...]`, the API/secret key pairs in the order the senders use them:
    `("HARNESS_PLATFORM_API_KEY", "HARNESS_PLATFORM_SECRET_KEY", "FI_API_KEY", "FI_SECRET_KEY", "FUTURE_AGI_API_KEY", "FUTURE_AGI_SECRET_KEY", "AGENT_LEARNING_API_KEY", "AGENT_LEARNING_SECRET_KEY")`.
  - `NEVER_UPLOADED_PREFIXES = ("FI_", "ALK_", "AGENTCC_", "FUTURE_AGI_", "AGENT_LEARNING_", "HARNESS_PLATFORM_")`.

- [ ] **Step 1: Write the failing tests** in `tests/test_mode.py`:
  - `test_defaults`: `resolve(environ={})` → `Mode(Execution.LOCAL, Telemetry.AUTO, ...)`, with `decided_by == {"execution": "default", "telemetry": "default"}`.
  - `test_argument_beats_env`: `resolve(telemetry="off", environ={"ALK_TELEMETRY": "on"}).telemetry is Telemetry.OFF`.
  - `test_alk_env_beats_legacy`: `{"ALK_TELEMETRY": "on", "AGENT_LEARNING_TELEMETRY": "off"}` → `ON`.
  - `test_legacy_off_switches_force_off`: parametrised over `AGENT_LEARNING_TELEMETRY=off`, `HARNESS_OBSERVABILITY=off`, `HARNESS_OBSERVABILITY=0` → `OFF`, with `decided_by["telemetry"]` naming the variable.
  - `test_sync_local_maps_to_offline`: `{"AGENT_LEARNING_SYNC": "local"}` → `OFFLINE`.
  - `test_invalid_env_value_raises`: `{"ALK_TELEMETRY": "of"}` raises `ModeError` with the message `ALK_TELEMETRY must be one of auto, on, offline, off`. Same pattern for `ALK_EXECUTION`: `must be one of local, platform`.
  - `test_values_are_case_and_space_insensitive`: `" Platform "` → `PLATFORM`.
- [ ] **Step 2:** `uv run pytest -q tests/test_mode.py`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `_mode.py` with the signatures above. Pure functions, no I/O, no caching.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat(TH-11282): add execution/telemetry resolver`.

### Task A2: CLI flags and process-wide mode

**Files:**
- Modify: `src/fi/alk/harness/cli.py`:
  - `build_parser()` (~1547): add the flags to the `run`, `simulate` and `auto` subparsers;
  - `main()` (~1739): resolve and export.
- Modify: `src/fi/alk/__init__.py` (or wherever `configure` is exported): extend `fi.alk.configure()` with `execution=` and `telemetry=` keyword arguments.
- Test: `tests/harness/test_cli_mode_flags.py`

**Interfaces:**
- Consumes: A1 `resolve`, `ModeError`.
- Produces:
  - `cli._add_mode_flags(parser: argparse.ArgumentParser) -> None`: adds `--on {local,platform}`, `--telemetry {auto,on,offline,off}` and `--local-only` (store_true). `--local-only` conflicts with `--on platform`, or with a `--telemetry` other than `off`; that is an argparse error (exit 2).
  - `_mode.export(mode: Mode, environ: MutableMapping[str, str] = os.environ) -> None`: sets `ALK_EXECUTION`/`ALK_TELEMETRY` so child processes inherit them. For `OFF` it also sets `AGENT_LEARNING_TELEMETRY=off`; for `OFFLINE` it sets `AGENT_LEARNING_SYNC=local`, so `telemetry/_contract.py` obeys without changes.
  - `main()` calls `resolve(execution=args.on, telemetry=...)` then `export(...)` before `asyncio.run`. On `ModeError` it prints the message to stderr and returns 2.

- [ ] **Step 1: Write the failing tests:**
  - `test_local_only_exports_off`: `main(["run", "--name", "x", "--local-only"])` with `_run` monkeypatched to a no-op leaves `os.environ["ALK_TELEMETRY"] == "off"` and `os.environ["AGENT_LEARNING_TELEMETRY"] == "off"`.
  - `test_cli_rejects_unknown_on_value`: `main([... "--on", "cloud"])` raises `SystemExit` with code 2.
  - `test_local_only_conflicts_with_on_platform`: exit 2.
  - `test_env_invalid_value_exits_2`: `ALK_TELEMETRY=bogus` makes `main([...])` return 2, and stderr contains `must be one of`.
  - `test_configure_accepts_mode`: `fi.alk.configure(telemetry="offline")` → `_mode.current().telemetry is Telemetry.OFFLINE`.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement `_add_mode_flags` and `export`, and wire `main()` and `configure()`.
- [ ] **Step 4:** Run. Expected: PASS. Also run `tests/test_config_and_facades.py`; expected PASS, unchanged.
- [ ] **Step 5:** Commit `feat(TH-11282): --on/--telemetry/--local-only flags`.

### Task A3: "keys present" ignores repo `.env`, and every sender asks `_mode`

**Files:**
- Modify: `src/fi/alk/harness/cli.py` `_load_connection_env` (~822): record the platform-key names it loaded from the repository in `ALK_REPOSITORY_ENV_NAMES` (comma-separated names, never values).
- Modify: `src/fi/alk/_mode.py`: add `reporting_blocked()` and `keys_present()`.
- Modify: `src/fi/alk/harness/platform.py` `configured()` (127-134): return `_mode.reporting_blocked()` when it is non-empty, before the existing checks.
- Modify: `src/fi/alk/harness/observability.py` `enabled()` (33-36): return `False` when `_mode.reporting_blocked()`.
- Modify: `src/fi/alk/telemetry/_contract.py` `sync_mode()` (108-116): `OFF` → the existing off value; `OFFLINE` → `"local"`.
- Modify: `src/fi/alk/harness/run/platform_evals.py` `configured()` (43-44): return `False` unless `_mode.current().execution is Execution.PLATFORM`. This covers the judging decision; the code is deleted with V1.
- Test: `tests/test_mode.py` (extend), `tests/harness/test_reporting_gate.py`

**Interfaces:**
- Produces:
  - `_mode.keys_present(environ=None) -> bool`: true when an API key and a secret key resolve from `PLATFORM_KEY_NAMES`, excluding any name listed in `ALK_REPOSITORY_ENV_NAMES`.
  - `_mode.reporting_blocked(environ=None) -> str`: `""` when reporting may happen. Otherwise one of these reasons:
    - `telemetry off (ALK_TELEMETRY=off), so this run stays local` (with the deciding variable named);
    - `telemetry offline, so this run is kept locally; upload later with agent-learn runs sync`;
    - `Future AGI keys not set, so this run stays local`;
    - `Future AGI keys came only from the agent's .env, so this run stays local; export them in your shell to report`.
  - `_mode.require_keys(mode: Mode, environ=None) -> None`: raises `ModeError("telemetry=on needs FI_API_KEY and FI_SECRET_KEY")` or `ModeError("--on platform needs FI_API_KEY and FI_SECRET_KEY")` when keys are missing. `main()` calls it after `export`.

- [ ] **Step 1: Write the failing tests:**
  - `test_repo_env_keys_do_not_enable_reporting`: write `FI_API_KEY=k` and `FI_SECRET_KEY=s` to `tmp/.env`; call `_load_connection_env(tmp)` with neither name set in the shell. Then:
    - `os.environ["FI_API_KEY"] == "k"` (the agent still gets it);
    - `"FI_API_KEY" in os.environ["ALK_REPOSITORY_ENV_NAMES"]`;
    - `platform.configured()` contains `came only from the agent's .env`;
    - `observability.enabled() is False`.
  - `test_shell_keys_enable_reporting_in_auto`: keys exported in the shell plus an `ALK_TELEMETRY` default → `platform.configured() == ""`.
  - `test_off_blocks_every_sender`: shell keys plus `ALK_TELEMETRY=off` →
    - `platform.configured()` starts with `telemetry off`;
    - `observability.enabled() is False`;
    - `_contract.sync_mode() == <off value>`;
    - `platform_evals.configured() is False`.
  - `test_offline_keeps_ledger_local`: `sync_mode() == "local"`.
  - `test_platform_evals_never_local`: shell keys plus `ALK_EXECUTION` unset → `platform_evals.configured() is False`.
  - `test_require_keys_on_without_keys`: `telemetry=on` with no keys raises `ModeError` with the text above.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run, then the gate: `uv run pytest -q tests/harness/test_cli_connection_env.py tests/harness/test_observability.py tests/telemetry tests/test_mode.py tests/harness/test_reporting_gate.py`. Expected: PASS.
- [ ] **Step 5:** Commit `feat(TH-11282): every sender asks the resolver; repo .env keys never enable reporting`.

### Task A4: gate the Node/Python simulation-mark hook

**Files:**
- Modify: `src/fi/alk/harness/process_runtime.py` (~2640-2665): do not inject the simulation-mark hook when `_mode.reporting_blocked()` is non-empty.
- Test: `tests/harness/test_simulation_mark_gate.py`

**Interfaces:** consumes A3 `reporting_blocked`.

- [ ] **Step 1: Write the failing test** `test_mark_hook_not_injected_when_off`. Build a process spec as the existing `process_runtime` tests do (reuse their fixture helper), with an OTLP endpoint in its environment and `ALK_TELEMETRY=off`. Assert that `sitecustomize.py` is not written and `simulation_mark_bootstrap.py` is not copied. Companion test `test_mark_hook_injected_in_auto_with_endpoint`: unchanged behaviour.
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement the guard.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit.

### Task A5: notice on keyed auto runs

**Files:**
- Modify: `src/fi/alk/harness/cli.py` `main()`.
- Test: `tests/harness/test_cli_mode_flags.py` (extend).

**Interfaces:** consumes A3. Produces `_mode.notice(mode, environ=None) -> str`: returns `Reporting to {host} · use --local-only to stop` when telemetry is `AUTO` and `reporting_blocked() == ""`, otherwise `""`. `{host}` is the hostname of `HARNESS_PLATFORM_URL` or `FI_BASE_URL`, defaulting to `api.futureagi.com`.

- [ ] **Step 1:**
  - `test_notice_printed_once_on_keyed_auto`: capsys shows exactly one notice line on stderr.
  - `test_no_notice_when_off_or_no_keys`.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task A6: egress e2e test (credential-free, runs in CI)

**Files:**
- Create: `tests/harness/egress_recorder.py`. Port of `exp3`'s recorder: a local HTTP "fake Future AGI" sink that records method, path and header names, never bodies or values.
- Create: `tests/harness/test_local_only_egress_e2e.py`.

**Interfaces:**
- Produces:
  - `egress_recorder.Sink`: a context manager that starts on a free port. `.url` returns the base URL; `.requests() -> list[dict]` returns the recorded requests.

**Test approach:** run the real CLI in a subprocess (`python -m fi.alk.harness.cli ...`) with:
- `FI_BASE_URL` and `HARNESS_PLATFORM_URL` pointing at the sink;
- shell keys set;
- a repo `.env` that also has keys.

The model stage is replaced by a scripted conversation through the module's existing test seam:
- use the seam the current `tests/test_harness.py` run tests use for `run_suite`;
- if none exists, add `ALK_TEST_SCRIPTED_RUN=<path to results json>`, read only by `_run`/`_simulate` when `ALK_TEST_MODE=1`.

That way the real resolver, `.env` loader, `platform.begin/send_result/deliver`, observability and ledger code all run.

- [ ] **Step 1: Write the failing tests:**
  - `test_local_only_egress_with_keys_in_shell_and_repo_env`: `harness simulate ... --local-only` → `sink.requests() == []`, and the exit code is 0.
  - `test_auto_with_shell_keys_reports`: the same command without `--local-only` → the sink saw `POST /simulate/api/alk-simulate/...`. This proves the test can see traffic.
  - `test_telemetry_offline_writes_ledger_no_egress`: `sink.requests() == []`, and the run ledger exists under the artifact dir.
- [ ] **Step 2:** Run. Expected: the first and third tests FAIL before A3 is applied, if A6 is written first. When run after A3, write the tests first and check they fail with A3 reverted (`git stash push -m th11282-a6` per the stash rules, then apply back).
- [ ] **Step 3:** Implement the recorder and any test seam.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `test(TH-11282): egress e2e for --local-only`.

**Phase A gate:**
- `uv run pytest -q tests/harness tests/telemetry tests/test_mode.py tests/test_config_and_facades.py tests/test_harness.py` passes.
- Claude whole-phase review.
- Done-when covered: "with `--local-only` and FI keys in the shell and in the agent's `.env`, no Future AGI traffic other than model calls"; "every keyed `auto` run prints where it is reporting".

---

## Phase B: `harness run` reports like `simulate`; local tracing (ALK)

### Task B1: `harness run` reports

**Files:**
- Modify: `src/fi/alk/harness/cli.py` `_run` (660-711): after `run_suite`, when `platform.configured() == ""`, call `platform.deliver(results, chosen, destination, modality=contract.modality or "text")` and print its outcome the way `run/tools.py:371` does. Otherwise print `not reported to the platform: {reason}`.
- Test: `tests/harness/test_run_reports.py`.

**Interfaces:** consumes A3. `platform.deliver(results, scenarios, destination, *, modality) -> tuple[Reported | None, list[str]]` already exists (`harness/platform.py:643`).

- [ ] **Step 1:**
  - `test_run_delivers_when_keyed`: monkeypatch `run_suite` to return two results and `platform.deliver` to record its call. With shell keys, `deliver` is called once with both results.
  - `test_run_does_not_deliver_when_off`: `ALK_TELEMETRY=off` → not called, and stdout contains `not reported to the platform: telemetry off`.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.
- [ ] **Step 6:** Extend A6 with `test_run_auto_reports_and_local_only_does_not`, using the sink.

### Task B2: local tracing in the CLI `auto` path

**Files:**
- Modify: `src/fi/alk/harness/observability.py`:
  - `begin()` gains `local: bool = False`;
  - when local, the project defaults to `FI_HARNESS_PROJECT` or `"alk-local"`, and the tag is `alk-local` instead of `hosted-harness` (`:68`, `:964-970`);
  - update the module docstring: hosted reports to the platform's account; local reports to the user's own account.
- Modify: `src/fi/alk/harness/cli.py` `_auto` (~965): when `observability.enabled()` and `args.job` is `None` (a direct CLI run, not the executor), call `observability.begin(job.job_id, job.run_id, {}, local=True, secret_values=<values of the declared connection names>)`, and `observability.end()` in `finally`.
- Test: `tests/harness/test_observability.py` (extend).

**Interfaces:** `begin(job_id: str, run_id: str, context: Mapping | None = None, *, local: bool = False, secret_values: Iterable[str] = ()) -> None`. Keep the existing parameters. If `begin` already takes secrets under another name, reuse that name and note it.

- [ ] **Step 1:**
  - `test_local_begin_uses_local_project_and_tag`, using the in-memory exporter fixture already in the file.
  - `test_auto_cli_traces_only_when_enabled`: monkeypatch `begin`/`end`; `_auto` called directly with keys → `begin(local=True)` once and `end` once even when a stage raises; `ALK_TELEMETRY=off` → not called.
  - `test_local_trace_masks_declared_secret_values`: a span attribute containing a declared value is exported with that value masked.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

**Phase B gate:** phase A suites plus `tests/harness/test_observability.py tests/harness/test_run_reports.py` pass, then review.

---

## Phase C: local runs use the certified V2 lane (ALK)

**Precondition (manual, live):** run the certified lane once on the exp1 Compose agent (`examples/harness/generic_multi_store_chat`) in a cloud VM with `AGENTCC_API_KEY`, using `tools/exp2b_certified.py` adapted to this branch. If it fails, phase C stops and a bug is filed before V1 removal (TH-10650). Record the result in `alk-research/t37-toggle-checks/D_compose_v2.md`.

### Task C1: `harness auto` builds a certified job and runs it through `HarnessExecutor`

**Files:**
- Modify: `src/fi/alk/harness/cli.py` `_auto` (965-1010): when `getattr(args, "job", None) is None` (a direct CLI call), build the job with:
  - `metadata["generic_harness_v1"] = True`;
  - `agent.secret_refs = {n: {"manager": "env", "key": n, "purpose": "target_provider"} for n in _declared_connection_env_names(source)}`;
  - `runtime = local_runtime_requirements()`.

  Then return the exit status of `await HarnessExecutor().run(job, source=source, output=destination)`. The executor calls back into `_auto` with `args.job` set, so there is no recursion.
- Create or modify: `src/fi/alk/harness/local_certified_runtime.py`: add `local_runtime_requirements() -> RuntimeRequirements`, sized from the host (`cpu_units = min(os.cpu_count() or 2, 4)`, `memory_mb = min(host_total_mb // 2, 8192)`). This fixes F15.
- Test: `tests/harness/test_auto_certified_lane.py`.

**Interfaces:** consumes `HarnessExecutor.run(job, *, source, output, ...) -> HarnessJobStatus` (`executor.py:135`). Produces the exit code mapping: completed with all passed → 0; checks failed → 2; failed → 1.

- [ ] **Step 1:**
  - `test_cli_auto_builds_certified_job`: monkeypatch `HarnessExecutor.run` to capture the job. Assert `job.metadata["generic_harness_v1"] is True`, the `secret_refs` keys equal the declared names with `manager == "env"`, and `job.runtime.cpu_units >= 1`.
  - `test_local_runtime_requirements_never_below_admission`: the defaults are at least the minimums `process_runtime` admits (`process_runtime.py:480-517`).
  - `test_executor_reentry_does_not_recurse`: `_auto` with `args.job` set takes the existing path.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.
- [ ] **Step 6 (live, cloud VM):** `test_auto_runs_framework_agent_certified` (`@pytest.mark.live_credentialed`). Run `agent-learn harness auto --path examples/harness/openai_agents_support --count 2 --local-only` and assert exit 0 and `results.json` with 2 scenarios.

**Phase C gate:** phases A–B suites plus `tests/harness/test_auto_certified_lane.py` pass; the live test passes in the VM; review.

---

## Phase D: `--on platform` with a fresh build on the platform (ALK)

### Task D1: secret selection and display

**Files:**
- Create: `src/fi/alk/harness/submit_secrets.py`.
- Test: `tests/harness/test_submit_secrets.py`.

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) class SecretPlan`: `values: dict[str, str]`, `files: dict[str, Path]`, `skipped: list[str]`.
  - `plan_secrets(source: Path, environ: Mapping[str, str]) -> SecretPlan`:
    - names come from `_declared_connection_env_names(source)`;
    - names with a `NEVER_UPLOADED_PREFIXES` prefix go to `skipped`;
    - names whose value is a path to an existing file go to `files` (for example `GOOGLE_APPLICATION_CREDENTIALS`);
    - empty values are skipped.
  - `describe(plan: SecretPlan) -> str`: names only, e.g. `uploading secrets: OPENAI_API_KEY, STRIPE_KEY (files: GOOGLE_APPLICATION_CREDENTIALS); not uploaded: FI_API_KEY`.

- [ ] **Step 1:**
  - `test_fi_and_alk_names_never_planned` (a `.env` with `FI_API_KEY`, `ALK_X`, `AGENTCC_API_KEY`, `OPENAI_API_KEY`) → `values` keys are `{"OPENAI_API_KEY"}`.
  - `test_file_credentials_go_to_files`.
  - `test_describe_never_contains_values`: assert that no value string appears in `describe(...)`.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task D2: `submit.py`, the source-upload path

**Files:**
- Create: `src/fi/alk/harness/submit.py`.
- Modify: `pyproject.toml`: add the optional extra `platform = ["futureagi>=0.8.0"]`.
- Test: `tests/harness/test_submit.py`, using a fake SDK client (see Interfaces) and no network.

**Interfaces:**
- Consumes: D1; `fi.platform` client operations `simulation.jobs.upload_sources`, `simulation.jobs.set_secret_values`, `simulation.jobs.upload_secret_file`, `simulation.jobs.create`, `simulation.jobs.get`, `simulation.environments.versions.list` (SDK `_operations.py:243-254`, `resources/simulation.py:122-200`).
- Produces:
  - `class SubmitError(RuntimeError)`: carries `.step: Literal["upload_source", "secrets", "create_job", "wait", "download"]`.
  - `async def submit(*, source: Path, out: Path, name: str, count: int, client: Any | None = None, interactive: bool, keep_platform_secrets: bool = False) -> int`:
    1. upload the source archive;
    2. resolve the environment (create it through `jobs.create` with `source.kind="archive"` and `credential_values` on the first run; on reruns, use `versions.list` to read `credential_names` and call `set_secret_values` only when needed);
    3. poll `jobs.get` until a terminal stage;
    4. download artifacts into `out` with the same layout as a local run (`job.json`, `runs.json` or `results.json`, `transcripts/`).

    Returns 0 / 2 / 1 like the local CLI.
  - Name-exists message, phase D version (no fingerprints yet): `{NAME} already exists on environment "{env}"; it will be replaced (creates a new agent version). Use --keep-platform-secrets to keep the stored value.` Interactive runs ask y/N; non-interactive runs follow `--keep-platform-secrets`.
  - `cli.main`: when `mode.execution is PLATFORM` and the subcommand is `auto`, call `submit(...)` instead of `_auto`. The `--keep-platform-secrets` flag is added to `auto`.

- [ ] **Step 1:**
  - `test_submit_happy_path_uses_archive_source_and_downloads_layout`: the fake client records calls in order `upload_sources → create → get… → download`; `out/runs.json` exists; exit 0.
  - `test_submit_never_sends_fi_names` (asserts on the recorded `credential_values` keys).
  - `test_rerun_with_existing_name_asks_before_replacing`: the fake `versions.list` returns `credential_names=["OPENAI_API_KEY"]`; non-interactive without the flag → replaced, with the message printed once; with `--keep-platform-secrets` → `set_secret_values` is not called for that name.
  - `test_platform_without_keys_exits_2_with_message` (through `main`).
  - `test_on_platform_with_telemetry_off_warns`: `--on platform --telemetry off` prints `a platform run is always recorded on the platform; --telemetry off only skips copying results back` and still submits.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task D3: failure handling

**Files:** `src/fi/alk/harness/submit.py`, `tests/harness/test_submit.py`.

- [ ] **Step 1:**
  - `test_submit_failure_after_upload_reports_step_and_writes_no_results`: the fake `create` raises → exit 1; stderr contains `create_job`; `out/runs.json` does not exist.
  - `test_wait_timeout_names_job_url`: the fake `get` never finishes and the timeout is set to 0.1 s → exit 1, and the message contains the job id.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task D4: live cross-repo e2e (cloud VM)

**Files:** `tests/harness/test_submit_live.py` (`@pytest.mark.live_credentialed`).

- [ ] Run against the platform e2e stack started from the platform worktree (`e2e/` Compose, mock sandbox). It must exercise only the API plumbing. Set `FI_BASE_URL=http://localhost:8100` and keys for the seeded e2e org.
  - Assert `agent-learn harness auto --on platform --path examples/harness/openai_agents_support` creates a job whose source kind is `archive`, uploads `OPENAI_API_KEY` only, and reaches a terminal stage on the mock sandbox.
  - The full sandbox run is checked manually on dev/staging. Record the outcome in `t37-toggle-checks/E2E_platform.md`.

**Phase D gate:** all ALK suites plus `tests/harness/test_submit*.py` pass; the live test passes in the VM; review.

---

## Phase E: platform accepts a pre-built bundle (platform repo)

All paths are under `futureagi/` in the platform worktree unless they start with `e2e/`.

### Task E1: `bundle` source kind and reserved metadata

**Files:**
- Modify: `simulate/serializers/harness_job.py`:
  - `HarnessSourceSerializer.kind` (~136): add `"bundle"`;
  - add `bundle_artifact_id = serializers.UUIDField(required=False, allow_null=True)`;
  - `validate`: a `bundle` source requires both `bundle_artifact_id` and `archive_artifact_id` (the source is still needed);
  - `validate_metadata` (680-702): add `"authoring_object_key"`, `"simulation_only"` and `"provided_bundle"` to `reserved`.
- Modify: `api_contracts/openapi` (regenerate per the repo's contract workflow).
- Test: `simulate/tests/test_harness_job_serializer.py` (extend).

**Interfaces:** produces source `{"kind": "bundle", "bundle_artifact_id": UUID, "archive_artifact_id": UUID}`.

- [ ] **Step 1:**
  - `test_bundle_source_requires_bundle_and_archive_ids`;
  - `test_bundle_source_accepted`;
  - `test_user_metadata_cannot_set_authoring_object_key` (each of the 3 keys → a `"reserved execution-control keys"` error).
  - Before adding the reserved keys, grep for callers that pass these keys through `HarnessJobCreateSerializer`, and list them in the commit message. If any exist, set the keys after validation in those callers instead.
- [ ] **Steps 2–5:** `bin/test -- simulate/tests/test_harness_job_serializer.py -q` (FAIL), implement, run (PASS), commit `feat(TH-11282): bundle job source kind`.

### Task E2: bundle upload endpoint with cheap checks

**Files:**
- Modify: `simulate/views/harness_job.py`: add `@action(detail=False, methods=["post"], url_path="bundles", parser_classes=[MultiPartParser])` named `bundle_upload`, with viewer-denied, scoped to org and workspace like `source_upload`.
- Create: `simulate/services/harness_bundle_upload.py`.
- Test: `simulate/tests/test_harness_bundle_upload.py`.

**Interfaces:**
- Produces:
  - `check_uploaded_bundle(archive: bytes) -> UploadedBundle`.
  - `@dataclass UploadedBundle`: `digest: str`, `source_digest: str`, `generator_version: str`, `files: int`.
  - Uses `harness_versioning/archives.py` `read_archive` (:126), `_regular_members` (:296), `member_digests` (:307).
  - Checks:
    - size ≤ `settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES` (default 200 MiB);
    - safe paths, no symlinks;
    - `manifest.json` present with `schema_version == "futureagi.environment-bundle.v2"`;
    - every `files[]` entry's sha256 and size match;
    - no unlisted files;
    - the digest has the form `sha256:<64 hex>`;
    - no `runtime-validation.json` trusted, i.e. it is stripped from the stored archive.
  - Stores the archive content-addressed with `sealed_key` (:259) and `put_archive` (:268).
  - Response 201: `{"bundle_artifact_id", "digest", "source_digest", "generator_version"}`.
  - Errors are 422 with codes `bundle_schema_unsupported`, `bundle_file_mismatch`, `bundle_unlisted_file`, `bundle_unsafe_path`, `bundle_too_large`.

- [ ] **Step 1:**
  - `test_valid_v2_bundle_is_stored_and_digest_returned`. Use the fixture bundle built from ALK `tests/fixtures/hosted_bundle_v2`; copy a minimal sealed bundle into `simulate/tests/fixtures/bundle_v2_min/`.
  - `test_v1_bundle_rejected_schema_unsupported`.
  - `test_tampered_file_rejected_file_mismatch`.
  - `test_symlink_rejected`.
  - `test_runtime_validation_json_is_stripped`.
  - `test_viewer_cannot_upload`.
  - `test_other_workspace_cannot_reference_bundle`.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task E3: create a job from a bundle; ALK version check

**Files:**
- Modify: `simulate/services/hosted_harness_gateway.py` `acquire_source_archive` (1391-1411): `kind == "bundle"` loads the source archive from `archive_artifact_id`, exactly like `archive`.
- Modify: the job create path (`services/harness_provider.py`, where the archive source is handled): for `bundle`, pack the stored bundle as `environment-bundle/` inside an authoring archive, set `metadata.authoring_object_key` and `metadata.provided_bundle = True`, and record `bundle_digest` and `generator_version` on the job. Follow `harness_versioning/assembly.py:1168-1178`.
- Modify: the version check. When `generator_version` differs from the sandbox ALK version (`settings.ALK_SANDBOX_VERSION`, or the template pin in `hosted_sandbox/factory.py:42-50`), respond 409 `bundle_version_mismatch` with `{"expected": ..., "got": ...}` so ALK can offer a fresh build.
- Modify: `simulate/models/harness_versioning.py` `HarnessAgentVersionRuntime.SourceKind` (:402-407): add `BUNDLE = "bundle"`. Create the migration.
- Test: `simulate/tests/test_harness_bundle_job.py`.

- [ ] **Step 1:**
  - `test_bundle_job_sets_provided_bundle_and_authoring_key`;
  - `test_bundle_job_source_archive_is_the_uploaded_source`;
  - `test_version_mismatch_requests_rebuild` (409 with the code);
  - `test_bundle_job_records_digest_and_generator_version`.
- [ ] **Steps 2–5:** Run (FAIL), implement plus migration, run (PASS) including `python manage.py makemigrations --check --dry-run`, commit.

### Task E4: sandbox copies and re-certifies a provided bundle

**Files:**
- Modify: `simulate/services/hosted_harness_gateway.py` (3478-3560):
  - `provided_bundle = bool(metadata.get("provided_bundle"))`;
  - when true, `bundle_command` copies `/work/authoring/environment-bundle` to `/work/bundle` and **never** copies `runtime-validation.json` (`rm -f /work/runtime-validation.json`);
  - `harness_builds` is false;
  - `bundle_steps` always prepends `bundle_cache.certify_steps(prove=False, deadline_at=...)` and `source_check_command(<bundle source_digest>)`, before the copy branch result.
- Test: `simulate/tests/test_hosted_harness_gateway.py` (extend; it already asserts command steps).

- [ ] **Step 1:**
  - `test_provided_bundle_never_copies_runtime_validation`: the step text contains no `cp /work/authoring/runtime-validation.json`.
  - `test_provided_bundle_runs_certify_and_source_check_before_entrypoint`: the order is certify → source check → copy → entrypoint.
  - `test_provided_bundle_skips_authoring`: no `bundle_author_v2` and no `--await-harness` in any step.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task E5: secret compare endpoint and file credentials beyond Google

**Files:**
- Modify: `simulate/views/harness_environment.py`: add `POST /simulate/api/harness-environments/{id}/secrets/compare/`. The body is `{"values": {NAME: value}}`; the response is `{NAME: "new" | "unchanged" | "different"}`. It compares against the default agent version's `credential_fingerprints` using the same org-keyed hash `change_credentials` uses (`services/harness_agent_versions.py`). It never returns values or fingerprints. Viewer-denied.
- Modify: `simulate/views/harness_job.py` `secret_file_upload` (:164-172): accept any `environment_name` that passes `check_credential_values` name rules. Store under the same encrypted path. Keep the 5 MiB limit. Mount the file in the sandbox at the path the variable points to (follow the Google ADC handling in `hosted_harness_gateway.py:815` and `:2115`).
- Modify: the `version_not_runnable` error (`harness_agent_versions.py:1379-1385`): add `detail.names_added` and `detail.names_removed`, so ALK can print them.
- Test: `simulate/tests/test_harness_secret_compare.py`, `simulate/tests/test_agent_stored_secrets.py` (extend).

- [ ] **Step 1:**
  - `test_compare_reports_new_unchanged_different`;
  - `test_compare_never_echoes_values` (no request value appears in the response body);
  - `test_compare_other_workspace_404`;
  - `test_non_google_credential_file_accepted_and_encrypted`;
  - `test_version_not_runnable_lists_changed_names`.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task E6: Playwright e2e for the bundle path

**Files:**
- Create: `e2e/flows/simulate/bundle-upload.spec.ts`.
- Modify: `e2e/stack/mock-daytona/server.mjs`: record every executed command in an in-memory journal, exposed at `GET /journal` (test-only, loopback). Skip this if a journal already exists.
- Create: `e2e/fixtures/bundle_v2_min.tgz` (the same minimal bundle as E2).

Tests follow the house style (`SIM-E2E-<next free number>`; check `e2e/` for the highest id first):
- [ ] `SIM-E2E-1127` "a developer uploads a locally built bundle and the platform runs it without rebuilding":
  - API: upload the source archive, upload the bundle, create the job with `kind: bundle`.
  - State: the DB row has `provided_bundle=true` and `bundle_digest` equals the upload response.
  - Mock journal: has a certify command and has no `bundle_author_v2`.
  - UI: the environment page shows "Uploaded bundle".
- [ ] `SIM-E2E-1128` "a self-certified fake bundle is re-certified": upload a bundle with a forged `runtime-validation.json`. The journal shows a certify step, and the stored archive has no `runtime-validation.json`.
- [ ] `SIM-E2E-1129` "a bundle from another ALK version asks for a fresh build": 409 `bundle_version_mismatch`.
- [ ] Run `yarn playwright test flows/simulate/bundle-upload.spec.ts` against the stack in the cloud VM. Expected: PASS. Commit.

### Task E7: provenance in the API and UI

**Files:**
- Modify: `simulate/serializers/harness_environment.py`: the versions list exposes `source_kind` and `bundle_digest`.
- Modify: the frontend environment page (`frontend/src/...`, wherever version source is shown; find it with `rg "source_kind" frontend/src`): render "Uploaded bundle (built locally at {time})" vs "Built on the platform".
- Test: a serializer test, a frontend Vitest for the label, and E6's UI assertion.

- [ ] Steps: test (FAIL), implement, test (PASS), commit.

**Phase E gate:**
- Backend `make test-unit` (or CI-equivalent shards) passes.
- `makemigrations --check` is clean.
- The `api_contracts` check passes.
- E6 Playwright passes in the VM.
- Then review.

---

## Phase F: ALK uses the bundle path (ALK + SDK)

### Task F1: SDK operations for the new endpoints

**Files (SDK worktree):** regenerate operations from the platform OpenAPI (phase E1, E2 and E5 contracts): `simulation.jobs.upload_bundle`, `simulation.environments.secrets.compare`. Tests per the SDK's generated-op test pattern.

- [ ] Test, regenerate, test, commit. Bump the version per the SDK release rules.

### Task F2: bundle-or-fresh-build choice

**Files:**
- Modify: `src/fi/alk/harness/submit.py`.
- Modify: `cli.py` (add `--use-bundle` / `--fresh-build` to `auto`, mutually exclusive).
- Test: `tests/harness/test_submit_bundle.py`.

**Interfaces:**
- Produces:
  - `find_local_bundle(out_root: Path, source: Path) -> LocalBundle | None`.
  - `LocalBundle`: `path`, `digest`, `source_digest`, `built_at`, `generator_version`, `stale: bool` (the source digest differs from the current source).
- Rules:
  - No bundle → fresh build (phase D path).
  - A bundle exists and the run is interactive → prompt `Upload the existing bundle (built {built_at}) or do a fresh build on the platform? [B/f]`, adding `warning: the source has changed since this bundle was built` when stale.
  - Non-interactive → `--use-bundle` is the default; when stale and neither flag is given, use a fresh build and print why.
  - A 409 `bundle_version_mismatch` → print the expected/got versions and fall back to a fresh build.

- [ ] **Step 1:**
  - `test_no_local_bundle_uses_fresh_build`;
  - `test_existing_bundle_uploaded_by_default_non_interactive`;
  - `test_stale_bundle_prompts_and_defaults_to_fresh_in_ci_when_digest_differs`;
  - `test_version_mismatch_falls_back_to_fresh_build`;
  - `test_use_bundle_and_fresh_build_are_exclusive`.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task F3: same/different value message using the compare endpoint

**Files:** `submit.py`, `tests/harness/test_submit.py`.

- [ ] **Step 1:**
  - `test_unchanged_secret_not_reuploaded`;
  - `test_different_secret_prints_exact_replace_message` (the Global Constraints text, with the version number from the platform response);
  - `test_new_secret_uploaded_without_prompt`.
- [ ] **Steps 2–5:** Run (FAIL), implement, run (PASS), commit.

### Task F4: one run list

**Files:** `src/fi/alk/harness/cli.py` (sessions list command: find the existing `sessions`/`list` subcommand with `rg "def _sessions|add_parser\(\"sessions\"" src/fi/alk/harness/cli.py`).

Local session records gain `where: "local" | "platform"`, `bundle_digest` and, for platform runs, `job_id`/`url`.

- [ ] Test `test_list_shows_local_and_platform_runs_tagged`, implement, commit.

### Task F5: live cross-repo e2e (cloud VM)

- [ ] Extend `tests/harness/test_submit_live.py` with `test_on_platform_uploads_local_bundle`, against the platform branch's e2e stack. Build locally with `--local-only`, then `--on platform --use-bundle`. Assert:
  - the job source kind is `bundle`;
  - the digest equals the local bundle's;
  - the mock journal shows certify and no authoring.

**Phase F gate:**
- All ALK suites pass.
- The SDK tests pass.
- Live e2e passes in the VM.
- Then a whole-branch review of all three repos against every "Done when" line of TH-11282, checked off with the evidence (test names) in `t37-toggle-checks/DONE.md`.

---

## Done-when → test map

| Ticket "Done when" | Proven by |
|---|---|
| Same environment runs with `--on local` and `--on platform`, same result layout | C1 live, D2 `test_submit_happy_path_uses_archive_source_and_downloads_layout`, D4, F5 |
| With a local bundle, `--on platform` asks bundle or fresh; the uploaded bundle runs as is | F2 tests, E4, E6 `SIM-E2E-1127`, F5 |
| Platform rejects or rebuilds tampered, self-certified, V1 and version-mismatched bundles | E2 tests, E3 `test_version_mismatch_requests_rebuild`, E4, E6 `SIM-E2E-1128/1129` |
| Secrets uploaded automatically, never FI/ALK/AgentCC, names listed, unchanged not re-uploaded, replace message shown | D1, D2, F3 |
| Local run graded only by ALK's judge, with or without FI keys | A3 `test_platform_evals_never_local`, C1 |
| `--local-only` with FI keys in shell and repo `.env`: no Future AGI traffic except model calls, in CI | A6 |
| `--telemetry offline` then `agent-learn runs sync` uploads | A6 `test_telemetry_offline_writes_ledger_no_egress`, plus the existing `tests/telemetry` sync tests |
| Every keyed `auto` run prints where it is reporting | A5 |

## Out of scope for this plan

- Removing the V1 bundle and lane (TH-10650).
- The eval changes (TH-11270).
- Hosted `metadata.telemetry` not being set (found during checks). File it separately.
- The platform calling back into a user-hosted environment.

## Changes during execution

- **2026-12-01, phase E:** the upload is the local **authoring tree**, not a bare bundle. Sandbox certification reads `contract.json`, `scenarios/` and `handlers/`, not only `environment-bundle/`.
  - ALK uploads `contract.json`, `scenarios/`, `handlers/` and `schema.sql` (when present) plus `environment-bundle/`. It does not upload `runs/`, `generic-harness/` or any `runtime-validation.json`.
  - Django checks the `environment-bundle/` subtree.
  - After re-certification, the sandbox fails with `bundle_changed_by_certification` unless the certified bundle's digest equals the uploaded digest. This keeps "the exact local bundle runs".
  - Affects E2, E3, E4 and F2.
- **2026-12-01, phase A:** the simulation-mark hook is dropped only for an explicit `off` (not `offline`, not missing keys): hosted sandboxes never carry `FI_*` keys and may queue sync locally. `HARNESS_OBSERVABILITY=off` only turns off ALK tracing; it does not force telemetry `off`, because the platform sets it in every hosted sandbox (`hosted_harness_gateway.py:707`).
