---
kind: agent-learning.docs-page.v1
track: reference
backing: []
artifact_kinds: []
commands:
  - agent-learn doctor
postcondition: python -c "from fi.alk import trinity; s=trinity.trinity_status(); assert s['status']=='passed', s; print('ok')"
claims: []
doctor_checks:
  - missing_engine_modules
  - public_boundary_passed
opt_in_lane: false
---

# Runtimes and Local Isolation

> **Twin:** none — reference page (`backing: []`). Requirements and failure
> checks below match `pyproject.toml`, `src/fi/alk/harness/world/workspace.py`,
> `src/fi/alk/harness/process_runtime.py`, `src/fi/alk/harness/privilege.py`,
> `src/fi/alk/harness/containment.py`, and `src/fi/alk/harness/egress_proxy.py`.

## 1. Host requirements by workflow

| Workflow | Needs | Failure check when missing |
| --- | --- | --- |
| Offline quickstart (`agent-learn doctor`, `init . --preset run`, `run manifests/run.json`) | **Python `>=3.10`** (`pyproject.toml`) and `agent-learning-kit`. No Docker, no host database binaries, no API keys, no network. | `agent-learn doctor` checks module availability (`missing_engine_modules`). |
| Compose-backed agents and generated container worlds | **Docker** (`docker` CLI and running daemon). Selected automatically when the agent folder contains `compose.yaml`, `compose.yml`, `docker-compose.yaml`, or `docker-compose.yml` (`src/fi/alk/harness/runtime_selection.py`), or when building a container world (`src/fi/alk/harness/world/workspace.py`). | `world/workspace.py` `available()` fails with `"docker is not installed, or not on the path"` or `"docker is installed but not running: ..."`. |
| Native process worlds with managed datastores (`runtime.kind = "process"`) | Host datastore binaries on `PATH` for whichever managed engines the bundle declares (`src/fi/alk/harness/process_runtime.py`): PostgreSQL requires **`postgres`** and **`initdb`**; Redis requires **`redis-server`**; RabbitMQ requires **`rabbitmq-server`**. | `preflight_host_engine_binaries()` fails before building or starting any process with diagnostic code `host_engine_binary_missing` (`"<binary> not on PATH; install it (e.g. brew install <package>) and add its bin directory to PATH"`). |
| Harness model stages (`harness auto`, `author`, `understand`, `build`, `scenarios`, `live`, `chat`, `run`, `simulate`) | A **Gemini model route** via either **(1) Agent Command Center** (`AGENTCC_API_KEY`, optional `AGENTCC_BASE_URL`, plus `ALK_HARNESS_MODEL` set to a Gemini model) or **(2) direct Vertex Gemini** (`ALK_HARNESS=vertex-gemini` and `ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER=1`, with `GOOGLE_CLOUD_PROJECT`, `GOOGLE_APPLICATION_CREDENTIALS` or active `gcloud` login, and optional `ALK_VERTEX_LOCATION`, default `global`). | `refuse_a_model_we_cannot_afford` (`src/fi/alk/harness/config.py`) refuses Claude and non-Gemini model names (including the default `claude-sonnet-4-6`) with `"this harness may only spend on gemini models"` or `"it is not recognisably a gemini model"`. |
| Hosted runs from the CLI (`harness auto --on platform`) | Optional extra `agent-learning-kit[platform]` (`futureagi>=0.8.0`) plus shell-exported platform keys (such as `FI_API_KEY` and `FI_SECRET_KEY`). | `submit.py` exits 2 with `"install agent-learning-kit[platform] to use --on platform"`; `_mode.require_keys` exits 2 with `"--on platform needs FI_API_KEY and FI_SECRET_KEY"`. |
| Hardened coding benchmark lane (`agent-learn bench --sandbox docker`) | Running Docker daemon. Without one, Docker rows are recorded as `void` rather than silently downgraded to `subprocess`. | `bench/_docker.py` records `void` with `docker unavailable`. |

### Note on the Gemini model guard

`src/fi/alk/harness/config.py` enforces `BILLABLE = ("gemini",)` across harness
stages. Without a gateway key, the default `claude` backend targets Anthropic on
Vertex (`CLAUDE_CODE_USE_VERTEX`), which cannot pass the Gemini guard. Until the
guard changes for local user-supplied keys, local harness runs must use either
Agent Command Center (`AGENTCC_API_KEY` + Gemini `ALK_HARNESS_MODEL`) or direct
Vertex Gemini (`ALK_HARNESS=vertex-gemini` +
`ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER=1`). An OpenAI or Anthropic key
alone cannot drive the harness stages today.

## 2. Local isolation vs. hosted isolation

Local runs do **not** have parity with the hosted Future AGI sandbox. Be clear
about what boundary exists on your machine:

| Boundary | Local machine | Hosted Future AGI platform | Source |
| --- | --- | --- | --- |
| Container isolation | **World container only**, when running a Compose agent or a generated container world (and `--sandbox docker` in `bench`, which applies `--network none`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--read-only`, and non-root `65534`). Native process worlds run directly on your host. | Isolated sandbox VM per job | `src/fi/alk/harness/world/workspace.py`, `src/fi/alk/bench/_docker.py` |
| Per-user OS privilege separation | **None.** Local machines run in `fixed_user` mode: every native process runs as your own OS user. | **Enabled** via `ALK_PROCESS_ISOLATION=required` (requires Linux capabilities `chown`, `dac_override`, `fowner`, `kill`, `setgid`, `setuid` and `fs.protected_hardlinks=1`). | `src/fi/alk/harness/privilege.py` |
| Process tree containment (cgroups) | **None.** No writable Linux cgroup v2 leaf (`cgroup.kill`, Linux 5.14+) is provisioned locally. | **Enabled** via per-execution cgroup v2 leaves (`containment.py`). | `src/fi/alk/harness/containment.py` |
| Egress firewall | **None.** `egress_proxy.py` is cooperative (`HTTP_PROXY` / `HTTPS_PROXY`); a client that ignores proxy variables connects directly. | **Enabled** by the sandbox firewall outside the process. | `src/fi/alk/harness/egress_proxy.py` |

## 3. Check your local runtime

```bash
agent-learn doctor
```

Verify the check passes:

```bash
python -c "from fi.alk import trinity; s=trinity.trinity_status(); assert s['status']=='passed', s; print('ok')"
```

## 4. When it fails

| Symptom | Cause | Next step |
| --- | --- | --- |
| `docker is not installed, or not on the path` / `docker is installed but not running` | Missing or stopped Docker daemon for a Compose agent or container world | Start Docker Desktop / Colima / `dockerd` and retry. |
| `host_engine_binary_missing` (`postgres`, `initdb`, `redis-server`, or `rabbitmq-server`) | Native process world declared a managed datastore whose host binary is not on `PATH` | Install the package (for example `brew install postgresql` or `brew install redis`) and add its `bin` directory to `PATH`. |
| `process_isolation_unavailable` | `ALK_PROCESS_ISOLATION=required` was exported on a host without Linux capabilities, `fs.protected_hardlinks=1`, or writable cgroup v2 | Unset `ALK_PROCESS_ISOLATION` for local runs; per-user isolation is hosted-only. |

## 5. Related pages

- [Network boundaries](network-boundaries.md) — every outbound channel, trigger, and off switch.
- [Environment bundle formats](bundle-formats.md) — v1 and v2 schemas and `--on platform` upload rules.
- [Supported frameworks](../frameworks/supported.md) — generated proof table (only a row marked proven at Run is supported for local runs).
