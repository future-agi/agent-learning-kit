---
kind: agent-learning.docs-page.v1
track: prove
objective: reliability
stage: prove
backing:
  - examples/sdk_account_sync.py
artifact_kinds:
  - agent-learning.run.v1
commands:
  - python examples/sdk_account_sync.py artifacts/account-sync.json
  - AGENT_LEARNING_LEDGER_PATH=examples/telemetry_ledger_fixture agent-learn runs list
  - AGENT_LEARNING_LEDGER_PATH=examples/telemetry_ledger_fixture agent-learn runs sync e77e2995 --dry-run
postcondition: python -c "import json; p=json.load(open('artifacts/account-sync.json')); assert p['kind']=='agent-learning.account-sync-dryrun.v1', p['kind']; assert p['sent'] is False, p; assert p['destination']['endpoint'].endswith('/tracer/v1/traces'), p['destination']; assert p['identity']['local_run_id']==p['identity']['encoded_run_id'], p['identity']; print('ok')"
claims: []
doctor_checks:
  - api_key_configured
  - public_boundary_passed
opt_in_lane: false
---

# Account sync: opt-in, keyed, metadata by default

> **Twin:** [`examples/sdk_account_sync.py`](../../examples/sdk_account_sync.py)
> · emits `agent-learning.run.v1` · offline, no credentials.
> A coding agent can complete this page from the frontmatter alone.

## 1. What you are testing

The kit has exactly two telemetry channels: the always-on local run ledger
([run-ledger](./run-ledger.md)) and keyed sync to *your own* Future AGI
account. There is no third, anonymous channel — not "off by default",
structurally absent, and the `telemetry_boundary` release gate scans both
`src/fi/alk/` and vendored `src/fi/` for any analytics endpoint or
network emission reachable without keys.

Reporting is opt-in. Keys in your shell are not consent: many people export
`FI_API_KEY` to trace their own app. By default a run stays on your machine
even with keys set — no run or trace reporting, no platform evals, no
automatic ledger sync — and a keyed run prints one line saying so.
`agent-learn runs sync` stays an explicit upload you run yourself. Opt in for one run with
`--telemetry auto`, or make it your standing default with
`export ALK_TELEMETRY=auto` in your shell profile (then `--local-only` opts a
single run out). There is no settings file; the variable is the switch.
`--on platform` runs on the platform, so choosing it is the opt-in for that
run. The legacy `AGENT_LEARNING_SYNC=auto` also opts in.

Once opted in, when both `FI_API_KEY` and `FI_SECRET_KEY` (or their
`FUTURE_AGI_` / `AGENT_LEARNING_` names) resolve, ledger rows sync to your account over the existing
fi-instrumentation-otel path (`POST {FI_BASE_URL}/tracer/v1/traces`) — the
same collector your traces already use. The default payload is **metadata
only**: `run_id`, kind, phase, verdicts, scores, gate outcomes, semconv
version, asset hashes. Content — transcripts, prompts, tool I/O — requires
the same capture+redaction contract the `live_lane_boundary` gate demands on
captured fixtures; without it, content stays on your machine even with valid
keys. The single kill switch `AGENT_LEARNING_TELEMETRY=off` (or `0`/`false`)
always wins: it overrides keys, `--telemetry`, `ALK_TELEMETRY` and
`AGENT_LEARNING_SYNC`, and binds every component, vendored `fi/*` included.
`harness auto --on platform` refuses under it (exit 2), because submitting
sends the agent to the platform.

The failure classes this page targets: a sync surface you cannot inspect
before bytes leave, content leaving without a redaction contract, and a
telemetry failure changing a run's verdict.

## 2. Run it

Write the example artifact, then list the fixture's runs and preview one by ID:

```bash
python examples/sdk_account_sync.py artifacts/account-sync.json
AGENT_LEARNING_LEDGER_PATH=examples/telemetry_ledger_fixture \
  agent-learn runs list
AGENT_LEARNING_LEDGER_PATH=examples/telemetry_ledger_fixture \
  agent-learn runs sync e77e2995 --dry-run
```

For `agent-learn runs sync <run_id> --dry-run`, choose an ID or prefix that
matches exactly one row, like `e77e2995` in the fixture. If a prefix is
ambiguous, use `agent-learn runs list --json` on the same ledger to see the
full IDs. If a full ID appears more than once, choose an ID that appears once.

The CLI dry-run never sends anything. With both keys present, it prints the
destination, header names (never values), channel, and encoded metadata row.
Without keys, it explains why nothing would be sent. The example artifact
contains its own encoded demo row, not the selected fixture row.

The same flow from the SDK:

```python
from fi.alk import telemetry
from fi.alk.telemetry import _sync

row = telemetry.RunLedger().rows()[0]
print(_sync.sync_destination())          # endpoint + header NAMES only
print(_sync.encode_metadata_row(row))    # the literal metadata payload
print(_sync.sync_enabled())              # False without keys / with the kill switch
```

With your own keys in env, `agent-learn runs sync <id>` sends the metadata
row; re-running is a no-op because the content address is the identity —
the same `run_id` appears locally and in your account.

## 3. What you built

Run the postcondition verbatim:

```bash
python -c "import json; p=json.load(open('artifacts/account-sync.json')); assert p['kind']=='agent-learning.account-sync-dryrun.v1', p['kind']; assert p['sent'] is False, p; assert p['destination']['endpoint'].endswith('/tracer/v1/traces'), p['destination']; assert p['identity']['local_run_id']==p['identity']['encoded_run_id'], p['identity']; print('ok')"
```

The artifact records the destination a real sync would use, the kill-switch
state, whether keys resolved, the metadata channel, the encoded row, and the
identity check — the locally computed `run_id` equals the sync-encoder
address byte-for-byte.

## 4. When it fails

| Symptom | First-mile class | Doctor check |
| --- | --- | --- |
| `sync_enabled` is False with keys exported | `AGENT_LEARNING_TELEMETRY=off` is set — the kill switch beats keys, `--telemetry` and `ALK_TELEMETRY` | `api_key_configured` |
| runs never appear in your account though keys are exported | reporting is opt-in — pass `--telemetry auto` or set `ALK_TELEMETRY=auto`; `agent-learn runs sync` uploads already-recorded runs | `api_key_configured` |
| `runs sync --content` refuses with `capture_contract_missing` | the run has no reviewed capture+redaction map — metadata still syncs | `api_key_configured` |
| `runs sync` reports `deferred` | collector unreachable — the row stays local and syncs later, idempotently | `public_boundary_passed` |
| a run's exit code changed after enabling sync | telemetry must never block or alter a run — file a bug; never ship | `public_boundary_passed` |

## 5. Prove it / keep it

The `telemetry_boundary` gate keeps this honest on every `release-check`:
zero network emission in the no-key path across both source trees, an
analytics-endpoint denylist over all kit source, the content-contract
discipline on every fixture row, and the local-vs-encoder identity check.
The one real-key validation is owner-run: `python examples/sdk_account_sync.py
--send` against a real account, then re-run to confirm the no-op.
