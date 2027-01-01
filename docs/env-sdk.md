# Environment SDK and `alk env` Guide

This guide documents the public extension contracts (`fi.alk.extensions`), package manifest (`alk-env.toml`), file-selection and licence rules, isolated execution model, certification checks (C1–C8), shipped templates, coding-agent skill files, and the `alk env` CLI.

---

## 1. Extension and Registry Architecture

ALK has four separate extension or registry mechanisms. They stay separate by design so discovery, metadata admission, simulation adapters, benchmark runners, and internal model backends do not collapse into one surface:

| Mechanism | Responsibility | Public extension point? |
|---|---|---|
| `fi.alk.extensions._REGISTRY` | Metadata records for 10 points (`environment`, `loss`, `optimizer`, `generator`, `world`, `tools`, `tasks`, `events`, `persona`, `verifier`) plus `extension_admission` | Yes |
| `fi.simulate.registry` | Runnable adapters for the simulation engine (`fi.simulate.environments`, `fi.simulate.endpoints`, `fi.simulate.simulators`) | Simulation engine adapters |
| `fi.alk.bench.runner_protocol` | Benchmark runner classes keyed by `world_runtime` (hosts packaged worlds via `env_package_world`) | Internal runner registry |
| `fi.alk.harness.backends` | Model loop that ALK itself runs on | No (internal only) |

### Discovery and Admission Rules (AD-J Amendment)

1. **Metadata-only discovery:** `fi.alk.extensions.discover_extensions` and `discover_environments` read `importlib.metadata` entry points (`fi.alk.environments`, `fi.alk.worlds`, `fi.alk.verifiers`, `fi.alk.tools`) and `alk-env.toml` without importing any package.
2. **Explicit loading only:** A package is loaded only when a user or command names it. Packages that install files under the shared `fi/` namespace are refused.
3. **Certificate-backed admission:** In gated contexts (`release-check`, promotion, training), `extension_admission` requires a green certificate whose certified digest matches the loaded package digest.

---

## 2. `fi.alk.extensions` v1 Contracts

Import package authoring contracts from a single module:

```python
from fi.alk.extensions import (
    API_VERSION,        # "1"
    Event,
    EventSource,
    Evidence,
    EvidenceVerifier,
    FinishedRun,
    Persona,
    Reference,
    Task,
    TaskSource,
    ToolCall,
    ToolPack,
    World,
    tool,
)
```

### Core Types

- **`Task(id, split, prompt, data={}, private={}, max_turns=20)`:** Separates world-visible `data` from withheld `private` data. `split` is `"train"`, `"validation"`, or `"test"`. `task.private` is always stripped before reaching the world child.
- **`World`:** Subclass for stateful Python environments. Implement `reset(self, task, seed)` and `state(self)`, and decorate agent-callable methods with `@tool` (or `@tool(writes=True)` for state-mutating tools). Override `tools(self, task)` to mask tools per episode and `close(self)` for cleanup.
- **`ToolPack`:** Attaches extra `@tool` methods to an existing `World` instance.
- **`TaskSource`:** Implement `splits() -> Mapping[str, int]` and `task(split, index) -> Task`. `TaskSource` runs deterministically at seal time; packages support up to **5,000** tasks (use `corpus` above that limit).
- **`Event` and `EventSource`:** Inject deterministic post-call text events or faults (`events(task, seed)`).
- **`Persona`:** Optional user simulator interface (`opening()`, `reply(agent_text)`, `close()`).
- **`FinishedRun(task, state, calls, messages)`:** Frozen episode snapshot delivered to the verifier after the world child exits.
- **`Evidence(passed, world_state={}, components={}, reason="")` and `EvidenceVerifier`:** Verifiers return **evidence**, never a reward number. `passed=True` or `False` records a graded verdict; `passed=None`, a crash, or a timeout maps to `grading_status="ungraded"` (`reward: null`) so an unmeasured check is never scored as a failure.
- **`Reference`:** Implement `solve(self, task, call)` using the same tools exposed to an agent so certification can verify solvability.

### Choosing the Right Mechanism

| Environment type | Package kind / hook | Notes |
|---|---|---|
| State machine, game, or clock simulation | `python_wheel` (`World`, `@tool`, `TaskSource`, `EvidenceVerifier`, `Reference`) | Pure-Python package isolated via JSON-lines children |
| Database, API, or one-page browser site | `release_pair` (`environment.json`, `tools.json`, `policy.json`, `world.sql`, `handlers/`, `site.json`, `site/`, `suite/`) | Sealed via `designed` + `releases`, certified with `gates.gate_world` |
| Container or shell task | `harbor` (`[harbor] root = "tasks"`) | Folder of `task.toml` tasks with `solution/` and `tests/` |
| Large lazy dataset (> 5,000 tasks) | `corpus` (`[corpus] release = "release"`) | Sealed corpus release with `corpus.json` index |
| Wrapped `alk harness auto` agent bundle | `bundle_v2` (`[bundle] root = "authoring"`) | Private only; wraps customer agent bundle for `--certify-only` |
| Desktop applications | Not open in v1 | Desktop applications must be pre-installed in the runtime image |

### Stability Promise

`alk-env.toml` declares `api = "1"`. Within version 1, changes are additive only. Breaking removals require `api = "2"`.

---

## 3. Package Manifest (`alk-env.toml`)

Every package has one strict manifest at its root. Unknown keys are refused.

```toml
schema = "futureagi.env-package.v1"
api = "1"
name = "@acme/parcel-desk"
version = "1.0.0"
kind = "python_wheel"
title = "Parcel desk"
summary = "Reroute parcels without breaking delivery rules."
domain = "operations_simulation"
modalities = ["text", "tool"]
withheld = ["src/parcel_desk/held/**"]
answer_exposure = "withheld"

[license]
package = "Apache-2.0"
notice = "NOTICE"

[entrypoints]
world = "parcel_desk.world:ParcelDesk"
tasks = "parcel_desk.held.tasks:Tasks"
verifier = "parcel_desk.held.verify:Held"
reference = "parcel_desk.held.verify:Solve"

[splits]
train = 40
test = 10

[limits]
max_turns = 20
call_timeout_seconds = 30
memory_mb = 1024
```

### Package Kinds and Kind-Specific Tables

| `kind` | Required table | Computed `runtime_kind` | Notes |
|---|---|---|---|
| `python_wheel` | `[entrypoints]` | `env_package_world` | Pure-Python wheel; no sdists (`setup.py`) or native extensions (`.so`/`.pyd`/`.dylib`/`.dll`) in v1 |
| `release_pair` | `[release] root = "."` | `sealed_release` | Designed source (`environment.json` + `suite/`) or pre-sealed `environment/` + `suite/` |
| `harbor` | `[harbor] root = "tasks"` | `harbor` | Shell/container task folders |
| `corpus` | `[corpus] release = "release"` | `corpus` | Sealed corpus release directory |
| `bundle_v2` | `[bundle] root = "authoring"` | `process_bundle` | Private only; wraps an `alk harness auto` authoring tree |

- **`network`, `gpu`, and custom images are not supported in v1.** Declaring any of them is rejected as an unknown manifest key: packages run with no network, no GPU, and ALK's runtime image.
- **`runtime_kind` and `hosting` are computed**, never declared in `alk-env.toml`.
- **Python entry-point packaging:** In `pyproject.toml`, register `[project.entry-points."fi.alk.environments"]` pointing to your package module and include `alk-env.toml` inside the wheel via `[tool.hatch.build.targets.wheel.force-include]`.

### Forks (`[base]`)

A fork pins its parent package in `[base]`:

```toml
[base]
ref = "@acme/parcel-desk@1.0.0"
digest = "sha256:..."
override = ["tasks"]
```

Allowed `override` values are `tasks`, `events`, `persona`, `tools`, `verifier`, and `world`. Forks never receive their base's held-out files, cannot move a base held-out task into the fork's `train` split, and must preserve base data licences and share-alike obligations.

---

## 4. File Selection and Withheld Rules

All packing, sealing, and certification steps use one selector: `fi.alk.envkit.files.select`.

| File category | Environment archive (world child) | Suite archive (verifier child) | Public suite | Preview |
|---|:--:|:--:|:--:|:--:|
| World code, tools, `Task.prompt`, `Task.data` | Yes | Yes | Train only | Train prompts only |
| `withheld` matches & always-withheld paths | No | Yes | Never | Never (count only) |
| `.env*`, keys, credential files, caches, VCS dirs | Skipped / refused | Skipped / refused | Skipped / refused | Skipped / refused |
| `certificate.json`, `proofs.json`, `runtime-validation.json`, `alk-env.lock.json`, etc. | Stripped | Written by certifier | Certifier's | Certifier's |

### Invariants

- **Always withheld (cannot be removed by manifest):** `solution/`, `solutions/`, `verifier/`, files or directories starting with `reference` or `answers`, the Python modules named by `entrypoints.tasks`, `entrypoints.verifier`, and `entrypoints.reference`, and (for `harbor`) `tests/` and `steps/*/tests/`.
- **Unmatched `withheld` globs fail closed:** Every pattern in `withheld` must match at least one file so a typo cannot silently publish held-out data.
- **No symlinks or secrets:** Symlinks fail selection immediately. File names and contents are scanned for credentials without ever echoing secret values.
- **Public train-only suite:** Sealed as an independent root suite with `provenance.derived_from = <full_suite_digest>` and `parent = null`, keeping only train scenarios, train-used sub-goals, and train split entries, then scanned across encodings for held-out keys and answers.
- **Allowlisted preview:** Contains only allowlisted train task cards (`<= 100` tasks, `<= 256 KiB`) plus a withheld count summary.

---

## 5. Licence Table and Hosting Policy

`hosting` is derived from the strictest licence across `license.package` and every `[[license.data]]` entry:

| SPDX Identifier | Local run | `alk env certify` | Private push | Public push | Computed `hosting` |
|---|:--:|:--:|:--:|:--:|---|
| `Apache-2.0`, `MIT`, `BSD-2-Clause`, `BSD-3-Clause`, `ISC`, `CC0-1.0`, `CC-BY-4.0`, `CDLA-Permissive-2.0`, `ODC-By-1.0` | Yes | Yes | Yes | Yes | `hosted` |
| `CC-BY-SA-4.0`, `ODbL-1.0` (share-alike; forks must keep licence) | Yes | Yes | Yes | Yes (with notice) | `hosted` |
| `LicenseRef-Proprietary` | Yes | Yes | Yes | No | `private` |
| `CC-BY-NC-4.0`, `CC-BY-NC-SA-4.0` | Yes | Local only | No | No | `byo_only` |
| `CC-BY-ND-4.0`, `UNVERIFIED`, `NOASSERTION`, empty, or unlisted | Yes (warning) | No | No | No | `refused` |

Certification records `"licence declared by the author"` and makes no legal determination beyond enforcing the SPDX table.

---

## 6. Isolated Execution Model

Package code never runs in the ALK host process. Communication uses JSON lines over `stdin`/`stdout` (nothing is unpickled):

1. **World child:** Receives only non-withheld package files (unpacked limit **64 MiB** for `python_wheel`). `Task.private` is always empty. Runs `World`, `ToolPack`, `EventSource`, and `Persona`.
2. **Verifier / Reference child:** Receives the full package and starts **strictly after the world child has exited**. Runs `TaskSource`, `Reference`, and `EvidenceVerifier`.

| Environment | `ALK_HANDLER_ISOLATION` | Boundary |
|---|---|---|
| Hosted sandbox | `namespace` (required; any other value is refused as unmeasured) | Linux user namespace, unprivileged UID, no network, empty environment, private `/tmp` |
| Local laptop | `process` (default when unset outside Linux namespaces) | Separate child process with an empty environment. **Warning: in `process` mode, package code can still read your local files and use your local network.** |

---

## 7. Certification Checks (C1–C8) and Exit Codes

Both local `alk env certify` and the hosted sandbox entry point (`python -m fi.alk.harness.env_certify --package P [--base B] --output O`) call the same certification function without reading any model API key or requiring internet access.

| Check | Requirement |
|---|---|
| **C1** | Tools and schemas valid; for `python_wheel`, world child loads cleanly without withheld files |
| **C2** | Reference solution passes deterministically across **3** runs |
| **C3** | Untouched / nop run fails (prevents vacuous verifiers) |
| **C4** | Every withheld file and held-out key/answer is absent from the environment archive and public suite |
| **C5** | No held-out text leaks into prompts, tool schemas, `Task.data`, or first observations (answers under 12 chars are counted under `not_checked.short_answers`) |
| **C6** | Sealing twice in clean directories yields identical digests and reproducible archives |
| **C7** | Splits are disjoint, match declared counts in `[splits]`, and respect fork split rules |
| **C8** | Allowlisted train-only preview validates within size and field caps with zero leaks |

- **Task sampling:** Certifies every task up to **200**, and a deterministic digest-seeded sample of **200** tasks above that. The certificate (`schema_version = "futureagi.env-certification.v1"`) reports `sample.checked`, `sample.total`, and `sample.seed`.
- **Judge-only tasks:** Counted under `not_checked.judge_only_tasks`; certification still requires at least one settled deterministic task.

### Exit Codes

| Exit code | Status | Meaning |
|---|---|---|
| `0` | `certified` | All applicable checks passed |
| `1` | `rejected` | One or more checks failed or licence/policy rejected |
| `2` | `bad_input` | Invalid path, manifest, unmatched withheld glob, symlink, or invalid arguments |
| `3` | `unmeasured` | Required isolation or check could not be measured (never treated as a pass or failure) |

---

## 8. `alk env` CLI Commands

All local commands accept `--local-only`.

| Command | Description |
|---|---|
| `alk env init DIR [--template python\|cua\|agent]` | Scaffold a working environment package plus the three coding-agent skill files |
| `alk env doctor [DIR]` | Validate `alk-env.toml`, licence policy, required extras/binaries, and isolation mode |
| `alk env test [DIR] [--task ID] [--base PATH]` | Fast local checks C1–C5 on up to 5 tasks (1 reference run) without writing to disk |
| `alk env certify [DIR] [--out DIR] [--base PATH]` | Full certification (C1–C8, 3 reference runs, reproducible archives, preview, and certificate) |
| `alk env serve [DIR] [--port 8788]` | Serve the environment over ORS on loopback `127.0.0.1` only; writes throwaway `FI_API_KEY` and `FI_SECRET_KEY` exports to a 0600 file and prints only its path (`source <path>`) |
| `alk env list [--registry DIR] [--install-dir DIR]` | List installed `fi.alk.environments` packages, local folder-registry releases, and side-by-side installs |

---

## 9. Shipped Templates

| Template | Kind | Description |
|---|---|---|
| `python` (default) | `python_wheel` | **Parcel desk** (`@acme/parcel-desk`): 40 train + 10 test tasks, `ParcelDesk` world (`find_parcel`, `reroute`), withheld `held/` tasks and verifier/reference |
| `cua` | `release_pair` | **Deskboard site** (`@acme/deskboard-site`): one-page browser task board (`site.json`, `site/`, `world.sql`, SQLite handlers, train/test scenarios) |
| `agent` | `bundle_v2` | **Agent bundle** (`@acme/agent-bundle`): wraps an `alk harness auto` output directory (`[bundle] root = "authoring"`) for local `--certify-only` certification |

---

## 10. Coding-Agent Skill Files

`alk env init` writes the canonical authoring guide from `src/fi/alk/envkit/skill/SKILL.md` identically into three locations so Claude Code, Codex, and Cursor follow the same certification workflow:

- `.claude/skills/alk-env/SKILL.md`
- `AGENTS.md`
- `.cursor/rules/alk-env.mdc`

The skill requires running `alk env test` after each authoring step and forbids reporting completion before `alk env certify` exits `0`.
