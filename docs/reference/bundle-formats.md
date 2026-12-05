---
kind: agent-learning.docs-page.v1
track: reference
backing: []
artifact_kinds: []
commands:
  - agent-learn doctor
postcondition: python -c "from fi.alk.harness.bundle import BUNDLE_SCHEMA_VERSION; from fi.alk.harness.bundle_v2 import BUNDLE_V2_SCHEMA_VERSION; assert BUNDLE_SCHEMA_VERSION=='futureagi.environment-bundle.v1'; assert BUNDLE_V2_SCHEMA_VERSION=='futureagi.environment-bundle.v2'; print('ok')"
claims: []
doctor_checks:
  - missing_engine_modules
opt_in_lane: false
---

# Environment Bundle Formats

> **Twin:** none — reference page (`backing: []`). Schema versions and rules
> below are read directly from `src/fi/alk/harness/bundle.py`,
> `src/fi/alk/harness/bundle_v2.py`, `src/fi/alk/harness/bundle_author_v2.py`,
> `src/fi/alk/harness/authoring_runtime_validation.py`, and
> `src/fi/alk/harness/submit.py`.

## 1. Schema versions

ALK uses two distinct, non-interchangeable environment bundle schemas. A bundle
contains no resolved secrets; runtime credentials are injected when a job starts,
and manifest validation rejects secret-shaped fields (`_reject_secret_values`).

| Schema ID | Written by | Structure | Accepted by `--on platform`? | Source |
| --- | --- | --- | --- | --- |
| `futureagi.environment-bundle.v1` | `export_session_bundle()` called from `agent-learn harness build` (and the `build` stage of `agent-learn harness auto --out <dir>` for legacy non-native worlds) via `after_world()` in `src/fi/alk/harness/cli.py`. | `manifest.json` with `digest` (`sha256:...`), `runtime` (`compose`, `process`, or `external`), `services`, `capabilities`, `readiness`, `provenance`, and `files`, plus an embedded source snapshot under `services/source/`. Restarted locally with `agent-learn harness environment up --bundle <path> --out <dir>`. | **No.** `submit.py`'s `find_local_bundle()` ignores v1 manifests (returns `None`), and the hosted v2 preflight (`process_preflight.py`) rejects `futureagi.environment-bundle.v1` with `bundle_schema_unsupported` rather than guessing. | `src/fi/alk/harness/bundle.py`, `src/fi/alk/harness/cli.py`, `src/fi/alk/harness/process_preflight.py` |
| `futureagi.environment-bundle.v2` | `bundle_author_v2.py` (native process worlds) and `compose_integration.py` (Compose v2 worlds), invoked during `agent-learn harness auto --out <dir>` runtime validation (`authoring_runtime_validation.py`). Validated bytes are frozen to `<out>/generic-harness/certified-bundle/`. | `manifest.json` with `digest` (`sha256:...`), `runtime` (`process`, `compose`, `scenarios_only`, or `external`, plus `evidence_seam`: `http_tool` or `tool_trace`), `processes` (managed engines `postgres`/`redis`/`rabbitmq` and source processes), `seed` (store baselines and sentinels), `capabilities`, `readiness`, `files`, and `provenance` (`source_digest`, `generator_version`). | **Yes.** `agent-learn harness auto --on platform` detects `<out>/generic-harness/certified-bundle/manifest.json` via `find_local_bundle()` and uploads it with authoring inputs (`contract.json`, `scenarios/`, `handlers/`, `schema.sql`) unless `--fresh-build` is passed. | `src/fi/alk/harness/bundle_v2.py`, `src/fi/alk/harness/bundle_author_v2.py`, `src/fi/alk/harness/submit.py` |

### Uploading a local v2 bundle (`--on platform`)

When you run `agent-learn harness auto --path <repo> --out <dir> --on platform`:

- `submit.py` (`find_local_bundle()`) checks `<out>/generic-harness/certified-bundle/manifest.json`
  for `schema_version == "futureagi.environment-bundle.v2"`, a valid `sha256:`
  digest, and a non-empty `generator_version`, and compares `source_digest`
  against the current repository fingerprint (returning `stale=True` if the
  source changed). Non-v2 or invalid manifests return `None`.
- If the bundle is fresh, `--on platform` offers (interactive) or selects
  (non-interactive) uploading that certified bundle. Use `--use-bundle` to force
  uploading it or `--fresh-build` to skip it and build on the platform instead.
- If the bundle is stale (`source_digest` mismatch), ALK prints a warning
  recommending a local re-run or `--fresh-build`. Non-interactive runs fall back
  to a fresh platform build; interactive runs still allow choosing the existing
  bundle (`B`), and `--use-bundle` forces uploading it after the warning.
- `submit.py` never substitutes a v1 bundle or an uncertified working copy.

## 2. What "certified" means

A bundle is copied into `<out>/generic-harness/certified-bundle/` only after
`authoring_runtime_validation.py` (`validate_and_repair` / `validate_once`)
exercises those exact bytes and records `CertificationChecks` in runtime
evidence:

- **`static`:** manifest schema validation, file digest verification, and
  secret-absence scanning.
- **`schema_and_seed`:** datastore migrations, baseline seed execution, and
  sentinel checks.
- **`processes`:** declared managed engines and source processes start and pass
  readiness probes.
- **`chat_ingress`:** conversational ingress readiness (when applicable).
- **`source_invariants`:** repository source-data invariants hold.
- **`scenario_setup_ready`:** every scenario's setup succeeds against the seeded
  baseline.
- **`tool_contract` and `action_behavior`:** tool binding certification and
  action behavior probes pass.
- **`reset_equivalence` and `world_isolation`:** resetting a world returns to
  the clean baseline without state leaking across worlds.

Certification applies only to the sealed `digest`, `source_digest`, and
`generator_version` recorded in `manifest.json`. Editing source files or
tampering with sealed files invalidates the bundle.

## 3. Portability boundary

Environment bundles (`futureagi.environment-bundle.v1` and
`futureagi.environment-bundle.v2`) are an internal format shared **between ALK
and the Future AGI platform**. They are not a general-purpose or cross-vendor
standard and are not designed to run outside ALK and the Future AGI platform.

## 4. Verify schema IDs locally

```bash
agent-learn doctor
python -c "from fi.alk.harness.bundle import BUNDLE_SCHEMA_VERSION; from fi.alk.harness.bundle_v2 import BUNDLE_V2_SCHEMA_VERSION; assert BUNDLE_SCHEMA_VERSION=='futureagi.environment-bundle.v1'; assert BUNDLE_V2_SCHEMA_VERSION=='futureagi.environment-bundle.v2'; print('ok')"
```

## 5. When it fails

| Symptom | Cause | Next step |
| --- | --- | --- |
| `bundle_schema_unsupported` (from `process_preflight.py`) or v1 ignored by `find_local_bundle()` | Passed a `futureagi.environment-bundle.v1` directory where v2 is required | Re-run `agent-learn harness auto` to produce a certified v2 bundle, or pass `--fresh-build` with `--on platform`. |
| `warning: this bundle was certified from different source files` | Repository files changed after `<out>/generic-harness/certified-bundle/` was sealed | Re-run `agent-learn harness auto` locally to re-certify, or pass `--fresh-build`. |
| `Bundle version mismatch: expected ..., got ...; using a fresh build on the platform.` | Platform expects a different bundle generator version (`bundle_version_mismatch`, HTTP 409) | Let `--on platform` fall back to a fresh platform build or upgrade `agent-learning-kit`. |

## 6. Related pages

- [Network boundaries](network-boundaries.md) — what leaves your machine during local and `--on platform` runs.
- [Runtimes and local isolation](runtimes.md) — Docker, host binaries, and sandboxing limits.
- [Supported frameworks](../frameworks/supported.md) — generated framework proof table (only a row marked proven at Run is supported for local runs).
