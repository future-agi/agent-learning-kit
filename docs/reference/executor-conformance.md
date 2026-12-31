# Harness Executor Conformance Contract

ALK separates the control plane (local CLI or hosted scheduler) from the harness
executor through a single public contract in
`fi.alk.harness.executor_contract`. Any alternative executor—such as a custom
runner, remote sandbox driver, or specialized runtime—can integrate with ALK by
implementing `HarnessExecutorProtocol` and passing the conformance suite without
importing private ALK authoring internals.

## Public Contract Surface

Import exclusively from `fi.alk.harness.executor_contract`:

- **Lifecycle protocol:** `HarnessExecutorProtocol` (`run(...)` and
  `acquire_and_run(...)`) plus `SourceAcquirer` / `SourceAcquisitionError`.
- **Job & status models:** `HarnessJob`, `HarnessJobStatus`, `HarnessStage`,
  `RepositorySource`, `AgentConnection`, `ExecutionMode`, `SourceKind`.
- **Event stream models:** `CanonicalEvent`, `EventReliability`,
  `EventOutbox`, `BufferedEventSink`, `EventTransport`.
- **Evidence & failure models:** `ScenarioEvidenceRecord`, `HarnessFailure`,
  `FailureDomain`, `FailureOwner`, `CustomerFailure`.
- **Conformance validators:** `check_executor_public_imports`,
  `validate_executor_run`, `verify_executor_conformance`,
  `ExecutorConformanceReport`.

## Required Invariants

1. **Lifecycle (`lifecycle`):**
   - `run()` and `acquire_and_run()` must return a `HarnessJobStatus` with the
     exact `job_id` and `run_id` of the input `HarnessJob`, a timezone-aware
     `updated_at`, and a terminal stage (`HarnessStage.COMPLETED` or
     `HarnessStage.FAILED`).
   - `completed_scenarios <= total_scenarios`, and completed runs report
     `completed_scenarios == total_scenarios >= 1`.
   - `acquire_and_run()` must invoke `acquirer.acquire(job, workspace)` before
     delegating to `run()`.
2. **Artifacts (`artifacts`):**
   - Every run writes `job.json` (valid `HarnessJob` matching `job_id`/`run_id`),
     `scenarios.json` (JSON array of scenario objects with a non-empty `id`,
     `scenario_id`, or `name`), and `harness-events.jsonl`.
3. **Events (`events`):**
   - Each non-empty line of `harness-events.jsonl` is a valid `CanonicalEvent`
     matching `job.run_id`, with unique `event_id` values and non-decreasing
     `monotonic_ns`.
   - Completed runs emit `harness.stage.started` and `harness.stage.completed`
     and emit no `harness.stage.failed` event.
   - Failed runs emit at least one `harness.stage.failed` event whose payload
     includes non-empty `stage` and `code`.
4. **Evidence (`evidence`):**
   - Completed runs write `results.json` as a JSON array of
     `ScenarioEvidenceRecord` objects covering every scenario in
     `scenarios.json`, matching `status.completed_scenarios`.
   - Any path listed in `record.artifacts` must be a relative path that exists
     inside `output` and must not escape the output directory.
5. **Failure Semantics (`failure_semantics`):**
   - Completed runs return `status.failure = None` and leave no `failure.json`.
   - Failed runs populate `status.failure` (`HarnessFailure` with non-empty
     `code` and `message`), persist a matching `failure.json`, and preserve
     owner separation via `status.failure.for_customer()` (`FailureDomain.AGENT`
     maps to `agent_failure`; non-agent domains map to `system_failure`).
6. **Public-Boundary Isolation (`isolation`):**
   - Alternative executors must not import private (`_...`) modules or symbols
     from `fi.alk.harness`. `check_executor_public_imports()` verifies this
     statically over the executor's AST.

## Running the Conformance Suite

```python
from pathlib import Path
from fi.alk.harness.executor_contract import verify_executor_conformance

report = await verify_executor_conformance(
    my_executor,
    source=Path("/path/to/agent"),
    work_dir=Path("/tmp/conformance"),
    failing_job=my_failing_job,
    executor_source=Path("/path/to/my_executor.py"),
)
assert report.passed, report.violations
```

## Proven Contract Compatibility vs. Deployment-Specific Behavior

Passing `verify_executor_conformance` proves **contract compatibility** with ALK's
executor boundary; it does **not** by itself prove deployment-specific security
or operational guarantees:

| Area | Proven by Conformance Contract | Deployment-Specific (Verify per Target) |
|---|---|---|
| Lifecycle & status reporting | Terminal stage transitions, `job_id`/`run_id` parity, `acquire_and_run` wiring | Scheduler queuing, cancellation propagation, retry budgeting, concurrency caps |
| Artifacts & evidence | Schema validity of `job.json`, `scenarios.json`, `results.json`, contained artifact paths | Object-storage upload, retention/TTL, encryption at rest, size quotas |
| Event stream | `CanonicalEvent` schema, unique `event_id`, monotonic timestamps, stage signals | Network delivery/backpressure, webhook authentication, platform ingestion latency |
| Failure semantics | Typed `HarnessFailure`, `failure.json` parity, agent vs. system owner separation | Alerting/paging, billing exemptions, automatic re-dispatch |
| Isolation & security | Zero private `fi.alk.harness` imports (`_...`) | Container/VM sandboxing, egress firewalling, credential injection & log redaction |
