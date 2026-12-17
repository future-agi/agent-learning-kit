---
kind: agent-learning.docs-page.v1
track: reference
objective: reliability
stage: simulate
backing:
  - examples/sdk_simulation_contract.py
artifact_kinds: []
commands:
  - agent-learn doctor
postcondition: python -c "from fi.alk.harness.outbound import BEST_EFFORT_V14_EVENT_TYPES; assert len(BEST_EFFORT_V14_EVENT_TYPES) == 6; print('ok')"
claims: []
doctor_checks:
  - missing_engine_modules
  - public_boundary_passed
opt_in_lane: false
---

# Hosted Outbound Event Vocabulary (v1.4)

Hosted harness workers (`alk-harness-worker`, `fi.alk.harness.hosted_entrypoint`) report
run progress, per-trial result receipts, and content-addressed artifacts to the Future AGI
platform over outbound HTTPS (`src/fi/alk/harness/outbound.py`). This note documents the
Channel 1 outbound event vocabulary bump from v1.3 (10 event types) to v1.4 (16 event
types), the `provider_rate_limited` failure code, backwards-compatibility behavior against
older (v1.3 / pre-G2) platforms, and the `call_monitor.listen_url` security contract.

The companion platform-side normative contract and JSON Schemas live in
`future-agi/api_contracts/harness/outbound-channels.md` (v1.4).

## Envelope, batching, and flush cadence

All Channel 1 events travel inside the unchanged `futureagi.harness-event.v1` envelope
(`event_id`, `job_id`, `attempt_id`, `attempt_number`, `sequence`, `emitted_at`, `stage`,
`type`, `payload`, `digest`) posted to `POST <endpoints.events>`:

- **Batch limits:** at most `100` events (`EVENTS_MAX_BATCH`) and `900 KiB` cumulative
  canonical bytes (`EVENTS_MAX_BATCH_BYTES`), with reactive halving on HTTP `413`.
- **Payload cap:** at most `32 KiB` canonical JSON bytes per event
  (`EVENT_PAYLOAD_MAX_BYTES`). `log`, `scenario_turn`, and `heartbeat` are truncated to
  stay within budget (`enforce_event_payload_cap`); all other event types are
  hard-rejected if oversized.
- **Heartbeat and periodic flush timers:** `OutboundAdapter` runs decoupled background
  loops emitting `heartbeat` every `5.0 s` (`DEFAULT_HEARTBEAT_INTERVAL_SECONDS`) and
  flushing buffered events (such as `scenario_turn`) every `1.5 s`
  (`DEFAULT_EVENT_FLUSH_INTERVAL_SECONDS`, within the `<= 2 s` contract bound).
- **Immediate flush events (`IMMEDIATE_FLUSH_EVENT_TYPES`):** `scenario_started`,
  `call_connected`, `heartbeat`, `scenario_grading`, `provider_paused`,
  `provider_resumed`, and `call_monitor` flush immediately rather than waiting for a stage
  boundary or receipt.

## Outbound vocabulary bump: v1.3 to v1.4

### Existing v1.3 event types (10)

`stage_changed`, `parallelism_degraded`, `baseline_frozen`, `baseline_inputs_changed`,
`world_unhealthy`, `scenario_started`, `scenario_retried`, `call_connected`, `log`, and
`terminal`.

**`call_connected` expansion in v1.4:** `call_connected` (`{scenario_key, provider_call_id}`)
is now emitted immediately for `vapi`, `retell`, `phone` (SIP outbound), and `livekit`
call paths (previously Vapi web and Retell web calls only).

### New v1.4 event types (6)

All six v1.4 event types belong to `BEST_EFFORT_V14_EVENT_TYPES`. Receipts (Channel 2)
remain the source of truth for verdicts, evaluations, and billing; v1.4 events drive live
run visibility only.

| Type | Payload fields | Emitted | Flush |
|---|---|---|---|
| `heartbeat` | `{active: [scenario_key], queued: int >= 0}` (`active` capped at 5000 items and trimmed to fit 32 KiB) | Every `5 s` while the job runs, including during provisioning | Immediate |
| `scenario_turn` | `{scenario_key, turn: int >= 0, role: "caller"\|"agent"\|"worker"\|"system", participant: str <= 120, start_ms: int >= 0, end_ms: int\|null, text: str <= 4000, truncated: bool, interrupted: bool, tool_calls: [{id, name, status: "pending"\|"ok"\|"error", latency_ms: int\|null, args_preview: str <= 500, result_preview: str <= 500}], handoff: {from, to}\|null}` (`tool_calls[].status` moves from `pending` to `ok` or `error`; `latency_ms` is `null` while `pending`) | After each completed turn (voice utterance end, chat message, incremental tool-trace / MCP updates) | Periodic (`<= 2 s`) |
| `scenario_grading` | `{scenario_key}` | When a trial call ends and grading begins across voice, chat, and MCP paths | Immediate |
| `provider_paused` | `{provider: str <= 64, status_code: 429\|503, retry_after_s: int 0..3600, queued: int >= 0}` | When Vapi or Retell returns a retryable `429`/`503` that pauses new call dispatch | Immediate |
| `provider_resumed` | `{provider: str <= 64}` | When the provider cooldown expires and call dispatch resumes | Immediate |
| `call_monitor` | Vapi: `{scenario_key, provider: "vapi", listen_url: wss?://..., expires_at: RFC3339\|null}`<br>LiveKit: `{scenario_key, provider: "livekit", room_name: str, livekit_url: wss?://..., expires_at: RFC3339\|null}` | Right after `call_connected` when Vapi returns a live `listenUrl` (hosted `CALL_MONITOR` active) or when a LiveKit voice simulation room is connected (live listen-in for voice simulations hosted in a LiveKit room) | Immediate |

Secret redaction (`redact_outbound_text`) runs on `scenario_turn` free-text fields
(`text`, `participant`, `tool_calls[].{id,name,args_preview,result_preview}`, and
`handoff.{from,to}`) before truncation and digest computation. Whenever text, previews,
identifiers, handoff participants, or the `tool_calls` list (max `100`) are shortened to
meet field limits or the `32 KiB` payload budget, `truncated` is set to `true`.

## New failure code: `provider_rate_limited`

- **Code:** `provider_rate_limited`
- **Failure domain:** `connectivity` (`FailureDomain.CONNECTIVITY` in both
  `hosted_scheduler.py` and `usage.py`)
- **Ownership and billing:** platform/connectivity fault: never scored as an agent
  failure and not billed.
- **Runtime behavior:** Vapi and Retell bridges surface `retryable` and parsed
  `Retry-After` headers (clamped to `0..3600 s`) on `429`/`503`. The scheduler coordinates
  a per-provider pause via `ProviderPauseGate`, emits `provider_paused`, holds queued
  calls instead of failing them, retries after the cooldown, and emits `provider_resumed`
  when dispatch resumes. If retries exhaust or cancellation interrupts the pause, the
  affected trial closes with an `errored` receipt carrying `failure.code =
  "provider_rate_limited"` and `failure.domain = "connectivity"`.

## Rollout ordering and backwards compatibility (pre-G2 platforms)

Platform ingestion maintains a closed event-type allow-list and rejects unknown event
types with `event_type_unknown`. The standard deploy order is **platform first (Gate G2),
ALK release/template second (Gate G3)** so production accepts all six v1.4 event types
before guests begin emitting them.

If a v1.4 ALK worker runs against an older (v1.3 / pre-G2) platform that rejects any of
the six v1.4 event types, live events are strictly **best-effort** and must not break,
stall, or block the run:

1. **Per-event rejection inside HTTP `200` (`rejected[]`):** When an older platform
   accepts v1.3 events in a batch and lists unknown v1.4 events in `rejected[]` (e.g.,
   `code: "event_type_unknown"`), `EventsClient.flush()` removes the rejected sequences
   from the spool (`drop_many`) and advances the spool watermark through
   `acked_through_sequence`. For best-effort v1.4 types rejected as `event_type_unknown`,
   `OutboundAdapter` logs once per unknown event type, skips uploading a `log`-kind
   diagnostic artifact, and suppresses further emission of that type for the remainder of
   the attempt so long runs stay quiet and bounded.
2. **Whole-batch HTTP `400` or `422` rejection with explicit `event_type_unknown`:** When
   an older platform or validator rejects an entire batch with HTTP `400` or `422`
   carrying an explicit `event_type_unknown` error code or message (generic proxy
   `400`/`422` errors never drop records):
   - `EventsClient.flush()` partitions the batch into `BEST_EFFORT_V14_EVENT_TYPES` and
     remaining (v1.3) records, physically removes only the v1.4 records from the spool,
     and immediately retries the remaining v1.3 records in the same flush call.
   - If the batch contained only v1.4 records, `EventsClient.flush()` advances the spool
     watermark contiguously past the dropped v1.4 sequences and returns with `error=None`.
   - If the batch was mixed (v1.3 + v1.4), once the retried v1.3 records are acknowledged,
     `EventsClient.flush()` advances the watermark through `acked_through_sequence` and
     past any immediately following dropped v1.4 sequences so no trailing v1.4 drop stalls
     the spool.
   - Subsequent v1.3 events (`stage_changed`, `scenario_started`, `call_connected`, `log`,
     `terminal`) and Channel 2 result receipts continue uninterrupted, and the job exits
     `0` (`EXIT_OK`) once all receipts and the terminal event are delivered.
3. **Unchanged error handling for non-400/422 outcomes:** HTTP `401`/`403` (fencing),
   exhausted `404` (channel failure), `409` (`attempt_superseded`), and retryable `5xx`
   / transport errors never trigger best-effort v1.4 dropping. If a batch contains only
   v1.3 events and receives HTTP `400`/`422`, those v1.3 records are preserved and the
   error is returned normally.

## `call_monitor` non-logging, LiveKit variant, and ephemeral spool contract

`call_monitor` supports two provider shapes:

- **Vapi (`provider: "vapi"`):** carries `listen_url` (a live bearer capability
  WebSocket URL `ws://` or `wss://`) and `expires_at` (`RFC3339|null`). `monitorPlan.listenEnabled`
  is injected on Vapi calls only when the hosted `CALL_MONITOR` callback is active so
  local/CLI runs do not alter assistant `monitorPlan` configuration.
- **LiveKit (`provider: "livekit"`):** carries `room_name`, `livekit_url` (`ws://` or
  `wss://`), and `expires_at` (`RFC3339|null`) to provide live listen-in for voice
  simulations hosted in a LiveKit room.

The Future AGI platform offers Listen live only for Vapi and LiveKit calls in this release.

ALK enforces the following handling rules inside the guest sandbox:

- **Ephemeral in-memory payload with durable URL-free placeholder on disk:**
  `OutboundSpool.append()` automatically routes `call_monitor` records to
  `append_ephemeral()`, keeping the live `call_monitor` payload (`listen_url` /
  `room_name` / `livekit_url`) strictly in process memory while writing a URL-free
  durable `heartbeat` (`{active: [], queued: 0}`) placeholder at the same `(sequence,
  event_id)` to `events.spool.jsonl`. Neither raw URLs nor room names ever touch disk,
  yet the on-disk spool stays contiguous for offline replay, crash recovery, and trial
  completion (`clear_ephemeral_for_scenario()` purges only the in-memory record so the
  durable placeholder fills the sequence without leaving a hole).
- **Validation and representation hygiene:** `CallMonitorPayload` declares
  `listen_url` with `repr=False` and `hide_input_in_errors=True`, and `HostedEventDraft`
  uses `_redact_validation_error` for `call_monitor` validation failures so malformed
  values are never echoed into exceptions or logs.
- **Rejected-event diagnostic sanitization and scrubbing:** If `call_monitor` is rejected
  by the platform (via HTTP `200` `rejected[]` or HTTP `400`/`422`),
  `sanitize_rejected_event_record()` strips `listen_url` and sets `"redacted": true`
  before persisting or uploading the `log`-kind diagnostic artifact. Both
  `EventsClient.flush()` and `OutboundAdapter` scrub any `listen_url` echoed in platform
  error codes or rejection messages before returning rejection entries, emitting `log`
  events, or writing Python logs.
- **Platform counterpart:** Per `api_contracts/harness/outbound-channels.md`, platform
  ingestion redacts `listen_url`, `room_name`, and `livekit_url` before storing the event
  in `HostedHarnessEvent.payload` (`{scenario_key, provider, expires_at, redacted: true}`),
  and keeps them only in an ephemeral Redis cache capped to the call (TTL at most call
  duration, max `3600 s`, deleted on trial end or cancel).
