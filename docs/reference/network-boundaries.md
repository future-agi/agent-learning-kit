---
kind: agent-learning.docs-page.v1
track: reference
backing: []
artifact_kinds: []
commands:
  - agent-learn doctor
  - agent-learn init . --preset run
  - agent-learn run manifests/run.json --output artifacts/run.json
postcondition: python -c "import json; p=json.load(open('artifacts/run.json')); assert p['kind']=='agent-learning.run.v1' and p['status']=='passed', p; print('ok')"
claims: []
doctor_checks:
  - missing_engine_modules
  - api_key_configured
  - public_boundary_passed
opt_in_lane: false
---

# Network Boundaries

> **Twin:** none — reference page (`backing: []`). Verified by
> [`tests/test_offline_quickstart_egress.py`](../../tests/test_offline_quickstart_egress.py)
> and [`tests/harness/test_local_only_egress_e2e.py`](../../tests/harness/test_local_only_egress_e2e.py).

## 1. What leaves your machine

Agent Learning Kit (ALK) separates outbound traffic into three distinct groups:
**Model and provider calls**, **Future AGI platform calls**, and **Telemetry**.
Telemetry is never mixed with model-provider calls.

By default, ALK runs locally (`ALK_EXECUTION=local`). Local results stay on your
machine until you export Future AGI API keys in your shell (or pass `--on platform`).
Keys present only in an agent repository's `.env` file (tracked in
`ALK_REPOSITORY_ENV_NAMES`) never trigger reporting to Future AGI.

### Mode resolution and flags

Harness execution and telemetry policy are resolved in `src/fi/alk/_mode.py` in
this precedence order (first set value wins):

1. CLI flags on `agent-learn harness auto`, `agent-learn harness run`, and
   `agent-learn harness simulate`: `--on {local,platform}`,
   `--telemetry {auto,on,offline,off}`, and `--local-only` (shorthand for
   `--on local --telemetry off`).
2. Environment variables: `ALK_EXECUTION` (`local` | `platform`) and
   `ALK_TELEMETRY` (`auto` | `on` | `offline` | `off`).
3. Legacy environment variables: `AGENT_LEARNING_TELEMETRY=off` (maps to
   `telemetry=off`) and `AGENT_LEARNING_SYNC=local` (maps to
   `telemetry=offline`).
4. Defaults: `execution=local`, `telemetry=auto`.

When `telemetry=auto` and shell-exported Future AGI keys resolve, ALK prints a
one-line notice on stderr before running:
`Reporting to <host> · use --local-only to stop`.

---

### Model and provider calls

| Channel | Trigger | Destination and content | Off switch | Source |
| --- | --- | --- | --- | --- |
| ALK's own model steps (`harness auto`, `author`, `understand`, `build`, `scenarios`, `live`, `chat`, `run`, `simulate`) | Always for model-driven harness commands | **Gateway route:** when `AGENTCC_API_KEY` is set, ALK sends prompts, agent source excerpts, simulated user turns, and local judge inputs to Agent Command Center (`AGENTCC_BASE_URL`, default `https://gateway.futureagi.com`; hosted runs may set `ALK_CLAUDE_GATEWAY_URL` + `ALK_CLAUDE_GATEWAY_API_KEY`). **Direct Vertex route:** without a gateway key, the default `claude` backend uses Vertex AI (`CLAUDE_CODE_USE_VERTEX`, `CLOUD_ML_REGION`, `ANTHROPIC_VERTEX_PROJECT_ID` / `GOOGLE_CLOUD_PROJECT`, `GOOGLE_APPLICATION_CREDENTIALS` or active `gcloud` login), or `ALK_HARNESS=vertex-gemini` when `ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER=1` is set. **Gemini guard:** `refuse_a_model_we_cannot_afford` currently permits Gemini models only (`BILLABLE = ("gemini",)`), so set `ALK_HARNESS_MODEL` to a Gemini model (the default `claude-sonnet-4-6` is refused by the guard). | No switch for model-driven harness steps (they need a model). Use the scripted offline quickstart below for zero-network runs. | `src/fi/alk/harness/config.py`, `src/fi/agentcc.py`, `src/fi/alk/harness/backends/__init__.py` |
| Your agent under test's own calls | Whenever the agent under test calls an external service or model API | Whatever endpoints, prompts, or payloads your agent sends. ALK points only its own model clients at Agent Command Center and leaves the agent's provider base URLs unchanged. | Your own agent configuration (for example, pointing the agent at a local stub). Local runs have no egress firewall. | `src/fi/agentcc.py` |
| Build-time package and image downloads | Building an agent environment or container world | Package registries (`pip`/`uv`/`npm`) and container image registries pulled by Compose or Dockerfile builds. | No switch unless all required packages and container images are already cached locally. | `src/fi/alk/harness/bundle_author_v2.py`, `src/fi/alk/harness/certified_compose_runtime.py` |

---

### Future AGI platform calls

Future AGI platform calls require both an API key and a secret key exported in
your shell (from `HARNESS_PLATFORM_API_KEY`/`HARNESS_PLATFORM_SECRET_KEY`,
`FI_API_KEY`/`FI_SECRET_KEY`, `FUTURE_AGI_API_KEY`/`FUTURE_AGI_SECRET_KEY`, or
`AGENT_LEARNING_API_KEY`/`AGENT_LEARNING_SECRET_KEY`). Keys loaded only from the
agent repository's `.env` file do not enable platform calls.

| Channel | Trigger | Destination and content | Off switch | Source |
| --- | --- | --- | --- | --- |
| Run reports | `harness simulate`, `harness run`, or local `harness auto` when shell keys resolve and telemetry is `auto` or `on` | `POST`/`PATCH` to `{HARNESS_PLATFORM_URL or FI_BASE_URL}/simulate/api/alk-simulate/...` (optional `HARNESS_PLATFORM_WORKSPACE_ID`). Sends `RunTest`, `TestExecution`, and `CallExecution` records: transcripts, checkpoints, evaluations, metadata, and audio recordings (when present). | Unset shell keys, pass `--local-only`, pass `--telemetry offline` or `--telemetry off`, or set `ALK_TELEMETRY=offline`, `ALK_TELEMETRY=off`, or `AGENT_LEARNING_TELEMETRY=off`. | `src/fi/alk/harness/platform.py`, `src/fi/alk/harness/cli.py` |
| Observe tracing | `FI_API_KEY` and `FI_SECRET_KEY` set in shell, reporting not blocked, and `HARNESS_OBSERVABILITY` not disabled | OTLP HTTP spans to `FI_BASE_URL` (project `FI_HARNESS_PROJECT`, default `alk-local` locally). Sends stage, model, and tool spans after `_CleaningExporter` masks secret values. | `HARNESS_OBSERVABILITY=off` (disables Observe tracing only, without blocking run reports or ledger sync), or `--local-only` / `--telemetry offline` / `--telemetry off` / `ALK_TELEMETRY=offline` / `ALK_TELEMETRY=off` / `AGENT_LEARNING_TELEMETRY=off`. | `src/fi/alk/harness/observability.py` |
| Platform evals | `ALK_EXECUTION=platform` (`--on platform`), reporting not blocked, and `FI_API_KEY` + `FI_SECRET_KEY` set | Future AGI eval API (`turing_large` / `turing_flash`). Sends run transcripts and tool-call records for platform grading templates. Local runs (`--on local`, default) do not call platform evals even when keys are exported. | Run locally (`--on local` / `ALK_EXECUTION=local`, the default), or pass `--local-only` / `--telemetry offline` / `--telemetry off`. | `src/fi/alk/harness/run/platform_evals.py` |
| Hosted submission (`--on platform`) | Explicit `agent-learn harness auto --on platform` (or `ALK_EXECUTION=platform`) with `agent-learning-kit[platform]` installed and shell keys set | Uploads agent source archive, optional locally certified v2 bundle (`futureagi.environment-bundle.v2`, controlled by `--use-bundle` / `--fresh-build`), and non-platform agent secrets (`--keep-platform-secrets` keeps stored values). Variables prefixed with `FI_`, `ALK_`, `AGENTCC_`, `FUTURE_AGI_`, `AGENT_LEARNING_`, or `HARNESS_PLATFORM_` are never uploaded. | Omit `--on platform` (default is `--on local`), or pass `--local-only`. On a platform run, `--telemetry off` skips copying results back locally; the platform still records the hosted run. | `src/fi/alk/harness/submit.py`, `src/fi/alk/_mode.py` |

---

### Telemetry

Telemetry in ALK consists of two surfaces only: the local run ledger and keyed
metadata sync to your own Future AGI account.

| Channel | Trigger | Destination and content | Off switch | Source |
| --- | --- | --- | --- | --- |
| Local run ledger | Every kit run when telemetry is `auto`, `on`, or `offline` | Local disk only: `${AGENT_LEARNING_HOME:-~/.agent-learning}/ledger/runs.jsonl` (override directory with `AGENT_LEARNING_LEDGER_PATH`). Appends a content-addressed, hash-chained metadata row (`run_id`, kind, phase, verdicts, scores, hashes). Opens zero network connections. | `--local-only`, `--telemetry off`, `ALK_TELEMETRY=off`, or `AGENT_LEARNING_TELEMETRY=off` (disables both ledger writes and sync). | `src/fi/alk/telemetry/_ledger.py`, `src/fi/alk/telemetry/_contract.py` |
| Keyed metadata sync | Shell keys resolve and sync mode is `auto` (default), or explicit `agent-learn runs sync` | `POST {FI_TRACES_URL or FI_BASE_URL or AGENT_LEARNING_API_URL or FUTURE_AGI_API_URL}/tracer/v1/traces` (default `https://api.futureagi.com/tracer/v1/traces`). Sends metadata rows only by default; `--content` is refused unless the row has a capture+redaction contract. Inspect payloads offline with `agent-learn runs sync --queued --dry-run`. | Unset shell keys; keep ledger rows locally with `--telemetry offline`, `ALK_TELEMETRY=offline`, or `AGENT_LEARNING_SYNC=local` (sync later with `agent-learn runs sync`); or disable ledger and sync with `--local-only`, `--telemetry off`, `ALK_TELEMETRY=off`, or `AGENT_LEARNING_TELEMETRY=off`. | `src/fi/alk/telemetry/_sync.py`, `src/fi/alk/telemetry/_emit.py`, `src/fi/alk/telemetry/_run.py` |
| Anonymous analytics | Never | None. Anonymous analytics are structurally absent from `src/fi/`; the `telemetry_boundary` release gate fails if any analytics host or SDK enters the source tree. | Not applicable (absent). | `src/fi/alk/trinity.py` |
| Update check / version ping | Never | None. ALK does not check PyPI or any remote endpoint for newer versions, and has no update-check flag or environment variable. | Not applicable (absent). | `src/fi/alk/` |

---

### Cloud only

The following capabilities exist only on the hosted Future AGI platform and are
not part of local ALK runs:

- **Epochs:** automated fix-and-verify improvement loops.
- **Insights:** cross-run failure clustering and issue discovery.
- **Shared run history:** workspace-level run records and team views.
- **Hosted isolation:** Linux per-user OS isolation (`ALK_PROCESS_ISOLATION=required`),
  cgroup v2 containment, and a sandbox egress firewall. See
  [Runtimes and local isolation](runtimes.md).

## 2. Run the offline quickstart (zero network)

The three commands below run completely offline with no API keys, no Docker, and
zero non-loopback network connections:

```bash
agent-learn doctor
agent-learn init . --preset run
agent-learn run manifests/run.json --output artifacts/run.json
```

To keep a local ledger row while blocking all Future AGI egress even when shell
keys are exported:

```bash
ALK_TELEMETRY=offline agent-learn run manifests/run.json --output artifacts/run.json
```

## 3. What you built

```bash
python -c "import json; p=json.load(open('artifacts/run.json')); assert p['kind']=='agent-learning.run.v1' and p['status']=='passed', p; print('ok')"
```

## 4. When it fails

| Symptom | First-mile class | Check |
| --- | --- | --- |
| `refusing to run on ...: this harness may only spend on gemini models` | model guard | Set `ALK_HARNESS_MODEL` to a Gemini model reached through `AGENTCC_API_KEY` or Vertex AI. |
| `--on platform needs FI_API_KEY and FI_SECRET_KEY` or `telemetry=on needs FI_API_KEY and FI_SECRET_KEY` | missing shell keys | Export `FI_API_KEY` and `FI_SECRET_KEY` in your shell (keys in the agent's `.env` do not count). |
| `--local-only conflicts with --on platform or --telemetry other than off` | flag conflict | Remove `--local-only` or drop the conflicting `--on` / `--telemetry` flag. |
| `install agent-learning-kit[platform] to use --on platform` | missing extra | Install `agent-learning-kit[platform]` or run locally (`--on local`). |

## 5. Prove it / keep it

`tests/test_offline_quickstart_egress.py` executes the three offline quickstart
commands in a subprocess with non-loopback sockets blocked and verifies:

1. Zero non-loopback connections and `status == "passed"` with no keys set.
2. Zero non-loopback connections, zero platform HTTP requests, and one written
   ledger row when Future AGI keys are exported with `ALK_TELEMETRY=offline`.

See [Runtimes and local isolation](runtimes.md) for host requirements and
[Environment bundle formats](bundle-formats.md) for bundle schemas and `--on platform`
uploads.
