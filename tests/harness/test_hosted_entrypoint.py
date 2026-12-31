"""`hosted_entrypoint.py` against in-memory fakes — no real postgres, no real network."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import random
import stat
import tempfile
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

import pytest
from platform_failure_rules import assert_platform_reads

from fi.alk.harness import hosted_entrypoint as he
from fi.alk.harness import outbound as ob
from fi.alk.harness import scenario_source as scenario_source_module
from fi.alk.harness.bundle_v2 import (
    BUNDLE_V2_SCHEMA_VERSION,
    EnvironmentBundleV2,
    EvidenceSeam,
    ManagedEngine,
    compute_inputs_digest,
    seal_bundle_v2,
)
from fi.alk.harness.hosted_scheduler import (
    Call,
    CallAborted,
    CallOutcome,
    HostedScheduler,
    ReceiptFailure,
    ResultReceipt,
    RunResult,
    WorldPool,
)
from fi.alk.harness.job import (
    AgentConnection,
    ArtifactLevel,
    ExecutionMode,
    FailureCause,
    FailureDomain,
    HarnessArtifactPolicy,
    HarnessJob,
    HarnessStage,
    RepositorySource,
    SourceKind,
    SourceVisibility,
)
from fi.alk.harness.process_runtime import (
    BuildOutput,
    EnvironmentRuntime,
    ProcessRuntimeError,
    ProcessRuntimeProvider,
    RuntimeEndpoint,
    RuntimeState,
)
from fi.alk.harness import scenario_clock
from fi.alk.harness.scenario_dates import clock_date, fixed_dates, may_have_passed, passed_dates
from fi.alk.harness.scenario_source import SCENARIOS_DIRNAME
from fi.simulate.runtime.spec import RuntimeIsolation, RuntimeRequirements, SecretRef

SCHEMA_SQL = b"CREATE TABLE riders (id int);\n"
SEED_SQL = b"INSERT INTO riders VALUES (1);\n"
TARGET_PROVIDER_ALIAS = "LIVEKIT_API_KEY"


# =================================================================================================
# Bundle fixture — mirrors test_process_preflight.py's own helper (not imported: this file is
# self-contained per the "touch only your two new files" rule).
# =================================================================================================


@pytest.fixture(autouse=True)
def _judged_sub_goals_decided_without_a_model(monkeypatch):
    """These tests are about the entrypoint, not about judging.

    A judged sub-goal now goes to a model, so without this every scenario carrying one would make a
    live call and fail on the verdict rather than on what the test is asking about.
    """
    from fi.alk.harness import hosted_scheduler

    async def _held(goal, world, calls):
        return True, f"{goal.name}: stubbed for an entrypoint test"

    monkeypatch.setattr(hosted_scheduler, "_judge", _held)


def _base_manifest_body() -> dict[str, Any]:
    return {
        "schema_version": BUNDLE_V2_SCHEMA_VERSION,
        "name": "demo",
        "runtime": {
            "kind": "process",
            "control_service": "agent",
            "evidence_seam": "http_tool",
        },
        "processes": [
            {
                "name": "postgres",
                "kind": "managed",
                "engine": "postgres",
                "version": "16",
                "user": "svc-data",
                "depends_on": [],
            },
            {
                "name": "agent",
                "kind": "source",
                "working_directory": ".",
                "build_commands": [["pip", "install", "-r", "requirements.txt"]],
                "run_command": ["python", "agent.py"],
                "environment": {
                    "DATABASE_URL": "{{DATABASE_URL}}",
                    "LIVEKIT_AGENT_NAME": "agent-w{{WORLD_INDEX}}",
                },
                "secret_purposes": ["target_provider"],
                "user": "svc-agent",
                "depends_on": ["postgres"],
            },
        ],
        "capabilities": {
            "database": {
                "protocol": "postgres",
                "service": "postgres",
                "configuration_name": "DATABASE_URL",
            },
        },
        "readiness": [],
        "provenance": {
            "source_kind": "repository",
            "repository": "org/repo",
            "source_digest": "c" * 64,
        },
        "metadata": {},
    }


def _write_bundle(root: Path, *, source_kind: str = "repository") -> EnvironmentBundleV2:
    root.mkdir(parents=True, exist_ok=True)
    body = _base_manifest_body()
    body["provenance"]["source_kind"] = source_kind
    file_contents = {"db/schema.sql": SCHEMA_SQL, "db/seed.sql": SEED_SQL}
    files: list[dict[str, Any]] = []
    for relative, content in file_contents.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        files.append(
            {
                "path": relative,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    body["files"] = files
    digest = compute_inputs_digest(
        root,
        ["db/schema.sql"],
        ["db/seed.sql"],
        engine=ManagedEngine.POSTGRES,
        version="16",
    )
    body["seed"] = {
        "stores": [
            {
                "capability": "database",
                "migrations": ["db/schema.sql"],
                "seed_files": ["db/seed.sql"],
                "baseline": {"strategy": "template_database", "inputs_digest": digest},
                "sentinel": {"query": "SELECT count(*) FROM riders", "expected": "1"},
            }
        ]
    }
    body["digest"] = "sha256:" + "0" * 64
    normalized = EnvironmentBundleV2.model_validate(body)
    body["digest"] = seal_bundle_v2(normalized)
    (root / "manifest.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
    return EnvironmentBundleV2.model_validate(body)


def _job(
    *,
    connector: str = "vapi",
    parallelism: int = 1,
    artifacts: HarnessArtifactPolicy | None = None,
) -> HarnessJob:
    runtime = RuntimeRequirements(
        isolation=RuntimeIsolation.DEDICATED_VM,
        cpu_units=max(parallelism, 1),
    )
    runtime = runtime.model_copy(update={"parallelism": parallelism})
    return HarnessJob(
        job_id="job-1",
        run_id="run-1",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(
            kind=SourceKind.GITHUB,
            repository="org/repo",
            visibility=SourceVisibility.PUBLIC,
            commit_sha="a" * 40,
        ),
        agent=AgentConnection(
            connector=connector,
            secret_refs={
                TARGET_PROVIDER_ALIAS: SecretRef(
                    manager="platform-vault", key="secret-id", purpose="target_provider"
                )
            },
        ),
        scenario_count=2,
        seed=1234,
        runtime=runtime,
        **({"artifacts": artifacts} if artifacts is not None else {}),
    )


def _write_job(path: Path, job: HarnessJob) -> None:
    path.write_text(job.model_dump_json(), encoding="utf-8")


def test_hosted_job_accepts_internal_platform_simulator_ref() -> None:
    job = _job()
    refs = dict(job.agent.secret_refs)
    refs["SIMULATOR_DEEPGRAM_API_KEY"] = SecretRef(
        manager="platform-config",
        key="SIMULATOR_DEEPGRAM_API_KEY",
        purpose="simulator_provider",
    )

    validated = HarnessJob.model_validate(
        job.model_dump() | {"agent": job.agent.model_dump() | {"secret_refs": refs}}
    )

    assert (
        validated.agent.secret_refs["SIMULATOR_DEEPGRAM_API_KEY"].purpose
        == "simulator_provider"
    )


def test_hosted_job_rejects_simulator_ref_from_customer_vault() -> None:
    job = _job()
    refs = dict(job.agent.secret_refs)
    refs["SIMULATOR_DEEPGRAM_API_KEY"] = SecretRef(
        manager="platform-vault",
        key="customer-selected",
        purpose="simulator_provider",
    )

    try:
        HarnessJob.model_validate(
            job.model_dump() | {"agent": job.agent.model_dump() | {"secret_refs": refs}}
        )
    except ValueError as exc:
        assert "hosted_secret_manager_unsupported" in str(exc)
    else:
        raise AssertionError("customer-vault simulator ref must be rejected")


# =================================================================================================
# Capabilities fixture.
# =================================================================================================


def _capabilities(*, attempt_id: str = "attempt-1") -> ob.HostedCapabilities:
    base = f"https://platform.example/simulate/api/harness/attempts/{attempt_id}"
    return ob.HostedCapabilities.model_validate(
        {
            "schema_version": ob.CAPABILITIES_SCHEMA_VERSION,
            "job_id": "job-1",
            "attempt_id": attempt_id,
            "attempt_number": 1,
            "fence": "fence-1",
            "expires_at": "2999-01-01T00:00:00.000Z",
            "token": "bearer-token",
            "endpoints": {
                "events": f"{base}/events/",
                "results": f"{base}/results/",
                "artifacts": f"{base}/artifacts/",
                "scenarios": f"{base}/scenarios/",
            },
        }
    )


# =================================================================================================
# FakeTransport — a minimal in-memory platform. Routes on a URL substring, not a full router: this
# module only needs the four channel shapes, not a general HTTP mock.
# =================================================================================================


@dataclass
class FakeTransport:
    fence_after: int | None = (
        None  # 1-based call count at which every further call 403s.
    )
    fence_on_url_substring: str | None = (
        None  # once a URL matches, that call and every later one 403s.
    )
    # fences the specific events POST whose batch carries a `type: "terminal"` record --
    # `emit_terminal()`'s own spool append succeeds, so this reproduces the fence landing on the
    # network flush that delivers the terminal event, not before it.
    fence_on_terminal_event: bool = False
    _fenced: bool = False
    calls: list[dict[str, Any]] = field(default_factory=list)
    event_records: list[dict[str, Any]] = field(default_factory=list)
    receipts: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    artifacts: dict[str, bytes] = field(default_factory=dict)
    manifests: list[dict[str, Any]] = field(default_factory=list)
    scenarios_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        data: bytes | Any | None = None,
        timeout: float = 30.0,
    ) -> ob.TransportResponse:
        del timeout
        self.calls.append({"method": method, "url": url, "headers": dict(headers)})
        if (
            self.fence_on_url_substring is not None
            and self.fence_on_url_substring in url
        ):
            self._fenced = True
        if (
            self.fence_on_terminal_event
            and "/events/" in url
            and method == "POST"
            and isinstance(data, (bytes, bytearray))
            and b'"type":"terminal"' in bytes(data)
        ):
            self._fenced = True
        if self._fenced or (
            self.fence_after is not None and len(self.calls) >= self.fence_after
        ):
            return ob.TransportResponse(
                status_code=403,
                body={
                    "error": "fenced",
                    "message": "attempt superseded",
                    "retryable": False,
                },
                headers={},
            )
        if "/events/" in url and method == "POST":
            body_bytes = data if isinstance(data, (bytes, bytearray)) else b""
            body = (
                json.loads(body_bytes.decode("utf-8")) if body_bytes else {"events": []}
            )
            events = body.get("events", [])
            self.event_records.extend(events)
            watermark = max((e["sequence"] for e in events), default=0)
            return ob.TransportResponse(
                200, {"acked_through_sequence": watermark, "rejected": []}, {}
            )
        if "/results/" in url and method == "POST" and json_body is not None:
            key = (json_body["job_id"], json_body["scenario_key"])
            existed = key in self.receipts
            self.receipts[key] = json_body
            return ob.TransportResponse(200 if existed else 201, {}, {})
        if url.endswith("/manifest/") and method == "POST" and json_body is not None:
            # The platform's `ingest_manifest` checks: every entry names an acknowledged
            # artifact, and a complete manifest carries build, result and log.
            unknown = [
                entry["artifact_id"]
                for entry in json_body["entries"]
                if entry["artifact_id"].removeprefix("sha256:") not in self.artifacts
            ]
            missing = {"build", "result", "log"} - {
                entry["kind"] for entry in json_body["entries"]
            }
            if unknown or (json_body["complete"] and missing):
                return ob.TransportResponse(
                    422,
                    {
                        "error": "artifact_unknown"
                        if unknown
                        else "manifest_required_artifact_missing",
                        "message": f"manifest refused: {unknown or sorted(missing)}",
                        "retryable": False,
                    },
                    {},
                )
            self.manifests.append(json_body)
            return ob.TransportResponse(200, {}, {})
        if "/artifacts/" in url and method == "PUT":
            digest = url.rstrip("/").rsplit("/", 1)[-1]
            payload = data if isinstance(data, (bytes, bytearray)) else b"".join(data)
            existed = digest in self.artifacts
            self.artifacts[digest] = bytes(payload)
            return ob.TransportResponse(200 if existed else 201, {}, {})
        if "/usage/" in url and method == "POST" and json_body is not None:
            if json_body.get("operation") == "check":
                return ob.TransportResponse(200, {"allowed": True}, {})
            if json_body.get("operation") == "report":
                return ob.TransportResponse(200, {"accepted": True}, {})
        if "/scenarios/" in url and method == "POST" and json_body is not None:
            # p13: Azain's real router mints exactly ONE url per attempt (a DRF detail `@action`,
            # no `url_path`) -- provision vs begin is a body-level `operation` field, never a URL
            # suffix, so routing here is on `json_body["operation"]`, not `url`.
            self.scenarios_calls.append((url, json_body))
            operation = json_body.get("operation")
            if operation == "provision":
                keys = [p.get("scenario_key") for p in json_body.get("personas", [])]
                scenarios = [
                    {"scenario_key": key, "scenario_id": f"platform-{key}"}
                    for key in keys
                ]
                return ob.TransportResponse(
                    200,
                    {"result": {"run_test_id": "run-test-1", "scenarios": scenarios}},
                    {},
                )
            if operation == "begin":
                return ob.TransportResponse(
                    200,
                    {"result": {"test_execution_id": "exec-1", "scenarios": []}},
                    {},
                )
            # No/unknown `operation` -- exercised by callers (e.g. `FakeScenarioSource`) that only
            # care about the call happening, never the response shape.
            return ob.TransportResponse(200, {"result": {"ok": True}}, {})
        return ob.TransportResponse(
            404,
            {
                "error": "not_found",
                "message": f"unmapped route: {url}",
                "retryable": False,
            },
            {},
        )

    def terminal_events(self) -> list[dict[str, Any]]:
        return [
            record for record in self.event_records if record.get("type") == "terminal"
        ]


# =================================================================================================
# Fake provisioner / world / scenario / call runner.
# =================================================================================================


class FakeProvisioner:
    """`_serialized` records any overlapping call into `overlaps` rather than asserting in-band --
    an in-band `assert not self._busy` fires INSIDE `WorldPool.lease()`'s own
    `except Exception as exc: reset_exc = exc` (a reset/healthy failure is expected there) or
    `_reconcile`'s `except Exception` (a reconcile must never crash the pool), so production
    swallows it and a caller driving this fake through `WorldPool` (rather than calling it
    directly) would never see the failure. Asserting on `overlaps` from the test's OWN frame is
    what actually makes a `_provider_lock` regression observable end-to-end (R7: this is the same
    fake `WorldPool`'s own test suite already exercises this way, now needed here too since
    `hosted_entrypoint.py` no longer wraps the provider in its own lock)."""

    name = "fake-process"  # mirrors `ProcessRuntimeProvider.name`.

    def __init__(self, instances: int = 1, *, always_unhealthy: bool = False) -> None:
        self.instances = instances
        self.always_unhealthy = always_unhealthy  # every healthy() probe fails.
        self.provision_calls = 0
        self.reset_calls = 0
        self.healthy_calls = 0
        self.closed = False
        self.overlaps: list[str] = []
        self._in_flight: list[str] = []
        self._runtimes = {
            i: EnvironmentRuntime(
                runtime_id=f"digest:w{i}",
                world_index=i,
                bundle_digest="digest",
                state=RuntimeState.READY,
                endpoints={},
            )
            for i in range(instances)
        }

    @contextlib.asynccontextmanager
    async def _serialized(self, label: str):
        if self._in_flight:
            self.overlaps.append(f"{self._in_flight[-1]} overlapped {label}")
        self._in_flight.append(label)
        try:
            await asyncio.sleep(0)
            yield
        finally:
            self._in_flight.remove(label)

    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any | None = None,
        instances: int = 1,
    ) -> list[EnvironmentRuntime]:
        del bundle, source, bundle_dir, work_directory, contract
        async with self._serialized("provision"):
            self.provision_calls += 1
            return [self._runtimes[i] for i in range(instances)]

    async def reset(self, runtime: EnvironmentRuntime, *, work_directory: Path) -> None:
        del work_directory
        async with self._serialized(f"reset(w{runtime.world_index})"):
            self.reset_calls += 1
            runtime.state = RuntimeState.READY

    async def healthy(
        self, runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> bool:
        del work_directory
        # v1.12 folds `healthy` into the same non-reentrant set as provision/reset/close.
        async with self._serialized(f"healthy(w{runtime.world_index})"):
            self.healthy_calls += 1
            return not self.always_unhealthy

    async def close(self, *, work_directory: Path) -> None:
        del work_directory
        async with self._serialized("close"):
            self.closed = True


class FakeWorld:
    def __init__(self, world_index: int, rng: Any) -> None:
        self.world_index = world_index
        self.rng = rng

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        del table
        return {}

    def put(
        self, collection: str, record: dict[str, Any], *, key: str = ""
    ) -> dict[str, Any]:
        del collection, key
        return record

    def change(
        self, collection: str, key: str, changes: dict[str, Any], *, by: str = ""
    ) -> int:
        del collection, key, changes, by
        return 1

    def drop(self, collection: str, key: str = "", *, by: str = "") -> int:
        del collection, key, by
        return 1

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> Call:
        raise NotImplementedError

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        del sql, params
        return []

    def read_only(self) -> "FakeWorld":
        return self


class FakeWorldFactory:
    async def create(self, runtime: EnvironmentRuntime, *, rng: Any) -> FakeWorld:
        return FakeWorld(runtime.world_index, rng)


@dataclass
class FakeSubGoal:
    name: str
    should_hold: bool
    # Empty: this fake carries a working check, so it is a CODED sub-goal. A real sub-goal is one
    # or the other -- `deterministic()` is `bool(check)` and scenario_source only marks `judged`
    # when no check file exists -- so a fake that claimed both routed itself to the judge and
    # never ran the check it was given.
    judged: str = ""

    def check(self, world: Any, calls: Any) -> object:
        del world, calls
        return None if self.should_hold else "the agent did not do it"


@dataclass
class FakeScenario:
    scenario_key: str
    scenario_id: str
    sub_goals: list[FakeSubGoal]

    def setup(self, world: Any) -> object:
        del world
        return None

    def ready(self, world: Any) -> object:
        del world
        return None


class FakeCallRunner:
    """Uploads a transcript through the adapter BEFORE returning, and can optionally trip the
    cancel signal the instant a named scenario starts (for the cancel-mid-run test)."""

    def __init__(
        self,
        adapter: he.OutboundAdapter,
        *,
        cancel_path: Path | None = None,
        cancel_on_scenario: str | None = None,
        cancel_reason: str = "user_canceled",
        delay_seconds: float = 0.05,
    ) -> None:
        self._adapter = adapter
        self._cancel_path = cancel_path
        self._cancel_on_scenario = cancel_on_scenario
        self._cancel_reason = cancel_reason
        self._delay_seconds = delay_seconds

    async def run(
        self, scenario: FakeScenario, runtime: EnvironmentRuntime
    ) -> CallOutcome:
        del runtime
        if (
            self._cancel_path is not None
            and scenario.scenario_key == self._cancel_on_scenario
        ):
            self._cancel_path.write_text(
                json.dumps({"reason": self._cancel_reason}), encoding="utf-8"
            )
        await asyncio.sleep(self._delay_seconds)
        transcript = json.dumps(
            [
                {
                    "speaker_role": "assistant",
                    "content": f"hello from {scenario.scenario_key}",
                }
            ]
        ).encode("utf-8")
        artifact_id = await self._adapter.upload_artifact(
            transcript,
            kind=ob.ArtifactKind.TRANSCRIPT,
            scenario_key=scenario.scenario_key,
        )
        now = _rfc3339(datetime.now(timezone.utc))
        return CallOutcome(
            calls=(
                Call(
                    name="tool",
                    arguments={},
                    result="ok",
                    ok=True,
                    error="",
                    refused=False,
                    at=0.0,
                ),
            ),
            turns=1,
            started_at=now,
            ended_at=now,
            duration_ms=10,
            transcript_artifact=artifact_id,
            recording_artifacts=(),
        )


def _rfc3339(value: datetime) -> str:
    return ob.format_rfc3339_millis(value)


class FakeScenarioSource:
    def __init__(self, scenarios: list[FakeScenario]) -> None:
        self._scenarios = scenarios

    async def build(
        self,
        job: HarnessJob,
        bundle: Any,
        scenarios_client: he.ScenariosClient,
        *,
        pool: Any,
        world_factory: Any,
        bundle_dir: Path,
    ) -> list[FakeScenario]:
        # `bundle_dir` (p12: the scenario-source adapter's own seam) is unused by this in-memory
        # fake -- accepted only because `run_job` now forwards it to every `ScenarioSource.build`,
        # injected or not.
        del job, bundle, pool, world_factory, bundle_dir
        # `operation` mirrors what `register_with_platform` (scenario_source.py) really sends --
        # this fake's own `scenario_keys`/`scenario_ids` bodies are otherwise arbitrary (never
        # parsed by `FakeTransport`, which only inspects `operation` to pick a response), kept only
        # so `test_scenarios_channel_uses_bearer_auth_never_api_key` and friends see two distinct,
        # non-empty POST bodies.
        await asyncio.to_thread(
            scenarios_client.provision,
            {
                "operation": "provision",
                "scenario_keys": [s.scenario_key for s in self._scenarios],
            },
        )
        await asyncio.to_thread(
            scenarios_client.begin, {"operation": "begin", "scenario_ids": {}}
        )
        return self._scenarios


# =================================================================================================
# Deps builder.
# =================================================================================================


@dataclass
class Harness:
    tmp: Path
    work: Path
    source: Path
    output: Path
    job_path: Path
    transport: FakeTransport
    provisioner: FakeProvisioner
    deps: he.HostedEntrypointDeps
    bundle_dir: Path


def _build_harness(
    *,
    scenarios: list[FakeScenario],
    job: HarnessJob | None = None,
    fence_after: int | None = None,
    fence_on_url_substring: str | None = None,
    fence_on_terminal_event: bool = False,
    cancel_on_scenario: str | None = None,
    cancel_reason: str = "user_canceled",
    corrupt_bundle: Callable[[Path], None] | None = None,
    instances: int = 1,
    always_unhealthy: bool = False,
    parallelism: int = 1,
    build_output: dict[str, Any] | None = None,
    artifacts: HarnessArtifactPolicy | None = None,
    # p12: leaves `deps.scenario_source` at its real default (`NotWiredScenarioSource`) instead of
    # the usual `FakeScenarioSource` -- for the scenario_source.py wiring tests, which need
    # `run_job` to actually choose between the default and the real `BundleScenarioSource` itself.
    use_default_scenario_source: bool = False,
    # p12: swaps in `_write_bundle_with_scenario_files` for the scenario-source wiring tests, which
    # need real scenario documents hashed into the manifest's `files[]` (§2e `bundle_file_unlisted`
    # otherwise rejects them at preflight) -- every other caller keeps the plain `_write_bundle`.
    bundle_writer: Callable[[Path], Any] = _write_bundle,
) -> Harness:
    tmp = Path(tempfile.mkdtemp(prefix="p10-e2e-"))
    work = tmp / "work"
    source = work / "source"
    output = work / "artifacts"
    bundle_dir = work / he.DEFAULT_BUNDLE_DIR_NAME
    source.mkdir(parents=True, exist_ok=True)
    bundle_writer(bundle_dir)
    if corrupt_bundle is not None:
        corrupt_bundle(bundle_dir)

    job_path = tmp / "job.json"
    _write_job(job_path, job or _job(parallelism=parallelism, artifacts=artifacts))

    if build_output is not None:
        # `write_build_output` (process_runtime.py) writes here; no test previously did, so
        # the baseline_frozen/parallelism_degraded block ran only its
        # empty-dict fallback in every prior test.
        output.mkdir(parents=True, exist_ok=True)
        (output / "build.json").write_text(json.dumps(build_output), encoding="utf-8")

    capabilities = _capabilities()
    transport = FakeTransport(
        fence_after=fence_after,
        fence_on_url_substring=fence_on_url_substring,
        fence_on_terminal_event=fence_on_terminal_event,
    )
    provisioner = FakeProvisioner(
        instances=instances, always_unhealthy=always_unhealthy
    )

    cancel_path = tmp / "cancel.json"

    holder: dict[str, he.OutboundAdapter] = {}

    def build_call_runner(
        adapter: he.OutboundAdapter, context: he.CallRunnerContext
    ) -> FakeCallRunner:
        holder["adapter"] = adapter
        holder["call_runner_context"] = context
        return FakeCallRunner(
            adapter,
            cancel_path=cancel_path,
            cancel_on_scenario=cancel_on_scenario,
            cancel_reason=cancel_reason,
        )

    deps = he.HostedEntrypointDeps(
        load_capabilities=lambda: capabilities,
        bundle_source=he.DefaultBundleSource(),
        scenario_source=(
            he.NotWiredScenarioSource()
            if use_default_scenario_source
            else FakeScenarioSource(scenarios)
        ),
        build_transport=lambda: transport,
        build_provider=lambda _capabilities, _transport: provisioner,
        build_call_runner=build_call_runner,
        build_world_factory=lambda work_directory, bundle_dir, **_kwargs: (
            FakeWorldFactory()
        ),
        cancel_path=cancel_path,
        secrets_path=tmp / "secrets.json",
        install_sigterm_handler=lambda cancel_state: lambda: None,
        flush_window_seconds=5.0,
    )
    return Harness(
        tmp=tmp,
        work=work,
        source=source,
        output=output,
        job_path=job_path,
        transport=transport,
        provisioner=provisioner,
        deps=deps,
        bundle_dir=bundle_dir,
    )


def _run(harness: Harness) -> int:
    return asyncio.run(
        he.run_job(harness.job_path, harness.source, harness.output, deps=harness.deps)
    )


def _build_adapter(
    transport: FakeTransport, *, extra_secret_values: tuple[str, ...] = ()
) -> he.OutboundAdapter:
    """Adapter-only fixture for tests that drive `OutboundAdapter` directly (no `run_job`) --
    mirrors `test_redaction_end_to_end_secret_never_crosses_any_channel`'s own inline construction,
    factored out for reuse across other adapter-level tests."""
    capabilities = _capabilities()
    channel_state = ob.ChannelState()
    retry_policy = ob.RetryPolicy()
    tmp = Path(tempfile.mkdtemp(prefix="p10-adapter-"))
    events_spool = ob.OutboundSpool(tmp / "spool", "events", sequenced=True)
    events_client = ob.EventsClient(
        capabilities,
        events_spool,
        transport,
        retry_policy=retry_policy,
        channel_state=channel_state,
    )
    results_client = ob.ResultsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        channel_state=channel_state,
    )
    artifacts_client = ob.ArtifactsClient(
        capabilities,
        transport,
        retry_policy=retry_policy,
        channel_state=channel_state,
    )
    return he.OutboundAdapter(
        capabilities,
        events_spool=events_spool,
        events_client=events_client,
        results_client=results_client,
        artifacts_client=artifacts_client,
        channel_state=channel_state,
        extra_secret_values=extra_secret_values,
    )


# =================================================================================================
# Pure-logic unit tests.
# =================================================================================================


def test_resolve_parallelism_reads_the_raw_value_without_clamping() -> None:
    # `RuntimeRequirements.parallelism` now exists -- `resolve_parallelism`
    # must return it RAW; clamping here would make `parallelism_out_of_range` unreachable.
    assert he.resolve_parallelism(_job(parallelism=1)) == 1
    assert he.resolve_parallelism(_job(parallelism=8)) == 8
    # An out-of-range value is preflight's to reject (§2e.7), not this function's to launder --
    # `RuntimeRequirements.parallelism` itself only enforces `ge=1`, so a too-large W passes model
    # validation and must still reach `resolve_parallelism` unclamped.
    assert he.resolve_parallelism(_job(parallelism=99)) == 99


def test_out_of_range_parallelism_is_rejected_by_preflight_not_clamped() -> None:
    # Confirms an out-of-range W reaches a
    # `parallelism_out_of_range` preflight rejection (§2e.7), never a silently clamped W=8 run.
    async def scenario() -> None:
        harness = _build_harness(scenarios=[], parallelism=20)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert (
            harness.provisioner.provision_calls == 0
        )  # rejected before any provision, like §2e.
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        payload = terminals[0]["payload"]
        assert payload["failure"]["code"] == "parallelism_out_of_range"
        assert payload["failure"]["domain"] == "environment"
        assert payload["failure"]["stage"] == "validating_environment"

    asyncio.run(scenario())


def test_job_secret_purposes_maps_alias_to_purpose() -> None:
    job = _job()
    assert he.job_secret_purposes(job) == {TARGET_PROVIDER_ALIAS: "target_provider"}


def test_peek_secret_values_reads_without_deleting(
    tmp_path_factory: Path | None = None,
) -> None:
    tmp = Path(tempfile.mkdtemp(prefix="p10-secrets-"))
    path = tmp / "secrets.json"
    path.write_text(
        json.dumps({"LIVEKIT_API_KEY": "sk-super-secret"}), encoding="utf-8"
    )
    values = he.peek_secret_values(path)
    assert values == ("sk-super-secret",)
    assert (
        path.exists()
    )  # non-destructive read -- the provisioner still owns load-and-delete.


def test_peek_secret_values_missing_file_is_empty() -> None:
    assert he.peek_secret_values(Path("/nonexistent/does-not-exist.json")) == ()


def test_load_simulator_secret_values_is_allowlisted_and_destructive(
    tmp_path: Path,
) -> None:
    path = tmp_path / "simulator-secrets.json"
    path.write_text(
        json.dumps(
            {
                "DEEPGRAM_API_KEY": "platform-deepgram",
                "GOOGLE_CLOUD_PROJECT": "platform-project",
                "LIVEKIT_URL": "wss://platform-livekit.example",
                "LIVEKIT_API_KEY": "platform-livekit-key",
                "LIVEKIT_API_SECRET": "platform-livekit-secret",
                "SIP_OUTBOUND_TRUNK_ID": "platform-trunk",
                "SIP_OUTBOUND_FROM_NUMBER": "+14155550000",
                "HARNESS_CALLER_BARGE_IN_RATE": "0.2",
                "ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER": "1",
                "UNRELATED": "must-not-load",
            }
        ),
        encoding="utf-8",
    )

    values = he.load_simulator_secret_values(path)

    assert values == {
        "DEEPGRAM_API_KEY": "platform-deepgram",
        "GOOGLE_CLOUD_PROJECT": "platform-project",
        "LIVEKIT_URL": "wss://platform-livekit.example",
        "LIVEKIT_API_KEY": "platform-livekit-key",
        "LIVEKIT_API_SECRET": "platform-livekit-secret",
        "SIP_OUTBOUND_TRUNK_ID": "platform-trunk",
        "SIP_OUTBOUND_FROM_NUMBER": "+14155550000",
        "HARNESS_CALLER_BARGE_IN_RATE": "0.2",
        "ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER": "1",
    }
    assert not path.exists()


_VALUES_A_HOSTED_RUN_DOES_NOT_USE = {
    "FI_API_KEY": "unused-api-key-value",
    "FI_BASE_URL": "https://unused.example.test",
    "FI_HARNESS_PROJECT": "unused-project-name",
    "FI_SECRET_KEY": "unused-secret-key-value",
}
_NAMES_A_HOSTED_RUN_DOES_NOT_USE = tuple(_VALUES_A_HOSTED_RUN_DOES_NOT_USE)

# Every name a hosted run reads from the simulator values document, listed by hand so that
# dropping one from the loader is caught here.
_EVERY_VALUE_A_HOSTED_RUN_USES = {
    "AGENTCC_API_KEY": "gateway-key-placeholder",
    "AGENTCC_BASE_URL": "https://gateway.example.test",
    "ALK_BACKGROUND_NOISE": "1",
    "ALK_BACKGROUND_NOISE_CATALOG": "[]",
    "ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER": "1",
    "ALK_HARNESS": "harness-backend-name",
    "ALK_HARNESS_MODEL": "gemini-3.7-flash",
    "ALK_HARNESS_THINKING": "disabled",
    "ALK_JUDGE_MODE": "separate",
    "ALK_VERTEX_LOCATION": "global",
    "ALK_VOICEMAIL_SCENARIOS": "1",
    "CARTESIA_API_KEY": "speech-out-placeholder",
    "DEEPGRAM_API_KEY": "speech-in-placeholder",
    "GEMINI_API_KEY": "model-placeholder",
    "GOOGLE_API_KEY": "google-placeholder",
    "GOOGLE_APPLICATION_CREDENTIALS": "/run/placeholder/google.json",
    "GOOGLE_CLOUD_LOCATION": "us-central1",
    "GOOGLE_CLOUD_PROJECT": "platform-project",
    "GOOGLE_GENAI_USE_VERTEXAI": "false",
    "HARNESS_BACKGROUND_NOISE_VOLUME": "0.3",
    "HARNESS_CALLER_BARGE_IN_RATE": "0.2",
    "HARNESS_OBSERVABILITY": "off",
    "HARNESS_OBSERVABILITY_API_KEY": "observability-api-key-placeholder",
    "HARNESS_OBSERVABILITY_PROJECT": "observability-project",
    "HARNESS_OBSERVABILITY_SECRET_KEY": "observability-secret-key-placeholder",
    "HARNESS_OBSERVABILITY_URL": "https://observability.example.test",
    "LIVEKIT_API_KEY": "livekit-placeholder",
    "LIVEKIT_API_SECRET": "livekit-secret-placeholder",
    "LIVEKIT_URL": "wss://livekit.example.test",
    "OPENAI_API_KEY": "openai-placeholder",
    "SIMULATOR_LLM_FALLBACK_MODELS": "gemini-3.6-flash",
    "SIMULATOR_LLM_MODEL": "gemini-3.7-flash",
    "SIMULATOR_LLM_PROVIDER": "vertex",
    "SIMULATOR_LLM_THINKING": "disabled",
    "SIMULATOR_STT_MODEL": "speech-in-model",
    "SIMULATOR_STT_PROVIDER": "deepgram",
    "SIMULATOR_TTS_MODEL": "speech-out-model",
    "SIMULATOR_TTS_PROVIDER": "cartesia",
    "SIP_OUTBOUND_FROM_NUMBER": "+15550000000",
    "SIP_OUTBOUND_TRUNK_ID": "trunk-placeholder",
}

_GATEWAY_VALUES = {
    "AGENTCC_API_KEY": "gateway-key-placeholder",
    "AGENTCC_BASE_URL": "https://gateway.example.test",
}


@contextlib.contextmanager
def _process_environment_without(*names: str):
    """The process environment with `names` removed, restored afterwards.

    `run_job` writes the loaded simulator values into the process environment, so every run here
    happens inside this block and leaves nothing behind for later tests.
    """
    with mock.patch.dict(os.environ):
        for name in names:
            os.environ.pop(name, None)
        yield


def _with_simulator_values(harness: Harness, values: dict[str, str]) -> None:
    harness.deps.simulator_secrets_path = harness.tmp / "simulator-secrets.json"
    harness.deps.simulator_secrets_path.write_text(json.dumps(values), encoding="utf-8")


def _record_tracing_registrations(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Stand in for the tracing package and record every attempt to start tracing.

    The stand-in offers everything the tracing module imports, so an attempt reaches `register`
    rather than stopping at an import error, and `register` refuses so nothing is exported.
    """
    import sys
    import types

    registered: list[dict[str, Any]] = []

    def register(**kwargs: Any) -> Any:
        registered.append(kwargs)
        raise RuntimeError("tracing is not available in this test")

    package = types.ModuleType("fi_instrumentation")
    package.register = register
    for name in ("FITracer", "using_metadata", "using_session", "using_tags", "using_user"):
        setattr(package, name, lambda *args, **kwargs: None)
    kinds = types.ModuleType("fi_instrumentation.fi_types")
    kinds.ProjectType = SimpleNamespace(OBSERVE="observe")
    package.fi_types = kinds
    monkeypatch.setitem(sys.modules, "fi_instrumentation", package)
    monkeypatch.setitem(sys.modules, "fi_instrumentation.fi_types", kinds)
    return registered


def test_load_simulator_secret_values_keeps_only_the_names_a_hosted_run_uses(
    tmp_path: Path,
) -> None:
    path = tmp_path / "simulator-secrets.json"
    path.write_text(
        json.dumps(
            {
                **_EVERY_VALUE_A_HOSTED_RUN_USES,
                **_VALUES_A_HOSTED_RUN_DOES_NOT_USE,
                "UNRELATED": "must-not-load",
            }
        ),
        encoding="utf-8",
    )

    values = he.load_simulator_secret_values(path)

    assert values == _EVERY_VALUE_A_HOSTED_RUN_USES
    assert not set(_NAMES_A_HOSTED_RUN_DOES_NOT_USE) & set(values)
    assert not path.exists()


def test_load_simulator_secret_values_still_loads_every_name_a_hosted_run_uses(
    tmp_path: Path,
) -> None:
    path = tmp_path / "simulator-secrets.json"
    path.write_text(json.dumps(_EVERY_VALUE_A_HOSTED_RUN_USES), encoding="utf-8")

    assert he.load_simulator_secret_values(path) == _EVERY_VALUE_A_HOSTED_RUN_USES
    assert not path.exists()


def test_hosted_run_environment_leaves_out_names_the_run_does_not_use() -> None:
    """Loading the simulator values document adds none of the names a hosted run does not use to
    the process environment, and still adds the ones it does use."""
    harness = _build_harness(scenarios=[], instances=1)
    _with_simulator_values(
        harness,
        {
            **_GATEWAY_VALUES,
            "HARNESS_OBSERVABILITY": "off",
            **_VALUES_A_HOSTED_RUN_DOES_NOT_USE,
        },
    )

    with _process_environment_without(
        *_NAMES_A_HOSTED_RUN_DOES_NOT_USE, *_GATEWAY_VALUES, "HARNESS_OBSERVABILITY"
    ):
        code = _run(harness)
        left_in_environment = sorted(
            name for name in _NAMES_A_HOSTED_RUN_DOES_NOT_USE if name in os.environ
        )
        gateway = {name: os.environ.get(name) for name in _GATEWAY_VALUES}
        tracing_switch = os.environ.get("HARNESS_OBSERVABILITY")

    assert code == he.EXIT_OK
    assert left_in_environment == []
    assert gateway == _GATEWAY_VALUES
    assert tracing_switch == "off"
    assert not harness.deps.simulator_secrets_path.exists()


def test_hosted_guest_stays_untraced_when_the_values_document_names_values_it_does_not_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness import observability

    registered = _record_tracing_registrations(monkeypatch)
    harness = _build_harness(scenarios=[], instances=1)
    # No tracing switch at all: leaving these names out has to be enough on its own.
    _with_simulator_values(
        harness, {**_GATEWAY_VALUES, **_VALUES_A_HOSTED_RUN_DOES_NOT_USE}
    )
    observability.end()
    try:
        with _process_environment_without(
            *_NAMES_A_HOSTED_RUN_DOES_NOT_USE, *_GATEWAY_VALUES, "HARNESS_OBSERVABILITY"
        ):
            code = _run(harness)
            tracing_enabled = observability.enabled()
    finally:
        observability.end()

    assert code == he.EXIT_OK
    assert registered == []
    assert tracing_enabled is False


@pytest.mark.parametrize(
    "document_names_them",
    [True, False],
    ids=["values-document-names-them", "values-document-omits-them"],
)
def test_hosted_run_judges_and_reports_without_the_names_it_does_not_use(
    monkeypatch: pytest.MonkeyPatch, document_names_them: bool
) -> None:
    """A hosted run decides a judged sub-goal through the gateway and reports it, with none of the
    names it does not use in its environment, whether or not the values document carries them."""
    from fi.alk.harness import judge as judge_module

    explanation = "The agent noted what the caller asked for and confirmed it back."
    document = {
        **_GATEWAY_VALUES,
        "ALK_HARNESS_MODEL": "gemini-3.7-flash",
        # One sub-goal, judged on its own, so a single gateway reply decides it.
        "ALK_JUDGE_MODE": "separate",
        "HARNESS_OBSERVABILITY": "off",
    }
    if document_names_them:
        document.update(_VALUES_A_HOSTED_RUN_DOES_NOT_USE)
    scenario = FakeScenario(
        "judged",
        "platform-judged",
        [
            FakeSubGoal(
                "request_noted",
                True,
                judged="The agent notes what the caller asks for.",
            )
        ],
    )
    harness = _build_harness(scenarios=[scenario], instances=1)
    _with_simulator_values(harness, document)
    gateway_calls: list[dict[str, Any]] = []

    class _GatewayReply:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            decide = {
                "verdict": "pass",
                "explanation": explanation,
                "evidence": "the action the agent took",
            }
            return {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "decide-1",
                                    "type": "function",
                                    "function": {
                                        "name": "decide",
                                        "arguments": json.dumps(decide),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

    def _post(url: str, **kwargs: Any) -> _GatewayReply:
        gateway_calls.append(
            {
                "url": url,
                "authorization": kwargs["headers"].get("Authorization"),
                "model": kwargs["json"]["model"],
                "names_in_environment": sorted(
                    name for name in _NAMES_A_HOSTED_RUN_DOES_NOT_USE if name in os.environ
                ),
            }
        )
        return _GatewayReply()

    monkeypatch.setattr(judge_module.requests, "post", _post)

    with _process_environment_without(
        *_NAMES_A_HOSTED_RUN_DOES_NOT_USE,
        *document,
        # These would route the judge somewhere other than the gateway values above.
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "AGENTCC_CLAUDE_MODEL_ALIAS",
        judge_module.JUDGE_MODEL_ALIAS,
    ):
        code = _run(harness)
        left_in_environment = sorted(
            name for name in _NAMES_A_HOSTED_RUN_DOES_NOT_USE if name in os.environ
        )

    assert code == he.EXIT_OK
    assert left_in_environment == []
    assert gateway_calls == [
        {
            "url": "https://gateway.example.test/v1/chat/completions",
            "authorization": "Bearer gateway-key-placeholder",
            "model": "gemini-3.7-flash",
            "names_in_environment": [],
        }
    ]

    terminals = harness.transport.terminal_events()
    assert len(terminals) == 1
    assert terminals[0]["payload"]["stage"] == "completed"
    assert terminals[0]["payload"]["scenario_counts"] == {
        "passed": 1,
        "failed": 0,
        "errored": 0,
        "skipped": 0,
    }
    receipt = harness.transport.receipts[("job-1", "judged")]
    assert receipt["status"] == "passed"
    assert receipt["sub_goals"] == [
        {
            "name": "request_noted",
            "held": True,
            "reason": explanation,
            "judged": True,
            "verdict": "pass",
            "evidence": ["transcript"],
        }
    ]
    assert not harness.deps.simulator_secrets_path.exists()


def test_peek_target_provider_secret_values_filters_by_purpose_and_keeps_the_alias() -> (
    None
):
    tmp = Path(tempfile.mkdtemp(prefix="p14-secrets-"))
    path = tmp / "secrets.json"
    path.write_text(
        json.dumps(
            {
                "LIVEKIT_API_KEY": "lk-secret",
                "GITHUB_INSTALLATION_TOKEN": "gh-secret",
            }
        ),
        encoding="utf-8",
    )
    values = he.peek_target_provider_secret_values(
        path,
        {
            "LIVEKIT_API_KEY": "target_provider",
            "GITHUB_INSTALLATION_TOKEN": "source_checkout",
        },
    )
    assert values == {"LIVEKIT_API_KEY": "lk-secret"}
    assert (
        path.exists()
    )  # non-destructive read, same timing contract as peek_secret_values.


def test_peek_target_provider_secret_values_missing_file_is_empty() -> None:
    assert (
        he.peek_target_provider_secret_values(
            Path("/nonexistent/does-not-exist.json"),
            {"LIVEKIT_API_KEY": "target_provider"},
        )
        == {}
    )


def test_peek_target_provider_secret_values_drops_an_alias_with_no_purpose_entry() -> (
    None
):
    tmp = Path(tempfile.mkdtemp(prefix="p14-secrets-"))
    path = tmp / "secrets.json"
    path.write_text(json.dumps({"UNKNOWN_ALIAS": "value"}), encoding="utf-8")
    assert he.peek_target_provider_secret_values(path, {}) == {}


def test_peek_simulator_provider_secret_values_isolated_from_target_provider() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="simulator-secrets-"))
    path = tmp / "secrets.json"
    path.write_text(
        json.dumps(
            {
                "AGENT_ANTHROPIC_API_KEY": "customer-key",
                "SIMULATOR_DEEPGRAM_API_KEY": "platform-key",
            }
        ),
        encoding="utf-8",
    )
    purposes = {
        "AGENT_ANTHROPIC_API_KEY": "target_provider",
        "SIMULATOR_DEEPGRAM_API_KEY": "simulator_provider",
    }
    assert he.peek_simulator_provider_secret_values(path, purposes) == {
        "SIMULATOR_DEEPGRAM_API_KEY": "platform-key"
    }
    assert he.peek_target_provider_secret_values(path, purposes) == {
        "AGENT_ANTHROPIC_API_KEY": "customer-key"
    }


# =================================================================================================
# CallRunner wiring (p14): the extended build_call_runner(adapter, context) seam, and the
# NotWired-stays-the-fallback / real-CallRunnerImpl split on `agent.connector`.
# =================================================================================================


def _call_runner_context(
    *, job: HarnessJob | None = None, evidence_seam: Any = EvidenceSeam.HTTP_TOOL
) -> he.CallRunnerContext:
    return he.CallRunnerContext(
        job=job or _job(),
        bundle_dir=Path("/nonexistent/bundle"),
        work_directory=Path("/nonexistent/work"),
        evidence_seam=evidence_seam,
        target_provider_secret_values={},
        attempt_number=1,
    )


def test_default_build_call_runner_returns_real_runner_for_vapi() -> None:
    runner = he._default_build_call_runner(
        mock.Mock(), _call_runner_context(job=_job(connector="vapi"))
    )
    assert isinstance(runner, he.CallRunnerImpl)


def test_default_build_call_runner_returns_real_runner_for_retell() -> None:
    runner = he._default_build_call_runner(
        mock.Mock(), _call_runner_context(job=_job(connector="retell"))
    )
    assert isinstance(runner, he.CallRunnerImpl)


def test_default_build_call_runner_returns_notwired_for_unresolved_auto() -> None:
    runner = he._default_build_call_runner(
        mock.Mock(), _call_runner_context(job=_job(connector="auto"))
    )
    assert isinstance(runner, he.NotWiredCallRunner)


def test_default_build_call_runner_resolves_auto_voice_contract_to_livekit() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="auto-voice-contract-"))
    (tmp / "contract.json").write_text(
        json.dumps({"modality": "voice"}), encoding="utf-8"
    )
    context = _call_runner_context(job=_job(connector="auto"))
    context = he.CallRunnerContext(
        job=context.job,
        bundle_dir=tmp,
        work_directory=context.work_directory,
        evidence_seam=context.evidence_seam,
        target_provider_secret_values=context.target_provider_secret_values,
        attempt_number=context.attempt_number,
    )
    runner = he._default_build_call_runner(mock.Mock(), context)
    assert isinstance(runner, he.CallRunnerImpl)


def test_default_build_call_runner_returns_a_real_call_runner_impl_for_livekit() -> (
    None
):
    runner = he._default_build_call_runner(
        mock.Mock(), _call_runner_context(job=_job(connector="livekit"))
    )
    assert isinstance(runner, he.CallRunnerImpl)


def test_call_runner_context_is_threaded_with_real_job_bundle_secrets_and_evidence_seam() -> (
    None
):
    """End-to-end through the real `run_job` wiring point (~line 1728): `secret_purposes =
    job_secret_purposes(job)` runs, `deps.peek_target_provider_secret_values` captures the alias
    map BEFORE `pool.start()` deletes `secrets.json`, and the resulting `CallRunnerContext` reaches
    whatever factory `deps.build_call_runner` names -- verified by capturing it, not by asserting
    on `CallRunnerImpl` internals (that belongs to test_call_runner.py).

    `SecretDeletingProvisioner` mirrors the REAL `ProcessRuntimeProvider`'s own lifetime rule
    (process_runtime.py:3535-3544): `secrets.json` is deleted on the provisioner's FIRST
    `provision()` call, which `pool.start()` awaits synchronously. Without this, `FakeProvisioner`
    never touches the file at all, and a capture that happened AFTER `pool.start()` instead of
    before would still see the intact secrets file and still pass -- the deletion is what makes
    the capture's timing actually load-bearing here, not just documented in a comment."""

    class SecretDeletingProvisioner(FakeProvisioner):
        def __init__(self, *args: Any, secrets_path: Path, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._secrets_path = secrets_path

        async def provision(
            self, *args: Any, **kwargs: Any
        ) -> list[EnvironmentRuntime]:
            runtimes = await super().provision(*args, **kwargs)
            self._secrets_path.unlink(missing_ok=True)
            return runtimes

    harness = _build_harness(scenarios=[])
    harness.deps.secrets_path.parent.mkdir(parents=True, exist_ok=True)
    harness.deps.secrets_path.write_text(
        json.dumps({TARGET_PROVIDER_ALIAS: "lk-secret-value"}), encoding="utf-8"
    )
    harness.deps.simulator_secrets_path = harness.tmp / "simulator-secrets.json"
    harness.deps.simulator_secrets_path.write_text(
        json.dumps(
            {
                "DEEPGRAM_API_KEY": "platform-deepgram",
                "GOOGLE_CLOUD_PROJECT": "platform-project",
                "LIVEKIT_URL": "wss://platform-livekit.example",
                "LIVEKIT_API_KEY": "platform-livekit-key",
                "LIVEKIT_API_SECRET": "platform-livekit-secret",
            }
        ),
        encoding="utf-8",
    )
    harness.deps.build_provider = lambda _capabilities, _transport: (
        SecretDeletingProvisioner(instances=1, secrets_path=harness.deps.secrets_path)
    )

    captured: dict[str, he.CallRunnerContext] = {}

    def build_call_runner(
        adapter: he.OutboundAdapter, context: he.CallRunnerContext
    ) -> FakeCallRunner:
        captured["context"] = context
        return FakeCallRunner(adapter, cancel_path=harness.deps.cancel_path)

    harness.deps.build_call_runner = build_call_runner
    code = _run(harness)
    assert code == he.EXIT_OK

    context = captured["context"]
    assert context.job.job_id == "job-1"
    assert context.bundle_dir == harness.bundle_dir
    # `_base_manifest_body()` (this file's own bundle fixture) declares `evidence_seam: "http_tool"`.
    assert context.evidence_seam is EvidenceSeam.HTTP_TOOL
    assert context.attempt_number == 1
    # The load-bearing assertion: the secrets file is genuinely gone by the time `provision()`
    # (inside `pool.start()`) returns -- if the capture had happened AFTER `pool.start()` instead
    # of before, this map would be empty, not the real alias -> value pair.
    assert context.target_provider_secret_values == {
        TARGET_PROVIDER_ALIAS: "lk-secret-value"
    }
    assert context.simulator_provider_secret_values == {
        "DEEPGRAM_API_KEY": "platform-deepgram",
        "GOOGLE_CLOUD_PROJECT": "platform-project",
        "LIVEKIT_URL": "wss://platform-livekit.example",
        "LIVEKIT_API_KEY": "platform-livekit-key",
        "LIVEKIT_API_SECRET": "platform-livekit-secret",
    }
    assert not harness.deps.secrets_path.exists()
    assert not harness.deps.simulator_secrets_path.exists()


def test_row_counts_for_capability_returns_the_matching_store() -> None:
    build_output = {"stores": [{"capability": "database", "row_counts": {"riders": 3}}]}
    assert he.row_counts_for_capability(build_output, "database") == {"riders": 3}


def test_row_counts_for_capability_raises_when_the_capability_is_absent() -> None:
    build_output = {"stores": [{"capability": "other", "row_counts": {}}]}
    try:
        he.row_counts_for_capability(build_output, "database")
    except he.WorldFactoryError:
        pass
    else:
        raise AssertionError("expected WorldFactoryError")


def test_cancel_state_reads_reason_from_file() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="p10-cancel-"))
    path = tmp / "cancel.json"
    state = he.CancelState(path)
    assert state.requested() is False
    path.write_text(json.dumps({"reason": "ttl_exceeded"}), encoding="utf-8")
    assert state.requested() is True
    assert state.reason() is ob.TerminalReason.TTL_EXCEEDED


def test_world_pool_serializes_concurrent_provider_calls_end_to_end() -> None:
    # R7: `hosted_entrypoint.py` used to wrap every provider in `SerializingProvider` before
    # `WorldPool` ever saw it -- removed now that `WorldPool`'s own `_provider_lock` covers
    # provision/reset/healthy/close (mutation-verified in review: `healthy` rides the same
    # non-reentrancy rule as the other three, per v1.12 §4.5b). This repoints the old
    # wrapper-level test at the SAME guarantee, one level up: `pool.start()` (a `provision()` call)
    # racing `pool._reconcile()` (a `provision()` THEN a `healthy()` call) against the bare,
    # unwrapped `FakeProvisioner` this module now wires directly.
    async def scenario() -> None:
        fake = FakeProvisioner(instances=1)
        work = Path(tempfile.mkdtemp(prefix="p10-pool-serial-"))
        pool = WorldPool(
            fake,
            bundle=None,
            source=work,
            bundle_dir=work,
            work_directory=work,
            instances=1,
        )
        await asyncio.gather(pool.start(), pool._reconcile())
        # `overlaps` is populated OUT-OF-BAND by `FakeProvisioner._serialized()` -- an in-band
        # `assert` there would fire inside `_reconcile`'s own `except Exception` (a reconcile must
        # never crash the pool) and never reach this frame, silently passing a broken lock.
        assert fake.overlaps == []
        assert fake.provision_calls >= 1
        await pool.close()

    asyncio.run(scenario())


def test_scenarios_client_provision_unwraps_the_result_envelope() -> None:
    # p13: keyed response (`{"scenarios": [{"scenario_key", "scenario_id"}, ...]}`), matching the
    # real platform's `_provision_response` (services/hosted_harness.py:487-501) -- never a
    # position-ordered `scenario_ids` array.
    capabilities = _capabilities()
    transport = FakeTransport()
    client = he.ScenariosClient(capabilities, transport)
    result = client.provision(
        {
            "operation": "provision",
            "name": "run-1",
            "personas": [{"scenario_key": "a"}, {"scenario_key": "b"}],
        }
    )
    assert result == {
        "run_test_id": "run-test-1",
        "scenarios": [
            {"scenario_key": "a", "scenario_id": "platform-a"},
            {"scenario_key": "b", "scenario_id": "platform-b"},
        ],
    }


def test_scenarios_client_provision_and_begin_hit_the_same_single_url() -> None:
    # p13: Azain's router mints exactly ONE url per attempt (views/hosted_harness.py:78-90's
    # `scenarios` detail `@action`, no `url_path`; urls.py:128-132) -- `provision_path`/
    # `begin_path` default to an EMPTY suffix now (not the old guessed `"provision/"`/`"begin/"`,
    # which 404 against the real router), so both calls land on `capabilities.endpoints.scenarios`
    # itself, discriminated only by the body's `operation` field.
    capabilities = _capabilities()
    transport = FakeTransport()
    client = he.ScenariosClient(capabilities, transport)
    client.provision({"operation": "provision", "name": "run-1", "personas": []})
    client.begin(
        {"operation": "begin", "run_test_id": "run-test-1", "scenario_keys": []}
    )
    urls = [call["url"] for call in transport.calls]
    assert urls == [capabilities.endpoints.scenarios, capabilities.endpoints.scenarios]


def test_scenarios_client_uses_sandbox_mailbox_when_callback_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OfflineTransport:
        def request(self, *args: Any, **kwargs: Any) -> ob.TransportResponse:
            raise ob.TransportError("callback blocked")

    request_id = "a" * 32
    monkeypatch.setattr(he.uuid, "uuid4", lambda: SimpleNamespace(hex=request_id))
    response = tmp_path / f"{request_id}.response.json"
    response.write_text(
        json.dumps(
            {
                "result": {
                    "run_test_id": "run-test-1",
                    "scenarios": [{"scenario_key": "a", "scenario_id": "platform-a"}],
                }
            }
        ),
        encoding="utf-8",
    )
    client = he.ScenariosClient(
        _capabilities(),
        OfflineTransport(),
        retry_policy=ob.RetryPolicy(max_attempts=1),
        sleep=lambda _: None,
        offline_control_root=tmp_path,
    )

    result = client.provision(
        {
            "operation": "provision",
            "name": "run-1",
            "personas": [{"scenario_key": "a"}],
        }
    )

    assert result["scenarios"][0]["scenario_id"] == "platform-a"
    request = json.loads(
        (tmp_path / f"{request_id}.request.json").read_text(encoding="utf-8")
    )
    assert request["payload"]["operation"] == "provision"
    assert request["job_id"] == _capabilities().job_id


def test_scenarios_client_mailbox_wait_spans_platform_poll_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OfflineTransport:
        def request(self, *args: Any, **kwargs: Any) -> ob.TransportResponse:
            raise ob.TransportError("callback blocked")

    ticks = iter((100.0, 100.0, 399.0, 401.0))
    monkeypatch.setattr(he.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(he.time, "sleep", lambda _: None)
    client = he.ScenariosClient(
        _capabilities(),
        OfflineTransport(),
        retry_policy=ob.RetryPolicy(max_attempts=1),
        sleep=lambda _: None,
        offline_control_root=tmp_path,
        offline_control_timeout_seconds=300.0,
    )

    with pytest.raises(he.ScenarioPreallocationError) as caught:
        client.provision({"operation": "provision", "name": "run-1", "personas": []})

    assert caught.value.error is not None
    assert caught.value.error.code == "offline_control_timeout"


def test_scenarios_client_fencing_latches_the_shared_channel_state() -> None:
    capabilities = _capabilities()
    transport = FakeTransport(fence_after=1)
    channel_state = ob.ChannelState()
    client = he.ScenariosClient(capabilities, transport, channel_state=channel_state)
    try:
        client.provision({"operation": "provision", "name": "run-1", "personas": []})
    except ob.HostedFencedError:
        pass
    else:
        raise AssertionError("expected HostedFencedError")
    try:
        channel_state.check()
    except ob.HostedFencedError:
        pass
    else:
        raise AssertionError(
            "channel_state should now be latched for every other channel too"
        )


# =================================================================================================
# Targeted orchestration tests.
# =================================================================================================


def test_capabilities_failure_exits_boot_failure_with_no_channel_and_no_event() -> None:
    async def scenario() -> None:
        tmp = Path(tempfile.mkdtemp(prefix="p10-boot-"))
        work = tmp / "work"
        source = work / "source"
        output = work / "artifacts"
        source.mkdir(parents=True, exist_ok=True)
        job_path = tmp / "job.json"
        _write_job(job_path, _job())

        def _raise() -> ob.HostedCapabilities:
            raise ob.CapabilitiesError("capabilities_file_missing", "no file")

        deps = he.HostedEntrypointDeps(load_capabilities=_raise)
        code = await he.run_job(job_path, source, output, deps=deps)
        assert code == he.EXIT_BOOT_FAILURE
        assert code != he.EXIT_FENCED
        assert not (
            work / he.EVENTS_SPOOL_DIR_NAME
        ).exists()  # no channel was ever built.

    asyncio.run(scenario())


def test_preflight_rejection_reaches_a_failed_terminal_event_before_any_provision() -> (
    None
):
    async def scenario() -> None:
        harness = _build_harness(
            scenarios=[],
            corrupt_bundle=lambda bundle_dir: (
                bundle_dir / "db" / "schema.sql"
            ).unlink(),
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert harness.provisioner.provision_calls == 0  # "BEFORE any provision"
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        payload = terminals[0]["payload"]
        assert payload["stage"] == "failed"
        assert payload["failure"]["domain"] == "environment"
        assert payload["failure"]["stage"] == "validating_environment"
        assert payload["failure"]["code"] == "bundle_file_missing"

    asyncio.run(scenario())


def test_hosted_fenced_error_stops_emitting_and_exits_3_with_no_terminal_event() -> (
    None
):
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        # Fenced mid-attempt (during the scenario's own receipt push), well after provisioning --
        # proves both halves of the contract: nothing further is ever emitted, AND close() still
        # runs (it is unconditional after scheduler.run(), not gated on fencing).
        harness = _build_harness(
            scenarios=scenarios, fence_on_url_substring="/results/"
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_FENCED
        assert harness.transport.terminal_events() == []
        assert harness.provisioner.closed is True  # close() still runs on the way out.

    asyncio.run(scenario())


def test_cancel_mid_run_synthesizes_a_skipped_receipt_for_the_unstarted_scenario() -> (
    None
):
    async def scenario() -> None:
        order: list[str] = []
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]

        class OrderTrackingTransport(FakeTransport):
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: bytes | Any | None = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                response = super().request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    data=data,
                    timeout=timeout,
                )
                if (
                    "/events/" in url
                    and method == "POST"
                    and isinstance(data, (bytes, bytearray))
                    and b'"type":"terminal"' in bytes(data)
                ):
                    order.append("terminal_delivered")
                if (
                    "/results/" in url
                    and method == "POST"
                    and json_body is not None
                    and json_body.get("status") == "skipped"
                ):
                    order.append("skipped_receipt_delivered")
                return response

        harness = _build_harness(
            scenarios=scenarios, cancel_on_scenario="first", instances=1
        )
        transport = OrderTrackingTransport()
        harness.deps.build_transport = lambda: transport
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        terminals = transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "canceled"
        assert terminals[0]["payload"]["reason"] == "user_canceled"
        statuses = {key[1]: body["status"] for key, body in transport.receipts.items()}
        assert statuses.get("first") == "passed"
        assert statuses.get("second") == "skipped"

        # outbound-channels.md v1.3 Sequencing ("terminal event -> skipped receipts ->
        # manifest") -- the skipped receipt for "second" must reach the platform, and strictly
        # after the terminal event, never before or instead of it.
        assert order == ["terminal_delivered", "skipped_receipt_delivered"]

        # the "skipped" receipt body (exact) per outbound-channels.md's own six-field list --
        # not just its `status`.
        skipped_body = transport.receipts[("job-1", "second")]
        assert skipped_body["scenario_attempt"] == 1
        assert skipped_body["world_index"] is None
        assert skipped_body["sub_goals"] == []
        assert skipped_body["evaluations"] == []
        assert skipped_body["call"] is None
        assert skipped_body["failure"] is None

        # a CANCELED run is cut short -- the manifest must say so.
        assert transport.manifests[-1]["complete"] is False

    asyncio.run(scenario())


def test_fenced_run_result_emits_zero_skipped_receipts() -> None:
    # `RunResult.fenced` must gate the entrypoint's own call to
    # `emit_skipped_receipts` -- checked here at the call site itself, not left to the scheduler's
    # own internal no-op. `HostedScheduler.run` is monkeypatched to hand back a fenced `RunResult`
    # regardless of how the real run went, since the real `OutboundAdapter` has no path that lets
    # a channel fence reach `WorldPool.fenced` (it swallows `HostedFencedError` internally --
    # see `OutboundAdapter._guarded`), so this is the only reliable way to exercise the branch
    # end-to-end through `run_job`.
    async def scenario() -> None:
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(scenarios=scenarios, instances=1)

        fence_exc = ob.HostedFencedError(
            ob.ChannelError(
                ob.ChannelOutcome.FENCED, None, "fence_mismatch", "attempt superseded"
            )
        )
        original_run = HostedScheduler.run
        original_emit = HostedScheduler.emit_skipped_receipts
        emit_calls: list[RunResult] = []

        async def fenced_run(self: HostedScheduler, scns: Any) -> RunResult:
            real = await original_run(self, scns)
            return RunResult(
                receipts=real.receipts, aborted=real.aborted, fenced=fence_exc
            )

        async def counting_emit(self: HostedScheduler, result: RunResult) -> None:
            emit_calls.append(result)
            await original_emit(self, result)

        HostedScheduler.run = fenced_run  # type: ignore[method-assign]
        HostedScheduler.emit_skipped_receipts = counting_emit  # type: ignore[method-assign]
        try:
            code = await he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )
        finally:
            HostedScheduler.run = original_run
            HostedScheduler.emit_skipped_receipts = original_emit

        assert code == he.EXIT_OK
        assert emit_calls == []

    asyncio.run(scenario())


def test_a_bundle_is_composed_from_releases_only_when_its_provenance_says_so(tmp_path: Path) -> None:
    assert he._composed_from_release(tmp_path) is False  # no manifest at all
    _write_bundle(tmp_path / "repository")
    assert he._composed_from_release(tmp_path / "repository") is False
    _write_bundle(tmp_path / "release", source_kind="release")
    assert he._composed_from_release(tmp_path / "release") is True


@pytest.mark.parametrize("source_kind,pinned", [("release", True), ("repository", False)])
def test_the_scheduler_is_told_a_release_bundle_runs_at_its_sealed_clock(source_kind: str, pinned: bool) -> None:
    # A prebuilt world is composed from releases and runs at its sealed clock, so its dates are never held; any other
    # bundle's are checked. A lost wiring here would flip that for every prebuilt suite.
    async def scenario() -> list[bool]:
        harness = _build_harness(
            scenarios=[FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)])],
            bundle_writer=lambda root: _write_bundle(root, source_kind=source_kind),
        )
        seen: list[bool] = []
        original_run = HostedScheduler.run

        async def recording_run(self: HostedScheduler, scns: Any) -> RunResult:
            seen.append(self._pinned_clock)
            return await original_run(self, scns)

        HostedScheduler.run = recording_run  # type: ignore[method-assign]
        try:
            await he.run_job(harness.job_path, harness.source, harness.output, deps=harness.deps)
        finally:
            HostedScheduler.run = original_run
        return seen

    assert asyncio.run(scenario()) == [pinned]


def test_emit_skipped_receipts_failure_does_not_lose_the_terminal_or_the_exit_code() -> (
    None
):
    # a failure inside the post-terminal `scheduler.emit_skipped_receipts` call must be
    # swallowed locally (matching every other best-effort post-terminal emission in this module),
    # never mask the terminal already delivered or flip the exit code.
    async def scenario() -> None:
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(
            scenarios=scenarios, cancel_on_scenario="first", instances=1
        )

        original_emit = HostedScheduler.emit_skipped_receipts

        async def poisoned_emit(self: HostedScheduler, result: RunResult) -> None:
            raise RuntimeError("synthetic emit_skipped_receipts failure")

        HostedScheduler.emit_skipped_receipts = poisoned_emit  # type: ignore[method-assign]
        try:
            code = await he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )
        finally:
            HostedScheduler.emit_skipped_receipts = original_emit

        assert code == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "canceled"
        assert terminals[0]["payload"]["reason"] == "user_canceled"
        statuses = {
            key[1]: body["status"] for key, body in harness.transport.receipts.items()
        }
        assert statuses.get("first") == "passed"

    asyncio.run(scenario())


def test_cancel_mid_run_with_ttl_exceeded_reports_that_reason() -> None:
    # the exit-code table's CANCELED branch is only ever exercised with `user_canceled`
    # elsewhere in this file -- `ttl_exceeded` is the contract's other legal reason
    # (`ob.TerminalReason`) and goes through the exact same `CancelState.reason()` path.
    async def scenario() -> None:
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(
            scenarios=scenarios,
            cancel_on_scenario="first",
            cancel_reason="ttl_exceeded",
            instances=1,
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "canceled"
        assert terminals[0]["payload"]["reason"] == "ttl_exceeded"

    asyncio.run(scenario())


def test_malformed_job_json_exits_crashed_with_no_terminal_event() -> None:
    # EXIT_CRASHED -- a malformed job.json exits non-zero with no channel of its own
    # kind (capabilities load already succeeded, but nothing typed can describe the failure).
    async def scenario() -> None:
        tmp = Path(tempfile.mkdtemp(prefix="p10-badjob-"))
        work = tmp / "work"
        source = work / "source"
        output = work / "artifacts"
        source.mkdir(parents=True, exist_ok=True)
        job_path = tmp / "job.json"
        job_path.write_text("{this is not valid json", encoding="utf-8")

        capabilities = _capabilities()
        transport = FakeTransport()
        deps = he.HostedEntrypointDeps(
            load_capabilities=lambda: capabilities,
            build_transport=lambda: transport,
            secrets_path=tmp / "secrets.json",
            install_sigterm_handler=lambda cancel_state: lambda: None,
        )
        code = await he.run_job(job_path, source, output, deps=deps)
        assert code == he.EXIT_CRASHED
        assert code != he.EXIT_FENCED
        assert transport.terminal_events() == []

    asyncio.run(scenario())


def test_world_pool_exhaustion_reaches_a_failed_terminal_world_pool_exhausted() -> None:
    # `RunResult.aborted` -> a terminal FAILED with domain `infrastructure`, stage
    # `running`, code `world_pool_exhausted`. Driven for real: the single world never passes its
    # `healthy()` probe, so `WorldPool.lease()` exhausts its reconcile budget and raises
    # `NoWorldsAvailable`, which `HostedScheduler.run()` turns into `RunResult.aborted`.
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(
            scenarios=scenarios, instances=1, always_unhealthy=True
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        payload = terminals[0]["payload"]
        assert payload["stage"] == "failed"
        assert payload["failure"]["domain"] == "infrastructure"
        assert payload["failure"]["stage"] == "running"
        assert payload["failure"]["code"] == "world_pool_exhausted"
        # Failure is not cancellation: all errored/skipped receipts and terminal artifacts were
        # emitted, so the evidence manifest is complete even though the outcome failed.
        assert harness.transport.manifests[-1]["complete"] is True
        assert harness.provisioner.closed is True

    asyncio.run(scenario())


def test_pool_exhaustion_forwards_readiness_timeout_to_terminal_event() -> None:
    scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
    harness = _build_harness(scenarios=scenarios, instances=1, always_unhealthy=True)
    runtime = harness.provisioner._runtimes[0]
    runtime.state = RuntimeState.UNHEALTHY
    runtime.unhealthy_cause = FailureCause.AGENT_NOT_READY_IN_TIME
    assert (
        asyncio.run(
            he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )
        )
        == he.EXIT_OK
    )
    [terminal] = harness.transport.terminal_events()
    failure = terminal["payload"]["failure"]
    assert failure["code"] == "world_pool_exhausted"
    assert failure["cause"] == "agent_not_ready_in_time"


def test_pool_exhaustion_schema_change_cause_is_environment_and_non_retryable() -> None:
    scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
    harness = _build_harness(scenarios=scenarios, instances=1, always_unhealthy=True)
    runtime = harness.provisioner._runtimes[0]
    runtime.state = RuntimeState.UNHEALTHY
    runtime.unhealthy_cause = FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED
    assert (
        asyncio.run(
            he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )
        )
        == he.EXIT_OK
    )
    [terminal] = harness.transport.terminal_events()
    failure = terminal["payload"]["failure"]
    assert failure["domain"] == "environment"
    assert failure["code"] == "spawn_failed"
    assert failure["cause"] == "service_schema_change_refused"
    assert failure["retryable"] is False


def test_provision_schema_change_error_sets_non_retryable_environment_failure() -> None:
    scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
    harness = _build_harness(scenarios=scenarios, instances=1)

    async def _raise_schema_change(*args: Any, **kwargs: Any) -> Any:
        raise ProcessRuntimeError(
            "depends_on",
            "spawn_failed",
            "tools-api: permission denied for schema public",
            process="tools-api",
            domain=FailureDomain.ENVIRONMENT,
            cause=FailureCause.SERVICE_SCHEMA_CHANGE_REFUSED,
        )

    harness.provisioner.provision = _raise_schema_change  # type: ignore[method-assign]
    assert (
        asyncio.run(
            he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )
        )
        == he.EXIT_OK
    )
    [terminal] = harness.transport.terminal_events()
    failure = terminal["payload"]["failure"]
    assert failure["domain"] == "environment"
    assert failure["code"] == "spawn_failed"
    assert failure["cause"] == "service_schema_change_refused"
    assert failure["retryable"] is False


def test_pool_exhaustion_omits_cause_when_world_causes_disagree() -> None:
    from fi.alk.harness.hosted_scheduler import NoWorldsAvailable, WorldPool

    provisioner = FakeProvisioner(instances=2, always_unhealthy=True)
    provisioner._runtimes[0].state = RuntimeState.UNHEALTHY
    provisioner._runtimes[0].unhealthy_cause = FailureCause.AGENT_NOT_READY_IN_TIME
    provisioner._runtimes[1].state = RuntimeState.UNHEALTHY
    provisioner._runtimes[1].unhealthy_cause = FailureCause.DEPENDENCY_NOT_READY_IN_TIME

    async def scenario() -> None:
        pool = WorldPool(
            provisioner,
            bundle=None,
            source=Path("/tmp"),
            bundle_dir=Path("/tmp"),
            work_directory=Path("/tmp"),
            instances=2,
        )
        await pool.start()
        try:
            with pytest.raises(NoWorldsAvailable) as excinfo:
                await pool.lease()
            assert excinfo.value.cause is None
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_fence_landing_on_the_final_drain_still_exits_fenced() -> None:
    # a fence that 403s specifically the events
    # POST carrying the terminal event (not an earlier one) must still exit 3 with no terminal
    # event DELIVERED, never a stale pre-drain fence check that misses it.
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(
            scenarios=scenarios, instances=1, fence_on_terminal_event=True
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_FENCED
        assert harness.transport.terminal_events() == []
        assert harness.provisioner.closed is True

    asyncio.run(scenario())


def test_fence_from_scenarios_client_exits_fenced_not_crashed() -> None:
    # `ScenariosClient._post` re-raises `HostedFencedError` after latching --
    # this must reach `run_job`'s typed handler around `scenario_source.build()`, not fall through
    # to a bare `except Exception` (exit 1, and the world pool leaked).
    async def scenario() -> None:
        harness = _build_harness(
            scenarios=[], instances=1, fence_on_url_substring="/scenarios/"
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_FENCED
        assert harness.transport.terminal_events() == []
        assert (
            harness.provisioner.closed is True
        )  # the pool must not leak on this path either.

    asyncio.run(scenario())


def test_scenarios_channel_uses_bearer_auth_never_api_key() -> None:
    # outbound-channels.md calls out bearer + X-Harness-Fence by name for pre-allocation --
    # never `X-Api-Key`.
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        scenarios_calls = [
            call for call in harness.transport.calls if "/scenarios/" in call["url"]
        ]
        assert scenarios_calls, "expected at least one call against endpoints.scenarios"
        for call in scenarios_calls:
            assert call["headers"].get("Authorization", "").startswith("Bearer ")
            assert "X-Api-Key" not in call["headers"]
            assert "X-Harness-Fence" in call["headers"]

    asyncio.run(scenario())


def test_process_world_factory_raises_when_no_postgres_endpoint() -> None:
    # `ProcessWorldFactory`/`_find_postgres_endpoint` had zero coverage -- only the pure
    # `row_counts_for_capability` helper was unit-tested.
    async def scenario() -> None:
        tmp = Path(tempfile.mkdtemp(prefix="p10-wf-endpoint-"))
        factory = he.ProcessWorldFactory(tmp)
        runtime = EnvironmentRuntime(
            runtime_id="digest:w0",
            world_index=0,
            bundle_digest="digest",
            state=RuntimeState.READY,
            endpoints={},
        )
        try:
            await factory.create(runtime, rng=random.Random(0))
        except he.WorldFactoryError:
            pass
        else:
            raise AssertionError(
                "expected WorldFactoryError for a runtime with no postgres endpoint"
            )

    asyncio.run(scenario())


def test_process_world_factory_raises_when_build_json_has_no_matching_store() -> None:
    async def scenario() -> None:
        tmp = Path(tempfile.mkdtemp(prefix="p10-wf-store-"))
        (tmp / "artifacts").mkdir(parents=True, exist_ok=True)
        (tmp / "artifacts" / "build.json").write_text(
            json.dumps({"stores": [{"capability": "other", "row_counts": {}}]}),
            encoding="utf-8",
        )
        factory = he.ProcessWorldFactory(tmp)
        endpoint = RuntimeEndpoint(
            capability="database",
            protocol="postgres",
            address="postgresql://u:p@localhost/db",
        )
        runtime = EnvironmentRuntime(
            runtime_id="digest:w0",
            world_index=0,
            bundle_digest="digest",
            state=RuntimeState.READY,
            endpoints={"database": endpoint},
        )
        try:
            await factory.create(runtime, rng=random.Random(0))
        except he.WorldFactoryError:
            pass
        else:
            raise AssertionError(
                "expected WorldFactoryError for a build.json with no matching store"
            )

    asyncio.run(scenario())


def test_build_json_two_stores_emit_two_baseline_frozen_events() -> None:
    # Each store in build.json's stores list gets its own baseline_frozen event, not just the first.
    async def scenario() -> None:
        build_output = {
            "stores": [
                {
                    "capability": "database",
                    "baseline_reference": "ref-database",
                    "inputs_digest": "digest-database",
                },
                {
                    "capability": "cache",
                    "baseline_reference": "ref-cache",
                    "inputs_digest": "digest-cache",
                },
            ],
        }
        harness = _build_harness(scenarios=[], instances=1, build_output=build_output)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        baseline_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "baseline_frozen"
        ]
        assert len(baseline_events) == 2
        refs = {event["payload"]["baseline_ref"] for event in baseline_events}
        assert refs == {"ref-database", "ref-cache"}

    asyncio.run(scenario())


def test_build_json_degrade_payload_matches_the_recorded_values() -> None:
    # `parallelism_degraded`'s payload must mirror build.json's own requested/effective/reason values exactly.
    async def scenario() -> None:
        build_output = {
            "requested_parallelism": 2,
            "effective_parallelism": 1,
            "degrade_reason": "conformance_gate_failed",
        }
        harness = _build_harness(scenarios=[], instances=1, build_output=build_output)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        degrade_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "parallelism_degraded"
        ]
        assert len(degrade_events) == 1
        payload = degrade_events[0]["payload"]
        assert payload == {
            "requested": 2,
            "effective": 1,
            "reason": "conformance_gate_failed",
        }

    asyncio.run(scenario())


def test_build_json_fixed_port_at_w1_does_not_crash() -> None:
    # `requested == effective == 1` with
    # `degrade_reason: fixed_port` is not representable as a `parallelism_degraded` event
    # (`1 <= effective < requested` fails); this must degrade to a `log`, never crash the run.
    async def scenario() -> None:
        build_output = {
            "requested_parallelism": 1,
            "effective_parallelism": 1,
            "degrade_reason": "fixed_port",
        }
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(
            scenarios=scenarios, instances=1, build_output=build_output
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert (
            harness.provisioner.closed is True
        )  # the pool must not be orphaned by a crash.
        degrade_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "parallelism_degraded"
        ]
        assert (
            degrade_events == []
        )  # not representable -- a log event carries it instead.
        log_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "log"
        ]
        assert any(
            "fixed_port" in record["payload"]["message"] for record in log_events
        )
        # a substring shared with the pydantic error text the blanket `except Exception`
        # would ALSO produce if the `effective < requested` guard were reverted -- this is the one
        # phrase that only the guard's own `else` branch ever writes, so it is what actually tells
        # the guard apart from the catch-all swallowing a ValidationError.
        assert any(
            "no parallelism_degraded event is representable"
            in record["payload"]["message"]
            for record in log_events
        )
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "completed"

    asyncio.run(scenario())


# --- C4 v1.3 §2 forward degrade transport: build.json `degrade_events` ledger -> events -------
# The pure ledger->(effective, reason) mapper enforces the two guest-side invariants
# (§2/§8: effective strictly decreasing, <=1 entry per reason) plus the `1 <= effective <
# requested` bound and the "reason must be a DegradeReason member" rule (D28), before any emit.


def test_degrade_events_to_emit_maps_each_entry_to_effective_and_reason() -> None:
    assert he.degrade_events_to_emit(
        [
            {"reason": "resource_limited", "from_w": 4, "to_w": 2},
            {"reason": "world_start_failed", "from_w": 2, "to_w": 1},
        ],
        requested=4,
    ) == [(2, "resource_limited"), (1, "world_start_failed")]


def _degrade_ledger_is_rejected(degrade_events: list, *, requested: int) -> None:
    """The file drives `test_*` directly (no pytest runner), so expected-exception cases use
    the try/except/else idiom rather than `pytest.raises`."""
    try:
        he.degrade_events_to_emit(degrade_events, requested=requested)
    except ValueError:
        return
    raise AssertionError(
        f"expected ValueError for degrade_events={degrade_events!r} requested={requested}"
    )


def test_degrade_events_to_emit_requires_effective_strictly_decreasing() -> None:
    _degrade_ledger_is_rejected(
        [
            {"reason": "resource_limited", "from_w": 4, "to_w": 2},
            {"reason": "world_start_failed", "from_w": 2, "to_w": 2},
        ],
        requested=4,
    )


def test_degrade_events_to_emit_requires_at_most_one_event_per_reason() -> None:
    _degrade_ledger_is_rejected(
        [
            {"reason": "resource_limited", "from_w": 4, "to_w": 3},
            {"reason": "resource_limited", "from_w": 3, "to_w": 2},
        ],
        requested=4,
    )


def test_degrade_events_to_emit_rejects_effective_zero() -> None:
    # W'=0 is unrepresentable (`1 <= effective`, C4 §2); world 0 failing at the first
    # provision call is a JOB FAILURE, never a degrade event.
    _degrade_ledger_is_rejected(
        [{"reason": "world_start_failed", "from_w": 2, "to_w": 0}], requested=2
    )


def test_degrade_events_to_emit_rejects_effective_not_below_requested() -> None:
    _degrade_ledger_is_rejected(
        [{"reason": "resource_limited", "from_w": 4, "to_w": 4}], requested=4
    )


def test_degrade_events_to_emit_rejects_a_non_degrade_reason() -> None:
    # D28: `port_not_consumable` (or any non-`DegradeReason` string) must never be
    # mis-routed into the degrade channel -- the mapper rejects it before any emit.
    _degrade_ledger_is_rejected(
        [{"reason": "port_not_consumable", "from_w": 4, "to_w": 1}], requested=4
    )


def test_build_json_degrade_events_list_emits_one_event_per_entry_in_causal_order() -> (
    None
):
    # C4 §2: the emitter turns each `degrade_events` entry into ONE parallelism_degraded
    # event, in list order; `requested` is the ATTEMPT CONSTANT (never `from_w`), `effective`
    # is the entry's `to_w`, `reason` is the entry's reason.
    async def scenario() -> None:
        build_output = {
            "requested_parallelism": 4,
            "effective_parallelism": 1,
            "degrade_reason": "world_start_failed",
            "degrade_events": [
                {"reason": "resource_limited", "from_w": 4, "to_w": 2},
                {"reason": "world_start_failed", "from_w": 2, "to_w": 1},
            ],
        }
        harness = _build_harness(scenarios=[], instances=1, build_output=build_output)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        degrade_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "parallelism_degraded"
        ]
        assert [event["payload"] for event in degrade_events] == [
            {"requested": 4, "effective": 2, "reason": "resource_limited"},
            {"requested": 4, "effective": 1, "reason": "world_start_failed"},
        ]
        # invariants ON THE EMITTED STREAM (§8 guest MUSTs): effective strictly decreasing,
        # at most one event per reason.
        effectives = [event["payload"]["effective"] for event in degrade_events]
        assert effectives == [2, 1]
        assert all(a > b for a, b in zip(effectives, effectives[1:]))
        reasons = [event["payload"]["reason"] for event in degrade_events]
        assert len(reasons) == len(set(reasons))

    asyncio.run(scenario())


def test_build_json_missing_degrade_events_list_falls_back_to_legacy_scalars() -> None:
    # C4 §2 missing-list fallback: an older guest (Track B behind Track C') writes only the
    # legacy scalar fields. The emitter MUST fall back to them and still emit today's
    # fixed_port/conformance_gate_failed event under the `1 <= effective < requested` guard --
    # never nothing.
    async def scenario() -> None:
        build_output = {
            "requested_parallelism": 3,
            "effective_parallelism": 1,
            "degrade_reason": "fixed_port",
        }
        harness = _build_harness(scenarios=[], instances=1, build_output=build_output)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        degrade_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "parallelism_degraded"
        ]
        assert len(degrade_events) == 1
        assert degrade_events[0]["payload"] == {
            "requested": 3,
            "effective": 1,
            "reason": "fixed_port",
        }

    asyncio.run(scenario())


def test_build_json_empty_degrade_events_list_uses_the_legacy_fallback() -> None:
    # An EMPTY list is the no-forward-degrade snapshot: fall back to the legacy scalars
    # exactly as a missing list does (never silence when the scalars record a degrade).
    async def scenario() -> None:
        build_output = {
            "requested_parallelism": 2,
            "effective_parallelism": 1,
            "degrade_reason": "conformance_gate_failed",
            "degrade_events": [],
        }
        harness = _build_harness(scenarios=[], instances=1, build_output=build_output)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        degrade_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "parallelism_degraded"
        ]
        assert len(degrade_events) == 1
        assert degrade_events[0]["payload"] == {
            "requested": 2,
            "effective": 1,
            "reason": "conformance_gate_failed",
        }

    asyncio.run(scenario())


def test_build_json_port_not_consumable_in_ledger_is_not_emitted_as_a_degrade() -> None:
    # D28 / §2 terminal block: `port_not_consumable` must never reach build.json's
    # degrade_events (B-prov raises it as a TERMINAL job failure, out-of-band). If a
    # malformed ledger carries it anyway, the emitter routes it to a `log` and emits NO
    # parallelism_degraded event -- it is never swallowed silently nor mis-routed into the
    # degrade channel, and the run does not crash.
    async def scenario() -> None:
        build_output = {
            "requested_parallelism": 4,
            "effective_parallelism": 1,
            "degrade_reason": "world_start_failed",
            "degrade_events": [
                {"reason": "port_not_consumable", "from_w": 4, "to_w": 1},
            ],
        }
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(
            scenarios=scenarios, instances=1, build_output=build_output
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert harness.provisioner.closed is True  # no crash, pool not orphaned.
        degrade_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "parallelism_degraded"
        ]
        assert degrade_events == []
        log_events = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "log"
        ]
        assert any(
            "port_not_consumable" in record["payload"]["message"]
            for record in log_events
        )

    asyncio.run(scenario())


def test_bprov_written_ledger_round_trips_through_the_cprime_emitter() -> None:
    # Cross-track seam (B-prov WRITER -> C′ READER): drive the actual writer
    # (`ProcessRuntimeProvider._append_degrade` + `BuildOutput.to_json`) and feed the produced
    # `degrade_events` dict list straight into the C′ mapper. This proves the two tracks agree on
    # the REAL serialized shape (key `degrade_events`, fields `{reason, from_w, to_w}`), not a
    # hand-built stand-in. `_append_degrade`'s dedup (a repeat reason lowers `to_w` in place,
    # never a second entry) is exercised here too.
    provider = ProcessRuntimeProvider()
    provider._append_degrade("resource_limited", 4, 3)
    provider._append_degrade("world_start_failed", 3, 2)
    provider._append_degrade(
        "world_start_failed", 3, 1
    )  # dedup: lowers this entry's to_w to 1.

    build_output = BuildOutput(
        bundle_digest="digest",
        stores=[],
        requested_parallelism=4,
        effective_parallelism=1,
        degrade_events=list(provider._degrade_ledger),
    )
    serialized = build_output.to_json()

    # The writer emits exactly the `{reason, from_w, to_w}` shape under key `degrade_events`, one
    # entry per reason in causal order (the repeat `world_start_failed` updated in place, not
    # appended twice).
    assert list(serialized.keys()).count("degrade_events") == 1
    assert serialized["degrade_events"] == [
        {"reason": "resource_limited", "from_w": 4, "to_w": 3},
        {"reason": "world_start_failed", "from_w": 3, "to_w": 1},
    ]

    # The C′ reader consumes that verbatim: each entry -> one (effective=to_w, reason) pair.
    assert he.degrade_events_to_emit(
        serialized["degrade_events"], requested=serialized["requested_parallelism"]
    ) == [(3, "resource_limited"), (1, "world_start_failed")]


def test_bprov_reason_vocabulary_is_lockstep_with_the_cprime_enum() -> None:
    # Seam 3: every reason string B-prov's writer appends is a member of C′'s FIVE-member
    # DegradeReason enum, and `port_not_consumable` is NEVER among them (D28: terminal, not a
    # degrade). Drive the writer with each degrade reason it uses in process_runtime and assert
    # the produced reason set equals the closed enum vocabulary.
    writer_reasons = {
        "resource_limited",
        "literal_local_endpoint",
        "fixed_port",
        "world_start_failed",
        "conformance_gate_failed",
    }
    enum_values = {member.value for member in ob.DegradeReason}
    assert writer_reasons == enum_values
    assert "port_not_consumable" not in enum_values
    assert "port_not_consumable" not in he._DEGRADE_REASON_VALUES

    # The reasons actually round-trip through the reader as members (no non-member leaks). Each is
    # emitted in its own single-entry ledger so the strictly-decreasing check never gates them.
    for reason in writer_reasons:
        provider = ProcessRuntimeProvider()
        provider._append_degrade(reason, 4, 1)
        pairs = he.degrade_events_to_emit(list(provider._degrade_ledger), requested=4)
        assert pairs == [(1, reason)]


def test_e2e_two_scenarios_one_pass_one_fail_reaches_completed_and_exits_0() -> None:
    async def scenario() -> None:
        scenarios = [
            FakeScenario("passing", "platform-passing", [FakeSubGoal("holds", True)]),
            FakeScenario("failing", "platform-failing", [FakeSubGoal("holds", False)]),
        ]
        harness = _build_harness(scenarios=scenarios, instances=1)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        payload = terminals[0]["payload"]
        assert payload["stage"] == "completed"
        assert payload["reason"] is None
        assert payload["failure"] is None
        assert payload["scenario_counts"] == {
            "passed": 1,
            "failed": 1,
            "errored": 0,
            "skipped": 0,
        }

        statuses = {
            key[1]: body["status"] for key, body in harness.transport.receipts.items()
        }
        assert statuses == {"passing": "passed", "failing": "failed"}

        # both receipts reference an already-uploaded, already-acked transcript artifact.
        for key, body in harness.transport.receipts.items():
            del key
            transcript = body["call"]["transcript_artifact"]
            assert transcript is not None
            assert transcript.split(":", 1)[1] in harness.transport.artifacts

        assert len(harness.transport.manifests) >= 1
        assert harness.transport.manifests[-1]["complete"] is True
        kinds = {entry["kind"] for entry in harness.transport.manifests[-1]["entries"]}
        assert {"build", "result", "log", "transcript"} <= kinds

        assert harness.provisioner.provision_calls >= 1
        assert harness.provisioner.closed is True

        # Scenario pre-allocation (item 3) actually ran against endpoints.scenarios -- p13: a
        # single url, discriminated by the body's `operation` field (never a `/provision/`/
        # `/begin/` url suffix, which 404s against the real platform router).
        assert any(
            body.get("operation") == "provision"
            for _, body in harness.transport.scenarios_calls
        )
        assert any(
            body.get("operation") == "begin"
            for _, body in harness.transport.scenarios_calls
        )

    asyncio.run(scenario())


def test_certification_chat_two_scenarios_emit_bound_transcripts_and_provenance() -> (
    None
):
    async def scenario() -> None:
        certification = {
            "campaign_id": "campaign-1",
            "case_key": "chat-case",
            "suite_digest": "a" * 64,
        }
        job = _job(connector="retell_chat").model_copy(
            update={"metadata": {"certification": certification}}
        )
        scenarios = [
            FakeScenario(
                f"chat-{index}",
                f"platform-chat-{index}",
                [FakeSubGoal("holds", True)],
            )
            for index in range(2)
        ]
        harness = _build_harness(scenarios=scenarios, instances=1, job=job)

        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        terminal = harness.transport.terminal_events()[0]
        assert terminal["payload"]["certification"] == certification
        for expected in scenarios:
            receipt = harness.transport.receipts[("job-1", expected.scenario_key)]
            transcript = receipt["call"]["transcript_artifact"]
            assert receipt["status"] == "passed"
            assert transcript is not None
            assert transcript.removeprefix("sha256:") in harness.transport.artifacts
            assert receipt["call"]["recording_artifacts"] == []

    asyncio.run(scenario())


def test_certification_voice_two_scenarios_emit_transcripts_and_recordings() -> None:
    async def scenario() -> None:
        certification = {
            "campaign_id": "campaign-1",
            "case_key": "voice-case",
            "suite_digest": "b" * 64,
        }

        class RecordingCallRunner(FakeCallRunner):
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> CallOutcome:
                outcome = await super().run(scenario, runtime)
                recording = await self._adapter.upload_artifact(
                    b"voice-recording",
                    kind=ob.ArtifactKind.RECORDING_COMBINED,
                    scenario_key=scenario.scenario_key,
                )
                return replace(
                    outcome, recording_artifacts=(recording,) if recording else ()
                )

        job = _job(
            connector="vapi",
            artifacts=HarnessArtifactPolicy(level=ArtifactLevel.FULL),
        ).model_copy(update={"metadata": {"certification": certification}})
        scenarios = [
            FakeScenario(
                f"voice-{index}",
                f"platform-voice-{index}",
                [FakeSubGoal("holds", True)],
            )
            for index in range(2)
        ]
        harness = _build_harness(scenarios=scenarios, instances=1, job=job)
        harness.deps.build_call_runner = lambda adapter, context: RecordingCallRunner(
            adapter
        )

        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        terminal = harness.transport.terminal_events()[0]
        assert terminal["payload"]["certification"] == certification
        for expected in scenarios:
            receipt = harness.transport.receipts[("job-1", expected.scenario_key)]
            transcript = receipt["call"]["transcript_artifact"]
            recordings = receipt["call"]["recording_artifacts"]
            assert receipt["status"] == "passed"
            assert transcript is not None
            assert transcript.removeprefix("sha256:") in harness.transport.artifacts
            assert len(recordings) == 1
            assert recordings[0].removeprefix("sha256:") in harness.transport.artifacts

    asyncio.run(scenario())


# =================================================================================================
# Additional tests closing mutation-honesty gaps -- cases where mutating the guarded code paths
# would have passed the suite unnoticed.
# =================================================================================================


def test_pool_close_backstop_runs_even_when_scenario_source_raises_untyped() -> None:
    # deleting the top-level `finally: pool.close()` backstop passed 29/29 -- every prior
    # test's exception path had an explicit close ahead of it. `MemoryError` matches none of
    # `run_job`'s typed handlers around `scenario_source.build()`, so it propagates straight past
    # the `finally` with no explicit close anywhere on this path -- only the backstop can close it.
    async def scenario() -> None:
        class ExplodingScenarioSource:
            async def build(
                self, job, bundle, scenarios_client, *, pool, world_factory, bundle_dir
            ):
                del job, bundle, scenarios_client, pool, world_factory, bundle_dir
                raise MemoryError("boom")

        harness = _build_harness(scenarios=[], instances=1)
        harness.deps.scenario_source = ExplodingScenarioSource()
        raised = False
        try:
            await he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )
        except MemoryError:
            raised = True
        assert raised, "expected the untyped exception to propagate past run_job"
        assert (
            harness.provisioner.closed is True
        )  # only the finally backstop could have done this

    asyncio.run(scenario())


def test_process_runtime_error_uses_the_carried_domain_over_the_fallback_map() -> None:
    # v1.15 §2f: the producer resolves and carries `domain` at the raise site -- `spawn_failed`'s
    # managed/source split is no longer re-derived from a manifest lookup here (mutation: force
    # `_process_runtime_error_domain` back to ignoring `exc.domain` and this test catches it, since
    # the SAME code with two different carried domains would then collapse to one fallback value).
    async def run_case(
        code: str, domain: FailureDomain | None, expected_domain: str
    ) -> None:
        class RaisingProvisioner(FakeProvisioner):
            async def provision(
                self,
                bundle: Any,
                *,
                source: Path,
                bundle_dir: Path,
                work_directory: Path,
                contract: Any | None = None,
                instances: int = 1,
            ) -> list[EnvironmentRuntime]:
                del bundle, source, bundle_dir, work_directory, contract, instances
                raise ProcessRuntimeError(
                    "build", code, "synthetic failure", domain=domain
                )

        harness = _build_harness(scenarios=[], instances=1)
        harness.deps.build_provider = lambda _capabilities, _transport: (
            RaisingProvisioner(instances=1)
        )
        result = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert result == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        failure = terminals[0]["payload"]["failure"]
        assert failure["domain"] == expected_domain
        assert failure["stage"] == "building_environment"

    # The same code, two different CARRIED domains -- proves the domain is read off the
    # exception, not re-derived from `code`/`process` (the map alone could never distinguish
    # these two cases, since both are `spawn_failed`).
    asyncio.run(
        run_case("spawn_failed", FailureDomain.AGENT, "agent")
    )  # source, carried
    asyncio.run(
        run_case("spawn_failed", FailureDomain.INFRASTRUCTURE, "infrastructure")
    )  # managed, carried
    # No carried domain (as a raise site outside this module's control might produce) -- the
    # closed map is consulted as a fallback only.
    asyncio.run(run_case("build_failed", None, "agent"))
    asyncio.run(run_case("seed_failed", None, "environment"))


def test_run_job_arms_dispatch_ack_on_the_guest_process_env() -> None:
    # FINDING 1 (D32 / C3 §4.5): the engine's dispatch-ack gate runs IN THIS guest main process
    # (`hosted_entrypoint` -> `call_runner` -> `engines/livekit.py`) and reads
    # `FI_HOSTED_DISPATCH_ACK` from `os.environ`. `run_job` (the guest main body) must arm it on the
    # process env before any scenario/engine runs -- otherwise the ladder is dormant on the hosted
    # path (the seam bug this test guards: the flag used to be authored onto the WRONG process, the
    # spawned agent-under-test child, which never runs the engine). The gate's own read of this same
    # key is proved in `test_livekit_dispatch_ack.py`.
    async def scenario() -> None:
        harness = _build_harness(scenarios=[], instances=1)
        result = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert result == he.EXIT_OK
        assert os.environ["FI_HOSTED_DISPATCH_ACK"] == "1"

    had = "FI_HOSTED_DISPATCH_ACK" in os.environ
    prev = os.environ.get("FI_HOSTED_DISPATCH_ACK")
    os.environ.pop("FI_HOSTED_DISPATCH_ACK", None)
    try:
        asyncio.run(scenario())
    finally:
        if had:
            os.environ["FI_HOSTED_DISPATCH_ACK"] = prev  # type: ignore[assignment]
        else:
            os.environ.pop("FI_HOSTED_DISPATCH_ACK", None)


def test_port_not_consumable_crosses_the_terminal_seam_with_its_code_preserved() -> (
    None
):
    # FINDING 2 (D28): B-prov raises `ProcessRuntimeError(code="port_not_consumable", domain=AGENT)`
    # as the actionable terminal. `_section_2f_code` clamps any code absent from `SECTION_2F_DOMAIN`
    # to `spawn_failed`, so unless `port_not_consumable` is in that table the actionable terminal
    # code is lost. This drives the code through the real entrypoint terminal seam and asserts it
    # ships intact (NOT relabeled `spawn_failed`), carrying its AGENT domain.
    async def scenario() -> None:
        class RaisingProvisioner(FakeProvisioner):
            async def provision(
                self,
                bundle: Any,
                *,
                source: Path,
                bundle_dir: Path,
                work_directory: Path,
                contract: Any | None = None,
                instances: int = 1,
            ) -> list[EnvironmentRuntime]:
                del bundle, source, bundle_dir, work_directory, contract, instances
                raise ProcessRuntimeError(
                    "provision",
                    "port_not_consumable",
                    "the agent did not honor its assigned port",
                    domain=FailureDomain.AGENT,
                )

        harness = _build_harness(scenarios=[], instances=1)
        harness.deps.build_provider = lambda _capabilities, _transport: (
            RaisingProvisioner(instances=1)
        )
        result = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert result == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        failure = terminals[0]["payload"]["failure"]
        assert failure["code"] == "port_not_consumable"
        assert failure["code"] != "spawn_failed"
        assert failure["domain"] == "agent"
        assert failure["stage"] == "building_environment"

    asyncio.run(scenario())


def test_scenario_entry_missing_scenario_key_fails_cleanly_never_an_attributeerror() -> (
    None
):
    # karthik-integration-changes.md K1: the Scenario Generation Contract's own model may not
    # carry `scenario_key` yet, and `hosted_scheduler.py` reads `scenario.scenario_key` with plain
    # attribute access -- an entry that lacks the field entirely used to raise AttributeError deep
    # in the scheduler (no terminal event, a crash exit code) instead of failing the job cleanly.
    class ScenarioMissingKey:
        scenario_id = "id-x"
        sub_goals: list[Any] = []

        def setup(self, world: Any) -> object:
            del world
            return None

        def ready(self, world: Any) -> object:
            del world
            return None

    class RawScenarioSource:
        """Returns entries verbatim -- unlike `FakeScenarioSource`, never reads `.scenario_key`
        itself before handing them back, so the entrypoint's own validation is what is under
        test, not this fixture crashing first."""

        def __init__(self, scenarios: list[Any]) -> None:
            self._scenarios = scenarios

        async def build(
            self,
            job: Any,
            bundle: Any,
            scenarios_client: he.ScenariosClient,
            *,
            pool: Any,
            world_factory: Any,
            bundle_dir: Path,
        ) -> list[Any]:
            del job, bundle, scenarios_client, pool, world_factory, bundle_dir
            return self._scenarios

    async def scenario() -> None:
        harness = _build_harness(scenarios=[], instances=1)
        harness.deps.scenario_source = RawScenarioSource([ScenarioMissingKey()])
        result = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert result == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        failure = terminals[0]["payload"]["failure"]
        assert failure["stage"] == "validating_scenarios"
        assert failure["domain"] == "environment"
        assert "scenario_key" in failure["message"]

    asyncio.run(scenario())


def test_finish_emits_the_terminal_before_closing_the_pool() -> None:
    # moving `_bounded_close()` before `emit_terminal()` inside `_finish` passed 29/29 --
    # nothing recorded the RELATIVE order of the two. This records both against one shared timeline.
    async def scenario() -> None:
        order: list[str] = []
        tmp = Path(tempfile.mkdtemp(prefix="p10-order-"))
        work = tmp / "work"
        source = work / "source"
        output = work / "artifacts"
        bundle_dir = work / he.DEFAULT_BUNDLE_DIR_NAME
        source.mkdir(parents=True, exist_ok=True)
        _write_bundle(bundle_dir)
        job_path = tmp / "job.json"
        _write_job(job_path, _job(parallelism=1))
        capabilities = _capabilities()

        class OrderTrackingTransport(FakeTransport):
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: bytes | Any | None = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                response = super().request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    data=data,
                    timeout=timeout,
                )
                if (
                    "/events/" in url
                    and method == "POST"
                    and isinstance(data, (bytes, bytearray))
                    and b'"type":"terminal"' in bytes(data)
                ):
                    order.append("terminal_delivered")
                return response

        class OrderTrackingProvisioner(FakeProvisioner):
            async def close(self, *, work_directory: Path) -> None:
                await super().close(work_directory=work_directory)
                order.append("pool_closed")

        transport = OrderTrackingTransport()
        provisioner = OrderTrackingProvisioner(instances=1)
        deps = he.HostedEntrypointDeps(
            load_capabilities=lambda: capabilities,
            bundle_source=he.DefaultBundleSource(),
            scenario_source=FakeScenarioSource([]),
            build_transport=lambda: transport,
            build_provider=lambda _capabilities, _transport: provisioner,
            build_world_factory=lambda work_directory, bundle_dir, **_kwargs: (
                FakeWorldFactory()
            ),
            cancel_path=tmp / "cancel.json",
            secrets_path=tmp / "secrets.json",
            install_sigterm_handler=lambda cancel_state: lambda: None,
            flush_window_seconds=5.0,
        )
        code = await he.run_job(job_path, source, output, deps=deps)
        assert code == he.EXIT_OK
        assert order == ["terminal_delivered", "pool_closed"]

    asyncio.run(scenario())


def test_redaction_end_to_end_secret_never_crosses_any_channel() -> None:
    # dropping the `extra_secret_values` threading (event_builder AND build_result_receipt),
    # or the two pre-existing `redact_outbound_text` calls (world_unhealthy.cause,
    # receipt.failure.message), all passed 29/29 -- nothing pinned redaction on the wire. Drives the
    # secret through a log message, world_unhealthy, a terminal failure, and a receipt failure --
    # the free-text fields the contract names -- and reads what actually reached the transport.
    async def scenario() -> None:
        secret = "sk-live-eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        capabilities = _capabilities()
        transport = FakeTransport()
        channel_state = ob.ChannelState()
        retry_policy = ob.RetryPolicy()
        tmp = Path(tempfile.mkdtemp(prefix="p10-redact-"))
        events_spool = ob.OutboundSpool(tmp / "spool", "events", sequenced=True)
        events_client = ob.EventsClient(
            capabilities,
            events_spool,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        results_client = ob.ResultsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        artifacts_client = ob.ArtifactsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        adapter = he.OutboundAdapter(
            capabilities,
            events_spool=events_spool,
            events_client=events_client,
            results_client=results_client,
            artifacts_client=artifacts_client,
            channel_state=channel_state,
            extra_secret_values=(secret,),
        )

        await adapter.log(level="error", message=f"boom: {secret}")
        await adapter.world_unhealthy(world_index=0, cause=f"probe failed: {secret}")
        await adapter.receipt(
            ResultReceipt(
                scenario_key="s1",
                scenario_id="platform-s1",
                scenario_attempt=1,
                world_index=0,
                status="errored",
                sub_goals=(),
                evaluations=(),
                call=None,
                failure=ReceiptFailure(
                    domain="agent",
                    stage="running",
                    code="call_failed",
                    message=f"failed calling out with {secret}",
                ),
            )
        )
        await adapter.emit_terminal(
            stage=HarnessStage.FAILED,
            failure={
                "domain": "infrastructure",
                "stage": "building_environment",
                "code": "provision_failed",
                "message": f"connection failed: {secret}",
            },
        )
        await adapter.drain(complete=True)

        for record in transport.event_records:
            assert secret not in json.dumps(record)
        for body in transport.receipts.values():
            assert secret not in json.dumps(body)

        log_events = [r for r in transport.event_records if r.get("type") == "log"]
        assert any("***" in r["payload"]["message"] for r in log_events)
        world_unhealthy_events = [
            r for r in transport.event_records if r.get("type") == "world_unhealthy"
        ]
        assert any("***" in r["payload"]["cause"] for r in world_unhealthy_events)
        terminal = transport.terminal_events()[0]
        assert "***" in terminal["payload"]["failure"]["message"]
        receipt_body = transport.receipts[("job-1", "s1")]
        assert "***" in receipt_body["failure"]["message"]

    asyncio.run(scenario())


def test_terminal_event_echoes_the_jobs_certification_metadata() -> None:
    # Campaign provenance passthrough: `run_job` wires `job.metadata.certification`
    # into the adapter after job.json parses; the terminal event must return it
    # verbatim so the platform can bind the terminal attempt to the campaign/case.
    async def scenario() -> None:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        adapter.set_certification_metadata(
            {
                "campaign_id": "cmp-123",
                "case_key": "cert-case",
                "suite_digest": "a" * 64,
            }
        )
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)
        await adapter.drain(complete=True)
        terminal = transport.terminal_events()[0]
        assert terminal["payload"]["certification"] == {
            "campaign_id": "cmp-123",
            "case_key": "cert-case",
            "suite_digest": "a" * 64,
        }

    asyncio.run(scenario())


def test_terminal_event_omits_certification_on_ordinary_runs() -> None:
    # Ordinary (non-certification) jobs carry no `metadata.certification` — the
    # key must be absent entirely, keeping their terminal payload byte-identical
    # to before the echo existed.
    async def scenario() -> None:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        await adapter.emit_terminal(stage=HarnessStage.COMPLETED)
        await adapter.drain(complete=True)
        terminal = transport.terminal_events()[0]
        assert "certification" not in terminal["payload"]

    asyncio.run(scenario())


def test_drain_loops_past_a_backlog_larger_than_one_batch_and_still_delivers_the_terminal() -> (
    None
):
    # A backlog bigger
    # than one `EVENTS_MAX_BATCH` (100) previously stranded the terminal event, the highest
    # sequence, while still exiting 0. A call runner that logs 260 chatter events before returning
    # reproduces the same shape end to end.
    async def scenario() -> None:
        class ChattyCallRunner:
            def __init__(self, adapter: he.OutboundAdapter, *, log_count: int) -> None:
                self._adapter = adapter
                self._log_count = log_count

            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> CallOutcome:
                del runtime
                for i in range(self._log_count):
                    await self._adapter.log(level="info", message=f"chatter {i}")
                now = _rfc3339(datetime.now(timezone.utc))
                return CallOutcome(
                    calls=(
                        Call(
                            name="tool",
                            arguments={},
                            result="ok",
                            ok=True,
                            error="",
                            refused=False,
                            at=0.0,
                        ),
                    ),
                    turns=1,
                    started_at=now,
                    ended_at=now,
                    duration_ms=10,
                    transcript_artifact=None,
                    recording_artifacts=(),
                )

        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        harness.deps.build_call_runner = lambda adapter, context: ChattyCallRunner(
            adapter, log_count=260
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1  # must not be stranded behind the backlog

        chatter_logs = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "log"
            and "chatter" in record["payload"].get("message", "")
        ]
        assert (
            len(chatter_logs) == 260
        )  # the WHOLE backlog drained, not just the first batch

    asyncio.run(scenario())


def test_call_aborted_with_no_ended_at_still_produces_a_receipt() -> None:
    # `CallAborted.partial.ended_at` is legitimately `None` (the
    # call started but never finished). Before the fix, `build_result_receipt` raised inside
    # `OutboundAdapter.receipt()` (outbound.CallSummary.ended_at is a required str), swallowed by
    # `HostedScheduler._emit`'s blanket `except Exception` -- the scenario reached the wire with NO
    # receipt at all despite `terminal.scenario_counts` claiming one `errored`.
    async def scenario() -> None:
        class AbortingCallRunner:
            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> CallOutcome:
                del runtime
                now = _rfc3339(datetime.now(timezone.utc))
                raise CallAborted(
                    "ran out of time before the call finished",
                    partial=CallOutcome(
                        calls=(),
                        turns=1,
                        started_at=now,
                        ended_at=None,
                        duration_ms=10,
                        transcript_artifact=None,
                        recording_artifacts=(),
                    ),
                )

        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        harness.deps.build_call_runner = lambda adapter, context: AbortingCallRunner()
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        statuses = {
            key[1]: body["status"] for key, body in harness.transport.receipts.items()
        }
        assert statuses.get("s1") == "errored"
        receipt_body = harness.transport.receipts[("job-1", "s1")]
        assert receipt_body["call"] is not None
        assert receipt_body["call"]["ended_at"] == receipt_body["call"]["started_at"]

        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["scenario_counts"]["errored"] == 1

    asyncio.run(scenario())


# =================================================================================================
# Additional tests: artifact-level admission coverage, terminal-delivery/receipt-rejection/
# message-capping edge cases, and mutation-survivor gaps around cancellation and the CANCELED manifest.
# =================================================================================================


def test_outbound_delivery_is_mirrored_for_control_plane_recovery_when_offline() -> (
    None
):
    from types import SimpleNamespace

    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        default_builder = harness.deps.build_call_runner

        class AlwaysDownArtifacts:
            def __init__(self, real: Any) -> None:
                self._real = real

            def upload(self, *_args: Any, **_kwargs: Any) -> Any:
                return SimpleNamespace(
                    error=ob.ChannelError(
                        ob.ChannelOutcome.CHANNEL_FAILED,
                        None,
                        "channel_failed",
                        "offline",
                    )
                )

            def push_manifest(self, *args: Any, **kwargs: Any) -> Any:
                return self._real.push_manifest(*args, **kwargs)

        def build_offline_runner(
            adapter: he.OutboundAdapter, context: he.CallRunnerContext
        ) -> Any:
            adapter._artifacts = AlwaysDownArtifacts(adapter._artifacts)
            adapter._upload_retry_backoff = ()
            return default_builder(adapter, context)

        harness.deps.build_call_runner = build_offline_runner

        await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )

        mirror = harness.work / he.EVENTS_SPOOL_DIR_NAME
        manifest = json.loads((mirror / "manifest.json").read_text(encoding="utf-8"))
        receipt_paths = list((mirror / "receipts").glob("*.json"))
        artifact_metadata = list((mirror / "artifacts").glob("*.json"))
        assert manifest["complete"] is True
        assert len(receipt_paths) == 1
        assert (
            json.loads(receipt_paths[0].read_text(encoding="utf-8"))["scenario_key"]
            == "s1"
        )
        assert {
            json.loads(path.read_text(encoding="utf-8"))["kind"]
            for path in artifact_metadata
        } >= {
            "build",
            "result",
            "log",
        }
        for metadata_path in artifact_metadata:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            assert (
                mirror / "artifacts" / f"{metadata['digest']}.bin"
            ).stat().st_size == metadata["size"]

    asyncio.run(scenario())


def test_outbound_delivery_removes_acked_artifact_mirrors_while_keeping_manifest_and_receipts() -> (
    None
):
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)

        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )

        assert code == he.EXIT_OK
        mirror = harness.work / he.EVENTS_SPOOL_DIR_NAME
        manifest = json.loads((mirror / "manifest.json").read_text(encoding="utf-8"))
        receipt_paths = list((mirror / "receipts").glob("*.json"))
        assert manifest["complete"] is True
        assert {entry["kind"] for entry in manifest["entries"]} >= {
            "build",
            "result",
            "log",
        }
        assert len(receipt_paths) == 1
        assert (
            json.loads(receipt_paths[0].read_text(encoding="utf-8"))["scenario_key"]
            == "s1"
        )
        artifacts_dir = mirror / "artifacts"
        assert list(artifacts_dir.glob("*.json")) == []
        assert list(artifacts_dir.glob("*.bin")) == []

    asyncio.run(scenario())


def test_metadata_only_artifact_level_refuses_transcript_upload_end_to_end() -> None:
    # `_ARTIFACT_LEVEL_FORBIDDEN_KINDS` had zero suite coverage -- emptying the table passed
    # every test. Drives a real `metadata-only` job through the default transcript-uploading call
    # runner and reads what actually reached the transport.
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(
            scenarios=scenarios,
            instances=1,
            artifacts=HarnessArtifactPolicy(level=ArtifactLevel.METADATA_ONLY),
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        # Metadata-only still carries mandatory terminal metadata, but no transcript bytes.
        kinds = {entry["kind"] for entry in harness.transport.manifests[-1]["entries"]}
        assert {"build", "result", "log"} <= kinds
        assert "transcript" not in kinds

        receipt_body = harness.transport.receipts[("job-1", "s1")]
        assert (
            receipt_body["status"] == "passed"
        )  # a refused upload must not error the scenario
        assert receipt_body["call"]["transcript_artifact"] is None

        log_events = [
            r for r in harness.transport.event_records if r.get("type") == "log"
        ]
        assert any(
            r["payload"]["level"] == "error"
            and "kind=transcript" in r["payload"]["message"]
            and "forbidden at level=metadata-only" in r["payload"]["message"]
            for r in log_events
        )

    asyncio.run(scenario())


def test_traces_artifact_level_refuses_recording_upload_end_to_end() -> None:
    # A second shape at a different level -- `traces` allows transcripts but forbids
    # recordings. A custom call runner uploads both so the table's per-kind behaviour is visible,
    # not just its per-level all-or-nothing behaviour.
    async def scenario() -> None:
        class RecordingCallRunner:
            def __init__(self, adapter: he.OutboundAdapter) -> None:
                self._adapter = adapter

            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> CallOutcome:
                del runtime
                transcript_id = await self._adapter.upload_artifact(
                    b"transcript-bytes",
                    kind=ob.ArtifactKind.TRANSCRIPT,
                    scenario_key=scenario.scenario_key,
                )
                recording_id = await self._adapter.upload_artifact(
                    b"recording-bytes",
                    kind=ob.ArtifactKind.RECORDING_COMBINED,
                    scenario_key=scenario.scenario_key,
                )
                now = _rfc3339(datetime.now(timezone.utc))
                return CallOutcome(
                    calls=(
                        Call(
                            name="tool",
                            arguments={},
                            result="ok",
                            ok=True,
                            error="",
                            refused=False,
                            at=0.0,
                        ),
                    ),
                    turns=1,
                    started_at=now,
                    ended_at=now,
                    duration_ms=10,
                    transcript_artifact=transcript_id,
                    recording_artifacts=(recording_id,) if recording_id else (),
                )

        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(
            scenarios=scenarios,
            instances=1,
            artifacts=HarnessArtifactPolicy(level=ArtifactLevel.TRACES),
        )
        harness.deps.build_call_runner = lambda adapter, context: RecordingCallRunner(
            adapter
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        receipt_body = harness.transport.receipts[("job-1", "s1")]
        assert receipt_body["status"] == "passed"
        assert (
            receipt_body["call"]["transcript_artifact"] is not None
        )  # traces allows transcripts
        assert (
            receipt_body["call"]["recording_artifacts"] == []
        )  # recordings refused at traces

        transcript_digest = receipt_body["call"]["transcript_artifact"].split(":", 1)[1]
        assert transcript_digest in harness.transport.artifacts
        kinds = {entry["kind"] for entry in harness.transport.manifests[-1]["entries"]}
        assert "recording_combined" not in kinds
        assert {"build", "result", "log", "transcript"} <= kinds

        log_events = [
            r for r in harness.transport.event_records if r.get("type") == "log"
        ]
        assert any(
            r["payload"]["level"] == "error"
            and "kind=recording_combined" in r["payload"]["message"]
            and "forbidden at level=traces" in r["payload"]["message"]
            for r in log_events
        )

    asyncio.run(scenario())


def test_secrets_unlink_failure_after_the_terminal_does_not_lose_the_terminal_event() -> (
    None
):
    # A non-writable secrets directory must not cost the terminal event -- the
    # unlink now runs AFTER `emit_terminal` and is wrapped, so an OSError there is logged, not
    # raised past `run_job`.
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        guard_dir = Path(tempfile.mkdtemp(prefix="p10-ro-"))
        secrets_path = guard_dir / "secrets.json"
        secrets_path.write_text('{"A": "x"}', encoding="utf-8")
        os.chmod(
            guard_dir, stat.S_IRUSR | stat.S_IXUSR
        )  # read-only directory -> unlink raises
        harness.deps.secrets_path = secrets_path
        try:
            code = await he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )
            assert code == he.EXIT_OK
            terminals = harness.transport.terminal_events()
            assert len(terminals) == 1
            assert terminals[0]["payload"]["stage"] == "completed"
        finally:
            os.chmod(guard_dir, stat.S_IRWXU)

    asyncio.run(scenario())


def test_events_channel_dying_on_the_final_drain_exits_terminal_undelivered() -> None:
    # The events channel dies specifically on the flush that carries the terminal
    # (sustained 5xx exhausts the retry budget) -- exit 0 would falsely claim a flush that never
    # happened. `terminal_undelivered` catches this via the spool watermark never reaching the
    # terminal's own sequence.
    async def scenario() -> None:
        class DyingOnTerminalTransport(FakeTransport):
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: bytes | Any | None = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                if (
                    method == "POST"
                    and "/events/" in url
                    and isinstance(data, (bytes, bytearray))
                    and b'"type":"terminal"' in bytes(data)
                ):
                    self.calls.append(
                        {"method": method, "url": url, "headers": dict(headers)}
                    )
                    return ob.TransportResponse(
                        500,
                        {"error": "server_error", "message": "boom", "retryable": True},
                        {},
                    )
                return super().request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    data=data,
                    timeout=timeout,
                )

        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        transport = DyingOnTerminalTransport()
        harness.deps.build_transport = lambda: transport
        harness.deps.retry_policy = lambda: ob.RetryPolicy(
            initial_backoff_seconds=0.0,
            max_backoff_seconds=0.0,
            max_attempts=3,
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_TERMINAL_UNDELIVERED
        assert transport.terminal_events() == []  # never actually reached the platform

    asyncio.run(scenario())


def test_platform_rejecting_the_terminal_event_exits_terminal_undelivered() -> None:
    # A different shape: the platform permanently rejects the terminal item itself (a per-item rejection
    # inside an otherwise-200 response), distinct from a dead channel.
    async def scenario() -> None:
        class RejectingTerminalTransport(FakeTransport):
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: bytes | Any | None = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                if (
                    method == "POST"
                    and "/events/" in url
                    and isinstance(data, (bytes, bytearray))
                ):
                    body = json.loads(bytes(data).decode("utf-8"))
                    events = body.get("events", [])
                    terminal = [e for e in events if e.get("type") == "terminal"]
                    if terminal:
                        self.calls.append(
                            {"method": method, "url": url, "headers": dict(headers)}
                        )
                        keep = [e for e in events if e.get("type") != "terminal"]
                        self.event_records.extend(keep)
                        rejected = [
                            {
                                "sequence": e["sequence"],
                                "code": "payload_invalid",
                                "message": "nope",
                            }
                            for e in terminal
                        ]
                        watermark = max((e["sequence"] for e in events), default=0)
                        return ob.TransportResponse(
                            200,
                            {"acked_through_sequence": watermark, "rejected": rejected},
                            {},
                        )
                return super().request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    data=data,
                    timeout=timeout,
                )

        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        transport = RejectingTerminalTransport()
        harness.deps.build_transport = lambda: transport
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_TERMINAL_UNDELIVERED
        assert (
            transport.terminal_events() == []
        )  # rejected, never landed as a delivered record

    asyncio.run(scenario())


def test_receipt_rejection_by_the_platform_is_logged() -> None:
    # `ResultsClient.push()` returns `ReceiptPushResult(error=...)` on a permanent rejection
    # rather than raising -- nothing inspected the return value before this fix, so the contract's
    # "guest logs, no retry" obligation for e.g. 409 receipt_conflict went unmet.
    async def scenario() -> None:
        class RejectingResultsTransport(FakeTransport):
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: bytes | Any | None = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                if method == "POST" and "/results/" in url and json_body is not None:
                    self.calls.append(
                        {"method": method, "url": url, "headers": dict(headers)}
                    )
                    return ob.TransportResponse(
                        409,
                        {
                            "error": "receipt_conflict",
                            "message": "digest mismatch",
                            "retryable": False,
                        },
                        {},
                    )
                return super().request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    data=data,
                    timeout=timeout,
                )

        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        transport = RejectingResultsTransport()
        harness.deps.build_transport = lambda: transport
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        log_events = [r for r in transport.event_records if r.get("type") == "log"]
        assert any(
            r["payload"]["level"] == "error"
            and "s1" in r["payload"]["message"]
            and "receipt_conflict" in r["payload"]["message"]
            for r in log_events
        )

    asyncio.run(scenario())


def test_receipt_failure_message_is_capped_like_the_terminal_message() -> None:
    # `receipt().failure.message` was uncapped while `emit_terminal` caps at 4KB -- an
    # oversized receipt failure message is the most plausible route into a 413 (the same silent-loss
    # shape as a rejected receipt). Adapter-level: no `run_job` needed for a pure formatting check.
    async def scenario() -> None:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        await adapter.receipt(
            ResultReceipt(
                scenario_key="s1",
                scenario_id="platform-s1",
                scenario_attempt=1,
                world_index=0,
                status="errored",
                sub_goals=(),
                evaluations=(),
                call=None,
                failure=ReceiptFailure(
                    domain="agent",
                    stage="running",
                    code="call_failed",
                    message="y" * 20_000,
                ),
            )
        )
        body = transport.receipts[("job-1", "s1")]
        message = body["failure"]["message"]
        assert len(message) <= he._TERMINAL_FAILURE_MESSAGE_MAX_CHARS
        assert message.endswith("…[truncated]")

    asyncio.run(scenario())


def _receipt_reason_sent(
    reason: str, *, extra_secret_values: tuple[str, ...] = ()
) -> str:
    async def scenario() -> str:
        transport = FakeTransport()
        adapter = _build_adapter(transport, extra_secret_values=extra_secret_values)
        await adapter.receipt(
            ResultReceipt(
                scenario_key="s1",
                scenario_id="platform-s1",
                scenario_attempt=1,
                world_index=0,
                status="passed",
                sub_goals=(),
                evaluations=(),
                call=None,
                failure=None,
                reason=reason,
            )
        )
        return transport.receipts[("job-1", "s1")]["reason"]

    return asyncio.run(scenario())


def test_a_receipt_note_with_a_secret_across_the_platform_s_limit_never_sends_part_of_it() -> (
    None
):
    secret = "sk-live-" + "q" * 40
    sent = _receipt_reason_sent(
        "did not reach the agent: " + "r" * 455 + secret, extra_secret_values=(secret,)
    )

    assert len(sent) <= he._RECEIPT_REASON_MAX_CHARS
    assert "sk-live-" not in sent and "qqqq" not in sent


def test_a_receipt_note_whose_url_credentials_are_dropped_fits_the_limit() -> None:
    # The cleaner drops a URL's userinfo outright (TH-9500), so this note shrinks when cleaned.
    sent = _receipt_reason_sent("did not reach the agent: " + "s://u:p@h " * 47)

    assert len(sent) <= he._RECEIPT_REASON_MAX_CHARS
    assert "u:p" not in sent and "p@" not in sent


def test_a_receipt_note_that_grows_when_cleaned_is_cut_to_the_limit() -> None:
    # Each "token=a1b2 " (11 chars) becomes "token=[redacted] " (17), so 47 of them pass the
    # limit only after cleaning: the note must be cleaned before it is cut.
    sent = _receipt_reason_sent("did not reach the agent: " + "token=a1b2 " * 47)

    assert len(sent) <= he._RECEIPT_REASON_MAX_CHARS and sent.endswith("…[truncated]")
    assert "a1b2" not in sent


def test_cancel_before_provision_skips_provisioning_entirely() -> None:
    # The pre-provision cancel checkpoint (`hosted_entrypoint.py:1342` area) had no
    # test driving a cancel signal written BEFORE `run_job` starts -- disabling all three
    # checkpoints still passed the whole suite.
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(scenarios=scenarios, instances=1)
        harness.deps.cancel_path.write_text(
            json.dumps({"reason": "ttl_exceeded"}), encoding="utf-8"
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert (
            harness.provisioner.provision_calls == 0
        )  # canceled before provisioning ever ran
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "canceled"
        assert terminals[0]["payload"]["reason"] == "ttl_exceeded"

        # a CANCELED run is cut short -- the manifest must say so.
        assert harness.transport.manifests[-1]["complete"] is False

    asyncio.run(scenario())


def test_evaluation_wire_coerces_an_int_score_to_float() -> None:
    # `_evaluation_wire`'s `float(score)` coercion had no direct unit test -- an
    # int score digest-mismatches `build_result_receipt`'s own re-derivation and silently drops the
    # whole receipt.
    class IntScoreEvaluation:
        kind = "metric"
        name = "accuracy"
        score = 1
        reason = "int not float"

    wire = he._evaluation_wire(IntScoreEvaluation())
    assert wire["score"] == 1.0
    assert isinstance(wire["score"], float)


def test_receipt_nulls_an_unacked_transcript_artifact_and_logs_it() -> None:
    # A receipt naming an artifact id this adapter never uploaded (and therefore
    # never acked) must ship `null`/`[]` on the wire, not the un-acked id -- the platform would 422
    # (`artifact_unknown`) the whole receipt otherwise.
    async def scenario() -> None:
        transport = FakeTransport()
        adapter = _build_adapter(transport)

        class UnackedCall:
            started_at = "2026-01-01T00:00:00.000Z"
            ended_at = "2026-01-01T00:00:01.000Z"
            duration_ms = 1000
            turns = 1
            transcript_artifact = (
                "sha256:" + "a" * 64
            )  # never uploaded through this adapter
            recording_artifacts = ("sha256:" + "b" * 64,)

        await adapter.receipt(
            ResultReceipt(
                scenario_key="s1",
                scenario_id="platform-s1",
                scenario_attempt=1,
                world_index=0,
                status="passed",
                sub_goals=(),
                evaluations=(),
                call=UnackedCall(),
                failure=None,
            )
        )
        body = transport.receipts[("job-1", "s1")]
        assert body["call"]["transcript_artifact"] is None
        assert body["call"]["recording_artifacts"] == []

        log_events = [r for r in transport.event_records if r.get("type") == "log"]
        assert any(
            r["payload"]["level"] == "error"
            and "un-acked transcript" in r["payload"]["message"]
            for r in log_events
        )
        assert any(
            r["payload"]["level"] == "error"
            and "un-acked recording" in r["payload"]["message"]
            for r in log_events
        )

    asyncio.run(scenario())


def test_pre_run_provision_failure_emits_the_terminal_before_closing_the_pool() -> None:
    # `test_finish_emits_the_terminal_before_...`
    # only drives the COMPLETED path -- a pre-run failure (`_fail` -> `_finish`) is a structurally
    # different entry into `_finish` and needs its own ordering check.
    async def scenario() -> None:
        order: list[str] = []

        class OrderTrackingTransport(FakeTransport):
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: bytes | Any | None = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                response = super().request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    data=data,
                    timeout=timeout,
                )
                if (
                    "/events/" in url
                    and method == "POST"
                    and isinstance(data, (bytes, bytearray))
                    and b'"type":"terminal"' in bytes(data)
                ):
                    order.append("terminal_delivered")
                return response

        class FailingProvisioner(FakeProvisioner):
            async def provision(
                self,
                bundle: Any,
                *,
                source: Path,
                bundle_dir: Path,
                work_directory: Path,
                contract: Any | None = None,
                instances: int = 1,
            ) -> list[EnvironmentRuntime]:
                del bundle, source, bundle_dir, work_directory, contract, instances
                raise ProcessRuntimeError(
                    "build", "build_failed", "synthetic", process="agent"
                )

            async def close(self, *, work_directory: Path) -> None:
                await super().close(work_directory=work_directory)
                order.append("pool_closed")

        harness = _build_harness(scenarios=[], instances=1)
        transport = OrderTrackingTransport()
        harness.deps.build_transport = lambda: transport
        harness.deps.build_provider = lambda _capabilities, _transport: (
            FailingProvisioner(instances=1)
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert order[:2] == ["terminal_delivered", "pool_closed"]
        terminals = transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["failure"]["domain"] == "agent"

    asyncio.run(scenario())


# =================================================================================================
# Additional tests -- the wire retargeted the fence-on-final-drain test to the pre-drain
# check; flush_terminal's and drain()'s bounded loops now cover for each other; the
# post-terminal wire block had no deadline.
# =================================================================================================


def test_fence_on_the_manifest_push_still_exits_fenced_with_the_terminal_already_delivered() -> (
    None
):
    # `flush_terminal` now delivers the terminal-carrying POST ahead of `drain()`, so a fence
    # on that POST is caught by the PRE-drain `is_fenced` check in `_finish`, not the post-drain
    # `if fenced: return EXIT_FENCED` line -- `test_fence_landing_on_the_final_
    # drain_still_exits_fenced` no longer exercises that check for the reason its own comment
    # claims. A fence that only starts on `/manifest/` lands strictly inside `drain()` itself
    # (drain()'s own `push_manifest` call), after a clean `flush_terminal`, so `drain()`'s return
    # value -- and therefore only the post-drain check -- is what decides the exit code here. Also
    # pins the observation that a fenced attempt can still have already delivered its terminal,
    # deliberately rather than by accident.
    async def scenario() -> None:
        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        harness = _build_harness(
            scenarios=scenarios,
            instances=1,
            fence_on_url_substring="/manifest/",
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_FENCED
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1  # delivered before the fence ever landed
        assert terminals[0]["payload"]["stage"] == "completed"
        assert harness.provisioner.closed is True

    asyncio.run(scenario())


def test_drain_alone_delivers_a_pre_run_backlog_larger_than_one_batch() -> None:
    # On a pre-run terminal (`_fail` -> `_finish` with no `scheduler_result`), the wire's
    # `flush_terminal` is never called at all -- `drain()`'s own bounded loop is the ONLY delivery
    # mechanism for whatever accumulated beforehand. `test_drain_loops_past_a_backlog_...` only
    # drives a post-run COMPLETED path, where `flush_terminal` already drains everything first and
    # masks a collapsed `drain()` loop. A `ScenarioSource` that logs a large pre-run backlog before
    # raising a typed pre-allocation failure reproduces the shape end to end, on the one path where
    # collapsing `drain()`'s loop to a single flush cannot be covered for by anything else.
    async def scenario() -> None:
        class ChattyPreRunScenarioSource:
            def __init__(self, *, chatter_count: int) -> None:
                self._chatter_count = chatter_count

            async def build(
                self,
                job: HarnessJob,
                bundle: Any,
                scenarios_client: he.ScenariosClient,
                *,
                pool: Any,
                world_factory: Any,
                bundle_dir: Path,
            ) -> list[FakeScenario]:
                del job, bundle, scenarios_client, world_factory, bundle_dir
                adapter = pool._outbound  # no adapter seam on ScenarioSource itself
                for i in range(self._chatter_count):
                    await adapter.log(level="info", message=f"pre-run chatter {i}")
                raise he.ScenarioPreallocationError(None)

        harness = _build_harness(scenarios=[], instances=1)
        harness.deps.scenario_source = ChattyPreRunScenarioSource(chatter_count=260)
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1  # must not be stranded behind the pre-run backlog
        assert terminals[0]["payload"]["stage"] == "failed"

        chatter_logs = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "log"
            and "pre-run chatter" in record["payload"].get("message", "")
        ]
        assert (
            len(chatter_logs) == 260
        )  # the whole backlog drained, not just the first batch

    asyncio.run(scenario())


def test_flush_terminal_alone_must_deliver_the_terminal_before_a_skipped_receipt_under_backlog() -> (
    None
):
    # The converse of the previous test -- on a cancel-mid-run path, `flush_terminal` is the
    # ONLY thing standing between "terminal not yet on the wire" and `emit_skipped_receipts`
    # pushing a receipt straight to `/results/` (that push is not gated on event delivery at all).
    # A backlog bigger than one batch, queued before the cancel is even noticed, means a collapsed
    # `flush_terminal` loop delivers only the first batch and leaves the terminal pending -- the
    # skipped receipt for "second" then reaches the platform BEFORE the terminal does, even though
    # `drain()`'s own (intact) loop mops up the rest a moment later. Ordering, not delivery count,
    # is what only `flush_terminal`'s loop can guarantee here.
    async def scenario() -> None:
        order: list[str] = []
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]

        class OrderTrackingTransport(FakeTransport):
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: bytes | Any | None = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                response = super().request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    data=data,
                    timeout=timeout,
                )
                if (
                    "/events/" in url
                    and method == "POST"
                    and isinstance(data, (bytes, bytearray))
                    and b'"type":"terminal"' in bytes(data)
                ):
                    order.append("terminal_delivered")
                if (
                    "/results/" in url
                    and method == "POST"
                    and json_body is not None
                    and json_body.get("status") == "skipped"
                ):
                    order.append("skipped_receipt_delivered")
                return response

        class ChattyCancelingCallRunner:
            def __init__(
                self,
                adapter: he.OutboundAdapter,
                *,
                cancel_path: Path,
                cancel_on_scenario: str,
                chatter_count: int,
            ) -> None:
                self._adapter = adapter
                self._cancel_path = cancel_path
                self._cancel_on_scenario = cancel_on_scenario
                self._chatter_count = chatter_count

            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> CallOutcome:
                del runtime
                if scenario.scenario_key == self._cancel_on_scenario:
                    for i in range(self._chatter_count):
                        await self._adapter.log(level="info", message=f"chatter {i}")
                    self._cancel_path.write_text(
                        json.dumps({"reason": "user_canceled"}), encoding="utf-8"
                    )
                now = _rfc3339(datetime.now(timezone.utc))
                return CallOutcome(
                    calls=(
                        Call(
                            name="tool",
                            arguments={},
                            result="ok",
                            ok=True,
                            error="",
                            refused=False,
                            at=0.0,
                        ),
                    ),
                    turns=1,
                    started_at=now,
                    ended_at=now,
                    duration_ms=10,
                    transcript_artifact=None,
                    recording_artifacts=(),
                )

        harness = _build_harness(
            scenarios=scenarios, cancel_on_scenario="first", instances=1
        )
        transport = OrderTrackingTransport()
        harness.deps.build_transport = lambda: transport
        harness.deps.build_call_runner = lambda adapter, context: (
            ChattyCancelingCallRunner(
                adapter,
                cancel_path=harness.deps.cancel_path,
                cancel_on_scenario="first",
                chatter_count=260,
            )
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        statuses = {key[1]: body["status"] for key, body in transport.receipts.items()}
        assert statuses.get("first") == "passed"
        assert statuses.get("second") == "skipped"

        assert order == ["terminal_delivered", "skipped_receipt_delivered"]

    asyncio.run(scenario())


def test_post_terminal_wire_block_is_bounded_by_the_remaining_flush_window() -> None:
    # `emit_skipped_receipts`/`receipt()` push with `deadline=None` -- a degraded-but-alive
    # events channel could previously retry every skipped scenario's receipt for the full
    # `RetryPolicy` budget regardless of how much of the flush window was already spent, well past
    # the point the gateway tears the sandbox down. Here `emit_skipped_receipts` never finishes on
    # its own (the stall stands in for the receipt push), so the run can end only when the flush
    # window's `wait_for` cancels it. The test checks the bound itself, not elapsed time: a spy on
    # `wait_for` records the `timeout` the code passes with `emit_skipped_receipts`, and that must
    # be the REMAINING window -- `deadline - now`, where the deadline is the arm time plus the
    # window and the terminal's own flush has already run since arming. So the tightest true bound
    # is `0 < timeout < window`: `None`, a padded timeout, or the full window (which would not
    # shrink as the window is spent) all fail, whatever the runner's speed. The outer guard turns
    # a missing bound into a failure rather than a hang.
    async def scenario() -> None:
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(
            scenarios=scenarios, cancel_on_scenario="first", instances=1
        )
        harness.deps.flush_window_seconds = 2.0

        original_emit = HostedScheduler.emit_skipped_receipts
        never = asyncio.Event()
        stall: dict[str, float] = {}
        bounds: list[float | None] = []
        real_wait_for = asyncio.wait_for

        async def stalled_emit(self: HostedScheduler, result: RunResult) -> None:
            try:
                await never.wait()
            except asyncio.CancelledError:
                stall["cut"] = time.monotonic()
                raise  # swallowing the cancel would break the bound under test

        async def spying_wait_for(aw: Any, timeout: float | None = None) -> Any:
            # `he.asyncio` is the shared asyncio module, so this also sees the outer guard below;
            # record only the call that wraps the stalled receipts.
            code = getattr(aw, "cr_code", None)
            if code is stalled_emit.__code__:
                bounds.append(timeout)
            return await real_wait_for(aw, timeout=timeout)

        HostedScheduler.emit_skipped_receipts = stalled_emit  # type: ignore[method-assign]
        try:
            try:
                with mock.patch.object(he.asyncio, "wait_for", spying_wait_for):
                    code = await real_wait_for(
                        he.run_job(
                            harness.job_path,
                            harness.source,
                            harness.output,
                            deps=harness.deps,
                        ),
                        timeout=30.0,
                    )
            except asyncio.TimeoutError:
                pytest.fail(
                    "the post-terminal wire block was not bounded by the flush window"
                )
        finally:
            HostedScheduler.emit_skipped_receipts = original_emit

        assert (
            code == he.EXIT_OK
        )  # the terminal was already delivered before the window ran out
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "canceled"

        statuses = {
            key[1]: body["status"] for key, body in harness.transport.receipts.items()
        }
        assert statuses.get("first") == "passed"

        assert "cut" in stall, "the stalled receipts were never cancelled"
        window = harness.deps.flush_window_seconds
        # Exactly one bounded wait, and its timeout is the remaining window: positive, and
        # strictly under the full window because the terminal flush ran after the window armed.
        assert len(bounds) == 1, bounds
        bound = bounds[0]
        assert bound is not None, "the receipts wait was given no timeout"
        assert 0 < bound < window, (bound, window)

        assert (
            harness.provisioner.closed is True
        )  # the finally backstop still closes the pool

    asyncio.run(scenario())


# =================================================================================================
# p12: scenario_source.py wiring -- item 4. Writes real scenario documents (`folder.py`'s own
# on-disk layout) straight into `harness.bundle_dir`, matching `scenario_source.py`'s
# `SCENARIOS_DIRNAME` constant. Deliberately its own tiny writer rather than importing
# `test_scenario_source.py`'s `_write_scenario` (no cross-test-module private-helper imports).
#
# §2e preflight (`bundle_file_unlisted`) rejects any bundle file absent from the manifest's
# `files[]` -- exactly the CONTRACT QUESTIONS obligation the report calls out for a real Scenario
# Generation Contract bundle author. So a scenario-bearing bundle for these tests cannot just drop
# files under `bundle_dir/scenarios/` after `_write_bundle` has already sealed the manifest; the
# scenario files have to be hashed into `files[]` and the bundle re-sealed, the same way
# `test_process_preflight.py`'s own `_build_bundle(extra_files=...)` does it.
# =================================================================================================


def _scenario_doc_files(
    name: str,
    *,
    scenario_key: str,
    scenario_id: str = "",
    sub_goals: list[str] | None = None,
    setup_code: str = "",
    checks: dict[str, str] | None = None,
) -> dict[str, bytes]:
    """One scenario folder's contents as {relative path: bytes} -- fed to
    `_write_bundle_with_scenario_files` below rather than written straight to disk, so every byte
    can be hashed into the manifest's `files[]` before the bundle is sealed."""
    body = {
        "name": name,
        "scenario_key": scenario_key,
        "scenario_id": scenario_id,
        "sub_goals": sub_goals or [],
    }
    prefix = f"{SCENARIOS_DIRNAME}/{name}"
    files = {f"{prefix}/scenario.json": json.dumps(body).encode("utf-8")}
    if setup_code:
        files[f"{prefix}/setup.py"] = setup_code.encode("utf-8")
    for goal_name, code in (checks or {}).items():
        files[f"{prefix}/checks/{goal_name}.py"] = code.encode("utf-8")
    return files


def _write_bundle_with_scenario_files(
    root: Path, scenario_files: dict[str, bytes]
) -> EnvironmentBundleV2:
    """`_write_bundle`, plus `scenario_files` hashed into `files[]` and the digest re-sealed over
    all of it -- otherwise every one of these trips `bundle_file_unlisted` at preflight, before
    `scenario_source.build()` is ever reached."""
    root.mkdir(parents=True, exist_ok=True)
    body = _base_manifest_body()
    file_contents = {
        "db/schema.sql": SCHEMA_SQL,
        "db/seed.sql": SEED_SQL,
        **scenario_files,
    }
    files: list[dict[str, Any]] = []
    for relative, content in file_contents.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        files.append(
            {
                "path": relative,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    body["files"] = files
    digest = compute_inputs_digest(
        root,
        ["db/schema.sql"],
        ["db/seed.sql"],
        engine=ManagedEngine.POSTGRES,
        version="16",
    )
    body["seed"] = {
        "stores": [
            {
                "capability": "database",
                "migrations": ["db/schema.sql"],
                "seed_files": ["db/seed.sql"],
                "baseline": {"strategy": "template_database", "inputs_digest": digest},
                "sentinel": {"query": "SELECT count(*) FROM riders", "expected": "1"},
            }
        ]
    }
    body["digest"] = "sha256:" + "0" * 64
    normalized = EnvironmentBundleV2.model_validate(body)
    body["digest"] = seal_bundle_v2(normalized)
    (root / "manifest.json").write_text(json.dumps(body, indent=2), encoding="utf-8")
    return EnvironmentBundleV2.model_validate(body)


def test_bundle_without_scenarios_keeps_the_notwired_regression() -> None:
    # item 4: a bundle that does not carry a `scenarios/` directory must keep behaving exactly as
    # it did before this adapter existed -- the default `NotWiredScenarioSource`'s typed failure,
    # never a crash and never a silently-empty run.
    async def scenario() -> None:
        harness = _build_harness(
            scenarios=[], instances=1, use_default_scenario_source=True
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        failure = terminals[0]["payload"]["failure"]
        assert failure["stage"] == "validating_scenarios"
        assert failure["domain"] == "platform_sync"
        assert failure["code"] == "scenario_preallocation_failed"

    asyncio.run(scenario())


def test_default_scenario_source_authors_and_stops_before_execution() -> None:
    # A real BundleScenarioSource provisions stable identities, validates the
    # suite, and terminalizes authoring without invoking the scheduler.
    async def scenario() -> None:
        harness = _build_harness(
            scenarios=[],
            instances=1,
            use_default_scenario_source=True,
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir,
                _scenario_doc_files(
                    # `scenario_id` non-empty here on purpose -- see
                    # `test_empty_scenario_id_receipt_is_dropped_by_the_wire_schema` just below for
                    # the (newly discovered, load-bearing) reason an EMPTY one cannot be used to
                    # prove a receipt actually arrives.
                    "passing",
                    scenario_key="passing",
                    scenario_id="platform-passing",
                    sub_goals=["holds"],
                    checks={"holds": "def check(world, calls):\n    return None\n"},
                ),
            ),
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        payload = terminals[0]["payload"]
        assert payload["stage"] == "completed"
        assert payload["failure"] is None

        assert harness.transport.event_records[-1].get("type") == "terminal"
        assert harness.transport.receipts == {}

    asyncio.run(scenario())


def test_execution_manifest_runs_only_the_selected_trial_entries() -> None:
    async def scenario() -> None:
        harness = _build_harness(
            scenarios=[],
            instances=1,
            use_default_scenario_source=True,
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir,
                _scenario_doc_files(
                    "passing",
                    scenario_key="passing",
                    scenario_id="",
                    sub_goals=["holds"],
                    checks={"holds": "def check(world, calls):\n    return None\n"},
                ),
            ),
        )
        job = json.loads(harness.job_path.read_text(encoding="utf-8"))
        job["scenario_count"] = 2
        job["metadata"]["execution_manifest"] = [
            {
                "execution_key": "trial-one",
                "scenario_key": "passing",
                "scenario_id": "platform-passing",
                "dataset_row_id": None,
                "trial_index": 1,
                "call_execution_id": "call-one",
            },
            {
                "execution_key": "trial-two",
                "scenario_key": "passing",
                "scenario_id": "platform-passing",
                "dataset_row_id": None,
                "trial_index": 2,
                "call_execution_id": "call-two",
            },
        ]
        harness.job_path.write_text(json.dumps(job), encoding="utf-8")

        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )

        assert code == he.EXIT_OK
        statuses = {
            key[1]: body["status"] for key, body in harness.transport.receipts.items()
        }
        assert statuses == {"trial-one": "passed", "trial-two": "passed"}

    asyncio.run(scenario())


def test_empty_scenario_key_from_bundle_document_fails_cleanly_via_existing_validation() -> (
    None
):
    # Mutation table item 2: "empty-key fixture -> typed failure", at the FULL integration level --
    # a hand-written document with an empty `scenario_key` flows verbatim through this adapter
    # (work item 3: never synthesized) into the scheduler's OWN pre-existing defense
    # (`_validate_scenario_entry`, untouched by this task), which must catch it as a typed FAILED
    # terminal rather than an `AttributeError` deep in the scheduler. `test_scenario_source.py`
    # covers the reader's verbatim carry and the mutation that would break it; this is the
    # end-to-end proof that the two halves agree.
    async def scenario() -> None:
        harness = _build_harness(
            scenarios=[],
            instances=1,
            use_default_scenario_source=True,
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir, _scenario_doc_files("s1", scenario_key="", sub_goals=[])
            ),
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        failure = terminals[0]["payload"]["failure"]
        assert failure["stage"] == "validating_scenarios"
        assert failure["domain"] == "environment"
        assert failure["code"] == "scenario_preallocation_failed"
        assert "scenario_key" in failure["message"]

    asyncio.run(scenario())


def test_mutation_adapter_off_makes_the_e2e_test_fail() -> None:
    # Mutation table item 1: "adapter-off -> e2e test fails". Patches `bundle_has_scenarios` (as
    # seen from `hosted_entrypoint.py`'s own namespace, where it was imported) to always report
    # "no scenarios here" -- simulating hard-rule edit (b) never having been made, i.e. the wiring
    # `if isinstance(...) and bundle_has_scenarios(...)` guard permanently failing closed.
    #
    # R1-6 fold-in (p12-review-r1.md LOW finding): the original version of this test asserted the
    # MUTANT's own failure terminal directly -- true, but it never actually ran the `stage ==
    # "completed"` assertion that is the real kill. This version runs the REAL
    # `test_default_scenario_source_authors_and_stops_before_execution` under the
    # patch and checks THAT it fails. `mock.patch.object` restores the original function in its own
    # `finally` regardless of how the inner call ends -- no manual restore bookkeeping needed.
    with mock.patch.object(he, "bundle_has_scenarios", lambda bundle_dir: False):
        try:
            test_default_scenario_source_authors_and_stops_before_execution()
        except AssertionError:
            pass
        else:
            raise AssertionError(
                "adapter-off mutant did not fail "
                "test_default_scenario_source_authors_and_stops_before_execution "
                "(no pytest.raises here -- this file runs stand-alone via TESTS, per its own "
                "module docstring)"
            )

    # Restored: the real test passes again.
    test_default_scenario_source_authors_and_stops_before_execution()


def test_unregistered_scenario_with_empty_scenario_id_receipt_still_drops_safely() -> (
    None
):
    # Preserves the property the pre-p13 pinning test proved: a scenario that reaches the
    # scheduler with an empty `scenario_id` (never pre-allocated) still has its receipt rejected by
    # `ResultReceiptDraft`'s own schema (`min_length=1`) and DROPPED, loudly, rather than crashing
    # the job or silently delivering a receipt the platform would 422 anyway. Through
    # `BundleScenarioSource` this is now unreachable (registration always assigns a real id or the
    # job fails first) -- so this is exercised through `FakeScenarioSource`'s injected-scenario
    # path instead, which never calls `register_with_platform` at all (an "unregistered" scenario
    # source, same shape as a future ScenarioSource that also skips pre-allocation).
    async def scenario() -> None:
        scenarios = [FakeScenario("passing", "", [FakeSubGoal("holds", True)])]
        harness = _build_harness(
            scenarios=scenarios, instances=1
        )  # FakeScenarioSource, as usual
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        payload = terminals[0]["payload"]
        assert payload["stage"] == "completed"  # the job itself does not fail
        assert (
            payload["scenario_counts"]["passed"] == 1
        )  # ...and reports the scenario as passed...

        statuses = {
            key[1]: body["status"] for key, body in harness.transport.receipts.items()
        }
        assert statuses == {}  # ...yet no receipt for it ever reached the platform.

        error_logs = [
            record
            for record in harness.transport.event_records
            if record.get("type") == "log"
            and record["payload"].get("level") == "error"
            and "ResultReceiptDraft" in record["payload"].get("message", "")
        ]
        assert (
            len(error_logs) == 1
        )  # the drop is at least loud, not silent -- but still a drop.

    asyncio.run(scenario())


def test_registration_response_mismatch_reaches_the_typed_platform_sync_terminal() -> (
    None
):
    # p13: a provision response that fails `_scenario_ids_by_key`'s guards (scenario_source.py --
    # here, naming NO scenario_key at all, so every submitted one is "missing") must fail the
    # whole job through the SAME typed `validating_scenarios`/`platform_sync` terminal
    # `run_job`'s existing `except (ScenarioSourceNotWired, ScenarioPreallocationError)` clause
    # already produces for every other pre-allocation failure -- no new except clause needed. The
    # scheduler must never run: no receipt for the scenario ever reaches the platform.
    async def scenario() -> None:
        class MismatchedProvisionTransport(FakeTransport):
            def request(
                self,
                method: str,
                url: str,
                *,
                headers: dict[str, str],
                json_body: dict[str, Any] | None = None,
                data: bytes | Any | None = None,
                timeout: float = 30.0,
            ) -> ob.TransportResponse:
                if (
                    method == "POST"
                    and "/scenarios/" in url
                    and json_body is not None
                    and json_body.get("operation") == "provision"
                ):
                    self.calls.append(
                        {"method": method, "url": url, "headers": dict(headers)}
                    )
                    self.scenarios_calls.append((url, json_body))
                    return ob.TransportResponse(
                        200,
                        {"result": {"run_test_id": "run-test-1", "scenarios": []}},
                        {},
                    )
                return super().request(
                    method,
                    url,
                    headers=headers,
                    json_body=json_body,
                    data=data,
                    timeout=timeout,
                )

        harness = _build_harness(
            scenarios=[],
            instances=1,
            use_default_scenario_source=True,
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir,
                _scenario_doc_files(
                    "passing",
                    scenario_key="passing",
                    scenario_id="",
                    sub_goals=["holds"],
                    checks={"holds": "def check(world, calls):\n    return None\n"},
                ),
            ),
        )
        transport = MismatchedProvisionTransport()
        harness.deps.build_transport = lambda: transport
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        terminals = transport.terminal_events()
        assert len(terminals) == 1
        failure = terminals[0]["payload"]["failure"]
        assert failure["stage"] == "validating_scenarios"
        assert failure["domain"] == "platform_sync"
        assert failure["code"] == "scenario_preallocation_failed"

        assert (
            transport.receipts == {}
        )  # the scheduler never ran -- registration failed first
        # `begin` must never have been attempted -- the provision-side guard stops it first.
        assert not any(
            body.get("operation") == "begin" for _, body in transport.scenarios_calls
        )

    asyncio.run(scenario())


def test_injected_scenario_source_always_wins_over_the_bundle_adapter() -> None:
    # item 4: even when the bundle ALSO carries a valid `scenarios/` directory, an explicitly
    # injected `ScenarioSource` must be used untouched -- the presence test only ever applies to
    # the untouched default.
    async def scenario() -> None:
        injected = [
            FakeScenario(
                "from-fake", "platform-from-fake", [FakeSubGoal("holds", True)]
            )
        ]
        harness = _build_harness(
            scenarios=injected,
            instances=1,  # FakeScenarioSource, as usual -- not the default
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir,
                _scenario_doc_files(
                    "from-bundle", scenario_key="from-bundle", sub_goals=[]
                ),
            ),
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        statuses = {
            key[1]: body["status"] for key, body in harness.transport.receipts.items()
        }
        assert statuses == {
            "from-fake": "passed"
        }  # the bundle's own scenario never ran

    asyncio.run(scenario())


# =================================================================================================
# R1-1 (CRITICAL, p12-review-r1.md) -- through the REAL `run_job`, on a sealed, preflight-clean
# bundle: a scenario document must never be able to set the guest's own exit code, and an unreadable
# or malformed scenario file must never escape as an unhandled exception with zero terminal events.
# The chmod-000 "unreadable file" trigger is proven directly against `scenario_source.py` in
# `test_scenario_source.py` instead of here -- see that file's R1-1 section docstring for why the
# full bundle/preflight pipeline cannot exercise it without touching `process_preflight.py`.
# =================================================================================================


def test_module_level_sys_exit_zero_in_setup_is_contained_as_a_typed_failure() -> None:
    # Before the fix: `sys.exit(0)` at module level inside `setup.py` propagated as a raw
    # `SystemExit` straight out of `run_job` -- the guest process itself would exit 0 with ZERO
    # terminal events (a "clean terminal that never happened", per spine §0.6), on a bundle whose
    # every byte was hashed into the manifest and §2e preflight passed.
    async def scenario() -> None:
        harness = _build_harness(
            scenarios=[],
            instances=1,
            use_default_scenario_source=True,
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir,
                _scenario_doc_files(
                    "s1",
                    scenario_key="s1",
                    sub_goals=[],
                    setup_code="import sys\nsys.exit(0)\n",
                ),
            ),
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        # The GUEST's own exit code -- EXIT_OK means "a terminal was reached and flushed", the
        # same meaning it carries for any other typed FAILED terminal, never the scenario's own
        # sys.exit(0) leaking through `run_job`'s return value.
        assert code == he.EXIT_OK

        terminals = harness.transport.terminal_events()
        assert (
            len(terminals) == 1
        )  # a terminal event WAS delivered -- not an empty event stream
        payload = terminals[0]["payload"]
        assert payload["stage"] == "failed"
        failure = payload["failure"]
        assert failure["domain"] == "environment"
        assert failure["stage"] == "validating_scenarios"
        assert failure["code"] == "scenario_preallocation_failed"

    asyncio.run(scenario())


def test_module_level_sys_exit_three_in_setup_does_not_hijack_the_guests_exit_code() -> (
    None
):
    # EXIT_FENCED == 3: before the fix, `sys.exit(3)` here was indistinguishable from the guest
    # itself choosing to exit fenced -- the platform would read an ordinary scenario content defect
    # as a fenced/superseded attempt instead.
    async def scenario() -> None:
        harness = _build_harness(
            scenarios=[],
            instances=1,
            use_default_scenario_source=True,
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir,
                _scenario_doc_files(
                    "s1",
                    scenario_key="s1",
                    sub_goals=[],
                    setup_code="import sys\nsys.exit(3)\n",
                ),
            ),
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert (
            code != he.EXIT_FENCED
        )  # explicit: the scenario's own exit code did not leak through

        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        failure = terminals[0]["payload"]["failure"]
        assert failure["domain"] == "environment"
        assert failure["code"] == "scenario_preallocation_failed"

    asyncio.run(scenario())


def test_non_utf8_setup_file_is_contained_as_a_typed_failure_not_an_escape() -> None:
    # Before the fix: a raw `UnicodeDecodeError` from `_read_text`'s `.read_text(encoding="utf-8")`
    # propagated straight out of `run_job` -- per spine §0.6 a non-zero exit with no terminal event
    # reads as `infrastructure` and gets retried to exhaustion, even though this is a deterministic
    # content defect that will never succeed on retry. The non-UTF-8 bytes hash and seal fine (§2e
    # preflight only hashes raw bytes, never decodes) -- only this module's own `.read_text()` call
    # ever attempts to decode them.
    async def scenario() -> None:
        files = _scenario_doc_files("s1", scenario_key="s1", sub_goals=[])
        files[f"{SCENARIOS_DIRNAME}/s1/setup.py"] = (
            b"def setup(world):\n    return '\xff\xfe'\n"
        )
        harness = _build_harness(
            scenarios=[],
            instances=1,
            use_default_scenario_source=True,
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir, files
            ),
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        failure = terminals[0]["payload"]["failure"]
        assert failure["domain"] == "environment"
        assert failure["stage"] == "validating_scenarios"
        assert failure["code"] == "scenario_preallocation_failed"

    asyncio.run(scenario())


class ProviderCleanupProvisioner(FakeProvisioner):
    """Records, on one timeline, when the provider targets are deleted and the pool closed."""

    def __init__(self, order: list[str], left: list[str] | None = None) -> None:
        super().__init__(instances=1)
        self.order = order
        self.left = left or []

    async def destroy_provider_targets(self) -> list[str]:
        async with self._serialized("destroy_provider_targets"):
            self.order.append("provider_targets_destroyed")
            return list(self.left)

    async def close(self, *, work_directory: Path) -> None:
        await super().close(work_directory=work_directory)
        self.order.append("pool_closed")


async def _run_with_tracked_terminal(
    harness: Harness,
    order: list[str],
    on_terminal: Callable[[], None] | None = None,
) -> int:
    original_emit = he.OutboundAdapter.emit_terminal

    async def tracking_emit(self: he.OutboundAdapter, **kwargs: Any) -> bool:
        order.append("terminal_emitted")
        if on_terminal is not None:
            on_terminal()
        return await original_emit(self, **kwargs)

    he.OutboundAdapter.emit_terminal = tracking_emit  # type: ignore[method-assign]
    try:
        return await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
    finally:
        he.OutboundAdapter.emit_terminal = original_emit  # type: ignore[method-assign]


def test_cancel_deletes_provider_targets_before_the_canceled_terminal() -> None:
    # The platform may delete a stopped run's sandbox once the canceled terminal arrives, without
    # waiting for the guest to close its pool: the clones in the customer's provider account go
    # first.
    async def scenario() -> None:
        order: list[str] = []
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(
            scenarios=scenarios, cancel_on_scenario="first", instances=1
        )
        provisioner = ProviderCleanupProvisioner(order)
        harness.deps.build_provider = lambda _capabilities, _transport: provisioner

        code = await _run_with_tracked_terminal(harness, order)

        assert code == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "canceled"
        assert order == [
            "provider_targets_destroyed",
            "terminal_emitted",
            "pool_closed",
        ]
        assert provisioner.overlaps == []

    asyncio.run(scenario())


def test_cancel_reports_provider_resources_it_could_not_delete_before_the_terminal() -> (
    None
):
    async def scenario() -> None:
        order: list[str] = []
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(
            scenarios=scenarios, cancel_on_scenario="first", instances=1
        )
        provisioner = ProviderCleanupProvisioner(order, left=["w0 assistant cloned-1"])
        harness.deps.build_provider = lambda _capabilities, _transport: provisioner

        code = await _run_with_tracked_terminal(harness, order)

        assert code == he.EXIT_OK
        records = harness.transport.event_records
        log_index = next(
            index
            for index, record in enumerate(records)
            if record.get("type") == "log"
            and "provider_cleanup_incomplete" in record["payload"]["message"]
        )
        terminal_index = next(
            index
            for index, record in enumerate(records)
            if record.get("type") == "terminal"
        )
        assert log_index < terminal_index
        assert "w0 assistant cloned-1" in records[log_index]["payload"]["message"]

    asyncio.run(scenario())


def test_a_completed_run_still_emits_the_terminal_before_closing_the_pool() -> None:
    # Only a canceled run deletes the provider targets ahead of its terminal; on every other
    # terminal the platform waits for the guest, and the pool's own close deletes them.
    async def scenario() -> None:
        order: list[str] = []
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(scenarios=scenarios, instances=1)
        provisioner = ProviderCleanupProvisioner(order)
        harness.deps.build_provider = lambda _capabilities, _transport: provisioner

        code = await _run_with_tracked_terminal(harness, order)

        assert code == he.EXIT_OK
        assert harness.transport.terminal_events()[0]["payload"]["stage"] == "completed"
        assert order == ["terminal_emitted", "pool_closed"]

    asyncio.run(scenario())


def _logged(calls: Any) -> list[str]:
    return [str(call.args[0]) for call in calls.call_args_list if call.args]


def test_cancel_sends_the_terminal_when_provider_cleanup_outlasts_its_wait() -> None:
    # The cleanup is still deleting when its share of the flush window runs out: the canceled
    # terminal goes out anyway, and the cleanup goes on, shielded, until the pool closes.
    async def scenario() -> None:
        order: list[str] = []
        release = asyncio.Event()
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(
            scenarios=scenarios, cancel_on_scenario="first", instances=1
        )
        harness.deps.flush_window_seconds = 2.0  # waits about 0.75 s for the cleanup

        class SlowCleanupProvisioner(ProviderCleanupProvisioner):
            async def destroy_provider_targets(self) -> list[str]:
                async with self._serialized("destroy_provider_targets"):
                    self.order.append("provider_cleanup_started")
                    await release.wait()
                    self.order.append("provider_targets_destroyed")
                    return ["w0 assistant cloned-1"]

        provisioner = SlowCleanupProvisioner(order)
        harness.deps.build_provider = lambda _capabilities, _transport: provisioner

        with mock.patch.object(he.logger, "warning", wraps=he.logger.warning) as warned:
            try:
                code = await asyncio.wait_for(
                    _run_with_tracked_terminal(harness, order, on_terminal=release.set),
                    timeout=30.0,
                )
            except asyncio.TimeoutError:
                pytest.fail(
                    "the canceled terminal waited for the provider cleanup to end"
                )

        assert code == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "canceled"
        assert order == [
            "provider_cleanup_started",
            "terminal_emitted",
            "provider_targets_destroyed",
            "pool_closed",
        ]
        assert provisioner.overlaps == []
        assert any(
            "provider target cleanup did not finish" in message
            for message in _logged(warned)
        )

    asyncio.run(scenario())


def test_cancel_sends_the_terminal_when_provider_cleanup_fails() -> None:
    async def scenario() -> None:
        order: list[str] = []
        scenarios = [
            FakeScenario("first", "platform-first", [FakeSubGoal("holds", True)]),
            FakeScenario("second", "platform-second", [FakeSubGoal("holds", True)]),
        ]
        harness = _build_harness(
            scenarios=scenarios, cancel_on_scenario="first", instances=1
        )

        class FailingCleanupProvisioner(ProviderCleanupProvisioner):
            async def destroy_provider_targets(self) -> list[str]:
                async with self._serialized("destroy_provider_targets"):
                    self.order.append("provider_cleanup_started")
                    raise RuntimeError("provider cleanup broke")

        provisioner = FailingCleanupProvisioner(order)
        harness.deps.build_provider = lambda _capabilities, _transport: provisioner

        with mock.patch.object(
            he.logger, "exception", wraps=he.logger.exception
        ) as logged_exception:
            code = await asyncio.wait_for(
                _run_with_tracked_terminal(harness, order), timeout=30.0
            )

        assert code == he.EXIT_OK
        terminals = harness.transport.terminal_events()
        assert len(terminals) == 1
        assert terminals[0]["payload"]["stage"] == "canceled"
        assert order == ["provider_cleanup_started", "terminal_emitted", "pool_closed"]
        assert provisioner.overlaps == []
        assert any(
            "provider target cleanup before the canceled terminal failed" in message
            for message in _logged(logged_exception)
        )

    asyncio.run(scenario())


def test_world_pool_provider_cleanup_waits_out_a_running_reconcile_and_closes_the_pool() -> (
    None
):
    # A reconcile already provisioning could make a world a new clone after the cleanup; the
    # cleanup waits it out, closes the pool to new leases and reconciles first, and the pool's
    # own close waits for the cleanup rather than overlapping it.
    from fi.alk.harness.hosted_scheduler import NoWorldsAvailable

    async def scenario() -> None:
        release_provision = asyncio.Event()
        seen: list[str] = []

        class BlockingProvisioner(FakeProvisioner):
            async def provision(
                self,
                bundle: Any,
                *,
                source: Path,
                bundle_dir: Path,
                work_directory: Path,
                contract: Any | None = None,
                instances: int = 1,
            ) -> list[EnvironmentRuntime]:
                if self.provision_calls >= 1:  # the reconcile's, not start()'s
                    await release_provision.wait()
                    seen.append("reconcile_provisioned")
                return await super().provision(
                    bundle,
                    source=source,
                    bundle_dir=bundle_dir,
                    work_directory=work_directory,
                    contract=contract,
                    instances=instances,
                )

            async def destroy_provider_targets(self) -> list[str]:
                async with self._serialized("destroy_provider_targets"):
                    reconcile = pool._reconcile_task
                    seen.append(
                        "destroy_after_reconcile"
                        if reconcile is None or reconcile.done()
                        else "destroy_during_reconcile"
                    )
                    await asyncio.sleep(0.05)
                    seen.append("destroy_done")
                    return ["w0 assistant cloned-1"]

            async def close(self, *, work_directory: Path) -> None:
                seen.append("close")
                await super().close(work_directory=work_directory)

        fake = BlockingProvisioner(instances=1)
        work = Path(tempfile.mkdtemp(prefix="pool-provider-cleanup-"))
        pool = WorldPool(
            fake,
            bundle=None,
            source=work,
            bundle_dir=work,
            work_directory=work,
            instances=1,
        )
        await pool.start()
        world_index, _ = await pool.lease()
        await pool.mark_unhealthy(
            world_index, cause="boom"
        )  # a reconcile starts provisioning
        await asyncio.sleep(0.05)
        assert pool._reconcile_task is not None and not pool._reconcile_task.done()

        cleanup = asyncio.create_task(pool.destroy_provider_targets())
        await asyncio.sleep(0.05)
        assert seen == []  # still waiting for the reconcile's provision
        try:
            await asyncio.wait_for(pool.lease(), timeout=1.0)
        except NoWorldsAvailable as exc:
            assert exc.reason == "closed"
        else:
            raise AssertionError("expected NoWorldsAvailable(reason='closed')")
        close = asyncio.create_task(pool.close())
        await asyncio.sleep(0.05)
        assert not fake.closed

        release_provision.set()
        assert await asyncio.wait_for(cleanup, timeout=2.0) == ["w0 assistant cloned-1"]
        await asyncio.wait_for(close, timeout=2.0)

        assert seen == [
            "reconcile_provisioned",
            "destroy_after_reconcile",
            "destroy_done",
            "close",
        ]
        assert fake.provision_calls == 2
        assert fake.overlaps == []

    asyncio.run(scenario())


TESTS = [
    test_resolve_parallelism_reads_the_raw_value_without_clamping,
    test_out_of_range_parallelism_is_rejected_by_preflight_not_clamped,
    test_job_secret_purposes_maps_alias_to_purpose,
    test_peek_secret_values_reads_without_deleting,
    test_peek_secret_values_missing_file_is_empty,
    test_peek_target_provider_secret_values_filters_by_purpose_and_keeps_the_alias,
    test_peek_target_provider_secret_values_missing_file_is_empty,
    test_peek_target_provider_secret_values_drops_an_alias_with_no_purpose_entry,
    test_default_build_call_runner_returns_real_runner_for_vapi,
    test_default_build_call_runner_returns_real_runner_for_retell,
    test_default_build_call_runner_returns_notwired_for_unresolved_auto,
    test_default_build_call_runner_resolves_auto_voice_contract_to_livekit,
    test_default_build_call_runner_returns_a_real_call_runner_impl_for_livekit,
    test_call_runner_context_is_threaded_with_real_job_bundle_secrets_and_evidence_seam,
    test_row_counts_for_capability_returns_the_matching_store,
    test_row_counts_for_capability_raises_when_the_capability_is_absent,
    test_cancel_state_reads_reason_from_file,
    test_world_pool_serializes_concurrent_provider_calls_end_to_end,
    test_scenarios_client_provision_unwraps_the_result_envelope,
    test_scenarios_client_provision_and_begin_hit_the_same_single_url,
    test_scenarios_client_fencing_latches_the_shared_channel_state,
    test_capabilities_failure_exits_boot_failure_with_no_channel_and_no_event,
    test_preflight_rejection_reaches_a_failed_terminal_event_before_any_provision,
    test_hosted_fenced_error_stops_emitting_and_exits_3_with_no_terminal_event,
    test_cancel_mid_run_synthesizes_a_skipped_receipt_for_the_unstarted_scenario,
    test_fenced_run_result_emits_zero_skipped_receipts,
    test_emit_skipped_receipts_failure_does_not_lose_the_terminal_or_the_exit_code,
    test_cancel_mid_run_with_ttl_exceeded_reports_that_reason,
    test_malformed_job_json_exits_crashed_with_no_terminal_event,
    test_world_pool_exhaustion_reaches_a_failed_terminal_world_pool_exhausted,
    test_fence_landing_on_the_final_drain_still_exits_fenced,
    test_fence_from_scenarios_client_exits_fenced_not_crashed,
    test_scenarios_channel_uses_bearer_auth_never_api_key,
    test_process_world_factory_raises_when_no_postgres_endpoint,
    test_process_world_factory_raises_when_build_json_has_no_matching_store,
    test_build_json_two_stores_emit_two_baseline_frozen_events,
    test_build_json_degrade_payload_matches_the_recorded_values,
    test_build_json_fixed_port_at_w1_does_not_crash,
    test_e2e_two_scenarios_one_pass_one_fail_reaches_completed_and_exits_0,
    test_pool_close_backstop_runs_even_when_scenario_source_raises_untyped,
    test_process_runtime_error_uses_the_carried_domain_over_the_fallback_map,
    test_finish_emits_the_terminal_before_closing_the_pool,
    test_redaction_end_to_end_secret_never_crosses_any_channel,
    test_drain_loops_past_a_backlog_larger_than_one_batch_and_still_delivers_the_terminal,
    test_call_aborted_with_no_ended_at_still_produces_a_receipt,
    test_metadata_only_artifact_level_refuses_transcript_upload_end_to_end,
    test_traces_artifact_level_refuses_recording_upload_end_to_end,
    test_secrets_unlink_failure_after_the_terminal_does_not_lose_the_terminal_event,
    test_events_channel_dying_on_the_final_drain_exits_terminal_undelivered,
    test_platform_rejecting_the_terminal_event_exits_terminal_undelivered,
    test_receipt_rejection_by_the_platform_is_logged,
    test_receipt_failure_message_is_capped_like_the_terminal_message,
    test_cancel_before_provision_skips_provisioning_entirely,
    test_evaluation_wire_coerces_an_int_score_to_float,
    test_receipt_nulls_an_unacked_transcript_artifact_and_logs_it,
    test_pre_run_provision_failure_emits_the_terminal_before_closing_the_pool,
    test_fence_on_the_manifest_push_still_exits_fenced_with_the_terminal_already_delivered,
    test_drain_alone_delivers_a_pre_run_backlog_larger_than_one_batch,
    test_flush_terminal_alone_must_deliver_the_terminal_before_a_skipped_receipt_under_backlog,
    test_post_terminal_wire_block_is_bounded_by_the_remaining_flush_window,
    test_bundle_without_scenarios_keeps_the_notwired_regression,
    test_default_scenario_source_authors_and_stops_before_execution,
    test_execution_manifest_runs_only_the_selected_trial_entries,
    test_empty_scenario_key_from_bundle_document_fails_cleanly_via_existing_validation,
    test_mutation_adapter_off_makes_the_e2e_test_fail,
    test_unregistered_scenario_with_empty_scenario_id_receipt_still_drops_safely,
    test_registration_response_mismatch_reaches_the_typed_platform_sync_terminal,
    test_injected_scenario_source_always_wins_over_the_bundle_adapter,
    test_module_level_sys_exit_zero_in_setup_is_contained_as_a_typed_failure,
    test_module_level_sys_exit_three_in_setup_does_not_hijack_the_guests_exit_code,
    test_non_utf8_setup_file_is_contained_as_a_typed_failure_not_an_escape,
    test_cancel_deletes_provider_targets_before_the_canceled_terminal,
    test_cancel_reports_provider_resources_it_could_not_delete_before_the_terminal,
    test_a_completed_run_still_emits_the_terminal_before_closing_the_pool,
    test_cancel_sends_the_terminal_when_provider_cleanup_outlasts_its_wait,
    test_cancel_sends_the_terminal_when_provider_cleanup_fails,
    test_world_pool_provider_cleanup_waits_out_a_running_reconcile_and_closes_the_pool,
]


if __name__ == "__main__":
    failures = 0
    for test_fn in TESTS:
        started = time.monotonic()
        try:
            test_fn()
        except Exception as exc:  # noqa: BLE001 - a direct-invocation runner, not pytest
            failures += 1
            print(f"FAIL {test_fn.__name__}: {type(exc).__name__}: {exc}")
        else:
            print(f"ok   {test_fn.__name__} ({time.monotonic() - started:.2f}s)")
    print(f"\n{len(TESTS) - failures}/{len(TESTS)} passed")
    raise SystemExit(1 if failures else 0)


def test_every_runner_log_line_carries_the_job_id(capsys):
    """Concurrent runs are collected into one log stream, so a line with no job id cannot be
    attributed to a run at all."""
    import logging

    from fi.alk.harness.hosted_entrypoint import configure_runner_logging

    root = logging.getLogger()
    saved = list(root.handlers)
    saved_level = root.level
    try:
        root.handlers = []
        configure_runner_logging("job-abc123")
        logging.getLogger("livekit.agents").warning("target disconnected")
        logging.getLogger("fi.alk.harness.hosted_entrypoint").info("stage finished")
        for handler in root.handlers:
            handler.flush()
    finally:
        root.handlers = saved
        root.setLevel(saved_level)

    err = capsys.readouterr().err
    assert "job=job-abc123 livekit.agents: target disconnected" in err
    assert "job=job-abc123" in err.splitlines()[-1]


def test_runner_logging_falls_back_when_the_job_id_is_unknown(capsys):
    """A boot that fails before the id is known must still produce readable lines."""
    import logging

    from fi.alk.harness.hosted_entrypoint import configure_runner_logging

    root = logging.getLogger()
    saved = list(root.handlers)
    saved_level = root.level
    try:
        root.handlers = []
        configure_runner_logging(None)
        logging.getLogger("boot").error("capabilities load failed")
        for handler in root.handlers:
            handler.flush()
    finally:
        root.handlers = saved
        root.setLevel(saved_level)

    assert "job=-" in capsys.readouterr().err


def test_two_callers_do_not_read_the_same_words_at_the_same_pace():
    """Delivery, not content."""
    from fi.alk.harness.simulator_voice import persona_speech_rate

    marcus = persona_speech_rate({"name": "Marcus Thorne"})
    priya = persona_speech_rate({"name": "Priya Sundaram"})

    assert 0.6 <= marcus <= 2.0
    assert 0.6 <= priya <= 2.0
    assert marcus != priya, "every caller would sound identical"


def test_a_persona_keeps_its_pace_across_reruns():
    """A rate that moves between runs makes two recordings of one scenario incomparable."""
    from fi.alk.harness.simulator_voice import persona_speech_rate

    assert persona_speech_rate({"name": "Marcus Thorne"}) == persona_speech_rate(
        {"name": "Marcus Thorne"}
    )
    assert persona_speech_rate({}) == 1.0
    assert persona_speech_rate(None) == 1.0


def test_the_simulator_definition_carries_the_persona_s_pace():
    from fi.alk.harness.simulator_voice import persona_speech_rate, simulator_definition

    definition = simulator_definition(lambda key: "", persona={"name": "Marcus Thorne"})

    assert definition.tts.speed == persona_speech_rate({"name": "Marcus Thorne"})


def test_the_caller_is_given_a_countable_reason_to_lose_patience():
    """Measured across 16 calls: ONE impatience marker, and that on a hostile do-not-call."""
    from fi.alk.harness.simulator_voice import simulator_instructions

    text = simulator_instructions("outbound", "expecting", "", "")

    assert "roughly ten in a row" in text, "the trigger has to be countable, not a mood"
    # Rule 3 forbids volunteering, and asking how much longer IS volunteering, so without an
    # explicit carve-out the two rules contradict and the earlier one wins. Measured: A/B against
    # the composed prompt produced 0 impatience markers over 14 questions until rule 3 said that
    # what it governs is FACTS, not a question about the call itself.
    assert "This governs FACTS about you" in text
    assert "not stop you asking your own question about the call itself" in text
    assert "how many more" in text
    assert "already gave it" in text, "a repeated question must be named as repeated"
    # The rules that protect the intake flow must survive.
    assert "Answer only what was asked, one fact at a time" in text
    assert "close in ONE turn and end the call" in text


def test_the_persona_s_pace_reaches_the_speech_provider(monkeypatch):
    """The definition carrying a speed proves nothing on its own: the provider call has to receive
    it. Cartesia documents speed as valid 0.6 to 2.0 for sonic-3, which is the model we use."""
    from types import SimpleNamespace

    from fi.simulate.agent.definition import TTSConfig

    pytest.importorskip("livekit.agents")
    from fi.simulate.simulation import livekit_models

    captured = {}

    def fake_tts(**kwargs):
        captured.update(kwargs)
        return "tts"

    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda name: SimpleNamespace(TTS=fake_tts),
    )
    monkeypatch.setenv("CARTESIA_API_KEY", "not-a-real-key")

    livekit_models._cartesia_tts(
        TTSConfig(provider="cartesia", model="sonic-3", voice="abc", speed=1.12),
        http_session=None,
    )

    assert captured["speed"] == 1.12
    assert captured["voice"] == "abc"
    # Absent because this persona has no recognised emotion, not because emotion is unsupported:
    # probing the live API settled that it is accepted, and it is wired from a validated set.
    assert "emotion" not in captured


def test_a_provider_with_no_speed_setting_is_left_alone(monkeypatch):
    """A persona with no rate must not send speed=None into a provider that would reject it."""
    from types import SimpleNamespace

    from fi.simulate.agent.definition import TTSConfig

    pytest.importorskip("livekit.agents")
    from fi.simulate.simulation import livekit_models

    captured = {}

    def fake_tts(**kwargs):
        captured.update(kwargs)
        return "tts"

    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda name: SimpleNamespace(TTS=fake_tts),
    )
    monkeypatch.setenv("CARTESIA_API_KEY", "not-a-real-key")

    livekit_models._cartesia_tts(
        TTSConfig(provider="cartesia", model="sonic-3", voice="abc"), http_session=None
    )

    assert "speed" not in captured


def test_the_delivery_a_persona_was_rendered_with_is_recoverable_from_the_log(
    monkeypatch, caplog
):
    """The only record of what the simulator actually sounded like.

    call_metadata reports conversation_speed 1.0 and a constant voice name on every call whatever
    the simulator was given, so without this line a run's real delivery cannot be checked after the
    fact, and the tests below would be the only evidence that either control was ever applied.
    """
    import logging
    from types import SimpleNamespace

    from fi.simulate.agent.definition import TTSConfig

    pytest.importorskip("livekit.agents")
    from fi.simulate.simulation import livekit_models

    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda name: SimpleNamespace(TTS=lambda **kwargs: "tts"),
    )
    monkeypatch.setenv("CARTESIA_API_KEY", "not-a-real-key")

    with caplog.at_level(logging.INFO, logger="fi.simulate.simulation.livekit_models"):
        livekit_models._cartesia_tts(
            TTSConfig(
                provider="cartesia",
                model="sonic-3",
                voice="abc",
                speed=1.12,
                emotion=["anger:low"],
            ),
            http_session=None,
        )

    said = caplog.text
    assert "voice=abc" in said
    assert "speed=1.12" in said
    assert "anger:low" in said


def test_every_emotion_we_can_emit_is_one_cartesia_accepts():
    """A level form ("positivity:high") or one of sonic-3's named emotions; nothing invented."""
    from fi.alk.harness.simulator_voice import (
        _CARTESIA_EMOTION_LEVELS,
        _CARTESIA_EMOTION_NAMES,
        _CARTESIA_NAMED_EMOTIONS,
        _PERSONALITY_EMOTION,
        persona_emotion,
    )

    assert _CARTESIA_NAMED_EMOTIONS == {"outraged"}
    for _words, emotion in _PERSONALITY_EMOTION:
        if emotion in _CARTESIA_NAMED_EMOTIONS:
            continue
        name, _, level = emotion.partition(":")
        assert name in _CARTESIA_EMOTION_NAMES, emotion
        assert level in _CARTESIA_EMOTION_LEVELS, emotion

    assert persona_emotion({"personality": "Something nobody mapped"}) == []
    assert persona_emotion({}) == []
    assert persona_emotion(None) == []


def test_an_angry_caller_is_voiced_angry_and_an_impatient_one_agitated():
    from fi.alk.harness.simulator_voice import persona_emotion, persona_speech_rate

    assert persona_emotion({"personality": "Frustrated and short"}) == ["outraged"]
    assert persona_emotion({"personality": "Furious"}) == ["outraged"]
    assert persona_emotion({"personality": "Impatient and direct"}) == ["outraged"]
    assert persona_emotion({"personality": "Emotional"}) == ["outraged"]
    assert (
        persona_speech_rate({"name": "Priya Sundaram", "personality": "Frustrated"})
        >= 1.12
    )
    assert (
        persona_speech_rate({"name": "Priya Sundaram", "personality": "Emotional"})
        >= 1.12
    )


def test_a_callers_voice_follows_their_age_group_and_gender():
    from fi.alk.harness.simulator_voice import _CARTESIA_AGE_VOICES, cartesia_voice_for

    for age_group, band in (
        ("13-17", "young"),
        ("18-25", "young"),
        ("50-60", "mature"),
        ("60+", "elderly"),
    ):
        for gender in ("female", "male"):
            persona = {
                "name": "Alex Morgan",
                "gender": gender,
                "age_group": age_group,
                "accent": "American",
            }
            assert cartesia_voice_for(persona) in _CARTESIA_AGE_VOICES[band][gender], (
                age_group,
                gender,
            )

    middle = {
        "name": "Alex Morgan",
        "gender": "male",
        "age_group": "40-50",
        "accent": "American",
    }
    assert all(
        cartesia_voice_for(middle) not in voices["male"]
        for voices in _CARTESIA_AGE_VOICES.values()
    )


def test_an_angry_caller_gets_a_voice_recorded_angry_unless_elderly():
    from fi.alk.harness.simulator_voice import _CARTESIA_AGE_VOICES, cartesia_voice_for

    angry = {
        "name": "Alex Morgan",
        "gender": "female",
        "age_group": "32-40",
        "accent": "Canadian",
        "personality": "Frustrated",
    }
    assert cartesia_voice_for(angry) in _CARTESIA_AGE_VOICES["angry"]["female"]
    older = {**angry, "gender": "male", "age_group": "60+"}
    assert cartesia_voice_for(older) in _CARTESIA_AGE_VOICES["elderly"]["male"]


def test_a_voice_cartesia_no_longer_serves_falls_back_to_the_next(monkeypatch):
    from fi.alk.harness import simulator_voice
    from fi.alk.harness.simulator_voice import (
        _CARTESIA_DEFAULT_VOICES,
        _cartesia_voice_candidates,
        served_cartesia_voice,
    )

    persona = {
        "name": "Alex Morgan",
        "gender": "male",
        "age_group": "60+",
        "accent": "American",
    }
    first, second = _cartesia_voice_candidates(persona)[:2]

    monkeypatch.setattr(
        simulator_voice, "_cartesia_voice_served", lambda voice, key: voice != first
    )
    assert served_cartesia_voice(persona) == second

    monkeypatch.setattr(
        simulator_voice, "_cartesia_voice_served", lambda voice, key: False
    )
    assert served_cartesia_voice(persona) == _CARTESIA_DEFAULT_VOICES["male"]
    assert (
        served_cartesia_voice({**persona, "gender": "female"})
        == _CARTESIA_DEFAULT_VOICES["female"]
    )

    # A check that cannot reach Cartesia keeps the caller's own voice.
    monkeypatch.setattr(
        simulator_voice, "_cartesia_voice_served", lambda voice, key: None
    )
    assert served_cartesia_voice(persona) == first


def test_the_voice_check_uses_the_calls_own_key_and_retries_without_one(monkeypatch):
    from fi.alk.harness import simulator_voice
    from fi.alk.harness.simulator_voice import (
        _cartesia_voice_candidates,
        served_cartesia_voice,
    )

    persona = {
        "name": "Priya Nair",
        "gender": "female",
        "age_group": "40-50",
        "accent": "Indian",
    }
    first, second = _cartesia_voice_candidates(persona)[:2]
    asked = []

    def urlopen(request, timeout):
        asked.append(
            (request.full_url.rsplit("/", 1)[-1], request.get_header("X-api-key"))
        )
        if request.full_url.endswith(first):
            raise simulator_voice.urllib.error.HTTPError(
                request.full_url, 404, "gone", {}, None
            )
        return contextlib.nullcontext(SimpleNamespace(status=200))

    monkeypatch.delenv("CARTESIA_API_KEY", raising=False)
    monkeypatch.setattr(simulator_voice, "_SERVED", {})
    monkeypatch.setattr(simulator_voice.urllib.request, "urlopen", urlopen)

    # No key for the call (a gateway-relayed call): nothing is asked and nothing is remembered.
    assert served_cartesia_voice(persona, "") == first
    assert asked == [] and simulator_voice._SERVED == {}

    # The call's own key is used though this process has none.
    assert served_cartesia_voice(persona, "call-key") == second
    assert asked == [(first, "call-key"), (second, "call-key")]


def test_a_refusal_other_than_not_found_keeps_the_voice_and_is_asked_again(monkeypatch):
    from fi.alk.harness import simulator_voice
    from fi.alk.harness.simulator_voice import (
        _cartesia_voice_candidates,
        served_cartesia_voice,
    )

    persona = {
        "name": "Priya Nair",
        "gender": "female",
        "age_group": "40-50",
        "accent": "Indian",
    }
    first = _cartesia_voice_candidates(persona)[0]
    codes = iter([400, 401, 404])

    def urlopen(request, timeout):
        raise simulator_voice.urllib.error.HTTPError(
            request.full_url, next(codes), "no", {}, None
        )

    monkeypatch.setattr(simulator_voice, "_SERVED", {})
    monkeypatch.setattr(simulator_voice.urllib.request, "urlopen", urlopen)
    # A bad request or a refused key says nothing about the voice: it is kept and not remembered.
    assert served_cartesia_voice(persona, "k") == first
    assert served_cartesia_voice(persona, "k") == first
    assert simulator_voice._SERVED == {}
    assert simulator_voice._cartesia_voice_served(first, "k") is False


def test_an_unreadable_voice_age_table_is_logged_and_skipped(monkeypatch, caplog):
    from fi.alk.harness import simulator_voice

    simulator_voice._cartesia_voice_ages.cache_clear()
    monkeypatch.setattr(
        simulator_voice.Path, "read_text", lambda self, encoding=None: "{not json"
    )
    try:
        with caplog.at_level("ERROR", logger=simulator_voice.logger.name):
            assert simulator_voice._cartesia_voice_ages() == {}
        assert "cartesia_voice_ages_unreadable" in caplog.text
    finally:
        monkeypatch.undo()
        simulator_voice._cartesia_voice_ages.cache_clear()
    assert simulator_voice._cartesia_voice_ages()


def test_every_fallback_voice_is_the_callers_gender():

    from fi.alk.harness import simulator_voice
    from fi.alk.harness.simulator_voice import (
        _cartesia_catalog,
        _cartesia_voice_candidates,
    )

    catalog = _cartesia_catalog()
    by_gender = {
        g: {one for lang in catalog.values() for one in lang.get(g, [])}
        for g in ("female", "male")
    }
    for gender in ("female", "male"):
        by_gender[gender] |= {simulator_voice._CARTESIA_DEFAULT_VOICES[gender]}
        for band in simulator_voice._CARTESIA_AGE_VOICES.values():
            by_gender[gender] |= set(band[gender])
        by_gender[gender] |= set(
            simulator_voice._CARTESIA_EMOTION_VOICES.get(gender, ())
        )
        for persona in (
            {
                "name": "Alex Morgan",
                "gender": gender,
                "age_group": "60+",
                "accent": "American",
            },
            {
                "name": "Alex Morgan",
                "gender": gender,
                "personality": "Frustrated",
                "accent": "Neutral",
            },
            {"name": "Lucia Gomez", "gender": gender, "languages": ["Spanish"]},
        ):
            assert set(_cartesia_voice_candidates(persona)) <= by_gender[gender], (
                persona
            )


def test_an_angry_caller_is_louder_and_a_calm_one_keeps_the_default(monkeypatch):
    from fi.alk.harness.simulator_voice import simulator_definition

    monkeypatch.setenv("CARTESIA_API_KEY", "not-a-real-key")
    angry = simulator_definition(
        lambda name: "", {"name": "Dana Price", "personality": "Emotional"}
    )
    calm = simulator_definition(
        lambda name: "",
        {"name": "Dana Price", "personality": "Friendly and cooperative"},
    )
    assert angry.tts.volume == 1.4
    assert calm.tts.volume is None


def test_an_emotional_caller_does_not_ask_to_go_one_step_at_a_time():
    from fi.alk.harness.simulator_voice import caller_habit

    assert "one step at a time" not in caller_habit({"personality": "Emotional"})
    assert "one step at a time" in caller_habit({"personality": "Anxious"})


def test_anger_voices_apply_only_to_american_english():
    from fi.alk.harness.simulator_voice import _CARTESIA_AGE_VOICES, cartesia_voice_for

    angry = {one for voices in _CARTESIA_AGE_VOICES["angry"].values() for one in voices}
    for persona in (
        {
            "name": "Alex Morgan",
            "gender": "male",
            "age_group": "32-40",
            "accent": "British",
            "personality": "Frustrated",
        },
        {
            "name": "Lucia Gomez",
            "gender": "female",
            "age_group": "40-50",
            "languages": ["Spanish"],
            "personality": "Frustrated",
        },
    ):
        assert cartesia_voice_for(persona) not in angry, persona


def _callers_in_every_language_and_accent(age_group):
    from fi.alk.harness.simulator_voice import _cartesia_catalog

    for gender in ("female", "male"):
        for name in (
            "Alex Morgan",
            "Priya Nair",
            "Lucia Gomez",
            "Hans Weber",
            "Mei Lin",
        ):
            for language in _cartesia_catalog():
                for personality in ("Friendly and cooperative", "Frustrated"):
                    yield {
                        "name": name,
                        "gender": gender,
                        "age_group": age_group,
                        "languages": [language],
                        "personality": personality,
                    }
            for accent in (
                "American",
                "British",
                "Australian",
                "Indian English",
                "Indian",
                "Southern",
                "Irish",
            ):
                yield {
                    "name": name,
                    "gender": gender,
                    "age_group": age_group,
                    "accent": accent,
                }


def test_an_older_caller_never_gets_a_young_voice_in_any_language():
    from fi.alk.harness.simulator_voice import (
        _cartesia_voice_ages,
        _cartesia_voice_candidates,
    )

    ages = _cartesia_voice_ages()
    for age_group in ("50-60", "60+"):
        for persona in _callers_in_every_language_and_accent(age_group):
            # Only the last resort, served when Cartesia reports every other voice gone, is exempt.
            assert all(
                ages.get(one) != "young"
                for one in _cartesia_voice_candidates(persona)[:-1]
            ), persona


def test_a_young_caller_never_gets_an_older_voice_in_any_language():
    from fi.alk.harness.simulator_voice import (
        _cartesia_voice_ages,
        _cartesia_voice_candidates,
    )

    ages = _cartesia_voice_ages()
    for age_group in ("13-17", "18-25", "25-32"):
        for persona in _callers_in_every_language_and_accent(age_group):
            assert all(
                ages.get(one) != "older" for one in _cartesia_voice_candidates(persona)
            ), persona


def test_an_older_caller_hears_their_own_language_first_then_an_english_voice_of_their_age():
    from fi.alk.harness.simulator_voice import (
        _CARTESIA_AGE_VOICES,
        _CARTESIA_LOCAL_AGE_VOICES,
        cartesia_voice_for,
    )

    def voice(**persona):
        return cartesia_voice_for(
            {"name": "Alex Morgan", "age_group": "60+", **persona}
        )

    local = _CARTESIA_LOCAL_AGE_VOICES
    assert (
        voice(gender="female", languages=["Spanish"])
        in local["es"]["elderly"]["female"]
    )
    assert (
        voice(gender="female", languages=["Hindi"]) in local["hi"]["mature"]["female"]
    )
    assert voice(gender="male", accent="British") in local["british"]["elderly"]["male"]
    assert (
        voice(gender="male", languages=["Hindi"])
        in _CARTESIA_AGE_VOICES["elderly"]["male"]
    )
    assert (
        voice(gender="female", languages=["Japanese"])
        in _CARTESIA_AGE_VOICES["elderly"]["female"]
    )
    assert (
        voice(gender="female", languages=["Tamil"])
        not in _CARTESIA_AGE_VOICES["elderly"]["female"]
    )
    assert (
        voice(gender="female", accent="British")
        in _CARTESIA_AGE_VOICES["elderly"]["female"]
    )
    assert (
        voice(gender="female", languages=["Spanish"], age_group="18-25")
        in local["es"]["young"]["female"]
    )


def test_the_american_age_pools_pick_as_before():
    from fi.alk.harness.simulator_voice import _CARTESIA_AGE_VOICES, cartesia_voice_for

    for age_group, band in (
        ("18-25", "young"),
        ("50-60", "mature"),
        ("60+", "elderly"),
    ):
        for gender in ("female", "male"):
            for name in ("Alex Morgan", "Priya Nair", "Lucia Gomez", "Hans Weber"):
                pool = _CARTESIA_AGE_VOICES[band][gender]
                expected = pool[sum(map(ord, name)) % len(pool)]
                persona = {
                    "name": name,
                    "gender": gender,
                    "age_group": age_group,
                    "accent": "American",
                }
                assert cartesia_voice_for(persona) == expected, persona


def test_the_callers_voice_speaks_their_language(monkeypatch):
    from types import SimpleNamespace

    from fi.alk.harness.simulator_voice import simulator_definition
    from fi.simulate.agent.definition import TTSConfig

    pytest.importorskip("livekit.agents")
    from fi.simulate.simulation import livekit_models

    monkeypatch.setenv("CARTESIA_API_KEY", "not-a-real-key")
    language = {
        str(languages): simulator_definition(
            lambda name: "", {"name": "Dana Price", "languages": languages}
        ).tts.language
        for languages in (
            ["Hindi"],
            ["Spanish", "English"],
            ["English"],
            ["Klingon"],
            [],
        )
    }
    assert language == {
        "['Hindi']": "hi",
        "['Spanish', 'English']": "es",
        "['English']": "en",
        "['Klingon']": None,
        "[]": None,
    }

    captured = {}
    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda name: SimpleNamespace(TTS=lambda **kw: captured.update(kw)),
    )
    livekit_models._cartesia_tts(
        TTSConfig(provider="cartesia", model="sonic-3", voice="abc", language="ta"),
        None,
    )
    assert captured["language"] == "ta"
    captured.clear()
    livekit_models._cartesia_tts(
        TTSConfig(provider="cartesia", model="sonic-3", voice="abc"), None
    )
    assert "language" not in captured


def test_a_caller_takes_a_refusal_the_same_way_every_run():
    from fi.alk.harness.simulator_voice import (
        _WHEN_BLOCKED,
        _WHEN_BLOCKED_SHORT_FUSE,
        caller_when_blocked,
    )

    calm = {"name": "Priya Nair", "personality": "Friendly and cooperative"}
    assert caller_when_blocked(calm) == caller_when_blocked(dict(calm))
    assert caller_when_blocked(calm) in _WHEN_BLOCKED
    short = {"name": "Priya Nair", "personality": "Impatient and direct"}
    assert caller_when_blocked(short) in _WHEN_BLOCKED_SHORT_FUSE + _WHEN_BLOCKED
    assert caller_when_blocked(None) in _WHEN_BLOCKED


def test_emotion_voices_extend_the_english_pool_only_for_matching_accents():
    from fi.alk.harness.simulator_voice import (
        _CARTESIA_EMOTION_VOICES,
        _cartesia_catalog,
        cartesia_voice_for,
    )

    catalog = _cartesia_catalog()["en"]["female"]
    extra = [
        voice for voice in _CARTESIA_EMOTION_VOICES["female"] if voice not in catalog
    ]
    picked = {
        cartesia_voice_for({"name": "a" * n, "gender": "female", "accent": "American"})
        for n in range(1, 600)
    }
    assert set(extra) <= picked, "every added voice is reachable"
    assert set(catalog) <= picked, "no catalog voice is dropped"
    australian = {
        cartesia_voice_for(
            {"name": "a" * n, "gender": "female", "accent": "Australian"}
        )
        for n in range(1, 600)
    }
    assert not australian & set(extra)
    indian = cartesia_voice_for(
        {"name": "Caller 1", "gender": "female", "accent": "Indian"}
    )
    assert indian in _cartesia_catalog()["hi"]["female"]


def test_a_caller_brings_the_same_habits_every_run():
    from fi.alk.harness.simulator_voice import _CALL_MOVES, caller_habit, caller_moves

    careful = {"name": "Priya Nair", "personality": "Detail-oriented and cautious"}
    assert "say steps and figures back" in caller_habit(careful)
    assert caller_habit(None) == caller_habit({})
    first, second = caller_moves(careful, "billing-question")
    assert first != second and {first, second} <= set(_CALL_MOVES)
    assert caller_moves(dict(careful), "billing-question") == (first, second)


def test_two_personalities_do_not_share_one_emotional_register():
    from fi.alk.harness.simulator_voice import persona_emotion

    assert persona_emotion({"personality": "Warm and chatty"}) == ["positivity:high"]
    assert persona_emotion({"personality": "Professional and formal"}) == [
        "positivity:low"
    ]
    assert persona_emotion({"personality": "Impatient and abrupt"}) == ["outraged"]
    assert persona_emotion({"personality": "Curious and sceptical"}) == [
        "curiosity:high"
    ]


def test_the_persona_s_emotion_reaches_the_speech_provider(monkeypatch):
    from types import SimpleNamespace

    from fi.simulate.agent.definition import TTSConfig

    pytest.importorskip("livekit.agents")
    from fi.simulate.simulation import livekit_models

    captured = {}
    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda name: SimpleNamespace(TTS=lambda **kw: captured.update(kw) or "tts"),
    )
    monkeypatch.setenv("CARTESIA_API_KEY", "not-a-real-key")

    livekit_models._cartesia_tts(
        TTSConfig(
            provider="cartesia",
            model="sonic-3",
            voice="abc",
            speed=1.05,
            emotion=["anger:low"],
        ),
        http_session=None,
    )

    assert captured["emotion"] == ["anger:low"]
    assert captured["speed"] == 1.05


def test_a_persona_with_no_recognised_emotion_sends_no_emotion_key(monkeypatch):
    """An empty list must not become emotion=[] on the wire; no control is the provider default."""
    from types import SimpleNamespace

    from fi.simulate.agent.definition import TTSConfig

    pytest.importorskip("livekit.agents")
    from fi.simulate.simulation import livekit_models

    captured = {}
    monkeypatch.setattr(
        livekit_models,
        "_import_plugin",
        lambda name: SimpleNamespace(TTS=lambda **kw: captured.update(kw) or "tts"),
    )
    monkeypatch.setenv("CARTESIA_API_KEY", "not-a-real-key")

    livekit_models._cartesia_tts(
        TTSConfig(provider="cartesia", model="sonic-3", voice="abc", emotion=[]),
        http_session=None,
    )

    assert "emotion" not in captured


def test_the_closing_turn_must_carry_everything_left_to_say():
    """Rule 9 named THANKS specifically and the model did not generalise."""
    from fi.alk.harness.simulator_voice import simulator_instructions

    text = simulator_instructions("outbound", "expecting", "", "")

    assert "EVERYTHING you still" in text
    for kind in ("a thanks", "a last condition", "a reminder", "a warning", "a caveat"):
        assert kind in text, kind
    # The worked example has to show both shapes, or the rule is abstract.
    assert "make sure it stays off the list. Goodbye." in text
    assert "Say your last point BEFORE the farewell" in text
    # And the rules this must not undo.
    assert "Answer only what was asked, one fact at a time" in text
    assert "After your closing turn you say nothing further" in text


def test_a_caller_reacts_differently_across_trials_but_the_same_within_one():
    from fi.alk.harness.simulator_voice import caller_scenario

    def built(variation):
        return caller_scenario(
            name="recurring-rides",
            persona={"name": "Priya Nair", "personality": "Impatient and direct"},
            situation="You want four morning rides.",
            fixture=None,
            tts_provider="cartesia",
            variation=variation,
        ).dataset[0]

    assert built("run-a").situation == built("run-a").situation
    assert built("run-a").behavior_policy == built("run-a").behavior_policy
    trials = [built(f"run-{index}") for index in range(6)]
    assert len({persona.situation for persona in trials}) > 1
    assert (
        len({persona.behavior_policy.interruption_propensity for persona in trials}) > 1
    )


@pytest.mark.parametrize("has_build", [True, False])
def test_terminal_build_upload_uses_provisioned_bytes_when_present(tmp_path, has_build):
    build = b'{ "stores": [], "degrade_events": [] }\n'
    if has_build:
        artifacts = tmp_path / "artifacts"
        artifacts.mkdir()
        (artifacts / "build.json").write_bytes(build)
    transport = FakeTransport()
    adapter = _build_adapter(transport)

    asyncio.run(
        adapter.ensure_terminal_artifacts(
            work_directory=tmp_path, stage=HarnessStage.COMPLETED, failure=None
        )
    )

    uploaded = [
        transport.artifacts[call["url"].rstrip("/").rsplit("/", 1)[-1]]
        for call in transport.calls
        if call["headers"].get("X-Artifact-Kind") == "build"
    ]
    assert uploaded == [build if has_build else b'{"status":"build metadata unavailable"}\n']


def test_process_logs_from_close_are_uploaded_before_final_manifest():
    async def scenario():
        class LoggingProvisioner(FakeProvisioner):
            async def close(self, *, work_directory):
                await super().close(work_directory=work_directory)
                logs = work_directory / "diagnostics" / "process-logs"
                logs.mkdir(parents=True, exist_ok=True)
                (logs / "worlds-w0-agent-generation.log").write_text(
                    "sanitized process tail"
                )

        harness = _build_harness(scenarios=[], instances=1)
        harness.deps.build_provider = lambda _capabilities, _transport: (
            LoggingProvisioner(instances=1)
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK
        assert any(
            b"sanitized process tail" in body
            for body in harness.transport.artifacts.values()
        )
        digest = next(
            key
            for key, body in harness.transport.artifacts.items()
            if b"sanitized process tail" in body
        )
        entries = harness.transport.manifests[-1]["entries"]
        assert any(
            entry["artifact_id"] == "sha256:" + digest and entry["kind"] == "log"
            for entry in entries
        )

    asyncio.run(scenario())


class _ProcessLogProvisioner(FakeProvisioner):
    """Writes `count` process logs during close, as the process runtime does."""

    def __init__(self, *, count: int) -> None:
        super().__init__(instances=1)
        self._count = count

    async def close(self, *, work_directory):
        await super().close(work_directory=work_directory)
        logs = work_directory / "diagnostics" / "process-logs"
        logs.mkdir(parents=True, exist_ok=True)
        for index in range(self._count):
            (logs / f"worlds-w0-agent-{index:02d}.log").write_text(f"tail {index}")


def _process_log_harness(
    *, count: int, intercept: Callable[..., ob.TransportResponse | None]
) -> Harness:
    """One scored scenario; `intercept(method, url, headers=, data=)` may answer a call in
    place of the fake platform."""
    harness = _build_harness(
        scenarios=[FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])],
        instances=1,
    )
    harness.deps.build_provider = lambda _capabilities, _transport: (
        _ProcessLogProvisioner(count=count)
    )
    platform = harness.transport.request

    def request(method, url, *, headers, json_body=None, data=None, timeout=30.0):
        answer = intercept(method, url, headers=headers, data=data)
        if answer is not None:
            return answer
        return platform(
            method,
            url,
            headers=headers,
            json_body=json_body,
            data=data,
            timeout=timeout,
        )

    harness.transport.request = request  # type: ignore[method-assign]
    return harness


def _is_process_log(method: str, data: Any) -> bool:
    return method == "PUT" and isinstance(data, bytes) and data.startswith(b"worlds-")


def test_a_slow_channel_after_terminal_still_delivers_the_manifest_within_the_window() -> (
    None
):
    # Process-log uploads after the terminal are best-effort. On a slow channel they used to
    # spend the whole flush window, and the manifest push then failed with
    # `deadline_exceeded` before its first attempt.
    def slow_process_logs(method, url, *, headers, data):
        if _is_process_log(method, data):
            time.sleep(0.2)
        return None

    harness = _process_log_harness(count=30, intercept=slow_process_logs)
    harness.deps.flush_window_seconds = 4.0

    code = _run(harness)

    assert code == he.EXIT_OK
    assert len(harness.transport.terminal_events()) == 1
    assert len(harness.transport.manifests) == 1
    assert harness.transport.manifests[0]["complete"] is True
    uploaded = [
        body
        for body in harness.transport.artifacts.values()
        if body.startswith(b"worlds-")
    ]
    assert 0 < len(uploaded) < 30  # the process logs were cut short, not the manifest


def test_an_artifact_the_platform_refused_is_left_out_of_the_manifest() -> None:
    # A manifest entry is recorded before its upload result is known. A refused upload used to
    # stay named on the wire, and the platform then refused the whole manifest as
    # `artifact_unknown`.
    def refuse_process_logs(method, url, *, headers, data):
        if _is_process_log(method, data):
            return ob.TransportResponse(
                413,
                {
                    "error": "artifact_budget_exceeded",
                    "message": "artifact exceeds the remaining job upload budget",
                    "retryable": False,
                },
                {},
            )
        return None

    harness = _process_log_harness(count=1, intercept=refuse_process_logs)

    code = _run(harness)

    assert code == he.EXIT_OK
    assert len(harness.transport.manifests) == 1
    refused = "sha256:" + hashlib.sha256(b"worlds-w0-agent-00.log\ntail 0").hexdigest()
    wire_ids = {
        entry["artifact_id"] for entry in harness.transport.manifests[0]["entries"]
    }
    assert refused not in wire_ids
    # The offline mirror still names it: the platform's replay ingests mirrored artifacts first.
    mirror = harness.work / he.EVENTS_SPOOL_DIR_NAME / "manifest.json"
    mirror_ids = {
        entry["artifact_id"]
        for entry in json.loads(mirror.read_text(encoding="utf-8"))["entries"]
    }
    assert mirror_ids == wire_ids | {refused}


def test_a_required_artifact_whose_upload_failed_is_reuploaded_before_the_manifest() -> (
    None
):
    # The `result` artifact's only upload attempt fails. A complete manifest is refused without
    # an acknowledged `result`, so it gets one more upload from the offline mirror first.
    failed: list[str] = []

    def fail_first_result_upload(method, url, *, headers, data):
        if (
            method == "PUT"
            and headers.get("X-Artifact-Kind") == "result"
            and not failed
        ):
            failed.append(url)
            return ob.TransportResponse(
                503,
                {"error": "unavailable", "message": "try later", "retryable": True},
                {},
            )
        return None

    harness = _process_log_harness(count=0, intercept=fail_first_result_upload)
    harness.deps.retry_policy = lambda: ob.RetryPolicy(max_attempts=1)

    code = _run(harness)

    assert code == he.EXIT_OK
    assert len(failed) == 1
    assert len(harness.transport.manifests) == 1
    result_entries = [
        entry
        for entry in harness.transport.manifests[0]["entries"]
        if entry["kind"] == "result"
    ]
    assert len(result_entries) == 1
    assert result_entries[0]["artifact_id"].removeprefix("sha256:") in (
        harness.transport.artifacts
    )


def test_hosted_job_passes_sealed_bundle_to_world_factory() -> None:
    observed = []

    def bundle_writer(root):
        _write_bundle(root)
        contract = json.dumps(
            {
                "runtime": {
                    "observations": {
                        "history": {
                            "capability": "app",
                            "path": "/history",
                            "body": {"operation": "read"},
                        }
                    }
                }
            }
        ).encode()
        (root / "contract.json").write_bytes(contract)
        path = root / "manifest.json"
        body = json.loads(path.read_text())
        body["files"].append(
            {
                "path": "contract.json",
                "sha256": hashlib.sha256(contract).hexdigest(),
                "size": len(contract),
            }
        )
        body["digest"] = seal_bundle_v2(EnvironmentBundleV2.model_validate(body))
        path.write_text(json.dumps(body))

    async def scenario():
        harness = _build_harness(
            scenarios=[FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])],
            bundle_writer=bundle_writer,
        )

        def build_factory(work_directory, bundle_dir, **_kwargs):
            factory = he.HostedEntrypointDeps().build_world_factory(
                work_directory, bundle_dir
            )
            observed.append(
                (work_directory, bundle_dir, factory._observations["history"].path)
            )
            return FakeWorldFactory()

        harness.deps.build_world_factory = build_factory
        assert (
            await he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )
            == he.EXIT_OK
        )
        assert observed == [(harness.work, harness.bundle_dir, "/history")]

    asyncio.run(scenario())


def test_hosted_compose_bootstrap_failure_stops_before_bundle_or_provision(monkeypatch):
    harness = _build_harness(scenarios=[])

    def reject(job, source):
        assert source == harness.source
        raise he.BrokerError("compose_bootstrap_source_changed")

    monkeypatch.setattr(he, "initialize_hosted_compose", reject)
    assert _run(harness) == he.EXIT_OK
    assert harness.provisioner.provision_calls == 0
    terminal = harness.transport.terminal_events()
    assert len(terminal) == 1
    assert terminal[0]["payload"]["failure"]["code"] == "compose_bootstrap_failed"


def test_unverified_compose_environment_does_not_enable_hosted_execution(monkeypatch):
    harness = _build_harness(scenarios=[])
    monkeypatch.setenv("ALK_COMPOSE_BROKER_SOCKET", "/tmp/untrusted.sock")
    monkeypatch.setattr(he, "initialize_hosted_compose", lambda job, source: None)
    original = he.preflight_bundle
    observed = []

    def preflight(*args, **kwargs):
        observed.append(kwargs["allow_compose"])
        return original(*args, **kwargs)

    monkeypatch.setattr(he, "preflight_bundle", preflight)
    assert _run(harness) == he.EXIT_OK
    assert observed == [False]


def test_hosted_compose_uses_broker_and_observation_world(monkeypatch):
    harness = _build_harness(scenarios=[])
    broker_path = Path("/run/alk-compose/broker.sock")
    monkeypatch.setattr(
        he, "initialize_hosted_compose", lambda job, source: broker_path
    )
    monkeypatch.setenv("ALK_COMPOSE_BROKER_SOCKET", str(broker_path))
    manifest, directory = harness.deps.bundle_source.load(
        he.load_job(harness.job_path),
        source=harness.source,
        work_directory=harness.work,
    )
    manifest = manifest.model_copy(
        update={
            "runtime": manifest.runtime.model_copy(
                update={"kind": he.RuntimeKindV2.COMPOSE, "document": "compose.json"}
            )
        }
    )

    class BundleSource:
        def load(self, *args, **kwargs):
            return manifest, directory

    harness.deps.bundle_source = BundleSource()
    monkeypatch.setattr(he, "preflight_bundle", lambda *args, **kwargs: None)
    selected = []

    def broker(path):
        assert path == broker_path
        selected.append("broker")
        return harness.provisioner

    def world(path):
        assert path == directory
        selected.append("observation")
        return FakeWorldFactory()

    monkeypatch.setattr(he, "ComposeBrokerClient", broker)
    monkeypatch.setattr(he, "ObservationWorldFactory", world)
    assert _run(harness) == he.EXIT_OK
    assert selected == ["broker", "observation"]
    assert harness.provisioner.provision_calls == 1
    assert harness.provisioner.closed


def test_a_scenario_start_reaches_the_platform_as_the_call_starts() -> None:
    """Not held for the receipt: a call the person stops mid-way is known to be in flight while its seal is waited on."""
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    asyncio.run(
        adapter.scenario_started(scenario_key="s1", world_index=0, scenario_attempt=1)
    )
    assert [record["type"] for record in transport.event_records] == [
        "scenario_started"
    ]


def test_a_placed_call_reaches_the_platform_with_its_provider_id_while_live() -> None:
    """Sent as the call is placed, not with its receipt: a stop checks this call with its provider by id."""
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    asyncio.run(adapter.call_connected(scenario_key="s1", provider_call_id="call-1"))
    assert [
        (record["type"], record["payload"]) for record in transport.event_records
    ] == [("call_connected", {"scenario_key": "s1", "provider_call_id": "call-1"})]


def test_the_call_runner_s_hook_tells_the_platform_a_placed_call_under_its_scenario() -> (
    None
):
    class ConnectingCallRunner(FakeCallRunner):
        def __init__(
            self, adapter: he.OutboundAdapter, context: he.CallRunnerContext
        ) -> None:
            super().__init__(adapter)
            self._context = context

        async def run(
            self, scenario: FakeScenario, runtime: EnvironmentRuntime
        ) -> CallOutcome:
            assert self._context.call_connected is not None
            await self._context.call_connected(scenario.scenario_key, "call-1")
            return await super().run(scenario, runtime)

    harness = _build_harness(
        scenarios=[
            FakeScenario("voice-0", "platform-voice-0", [FakeSubGoal("holds", True)])
        ]
    )
    harness.deps.build_call_runner = ConnectingCallRunner
    assert _run(harness) == he.EXIT_OK
    assert [
        record["payload"]
        for record in harness.transport.event_records
        if record["type"] == "call_connected"
    ] == [{"scenario_key": "voice-0", "provider_call_id": "call-1"}]


def test_bad_subfolder_fails_terminal_before_compose(monkeypatch):
    from fi.alk.harness.source_folder import subfolder_not_found

    harness = _build_harness(scenarios=[])
    job = _job().model_copy(
        update={
            "source": RepositorySource(
                kind=SourceKind.GITHUB,
                repository="org/repo",
                visibility=SourceVisibility.PUBLIC,
                commit_sha="a" * 40,
                subfolder="agents/missing",
            )
        }
    )
    _write_job(harness.job_path, job)
    started: list[str] = []
    monkeypatch.setattr(
        he, "initialize_hosted_compose", lambda job, source: started.append("compose")
    )

    assert _run(harness) == he.EXIT_OK

    assert started == []
    assert harness.provisioner.provision_calls == 0
    terminal = harness.transport.terminal_events()
    assert len(terminal) == 1
    assert terminal[0]["payload"]["failure"] == {
        "domain": "agent",
        "stage": "acquiring_source",
        "code": "subfolder_not_found",
        "message": subfolder_not_found("agents/missing").message,
        "retryable": False,
        "details": {"subfolder": "agents/missing"},
    }
    assert_platform_reads(terminal[0]["payload"]["failure"])


def test_subfolder_on_a_non_github_source_fails_terminal_not_crashed(monkeypatch):
    harness = _build_harness(scenarios=[])
    body = json.loads(_job().model_dump_json())
    body["source"] = {
        "kind": "archive",
        "archive_artifact_id": "art-1",
        "subfolder": "agents/a",
    }
    harness.job_path.write_text(json.dumps(body), encoding="utf-8")
    started: list[str] = []
    monkeypatch.setattr(
        he, "initialize_hosted_compose", lambda job, source: started.append("compose")
    )

    assert _run(harness) == he.EXIT_OK

    assert started == []
    assert harness.provisioner.provision_calls == 0
    [terminal] = harness.transport.terminal_events()
    failure = terminal["payload"]["failure"]
    assert failure["domain"] == "agent"
    assert failure["stage"] == "acquiring_source"
    assert failure["code"] == "subfolder_requires_github_source"
    assert "GitHub" in failure["message"]
    assert failure["retryable"] is False
    assert failure["details"] == {"subfolder": "agents/a"}
    assert_platform_reads(failure)


def test_other_malformed_job_still_exits_crashed():
    harness = _build_harness(scenarios=[])
    body = json.loads(_job().model_dump_json())
    body["source"] = {"kind": "archive", "subfolder": ""}  # no locator: not this reason
    harness.job_path.write_text(json.dumps(body), encoding="utf-8")

    assert _run(harness) == he.EXIT_CRASHED
    assert harness.transport.terminal_events() == []


def test_a_job_malformed_otherwise_too_still_exits_crashed():
    # The folder on a non-GitHub source is reported only when it's the job's one fault.
    harness = _build_harness(scenarios=[])
    body = json.loads(_job().model_dump_json())
    body["source"] = {
        "kind": "archive",
        "archive_artifact_id": "art-1",
        "subfolder": "agents/a",
    }
    body.pop("job_id")
    harness.job_path.write_text(json.dumps(body), encoding="utf-8")

    assert _run(harness) == he.EXIT_CRASHED
    assert harness.transport.terminal_events() == []


def test_a_local_job_with_a_folder_on_another_source_still_exits_crashed():
    # load_job's own check, that the job is hosted, sits outside the model: a job failing it
    # is malformed otherwise too, so the folder isn't reported.
    harness = _build_harness(scenarios=[])
    body = json.loads(_job().model_dump_json())
    body["source"] = {
        "kind": "archive",
        "archive_artifact_id": "art-1",
        "subfolder": "agents/a",
    }
    body["execution"] = "local"
    harness.job_path.write_text(json.dumps(body), encoding="utf-8")

    assert _run(harness) == he.EXIT_CRASHED
    assert harness.transport.terminal_events() == []


def _harness_with_a_packaged_agent(
    packaged_main: bytes = b"from crewai import Crew\nCrew()\n",
    source_origin: str = "bundle",
) -> Harness:
    real_body = _base_manifest_body

    def packaged_body() -> dict[str, Any]:
        body = real_body()
        body["processes"][1]["working_directory"] = "generated/source/agent"
        body["processes"][1]["source_origin"] = source_origin
        return body

    files = {
        **_scenario_doc_files(
            "passing",
            scenario_key="passing",
            scenario_id="platform-passing",
            sub_goals=["holds"],
            checks={"holds": "def check(world, calls):\n    return None\n"},
        ),
        "contract.json": json.dumps({"agent": "crew-bot", "tools": []}).encode("utf-8"),
        "generated/source/agent/main.py": packaged_main,
    }
    with mock.patch.dict(globals(), {"_base_manifest_body": packaged_body}):
        return _build_harness(
            scenarios=[],
            instances=1,
            use_default_scenario_source=True,
            bundle_writer=lambda bundle_dir: _write_bundle_with_scenario_files(
                bundle_dir, files
            ),
        )


def _folder_build(harness: Harness, subfolder: str = "agents/a") -> None:
    """Make ``harness`` a build of the folder ``subfolder``; its saved contract names no folder."""
    (harness.source / subfolder).mkdir(parents=True)
    (harness.source / subfolder / "main.py").write_text("x = 1\n", encoding="utf-8")
    body = json.loads(harness.job_path.read_text(encoding="utf-8"))
    body["source"]["subfolder"] = subfolder
    harness.job_path.write_text(json.dumps(body), encoding="utf-8")


def _failed_document_terminal(harness: Harness) -> dict[str, Any]:
    assert _run(harness) == he.EXIT_OK
    assert [
        body for _, body in harness.transport.scenarios_calls if "agent" in body
    ] == []
    [terminal] = harness.transport.terminal_events()
    return terminal["payload"]["failure"]


def test_a_folder_build_whose_document_fails_fails_with_the_builds_own_code() -> None:
    harness = _harness_with_a_packaged_agent()
    _folder_build(harness)

    failure = _failed_document_terminal(harness)

    assert failure["domain"] == "agent"
    assert failure["code"] == "agent_invalid"
    assert failure["stage"] == "validating_scenarios"
    assert "agent_invalid" in failure["message"]
    assert_platform_reads(failure)


def test_a_folder_build_whose_document_raises_otherwise_fails_agent_document_failed() -> (
    None
):
    harness = _harness_with_a_packaged_agent()
    _folder_build(harness)

    with mock.patch.object(
        scenario_source_module,
        "authored_agent_document",
        side_effect=RuntimeError("boom /secret"),
    ):
        failure = _failed_document_terminal(harness)

    assert failure["domain"] == "agent"
    assert failure["code"] == "agent_document_failed"
    assert "secret" not in failure["message"]
    assert_platform_reads(failure)


def test_a_build_without_a_folder_keeps_going_without_the_document() -> None:
    harness = _harness_with_a_packaged_agent()
    with mock.patch.object(
        scenario_source_module,
        "authored_agent_document",
        side_effect=RuntimeError("boom"),
    ):
        assert _run(harness) == he.EXIT_OK

    assert [
        body for _, body in harness.transport.scenarios_calls if "agent" in body
    ] == []
    assert harness.transport.scenarios_calls
    assert not any(
        event["payload"].get("failure") for event in harness.transport.terminal_events()
    )


def _posted_framework(harness: Harness) -> dict[str, Any]:
    [document] = [
        body["agent"]["agent"]
        for _, body in harness.transport.scenarios_calls
        if "agent" in body
    ]
    return document["extension"]["framework"]


def _install_crewai(package_dir: Path) -> None:
    dist_info = (
        package_dir
        / ".venv"
        / "lib"
        / "python3.12"
        / "site-packages"
        / "crewai-0.86.0.dist-info"
    )
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_bytes(
        b"Metadata-Version: 2.1\nName: crewai\nVersion: 0.86.0\n"
    )


def _framework_log_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("framework")
    ]


def test_run_job_gives_bundle_source_its_folders(caplog) -> None:
    async def scenario() -> None:
        harness = _harness_with_a_packaged_agent()
        _install_crewai(harness.work / "build" / "agent")

        with mock.patch.object(
            he, "framework_folders_for", wraps=he.framework_folders_for
        ) as folders_for:
            code = await he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )

        assert code == he.EXIT_OK
        assert _posted_framework(harness) == {"name": "crewai", "version": "0.86.0"}
        assert folders_for.call_args.kwargs["source"] == harness.source
        lines = _framework_log_lines(caplog)
        assert any("name=crewai" in line for line in lines)
        assert not any("0.86.0" in line for line in lines)

    with caplog.at_level("INFO", logger="fi.alk.harness"):
        asyncio.run(scenario())


def test_run_job_gives_repository_source_its_folders(caplog) -> None:
    async def scenario() -> None:
        # The crew only in `source`: scanning the bundle's copy would find none.
        harness = _harness_with_a_packaged_agent(
            packaged_main=b"print('plain')\n", source_origin="repository"
        )
        agent = harness.source / "generated" / "source" / "agent"
        agent.mkdir(parents=True)
        (agent / "main.py").write_text(
            "from crewai import Crew\nCrew()\n", encoding="utf-8"
        )
        _install_crewai(harness.work / "build" / "agent")

        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )

        assert code == he.EXIT_OK
        assert _posted_framework(harness) == {"name": "crewai", "version": "0.86.0"}

    with caplog.at_level("INFO", logger="fi.alk.harness"):
        asyncio.run(scenario())


def test_folder_step_failure_keeps_the_run_going(caplog) -> None:
    secret = "/customer/private/path"

    async def scenario() -> None:
        # The crew only in `source`, and a version where each wrong fallback would read
        # one: the fallback is the source, with no build tree.
        harness = _harness_with_a_packaged_agent(packaged_main=b"print('plain')\n")
        (harness.source / "main.py").write_text(
            "from crewai import Crew\nCrew()\n", encoding="utf-8"
        )
        _install_crewai(harness.work / "build" / "agent")
        _install_crewai(harness.work)

        with mock.patch.object(
            he, "framework_folders_for", side_effect=RuntimeError(secret)
        ):
            code = await he.run_job(
                harness.job_path, harness.source, harness.output, deps=harness.deps
            )

        assert code == he.EXIT_OK
        assert _posted_framework(harness) == {"name": "crewai", "version": None}
        assert len(harness.transport.terminal_events()) == 1
        lines = _framework_log_lines(caplog)
        assert any("class=RuntimeError" in line for line in lines)
        assert not any(secret in line for line in lines)

    with caplog.at_level("INFO", logger="fi.alk.harness"):
        asyncio.run(scenario())


# -- TH-9491: URL credentials never reach the judge or the job's events -------------------------

_TH9491_URL = "https://bot:hunter2@hooks.example/v1?key=sk-1#frag"


@pytest.mark.parametrize("where", ["job_prompt", "excerpt", "summary", "rule"])
def test_the_judge_text_loses_url_credentials_wherever_the_url_is(
    tmp_path: Path, where: str
) -> None:
    """B4: the job's own prompt, the excerpt, the summary or a rule."""
    said = f"Post to {_TH9491_URL} after."
    body = {
        "system_prompt_excerpt": said if where == "excerpt" else "Take orders.",
        "one_liner": said if where == "summary" else "Takes orders",
        "hard_constraints": [said if where == "rule" else "Be brief"],
    }
    (tmp_path / "contract.json").write_text(json.dumps(body), encoding="utf-8")
    config = {"target_system_prompt": said} if where == "job_prompt" else {}
    job = SimpleNamespace(agent=SimpleNamespace(config=config))

    text = he._agent_instructions(job, tmp_path)

    assert "Post to https://hooks.example/v1 after." in text
    assert "hunter2" not in text and "sk-1" not in text


def test_activity_events_in_the_job_response_lose_url_credentials(
    tmp_path, monkeypatch
):
    """B16 (plan v5.1 §W8a): harness.activity events, which /v1/jobs/{id} returns."""
    from fi.alk.harness import cli
    from fi.alk.harness.session import Event

    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"

    async def reading(_args):
        cli._render_observable(
            Event(
                kind="tool",
                text=f"grep found: hook = '{_TH9491_URL}'",
                tool="grep",
                detail={
                    "stage": "understand",
                    "target": _TH9491_URL,
                    "path": "agent.py",
                },
            )
        )
        return 78

    monkeypatch.setattr(cli, "_understand", reading)
    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _: None)
    monkeypatch.setattr(cli, "_AUTO_EVENT_SINK", None)
    args = SimpleNamespace(
        path=str(source),
        out=str(output),
        name="fixture",
        kind="repo",
        count=2,
        model=None,
        authoring_only=True,
        job=HarnessJob(
            job_id="events",
            run_id="events",
            execution="local",
            source={"kind": "local_repository", "local_path": str(source)},
            agent={"connector": "auto"},
            scenario_count=2,
            metadata={"generic_harness_v1": True},
        ),
        runtime_readiness=None,
    )

    assert asyncio.run(cli._auto(args)) == 78

    events = (output / "harness-events.jsonl").read_text(encoding="utf-8")
    [activity] = [
        json.loads(line)
        for line in events.splitlines()
        if json.loads(line).get("type") == "harness.activity"
    ]
    payload = activity["payload"]
    assert payload["text"] == "grep found: hook = 'https://hooks.example/v1"
    assert payload["detail"] == {
        "target": "https://hooks.example/v1",
        "path": "agent.py",
    }
    assert "hunter2" not in events and "sk-1" not in events


def test_a_tool_result_is_cleaned_before_it_is_cut_at_600_characters():
    """TH-9500 X1 (plan v1.1 section 6, r1 M1): session.py:388 cleans before it cuts, so a key
    past character 597 is masked whole, and a query URL before it can't move the cut rules."""
    from fi.alk.harness.backends.base import SessionSpec, ToolReturned
    from fi.alk.harness.session import RESULT, Stage, Turn

    key = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    # Cut first, 6 of the key's characters would be left before the "...": too few for the
    # rule that masks a key cut short.
    text = "see https://h.example/x?a=1 then " + "y " * 277 + key
    assert text.index(key) + len("ghp_A1b2C3") == 597
    stage = Stage(SessionSpec(system_prompt=""), name="understand")

    [event] = stage._events(ToolReturned(id="c1", text=text), Turn())

    assert event.kind == RESULT
    assert "A1b2C3" not in event.text
    assert event.text == "see https://h.example/x then " + "y " * 277 + "[redacted]"


def test_the_activity_printed_to_stdout_loses_url_credentials(capsys, monkeypatch):
    """Change review r1, A-H1: the platform keeps the tail of the guest's stdout."""
    from fi.alk.harness import cli
    from fi.alk.harness.session import Event

    monkeypatch.setattr(cli, "_AUTO_EVENT_SINK", None)
    cli._render_observable(
        Event(
            kind="tool",
            tool="grep",
            detail={"stage": "understand", "target": _TH9491_URL},
        )
    )
    cli._render_observable(
        Event(kind="result", text=f"agent.py:3: hook = {_TH9491_URL}\nagent.py:4: ok")
    )
    cli._render_observable(
        Event(kind="text", text=f"The agent posts to {_TH9491_URL} after.")
    )

    printed = capsys.readouterr().out
    assert "hunter2" not in printed and "bot:" not in printed
    assert "sk-1" not in printed and "key=" not in printed and "frag" not in printed
    assert "  [grep https://hooks.example/v1" in printed
    assert (
        "  > agent.py:3: hook = https://hooks.example/v1\n  > agent.py:4: ok" in printed
    )
    assert "The agent posts to https://hooks.example/v1 after." in printed


def test_the_job_masks_every_value_in_spans_but_the_platform_settings(
    monkeypatch,
) -> None:
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from fi.alk.harness import observability

    harness = _build_harness(
        scenarios=[
            FakeScenario("passing", "platform-passing", [FakeSubGoal("holds", True)])
        ]
    )
    harness.deps.secrets_path.write_text(
        json.dumps(
            {
                "CUSTOMER_DSN": "customer-dsn-value-1234567890",
                "OPENAI_API_KEY": "sk-customer-FAKE-AAAA2222",
                "GOOGLE_CLOUD_PROJECT": "cust-gcp-proj-fake-778899",
            }
        ),
        encoding="utf-8",
    )
    harness.deps.simulator_secrets_path = harness.tmp / "simulator-secrets.json"
    # The gateway's values: credentials among models and the Observe project, one name the customer
    # also declared, and a value under a name not on the settings list.
    harness.deps.simulator_secrets_path.write_text(
        json.dumps(
            {
                "AGENTCC_API_KEY": "agentcc-key-1234567890",
                "OPENAI_API_KEY": "sk-platform-FAKE-BBBB2222",
                "SIP_OUTBOUND_FROM_NUMBER": "+15550109988",
                "ALK_HARNESS_MODEL": "vertex_ai/claude-sonnet-4-5",
                "SIMULATOR_LLM_MODEL": "gemini-2.5-flash-lite",
                "FI_HARNESS_PROJECT": "hosted-harness-prod",
                "GOOGLE_CLOUD_PROJECT": "platform-project-1",
            }
        ),
        encoding="utf-8",
    )
    handed: list[tuple[str, ...]] = []

    def begin(job_id, run_id, context=None, secret_values=()):
        handed.append(tuple(secret_values))

    monkeypatch.setattr(observability, "begin", begin)

    with mock.patch.dict(os.environ):
        assert _run(harness) == he.EXIT_OK

    assert len(handed) == 1
    memory = InMemorySpanExporter()
    provider = TracerProvider(
        resource=Resource({"project_name": "hosted-harness-prod"})
    )
    provider.add_span_processor(SimpleSpanProcessor(memory))
    with provider.get_tracer("test").start_as_current_span(
        "llm",
        attributes={
            "gen_ai.request.model": "vertex_ai/claude-sonnet-4-5",
            "llm.model_name": "gemini-2.5-flash-lite",
            "input.value": "a agentcc-key-1234567890 b customer-dsn-value-1234567890 "
            "c sk-customer-FAKE-AAAA2222 d cust-gcp-proj-fake-778899 "
            "e sk-platform-FAKE-BBBB2222 f +15550109988",
        },
    ):
        pass
    sink = InMemorySpanExporter()
    observability._CleaningExporter(sink, handed[0]).export(memory.get_finished_spans())

    (copy,) = sink.get_finished_spans()
    assert copy.attributes["gen_ai.request.model"] == "vertex_ai/claude-sonnet-4-5"
    assert copy.attributes["llm.model_name"] == "gemini-2.5-flash-lite"
    assert copy.resource.attributes["project_name"] == "hosted-harness-prod"
    assert copy.attributes["input.value"] == "a *** b *** c *** d *** e *** f ***"


def test_a_transcript_upload_the_platform_did_not_take_is_tried_again_before_the_receipt_drops_it() -> (
    None
):
    # A backend restarted mid-run refused a transcript upload; the receipt used to drop the transcript at once.
    from types import SimpleNamespace

    class Flaky:
        def __init__(self, real: Any, fails: int) -> None:
            self.real, self.fails = real, fails

        def upload(self, digest: str, data: bytes, **kwargs: Any) -> Any:
            if self.fails > 0:
                self.fails -= 1
                down = ob.ChannelError(
                    ob.ChannelOutcome.CHANNEL_FAILED,
                    None,
                    "channel_failed",
                    "backend restarting",
                )
                return SimpleNamespace(error=down)
            return self.real.upload(digest, data, **kwargs)

    async def receipt_after(fails: int) -> tuple[dict[str, Any], FakeTransport]:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        adapter._artifacts = Flaky(adapter._artifacts, fails)
        adapter._upload_retry_backoff = (0.0, 0.0)
        transcript = await adapter.upload_artifact(
            b'{"messages": []}', kind=ob.ArtifactKind.TRANSCRIPT, scenario_key="s1"
        )

        class Call:
            started_at = "2026-01-01T00:00:00.000Z"
            ended_at = "2026-01-01T00:00:01.000Z"
            duration_ms = 1000
            turns = 1
            transcript_artifact = transcript
            recording_artifacts = ()

        await adapter.receipt(
            ResultReceipt(
                scenario_key="s1",
                scenario_id="platform-s1",
                scenario_attempt=1,
                world_index=0,
                status="passed",
                sub_goals=(),
                evaluations=(),
                call=Call(),
                failure=None,
            )
        )
        return transport.receipts[("job-1", "s1")], transport

    body, transport = asyncio.run(receipt_after(fails=2))
    assert body["call"]["transcript_artifact"] is not None
    assert body["call"]["transcript_artifact"].split(":", 1)[1] in transport.artifacts
    # Refused through every retry: only then is it left out of the receipt.
    body, _ = asyncio.run(receipt_after(fails=10))
    assert body["call"]["transcript_artifact"] is None

    # A refusal that is final (an item the platform will never take) is not queued to try again.
    async def refused_for_good() -> tuple[str | None, int]:
        adapter = _build_adapter(FakeTransport())

        class Refusing:
            def upload(self, *_args: Any, **_kwargs: Any) -> Any:
                final = ob.ChannelError(
                    ob.ChannelOutcome.PERMANENT_ITEM,
                    None,
                    "artifact_budget_exceeded",
                    "too big",
                )
                return SimpleNamespace(error=final)

        adapter._artifacts = Refusing()
        said = await adapter.upload_artifact(
            b"x", kind=ob.ArtifactKind.TRANSCRIPT, scenario_key="s1"
        )
        return said, len(adapter._failed_uploads)

    assert asyncio.run(refused_for_good()) == (None, 0)


def test_a_receipt_retries_only_within_the_best_effort_window_and_skips_an_upload_another_retry_took() -> (
    None
):
    from types import SimpleNamespace

    down = ob.ChannelError(
        ob.ChannelOutcome.CHANNEL_FAILED, None, "channel_failed", "backend restarting"
    )

    class Down:
        def __init__(self) -> None:
            self.calls = 0

        def upload(self, *_args: Any, **_kwargs: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(error=down)

    async def window_spent() -> tuple[dict[str, Any], int]:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        adapter._artifacts = Down()
        adapter._upload_retry_backoff = (600.0,)
        adapter.best_effort_deadline = lambda: time.monotonic() - 1
        transcript = await adapter.upload_artifact(
            b"{}", kind=ob.ArtifactKind.TRANSCRIPT, scenario_key="s1"
        )

        class Call:
            started_at = "2026-01-01T00:00:00.000Z"
            ended_at = "2026-01-01T00:00:01.000Z"
            duration_ms = 1000
            turns = 1
            transcript_artifact = transcript
            recording_artifacts = ()

        receipt = ResultReceipt(
            scenario_key="s1",
            scenario_id="platform-s1",
            scenario_attempt=1,
            world_index=0,
            status="passed",
            sub_goals=(),
            evaluations=(),
            call=Call(),
            failure=None,
        )
        await asyncio.wait_for(adapter.receipt(receipt), timeout=5)
        return transport.receipts[("job-1", "s1")], len(adapter._failed_uploads)

    body, still_queued = asyncio.run(window_spent())
    # No wait past the window: dropped from this receipt, still queued for the final flush.
    assert body["call"]["transcript_artifact"] is None and still_queued == 1

    # Mid-run, before any flush window, a receipt waits at most one backoff step, never the whole ladder.
    async def mid_run() -> tuple[dict[str, Any], int]:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        down_now = Down()
        adapter._artifacts = down_now
        adapter._upload_retry_backoff = (0.05, 600.0)
        assert adapter.best_effort_deadline() is None
        transcript = await adapter.upload_artifact(
            b"{}", kind=ob.ArtifactKind.TRANSCRIPT, scenario_key="s1"
        )

        class Call:
            started_at = "2026-01-01T00:00:00.000Z"
            ended_at = "2026-01-01T00:00:01.000Z"
            duration_ms = 1000
            turns = 1
            transcript_artifact = transcript
            recording_artifacts = ()

        receipt = ResultReceipt(
            scenario_key="s1",
            scenario_id="platform-s1",
            scenario_attempt=1,
            world_index=0,
            status="passed",
            sub_goals=(),
            evaluations=(),
            call=Call(),
            failure=None,
        )
        await asyncio.wait_for(adapter.receipt(receipt), timeout=5)
        return transport.receipts[("job-1", "s1")], down_now.calls

    body, tries = asyncio.run(mid_run())
    # The first upload, a try at once and one after the first step: never the 600 s one.
    assert body["call"]["transcript_artifact"] is None and tries == 3

    async def taken_meanwhile() -> set[str]:
        adapter = _build_adapter(FakeTransport())
        adapter._upload_retry_backoff = ()
        adapter._failed_uploads = {
            "a": (b"a", ob.ArtifactKind.TRANSCRIPT, "s1"),
            "b": (b"b", ob.ArtifactKind.TRANSCRIPT, "s1"),
        }

        class TakesTheOther:
            def upload(self, digest: str, *_args: Any, **_kwargs: Any) -> Any:
                adapter._failed_uploads.pop("b", None)
                return SimpleNamespace(error=None)

        adapter._artifacts = TakesTheOther()
        await adapter.retry_failed_uploads()
        return set(adapter._failed_uploads)

    assert asyncio.run(taken_meanwhile()) == set()


def test_a_receipt_s_duplicate_commits_reach_the_platform_as_a_field() -> None:
    from fi.alk.harness.hosted_scheduler import CallSummary

    async def sent(duplicates: int) -> dict[str, Any]:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        call = CallSummary(
            started_at="2026-01-01T00:00:00.000Z",
            ended_at="2026-01-01T00:00:01.000Z",
            duration_ms=1000,
            turns=1,
            duplicate_commits=duplicates,
        )
        receipt = ResultReceipt(
            scenario_key="s1",
            scenario_id="platform-s1",
            scenario_attempt=1,
            world_index=0,
            status="failed",
            sub_goals=(),
            evaluations=(),
            call=call,
            failure=None,
        )
        await asyncio.wait_for(adapter.receipt(receipt), timeout=5)
        return transport.receipts[("job-1", "s1")]

    assert asyncio.run(sent(2))["call"]["duplicate_commits"] == 2
    assert "duplicate_commits" not in asyncio.run(sent(0))["call"]


def test_a_receipt_s_text_rehearsal_mode_reaches_the_platform_and_a_spoken_call_sends_none() -> (
    None
):
    from fi.alk.harness.hosted_scheduler import CallSummary

    async def sent(mode: str | None) -> dict[str, Any]:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        call = CallSummary(
            started_at="2026-01-01T00:00:00.000Z",
            ended_at="2026-01-01T00:00:01.000Z",
            duration_ms=1000,
            turns=1,
            mode=mode,
        )
        receipt = ResultReceipt(
            scenario_key="s1",
            scenario_id="platform-s1",
            scenario_attempt=1,
            world_index=0,
            status="failed",
            sub_goals=(),
            evaluations=(),
            call=call,
            failure=None,
        )
        await asyncio.wait_for(adapter.receipt(receipt), timeout=5)
        return transport.receipts[("job-1", "s1")]

    assert asyncio.run(sent("text_rehearsal"))["call"]["mode"] == "text_rehearsal"
    assert "mode" not in asyncio.run(sent(None))["call"]


# -- Tool content masked before an upload ---------------------------------------------------------

_MASKED_KEY = "sk-proj-" + "Ab3x9Q" * 8


def _uploads(adapter: he.OutboundAdapter, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    said: list[str] = []

    async def log(*, level: str, message: str, **_: Any) -> None:
        said.append(f"{level}: {message}")

    monkeypatch.setattr(adapter, "log", log)
    return said


def test_an_uploaded_tool_trace_is_masked_and_named_by_its_masked_bytes() -> None:
    transport = FakeTransport()
    adapter = _build_adapter(transport, extra_secret_values=("declared-" + "Zq7" * 5,))
    line = {
        "name": "fetch",
        "arguments": {"password": "plainpass1"},
        "result": "declared-" + "Zq7" * 5,
    }
    raw = json.dumps(line, sort_keys=True).encode()

    artifact_id = asyncio.run(
        adapter.upload_artifact(raw, kind=ob.ArtifactKind.TOOL_TRACE, scenario_key="s1")
    )

    digest = artifact_id.removeprefix("sha256:")
    sent = transport.artifacts[digest]
    assert digest == hashlib.sha256(sent).hexdigest()
    assert json.loads(sent) == {
        "name": "fetch",
        "arguments": {"password": "[redacted]"},
        "result": "***",
    }
    # Acked upload removes its offline mirror; raw secret never remains in the spool.
    assert list((adapter._spool.root / "artifacts").rglob(f"{digest}*")) == []
    assert [entry["artifact_id"] for entry in adapter._manifest_entries] == [
        artifact_id
    ]
    # Sent again, the same masked bytes: the same id, uploaded once.
    assert (
        asyncio.run(
            adapter.upload_artifact(
                raw, kind=ob.ArtifactKind.TOOL_TRACE, scenario_key="s1"
            )
        )
        == artifact_id
    )


def test_an_upload_with_nothing_to_mask_sends_the_bytes_it_was_handed() -> None:
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    raw = json.dumps(
        {"name": "look_up_order", "arguments": {"order_id": "A-1001"}}
    ).encode()

    artifact_id = asyncio.run(
        adapter.upload_artifact(raw, kind=ob.ArtifactKind.TOOL_TRACE, scenario_key="s1")
    )

    assert artifact_id == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert transport.artifacts[artifact_id.removeprefix("sha256:")] == raw


def test_an_upload_whose_masking_fails_is_refused_and_never_sent_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    said = _uploads(adapter, monkeypatch)
    raw = b"\xff\xfe " + _MASKED_KEY.encode()

    assert (
        asyncio.run(
            adapter.upload_artifact(
                raw, kind=ob.ArtifactKind.TOOL_TRACE, scenario_key="s1"
            )
        )
        is None
    )

    assert transport.artifacts == {}
    assert said == [
        "error: artifact upload refused: kind=tool_trace, masking failed (UnicodeDecodeError)"
    ]
    assert _MASKED_KEY not in "".join(said)


def test_an_upload_holding_json_nested_deep_is_masked_and_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    said = _uploads(adapter, monkeypatch)
    # Deep, and shallow enough for the json module on every supported Python (before 3.12 it
    # stops near the recursion limit, 1,000 levels).
    deep = "[" * 500 + "]" * 500
    raw = json.dumps(
        {
            "name": "search",
            "arguments": {"filter": deep, "password": "plainpass1"},
            "result": "ok",
            "ok": True,
        }
    ).encode()

    artifact_id = asyncio.run(
        adapter.upload_artifact(raw, kind=ob.ArtifactKind.TOOL_TRACE, scenario_key="s1")
    )

    assert artifact_id is not None and artifact_id.startswith("sha256:")
    sent = json.loads(transport.artifacts[artifact_id.removeprefix("sha256:")])
    assert sent["arguments"] == {"filter": deep, "password": "[redacted]"}
    assert not [message for message in said if "masking failed" in message]


@pytest.mark.parametrize(
    "kind", [ob.ArtifactKind.TOOL_TRACE, ob.ArtifactKind.TRANSCRIPT]
)
def test_a_withheld_kind_is_refused_before_it_is_masked(
    kind: ob.ArtifactKind, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    adapter.configure_artifacts(
        HarnessArtifactPolicy(level=ArtifactLevel.METADATA_ONLY)
    )
    said = _uploads(adapter, monkeypatch)

    with mock.patch.object(he, "mask_artifact", side_effect=AssertionError("masked")):
        assert (
            asyncio.run(adapter.upload_artifact(b"{}", kind=kind, scenario_key="s1"))
            is None
        )

    assert said == [
        f"error: artifact upload refused: kind={kind.value} forbidden at level=metadata-only"
    ]


def test_an_upload_queued_to_try_again_holds_the_masked_bytes() -> None:
    from types import SimpleNamespace

    adapter = _build_adapter(FakeTransport())

    class Busy:
        def upload(self, *_args: Any, **_kwargs: Any) -> Any:
            busy = ob.ChannelError(
                ob.ChannelOutcome.RETRYABLE, None, "unavailable", "try later"
            )
            return SimpleNamespace(error=busy)

    adapter._artifacts = Busy()
    raw = json.dumps(
        {"name": "fetch", "arguments": {"password": "plainpass1"}}
    ).encode()

    artifact_id = asyncio.run(
        adapter.upload_artifact(raw, kind=ob.ArtifactKind.TOOL_TRACE, scenario_key="s1")
    )

    digest = artifact_id.removeprefix("sha256:")
    (queued, kind, _) = adapter._failed_uploads[digest]
    assert kind is ob.ArtifactKind.TOOL_TRACE
    assert queued is None
    mirrored = (adapter._spool.root / "artifacts" / f"{digest}.bin").read_bytes()
    assert b"plainpass1" not in mirrored and b"[redacted]" in mirrored
    assert hashlib.sha256(mirrored).hexdigest() == digest


def test_a_path_b_receipt_s_policy_call_count_reaches_the_platform_zero_included() -> (
    None
):
    from fi.alk.harness.hosted_scheduler import CallSummary

    async def sent(policy_calls: int | None) -> dict[str, Any]:
        transport = FakeTransport()
        adapter = _build_adapter(transport)
        call = CallSummary(
            started_at="2026-01-01T00:00:00.000Z",
            ended_at="2026-01-01T00:00:01.000Z",
            duration_ms=1000,
            turns=1,
            policy_calls=policy_calls,
        )
        receipt = ResultReceipt(
            scenario_key="s1",
            scenario_id="platform-s1",
            scenario_attempt=1,
            world_index=0,
            status="passed",
            sub_goals=(),
            evaluations=(),
            call=call,
            failure=None,
        )
        await asyncio.wait_for(adapter.receipt(receipt), timeout=5)
        return transport.receipts[("job-1", "s1")]

    path_b = asyncio.run(sent(3))["call"]
    # The rules the reward was scored by travel with it, so Platform can refuse rules it does not know.
    assert (path_b["policy_calls"], path_b["reward_definition"]) == (
        3,
        "futureagi.reward.v2",
    )
    # Zero is the answer that the agent never called the trainer's model, so it is sent.
    assert asyncio.run(sent(0))["call"]["policy_calls"] == 0
    other = asyncio.run(sent(None))["call"]
    assert "policy_calls" not in other and "reward_definition" not in other


def test_load_simulator_secret_values_normalizes_legacy_fi_and_loads_harness_observability(
    tmp_path: Path,
) -> None:
    legacy_path = tmp_path / "legacy-simulator-secrets.json"
    legacy_path.write_text(
        json.dumps(
            {
                "FI_BASE_URL": "https://collector.example.test",
                "FI_HARNESS_PROJECT": "hosted-harness-prod",
                "FI_API_KEY": "legacy-obs-key",
                "FI_SECRET_KEY": "legacy-obs-secret",
                "HARNESS_OBSERVABILITY": "off",
            }
        ),
        encoding="utf-8",
    )

    legacy_values = he.load_simulator_secret_values(legacy_path)
    assert legacy_values == {
        "HARNESS_OBSERVABILITY_URL": "https://collector.example.test",
        "HARNESS_OBSERVABILITY_PROJECT": "hosted-harness-prod",
        "HARNESS_OBSERVABILITY_API_KEY": "legacy-obs-key",
        "HARNESS_OBSERVABILITY_SECRET_KEY": "legacy-obs-secret",
        "HARNESS_OBSERVABILITY": "off",
    }
    assert not any(k.startswith("FI_") for k in legacy_values)

    canonical_path = tmp_path / "canonical-simulator-secrets.json"
    canonical_path.write_text(
        json.dumps(
            {
                "HARNESS_OBSERVABILITY_URL": "https://obs.example.test",
                "HARNESS_OBSERVABILITY_PROJECT": "hosted-harness-v2",
                "HARNESS_OBSERVABILITY": "off",
            }
        ),
        encoding="utf-8",
    )
    assert he.load_simulator_secret_values(canonical_path) == {
        "HARNESS_OBSERVABILITY_URL": "https://obs.example.test",
        "HARNESS_OBSERVABILITY_PROJECT": "hosted-harness-v2",
        "HARNESS_OBSERVABILITY": "off",
    }


def test_run_job_marks_controller_process_so_ambient_fi_cannot_enable_observability(
    monkeypatch,
) -> None:
    from fi.alk.harness import observability

    monkeypatch.setenv("FI_API_KEY", "ambient-fi-key-value")
    monkeypatch.setenv("FI_SECRET_KEY", "ambient-fi-secret-value")
    monkeypatch.setenv("ALK_TELEMETRY", "auto")
    for name in (
        "HARNESS_OBSERVABILITY",
        "HARNESS_OBSERVABILITY_API_KEY",
        "HARNESS_OBSERVABILITY_SECRET_KEY",
        "HARNESS_OBSERVABILITY_URL",
        "AGENT_LEARNING_SYNC",
        "AGENT_LEARNING_TELEMETRY",
        "ALK_REPOSITORY_ENV_NAMES",
        "ALK_HOSTED_EXECUTION",
        "ALK_RUNTIME_CONFIGURATION_NAMES",
    ):
        monkeypatch.delenv(name, raising=False)

    assert observability.enabled() is True

    observed_states: list[tuple[bool, bool]] = []

    def begin(job_id, run_id, context=None, secret_values=()):
        observed_states.append(
            ("ALK_RUNTIME_CONFIGURATION_NAMES" in os.environ, observability.enabled())
        )

    monkeypatch.setattr(observability, "begin", begin)

    harness = _build_harness(scenarios=[], instances=1)
    with mock.patch.dict(os.environ):
        assert _run(harness) == he.EXIT_OK

    assert observed_states == [(True, False)]


def test_job_json_without_protected_evidence_bytes_parses_with_zero() -> None:
    payload = _job().model_dump(mode="json")
    payload["artifacts"].pop("protected_evidence_bytes", None)
    assert "protected_evidence_bytes" not in payload["artifacts"]

    parsed_old = HarnessJob.model_validate_json(json.dumps(payload))
    assert parsed_old.artifacts.protected_evidence_bytes == 0

    payload_with_share = {
        **payload,
        "artifacts": {**payload["artifacts"], "protected_evidence_bytes": 1024},
    }
    parsed_new = HarnessJob.model_validate_json(json.dumps(payload_with_share))
    assert parsed_new.artifacts.protected_evidence_bytes == 1024

    payload_larger_than_budget = {
        **payload,
        "artifacts": {
            **payload["artifacts"],
            "max_artifact_bytes": 500,
            "protected_evidence_bytes": 1000,
        },
    }
    parsed_clamped = HarnessJob.model_validate_json(
        json.dumps(payload_larger_than_budget)
    )
    assert parsed_clamped.artifacts.protected_evidence_bytes == 1000


def test_recording_past_the_protected_share_is_refused_locally_and_result_log_still_upload() -> (
    None
):
    async def scenario() -> None:
        recording_payload = b"R" * 5_001
        recording_digest = hashlib.sha256(recording_payload).hexdigest()

        class BudgetRecordingCallRunner:
            def __init__(self, adapter: he.OutboundAdapter) -> None:
                self._adapter = adapter

            async def run(
                self, scenario: FakeScenario, runtime: EnvironmentRuntime
            ) -> CallOutcome:
                del runtime
                transcript_id = await self._adapter.upload_artifact(
                    b"transcript-bytes",
                    kind=ob.ArtifactKind.TRANSCRIPT,
                    scenario_key=scenario.scenario_key,
                )
                recording_id = await self._adapter.upload_artifact(
                    recording_payload,
                    kind=ob.ArtifactKind.RECORDING_COMBINED,
                    scenario_key=scenario.scenario_key,
                )
                now = _rfc3339(datetime.now(timezone.utc))
                return CallOutcome(
                    calls=(
                        Call(
                            name="tool",
                            arguments={},
                            result="ok",
                            ok=True,
                            error="",
                            refused=False,
                            at=0.0,
                        ),
                    ),
                    turns=1,
                    started_at=now,
                    ended_at=now,
                    duration_ms=10,
                    transcript_artifact=transcript_id,
                    recording_artifacts=(recording_id,) if recording_id else (),
                )

        scenarios = [FakeScenario("s1", "platform-s1", [FakeSubGoal("holds", True)])]
        # B=10_000, P=5_000 -> media cap is 5_000. The 5_001-byte recording fits inside B
        # but exceeds B - P, so the guest refuses it locally while tier-0 evidence still uploads.
        harness = _build_harness(
            scenarios=scenarios,
            instances=1,
            artifacts=HarnessArtifactPolicy(
                level=ArtifactLevel.TRACES_AND_RECORDINGS,
                max_artifact_bytes=10_000,
                protected_evidence_bytes=5_000,
            ),
        )
        harness.deps.build_call_runner = lambda adapter, context: (
            BudgetRecordingCallRunner(adapter)
        )
        code = await he.run_job(
            harness.job_path, harness.source, harness.output, deps=harness.deps
        )
        assert code == he.EXIT_OK

        receipt_body = harness.transport.receipts[("job-1", "s1")]
        assert receipt_body["status"] == "passed"
        assert receipt_body["call"]["transcript_artifact"] is not None
        assert receipt_body["call"]["recording_artifacts"] == []

        assert recording_digest not in harness.transport.artifacts
        assert harness.transport.manifests
        manifest = harness.transport.manifests[-1]
        assert manifest["complete"] is True
        kinds = {entry["kind"] for entry in manifest["entries"]}
        assert "recording_combined" not in kinds
        assert {"build", "result", "log", "transcript"} <= kinds
        for entry in manifest["entries"]:
            assert (
                entry["artifact_id"].removeprefix("sha256:")
                in harness.transport.artifacts
            )

        log_events = [
            r for r in harness.transport.event_records if r.get("type") == "log"
        ]
        assert any(
            r["payload"]["level"] == "error"
            and "kind=recording_combined" in r["payload"]["message"]
            and "budget exhausted" in r["payload"]["message"]
            for r in log_events
        )

    asyncio.run(scenario())


def test_default_max_artifact_bytes_is_5_gib() -> None:
    import inspect

    from fi.alk.harness.artifacts import seal_artifacts

    assert HarnessArtifactPolicy().max_artifact_bytes == 5_368_709_120
    assert (
        inspect.signature(seal_artifacts).parameters["max_bytes"].default
        == 5_368_709_120
    )


def test_acked_upload_removes_offline_mirror() -> None:
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    adapter.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))

    artifact_id = asyncio.run(
        adapter.upload_artifact(
            b"acked-bytes", kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s1"
        )
    )
    assert artifact_id is not None
    digest = artifact_id.removeprefix("sha256:")
    assert adapter.acknowledged(artifact_id) is True
    assert adapter._failed_uploads == {}
    artifacts_dir = adapter._spool.root / "artifacts"
    assert not (artifacts_dir / f"{digest}.json").exists()
    assert not (artifacts_dir / f"{digest}.bin").exists()


def test_queued_upload_keeps_mirror_until_retry_acks() -> None:
    from types import SimpleNamespace

    transport = FakeTransport()
    adapter = _build_adapter(transport)
    adapter.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))
    adapter._upload_retry_backoff = ()

    class Flaky:
        def __init__(self, real: Any, fails: int) -> None:
            self.real, self.fails = real, fails

        def upload(self, digest: str, data: bytes, **kwargs: Any) -> Any:
            if self.fails > 0:
                self.fails -= 1
                return SimpleNamespace(
                    error=ob.ChannelError(
                        ob.ChannelOutcome.RETRYABLE,
                        None,
                        "unavailable",
                        "try later",
                    )
                )
            return self.real.upload(digest, data, **kwargs)

    adapter._artifacts = Flaky(adapter._artifacts, fails=1)
    payload = b"queued-then-acked"

    async def exercise() -> None:
        artifact_id = await adapter.upload_artifact(
            payload, kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s1"
        )
        assert artifact_id is not None
        digest = artifact_id.removeprefix("sha256:")
        artifacts_dir = adapter._spool.root / "artifacts"
        assert adapter.acknowledged(artifact_id) is False
        assert digest in adapter._failed_uploads
        assert (artifacts_dir / f"{digest}.json").is_file()
        assert (artifacts_dir / f"{digest}.bin").read_bytes() == payload

        await adapter.retry_failed_uploads()
        assert adapter.acknowledged(artifact_id) is True
        assert adapter._failed_uploads == {}
        assert transport.artifacts[digest] == payload
        assert not (artifacts_dir / f"{digest}.json").exists()
        assert not (artifacts_dir / f"{digest}.bin").exists()

    asyncio.run(exercise())


def test_final_refusal_keeps_mirror() -> None:
    from types import SimpleNamespace

    transport = FakeTransport()
    adapter = _build_adapter(transport)
    adapter.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))

    class PermanentRefusal:
        def upload(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(
                error=ob.ChannelError(
                    ob.ChannelOutcome.PERMANENT_ITEM,
                    422,
                    "invalid_artifact",
                    "rejected permanently",
                )
            )

    adapter._artifacts = PermanentRefusal()
    payload = b"permanently-refused"
    digest = hashlib.sha256(payload).hexdigest()

    artifact_id = asyncio.run(
        adapter.upload_artifact(
            payload, kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s1"
        )
    )
    assert artifact_id is None
    assert adapter.acknowledged(f"sha256:{digest}") is False
    assert adapter._failed_uploads == {}
    artifacts_dir = adapter._spool.root / "artifacts"
    assert (artifacts_dir / f"{digest}.json").is_file()
    assert (artifacts_dir / f"{digest}.bin").read_bytes() == payload


def test_receipt_dropped_digest_stays_mirrored_after_late_ack() -> None:
    from types import SimpleNamespace

    transport = FakeTransport()
    adapter = _build_adapter(transport)
    adapter.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))
    adapter._upload_retry_backoff = ()

    class FlakyThenUp:
        def __init__(self, real: Any) -> None:
            self.real = real
            self.online = False

        def upload(self, digest: str, data: bytes, **kwargs: Any) -> Any:
            if not self.online:
                return SimpleNamespace(
                    error=ob.ChannelError(
                        ob.ChannelOutcome.CHANNEL_FAILED,
                        None,
                        "channel_failed",
                        "temporarily down",
                    )
                )
            return self.real.upload(digest, data, **kwargs)

    flaky = FlakyThenUp(adapter._artifacts)
    adapter._artifacts = flaky

    async def exercise() -> None:
        transcript_id = await adapter.upload_artifact(
            b'{"messages": []}', kind=ob.ArtifactKind.TRANSCRIPT, scenario_key="s1"
        )
        recording_id = await adapter.upload_artifact(
            b"RIFF-audio", kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s1"
        )
        assert transcript_id is not None and recording_id is not None

        class Call:
            started_at = "2026-01-01T00:00:00.000Z"
            ended_at = "2026-01-01T00:00:01.000Z"
            duration_ms = 1000
            turns = 1
            transcript_artifact = transcript_id
            recording_artifacts = (recording_id,)

        await adapter.receipt(
            ResultReceipt(
                scenario_key="s1",
                scenario_id="platform-s1",
                scenario_attempt=1,
                world_index=0,
                status="passed",
                sub_goals=(),
                evaluations=(),
                call=Call(),
                failure=None,
            )
        )
        receipt_body = transport.receipts[("job-1", "s1")]
        assert receipt_body["call"]["transcript_artifact"] is None
        assert receipt_body["call"]["recording_artifacts"] == []

        flaky.online = True
        await adapter.retry_failed_uploads()

        artifacts_dir = adapter._spool.root / "artifacts"
        for artifact_id in (transcript_id, recording_id):
            digest = artifact_id.removeprefix("sha256:")
            assert adapter.acknowledged(artifact_id) is True
            assert (artifacts_dir / f"{digest}.json").is_file()
            assert (artifacts_dir / f"{digest}.bin").is_file()
        assert adapter._failed_uploads == {}

    asyncio.run(exercise())


def test_same_digest_acked_by_another_upload_leaves_retry_queue() -> None:
    from types import SimpleNamespace

    transport = FakeTransport()
    adapter = _build_adapter(transport)
    adapter.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))

    class FailOnce:
        def __init__(self, real: Any) -> None:
            self.real = real
            self.failed = False

        def upload(self, digest: str, data: bytes, **kwargs: Any) -> Any:
            if not self.failed:
                self.failed = True
                return SimpleNamespace(
                    error=ob.ChannelError(
                        ob.ChannelOutcome.RETRYABLE,
                        None,
                        "unavailable",
                        "try later",
                    )
                )
            return self.real.upload(digest, data, **kwargs)

    adapter._artifacts = FailOnce(adapter._artifacts)
    payload = b"shared-payload"

    async def exercise() -> None:
        first_id = await adapter.upload_artifact(
            payload, kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s1"
        )
        assert first_id is not None
        digest = first_id.removeprefix("sha256:")
        assert digest in adapter._failed_uploads
        assert adapter.acknowledged(first_id) is False

        second_id = await adapter.upload_artifact(
            payload, kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s2"
        )
        assert second_id == first_id
        assert adapter.acknowledged(first_id) is True
        assert adapter._failed_uploads == {}
        artifacts_dir = adapter._spool.root / "artifacts"
        assert not (artifacts_dir / f"{digest}.json").exists()
        assert not (artifacts_dir / f"{digest}.bin").exists()

    asyncio.run(exercise())


def test_mirror_unlink_error_does_not_fail_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    adapter.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))

    real_unlink = Path.unlink

    def flaky_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.parent.name == "artifacts":
            raise OSError("permission denied")
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    artifact_id = asyncio.run(
        adapter.upload_artifact(
            b"unlink-fails", kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s1"
        )
    )
    assert artifact_id is not None
    assert adapter.acknowledged(artifact_id) is True


def test_mirror_json_unlink_error_preserves_bin_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTransport()
    adapter = _build_adapter(transport)
    adapter.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))

    real_unlink = Path.unlink
    bin_unlink_attempted = False

    def fail_json_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        nonlocal bin_unlink_attempted
        if self.parent.name == "artifacts" and self.suffix == ".json":
            raise OSError("json locked")
        if self.parent.name == "artifacts" and self.suffix == ".bin":
            bin_unlink_attempted = True
        real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_json_unlink)
    payload = b"keep-bin-if-json-stays"
    artifact_id = asyncio.run(
        adapter.upload_artifact(
            payload, kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s1"
        )
    )
    assert artifact_id is not None
    digest = artifact_id.removeprefix("sha256:")
    assert adapter.acknowledged(artifact_id) is True
    assert bin_unlink_attempted is False
    artifacts_dir = adapter._spool.root / "artifacts"
    assert (artifacts_dir / f"{digest}.json").is_file()
    assert (artifacts_dir / f"{digest}.bin").read_bytes() == payload


def test_queued_upload_holds_no_bytes_when_mirrored_and_keeps_bytes_when_mirror_write_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    class Flaky:
        def __init__(self, real: Any) -> None:
            self.real = real
            self.online = False

        def upload(self, digest: str, data: bytes, **kwargs: Any) -> Any:
            if not self.online:
                return SimpleNamespace(
                    error=ob.ChannelError(
                        ob.ChannelOutcome.RETRYABLE,
                        None,
                        "unavailable",
                        "try later",
                    )
                )
            return self.real.upload(digest, data, **kwargs)

    async def exercise() -> None:
        # Case 1: mirror write succeeds -> no bytes pinned in _failed_uploads, retry reads .bin.
        transport1 = FakeTransport()
        adapter1 = _build_adapter(transport1)
        adapter1.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))
        adapter1._upload_retry_backoff = ()
        flaky1 = Flaky(adapter1._artifacts)
        adapter1._artifacts = flaky1

        payload1 = b"mirrored-bytes"
        id1 = await adapter1.upload_artifact(
            payload1, kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s1"
        )
        assert id1 is not None
        digest1 = id1.removeprefix("sha256:")
        assert adapter1._failed_uploads[digest1] == (
            None,
            ob.ArtifactKind.RECORDING_COMBINED,
            "s1",
        )
        flaky1.online = True
        await adapter1.retry_failed_uploads()
        assert transport1.artifacts[digest1] == payload1
        assert adapter1._failed_uploads == {}

        # Case 2: mirror write fails -> bytes kept in memory, retry still succeeds.
        transport2 = FakeTransport()
        adapter2 = _build_adapter(transport2)
        adapter2.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))
        adapter2._upload_retry_backoff = ()
        flaky2 = Flaky(adapter2._artifacts)
        adapter2._artifacts = flaky2
        monkeypatch.setattr(adapter2, "_persist_offline_artifact", lambda **_kw: False)

        payload2 = b"in-memory-fallback-bytes"
        id2 = await adapter2.upload_artifact(
            payload2, kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s2"
        )
        assert id2 is not None
        digest2 = id2.removeprefix("sha256:")
        assert adapter2._failed_uploads[digest2] == (
            payload2,
            ob.ArtifactKind.RECORDING_COMBINED,
            "s2",
        )
        flaky2.online = True
        await adapter2.retry_failed_uploads()
        assert transport2.artifacts[digest2] == payload2
        assert adapter2._failed_uploads == {}

        # Case 3: mirrored .bin disappears before retry -> logged and dropped without crashing.
        transport3 = FakeTransport()
        adapter3 = _build_adapter(transport3)
        adapter3.configure_artifacts(HarnessArtifactPolicy(level=ArtifactLevel.FULL))
        adapter3._upload_retry_backoff = ()
        flaky3 = Flaky(adapter3._artifacts)
        adapter3._artifacts = flaky3

        payload3 = b"missing-bin-bytes"
        id3 = await adapter3.upload_artifact(
            payload3, kind=ob.ArtifactKind.RECORDING_COMBINED, scenario_key="s3"
        )
        assert id3 is not None
        digest3 = id3.removeprefix("sha256:")
        (adapter3._spool.root / "artifacts" / f"{digest3}.bin").unlink()
        flaky3.online = True
        await adapter3.retry_failed_uploads()
        assert digest3 not in adapter3._failed_uploads
        assert digest3 not in transport3.artifacts

    asyncio.run(exercise())


def test_terminal_result_artifact_masks_failure_message_and_details() -> None:
    async def scenario() -> None:
        secret = "sk-live-zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
        cred_url = "https://svcuser:supersecretpass99@db.example/app"
        nested_api_key = "api-key-nested-value-99887766"
        capabilities = _capabilities()
        transport = FakeTransport()
        channel_state = ob.ChannelState()
        retry_policy = ob.RetryPolicy()
        tmp = Path(tempfile.mkdtemp(prefix="p10-result-mask-"))
        events_spool = ob.OutboundSpool(tmp / "spool", "events", sequenced=True)
        events_client = ob.EventsClient(
            capabilities,
            events_spool,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        results_client = ob.ResultsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        artifacts_client = ob.ArtifactsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        adapter = he.OutboundAdapter(
            capabilities,
            events_spool=events_spool,
            events_client=events_client,
            results_client=results_client,
            artifacts_client=artifacts_client,
            channel_state=channel_state,
            extra_secret_values=(secret,),
        )

        failure = {
            "domain": "infrastructure",
            "stage": "building_environment",
            "code": "provision_failed",
            "message": f"provision_failed: dial {cred_url} token={secret}",
            "details": {
                "api_key": nested_api_key,
                "nested": [f"upstream {cred_url} {secret}"],
            },
        }
        original_snapshot = json.loads(json.dumps(failure))

        await adapter.ensure_terminal_artifacts(
            work_directory=tmp,
            stage=HarnessStage.FAILED,
            failure=failure,
        )
        await adapter.emit_terminal(
            stage=HarnessStage.FAILED,
            failure=failure,
        )
        await adapter.drain(complete=True)

        assert failure == original_snapshot

        result_uploads = [
            data
            for data in transport.artifacts.values()
            if b'"scenario_counts"' in data and b'"failure"' in data
        ]
        assert len(result_uploads) == 1
        result_text = result_uploads[0].decode("utf-8")
        for sensitive in (secret, "supersecretpass99", nested_api_key):
            assert sensitive not in result_text
        result_payload = json.loads(result_text)
        assert "***" in result_payload["failure"]["message"]
        assert result_payload["failure"]["details"]["api_key"] == "[redacted]"

        terminal = transport.terminal_events()[0]
        terminal_text = json.dumps(terminal)
        for sensitive in (secret, "supersecretpass99", nested_api_key):
            assert sensitive not in terminal_text
        assert terminal["payload"]["failure"]["details"]["api_key"] == "[redacted]"

    asyncio.run(scenario())


def test_receipt_failure_details_are_masked_before_sending() -> None:
    async def scenario() -> None:
        secret = "sk-live-yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy"
        capabilities = _capabilities()
        transport = FakeTransport()
        channel_state = ob.ChannelState()
        retry_policy = ob.RetryPolicy()
        tmp = Path(tempfile.mkdtemp(prefix="p10-receipt-details-"))
        events_spool = ob.OutboundSpool(tmp / "spool", "events", sequenced=True)
        events_client = ob.EventsClient(
            capabilities,
            events_spool,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        results_client = ob.ResultsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        artifacts_client = ob.ArtifactsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        adapter = he.OutboundAdapter(
            capabilities,
            events_spool=events_spool,
            events_client=events_client,
            results_client=results_client,
            artifacts_client=artifacts_client,
            channel_state=channel_state,
            extra_secret_values=(secret,),
        )

        await adapter.receipt(
            ResultReceipt(
                scenario_key="s-details",
                scenario_id="platform-s-details",
                scenario_attempt=1,
                world_index=0,
                status="errored",
                sub_goals=(),
                evaluations=(),
                call=None,
                failure=ReceiptFailure(
                    domain="agent",
                    stage="running",
                    code="call_failed",
                    message=f"failed with {secret}",
                    details={
                        "password": "plain-db-password-42",
                        "trace": f"auth https://u:pw99@host.example/x {secret}",
                    },
                ),
            )
        )
        body = transport.receipts[("job-1", "s-details")]
        body_text = json.dumps(body)
        for sensitive in (secret, "plain-db-password-42", "pw99"):
            assert sensitive not in body_text
        assert body["failure"]["details"]["password"] == "[redacted]"

    asyncio.run(scenario())


class _ErroredCallRunner:
    async def run(self, *_args: Any, **_kwargs: Any) -> Any:
        raise CallAborted(
            "vapi_target_id_unavailable: missing assistant_id",
            code="vapi_target_id_unavailable",
        )


def test_run_job_fails_when_only_trial_receipt_errored() -> None:
    harness = _build_harness(scenarios=[FakeScenario("s1", "id-1", [])])
    deps = replace(
        harness.deps, build_call_runner=lambda *_a, **_kw: _ErroredCallRunner()
    )
    asyncio.run(he.run_job(harness.job_path, harness.source, harness.output, deps=deps))
    terminals = harness.transport.terminal_events()
    assert len(terminals) == 1
    payload = terminals[0]["payload"]
    assert payload["stage"] == he.HarnessStage.FAILED.value
    assert payload["failure"]["code"] == "vapi_target_id_unavailable"


def _receipt(status: str, domain: str | None = None, code: str = "") -> SimpleNamespace:
    failure = (
        SimpleNamespace(domain=domain, code=code, message=f"{code} happened")
        if domain
        else None
    )
    return SimpleNamespace(status=status, failure=failure)


def test_an_all_errored_run_fails_on_its_environment_or_agent_failure_whatever_the_order() -> None:
    infrastructure = _receipt("errored", "infrastructure", "world_unreachable")
    environment = _receipt("errored", "environment", "vapi_target_id_unavailable")

    for receipts in ([infrastructure, environment], [environment, infrastructure]):
        failure = he._all_errored_failure(SimpleNamespace(receipts=receipts))
        assert (failure["domain"], failure["code"]) == (
            "environment",
            "vapi_target_id_unavailable",
        )


def test_a_run_with_a_passed_and_an_errored_trial_is_not_failed_as_all_errored() -> None:
    receipts = [_receipt("passed"), _receipt("errored", "environment", "x")]

    assert he._all_errored_failure(SimpleNamespace(receipts=receipts)) is None


# --- `scenario_dates`: which dates a scenario's reference fixes have been passed by the run's date ---
#
# Every run date here is injected; nothing reads the wall clock.

RUN_DATE = date(2026, 11, 12)
WORLD_NOW = date(2026, 11, 1)


def _booking(day: str, *, fixed: dict[str, str] | None = None) -> list[dict[str, Any]]:
    return [
        {
            "tool": "book_appointment",
            "arguments": {"date": day, "time": "10:00"},
            "fixed": {"date": "caller"} if fixed is None else fixed,
        }
    ]


def test_a_fixed_date_the_run_has_passed_is_named() -> None:
    found = passed_dates(_booking("2026-11-06"), run_date=RUN_DATE, world_now=WORLD_NOW)

    assert len(found) == 1
    assert "2026-11-06" in found[0]
    assert "2026-11-12" in found[0]


def test_a_date_before_the_world_s_clock_is_a_deliberate_past_date() -> None:
    assert passed_dates(_booking("2026-10-20"), run_date=RUN_DATE, world_now=WORLD_NOW) == []


def test_a_date_ahead_of_a_sealed_clock_and_of_the_run_is_not_passed() -> None:
    # A prebuilt world's shape: clock 2 March, the reference fixes 9 March, the run is on 5 March.
    solution = [
        {
            "tool": "find_available_slots",
            "arguments": {"date_from": "2026-03-09", "provider_id": "P1"},
            "fixed": {"date_from": "rule"},
        }
    ]

    assert passed_dates(solution, run_date=date(2026, 3, 5), world_now=date(2026, 3, 2)) == []


def test_a_date_the_reference_does_not_fix_is_not_checked() -> None:
    solution = _booking("2026-11-06", fixed={"time": "caller"})

    assert fixed_dates(solution) == []
    assert passed_dates(solution, run_date=RUN_DATE, world_now=WORLD_NOW) == []


def test_a_date_one_day_behind_the_run_s_date_is_not_passed() -> None:
    assert passed_dates(_booking("2026-11-11"), run_date=RUN_DATE, world_now=WORLD_NOW) == []


def test_a_world_with_no_clock_flags_nothing() -> None:
    # Without the world's clock a deliberate past date and a stale one look the same.
    assert passed_dates(_booking("2026-11-06"), run_date=RUN_DATE, world_now=None) == []
    assert passed_dates(_booking("2026-10-20"), run_date=RUN_DATE, world_now=None) == []


def test_dates_inside_datetimes_and_nested_values_are_found_once_each() -> None:
    solution = [
        {
            "tool": "book_many",
            "arguments": {
                "slots": [{"start": "2026-11-06T10:00:00"}, {"start": "2026-11-06T11:00:00"}],
                "note": "move from 2026-11-07 please",
                "count": 2,
            },
        }
    ]

    assert fixed_dates(solution) == [date(2026, 11, 6), date(2026, 11, 6), date(2026, 11, 7)]
    found = passed_dates(solution, run_date=RUN_DATE, world_now=WORLD_NOW)
    assert len(found) == 2
    assert "2026-11-06" in found[0] and "2026-11-07" in found[1]


def test_text_that_only_looks_like_a_date_is_ignored() -> None:
    solution = [{"tool": "lookup", "arguments": {"reference": "2026-13-45", "order": "12026-11-06"}}]

    assert fixed_dates(solution) == []


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([{"now": "2026-03-02T09:00:00"}], date(2026, 3, 2)),
        ([{"now": "2026-10-26T12:00:00Z"}], date(2026, 10, 26)),
        ([{"now": datetime(2026, 3, 2, 9, 0)}], date(2026, 3, 2)),
        ([{"now": date(2026, 3, 2)}], date(2026, 3, 2)),
        ([], None),
        (None, None),
        ([{"now": "soon"}], None),
        ([{"now": None}], None),
        (["2026-03-02"], None),
    ],
    ids=["text", "utc_text", "datetime", "date", "no_row", "no_rows", "unreadable", "null", "not_a_row"],
)
def test_the_world_s_clock_reads_as_its_date(rows: Any, expected: date | None) -> None:
    assert clock_date(rows) == expected


def test_the_clock_is_read_only_when_some_fixed_date_is_behind_the_run() -> None:
    assert may_have_passed(_booking("2026-11-06"), run_date=RUN_DATE) is True
    assert may_have_passed(_booking("2026-11-11"), run_date=RUN_DATE) is False
    assert may_have_passed(_booking("2026-12-01"), run_date=RUN_DATE) is False
    assert may_have_passed([], run_date=RUN_DATE) is False
    assert may_have_passed(None, run_date=RUN_DATE) is False


# --- `scenario_clock`: moving an authored scenario's dates to the run's date ---


@pytest.mark.parametrize(
    "run_date,days",
    [
        (date(2026, 11, 1), 0),
        (date(2026, 10, 1), 0),
        (date(2026, 11, 2), 7),
        (date(2026, 11, 8), 7),
        (date(2026, 11, 9), 14),
        (date(2026, 12, 4), 35),
    ],
    ids=["same_day", "before", "one_day", "one_week", "week_and_a_day", "month"],
)
def test_the_offset_is_whole_weeks_rounded_up(run_date: date, days: int) -> None:
    assert scenario_clock.run_offset(WORLD_NOW, run_date, pinned=False) == days
    assert days % 7 == 0


def test_the_offset_is_zero_when_pinned_or_the_world_has_no_clock() -> None:
    assert scenario_clock.run_offset(WORLD_NOW, date(2026, 12, 4), pinned=True) == 0
    assert scenario_clock.run_offset(None, date(2026, 12, 4), pinned=False) == 0


def test_the_anchor_is_the_authored_clock() -> None:
    assert scenario_clock.anchor_of({"clock": [{"now": "2026-11-01T09:00:00"}]}) == WORLD_NOW
    assert scenario_clock.anchor_of({"clock": []}) is None
    assert scenario_clock.anchor_of(None) is None


def test_shift_moves_dates_in_nested_values_and_keeps_the_rest() -> None:
    value = {
        "slots": [{"start": "2026-11-06T10:00:00+05:30"}, ("2026-11-07", 3)],
        "note": "move from 2026-11-07 please",
        "count": 2,
        "on": date(2026, 11, 6),
        "at": datetime(2026, 11, 6, 9, 0, tzinfo=timezone.utc),
    }

    moved = scenario_clock.shift(value, 28)

    assert moved["slots"] == [{"start": "2026-12-04T10:00:00+05:30"}, ("2026-12-05", 3)]
    assert moved["note"] == "move from 2026-12-05 please"
    assert moved["count"] == 2
    assert moved["on"] == date(2026, 12, 4)
    assert moved["at"] == datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
    assert value["slots"][0] == {"start": "2026-11-06T10:00:00+05:30"}


def test_shift_by_nothing_returns_the_input() -> None:
    value = {"on": "2026-11-06"}

    assert scenario_clock.shift(value, 0) is value


def test_shift_ignores_text_that_only_looks_like_a_date() -> None:
    value = {"reference": "2026-13-45", "order": "12026-11-06", "code": "2026-11-061", "phone": "555-12-3456"}

    assert scenario_clock.shift(value, 7) == value


def test_tokens_render_from_the_anchor_and_the_move() -> None:
    text = "Book {date:+5} or {date:-1}, say {date:+5:spoken}; keep 2026-11-06."

    assert scenario_clock.shift(text, 0, anchor=WORLD_NOW) == (
        "Book 2026-11-06 or 2026-10-31, say Friday, November 6; keep 2026-11-06."
    )
    assert scenario_clock.shift(text, 28, anchor=WORLD_NOW) == (
        "Book 2026-12-04 or 2026-11-28, say Friday, December 4; keep 2026-12-04."
    )
    # Without an anchor a token has nothing to count from and stays as written.
    assert scenario_clock.shift("{date:+5}", 7) == "{date:+5}"


def test_the_document_a_call_reads_moves_only_as_noted_for_its_scenario() -> None:
    document = {
        "instruction": "Book 2026-11-06.",
        "persona": {"initial_message": "I need 2026-11-06 {date:+1}"},
        "variables": {"day": "2026-11-07"},
        "name": "2026-11-06",
    }
    metadata: dict[str, Any] = {}
    scenario_clock.record_date_shift(metadata, ("a", "b"), WORLD_NOW, 28)

    moved = scenario_clock.dated_document(document, metadata, "b")

    assert moved["instruction"] == "Book 2026-12-04."
    assert moved["persona"] == {"initial_message": "I need 2026-12-04 2026-11-30"}
    assert moved["variables"] == {"day": "2026-12-05"}
    assert moved["name"] == "2026-11-06"
    assert scenario_clock.dated_document(document, metadata, "other") is document
    scenario_clock.record_date_shift(metadata, ("b",), None, 0)
    assert scenario_clock.dated_document(document, metadata, "b") is document


def test_the_judge_s_text_and_the_presented_situation_move_with_the_reference() -> None:
    from fi.alk.harness.scenario_source import _CompiledScenario, _CompiledSubGoal

    goal = _CompiledSubGoal(
        name="booked",
        judged="the agent confirms the 2026-11-06 booking",
        check=lambda world, calls: None,
        what="books 2026-11-06",
        compares="the booking on {date:+5}",
    )
    scenario = _CompiledScenario(
        scenario_key="s1-t1",
        scenario_id="id-1",
        sub_goals=(goal,),
        setup=lambda world: None,
        ready=lambda world: None,
        presented={"situation": "Book 2026-11-06"},
        presented_fields={"instruction": "Book {date:+5}"},
        source_scenario_key="s1",
        solution=tuple(_booking("2026-11-06")),
    )

    moved = scenario_clock.dated_scenario(scenario, 35, WORLD_NOW)

    assert moved.sub_goals[0].what == "books 2026-12-11"
    assert moved.sub_goals[0].judged == "the agent confirms the 2026-12-11 booking"
    assert moved.sub_goals[0].compares == "the booking on 2026-12-11"
    assert moved.sub_goals[0].check is goal.check
    assert moved.presented == {"situation": "Book 2026-12-11"}
    assert moved.presented_fields == {"instruction": "Book 2026-12-11"}
    assert isinstance(moved.solution, tuple)
    assert moved.solution[0]["arguments"] == {"date": "2026-12-11", "time": "10:00"}
    assert (moved.scenario_key, moved.source_scenario_key) == ("s1-t1", "s1")
    # The loaded scenario is left as authored.
    assert scenario.sub_goals[0].what == "books 2026-11-06"


def test_tokens_and_dates_in_sealed_code_are_found_where_nothing_can_move_them() -> None:
    from fi.alk.harness.scenario_source import _compile_entry, _CompiledSubGoal

    def returning(text: str) -> SimpleNamespace:
        source = f"def check(world, calls):\n    return {text!r}\n"
        check = _compile_entry(source, label="checks/g.py", entry="check")
        return SimpleNamespace(sub_goals=[_CompiledSubGoal(name="g", judged="", check=check)])

    dated, tokened = returning("2026-11-06"), returning("{date:+5}")
    referenced = SimpleNamespace(sub_goals=[], solution=_booking("{date:+1}"))

    assert scenario_clock.checks_fix_dates(dated)
    assert not scenario_clock.checks_fix_dates(tokened)
    assert not scenario_clock.has_tokens(dated)
    assert scenario_clock.has_tokens(tokened, sealed_only=True)
    assert scenario_clock.has_tokens(referenced)
    assert not scenario_clock.has_tokens(referenced, sealed_only=True)


class _ShiftWorld:
    """`shift_world`'s view of a world: its rows as `state()` gives them (less `hidden`), the
    tables the catalogue lists, primary keys, and every change made, in order."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]], *, hidden: tuple[str, ...] = ()) -> None:
        self.rows = rows
        self.hidden = hidden
        self.changes: list[tuple[str, str, dict[str, Any]]] = []

    def state(self) -> dict[str, list[dict[str, Any]]]:
        return {name: [dict(row) for row in rows] for name, rows in self.rows.items() if name not in self.hidden}

    def query(self, sql: str) -> list[dict[str, Any]]:
        if "pg_tables" in sql:
            # As the catalogue may hand names back: bytes.
            return [{"tablename": name.encode()} for name in self.rows]
        return [{"index_id": "1", "table_name": b"slots", "column_name": b"day", "is_primary": True}]

    def change(self, table: str, key: str, changes: dict[str, Any], *, by: str) -> int:
        self.changes.append((table, key, changes))
        return 1


@pytest.mark.parametrize("hidden,moved", [("audit", False), ("_alk_actors", True)])
def test_a_world_with_a_table_left_out_of_its_snapshot_is_not_moved_at_all(hidden: str, moved: bool) -> None:
    world = _ShiftWorld(
        {
            "clock": [{"now": "2026-11-01T09:00:00"}],
            "slots": [{"day": date(2026, 11, 6)}, {"day": date(2026, 11, 13)}],
            hidden: [{"at": "2026-10-30"}],
        },
        hidden=(hidden,),
    )

    assert scenario_clock.shift_world(world, 7) is moved

    if moved:
        # A date key moves latest first, the clock last.
        assert world.changes == [
            ("slots", "2026-11-13", {"day": date(2026, 11, 20)}),
            ("slots", "2026-11-06", {"day": date(2026, 11, 13)}),
            ("clock", "2026-11-01T09:00:00", {"now": "2026-11-08T09:00:00"}),
        ]
    else:
        assert world.changes == []


def test_the_document_a_call_reads_moves_by_its_own_trial_s_note_with_or_without_edits() -> None:
    from fi.alk.harness.call_runner import _with_scenario_edits

    document = {
        "instruction": "Book 2026-11-06.",
        "persona": {"occupation": "nurse", "initial_message": "On {date:+5}"},
        "max_turns": 8,
    }
    metadata: dict[str, Any] = {}
    scenario_clock.record_date_shift(metadata, ("s1-t1",), WORLD_NOW, 35)

    plain = _with_scenario_edits(document, metadata, "s1", "s1-t1")

    assert plain["instruction"] == "Book 2026-12-11."
    assert plain["persona"] == {"occupation": "nurse", "initial_message": "On 2026-12-11"}
    # Another trial of the scenario, and the scenario's own key, carry no note of their own.
    assert _with_scenario_edits(document, metadata, "s1", "s1-t2") is document
    assert _with_scenario_edits(document, metadata, "s1") is document

    metadata["scenario_edits"] = {"s1": {"max_turns": 4, "persona": {"occupation": "teacher since 2026-11-07"}}}
    edited = _with_scenario_edits(document, metadata, "s1", "s1-t1")

    assert edited["max_turns"] == 4
    assert edited["instruction"] == "Book 2026-12-11."
    assert edited["persona"] == {"occupation": "teacher since 2026-12-12", "initial_message": "On 2026-12-11"}


@pytest.mark.parametrize("connector", ["vapi", "retell_chat"])
def test_the_built_runner_notes_a_move_under_the_trial_s_own_key_in_the_job_it_sends(connector: str) -> None:
    context = _call_runner_context(job=_job(connector=connector))
    runner = he._default_build_call_runner(mock.Mock(), context)

    runner.shift_dates(("s1-t1",), WORLD_NOW, 35)
    runner.shift_dates(("s1-t2",), WORLD_NOW, 42)
    runner.shift_dates(("s1-t2",), None, 0)

    # What `IsolatedChatCallRunner.run` sends its worker, and what the voice runner reads.
    sent = HarnessJob.model_validate(context.job.model_dump(mode="json"))
    assert sent.metadata[scenario_clock.METADATA_KEY] == {"s1-t1": {"anchor": "2026-11-01", "days": 35}}


def test_a_retell_chat_trial_s_simulated_customer_is_told_its_own_moved_dates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fi.alk.harness import retell_chat_call_runner as retell
    from fi.alk.harness.call_runner import RETELL_API_KEY_ALIAS
    from fi.alk.harness.chat_worker import IsolatedChatCallRunner
    from fi.alk.harness.contract import AgentContract

    folder = tmp_path / "scenarios" / "booking"
    folder.mkdir(parents=True)
    authored = {
        "scenario_key": "s1",
        "instruction": "Book 2026-11-06, say {date:+5}",
        "persona": {"initial_message": "2026-11-06 please"},
    }
    (folder / "scenario.json").write_text(json.dumps(authored), encoding="utf-8")
    contract = AgentContract(agent="booking", real_use_cases=["book"])
    (tmp_path / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    job = _job(connector="retell_chat")
    job = job.model_copy(update={"agent": job.agent.model_copy(update={"config": {"agent_id": "agent_1"}})})
    context = he.CallRunnerContext(
        job=job,
        bundle_dir=tmp_path,
        work_directory=tmp_path / "work",
        evidence_seam=EvidenceSeam.HTTP_TOOL,
        target_provider_secret_values={RETELL_API_KEY_ALIAS: "retell-key"},
        attempt_number=1,
    )
    # The scheduler's side: the factory's runner for this connector is told each trial's move.
    isolated = he._default_build_call_runner(mock.Mock(), context)
    assert isinstance(isolated, IsolatedChatCallRunner)
    isolated.shift_dates(("s1-t1",), WORLD_NOW, 35)
    isolated.shift_dates(("s1-t2",), WORLD_NOW, 42)

    # The worker's side: the job as `run()` sends it, and the runner the worker builds for it.
    sent = replace(context, job=HarnessJob.model_validate(context.job.model_dump(mode="json")))
    told: list[dict[str, Any]] = []

    def conversation(document: dict[str, Any]) -> Any:
        told.append(document)
        raise CallAborted("stopped once the document was read")

    monkeypatch.setattr(retell, "_conversation_scenario", conversation)
    runner = retell.RetellChatCallRunner(mock.Mock(), sent)
    runtime = EnvironmentRuntime(
        runtime_id="digest:w0", world_index=0, bundle_digest="digest", state=RuntimeState.READY
    )
    for key in ("s1-t1", "s1-t2"):
        trial = SimpleNamespace(scenario_key=key, source_scenario_key="s1", scenario_id=f"id-{key}")
        with pytest.raises(CallAborted, match="stopped once the document was read"):
            asyncio.run(runner.run(trial, runtime))

    first, second = told
    assert first["instruction"] == "Book 2026-12-11, say 2026-12-11"
    assert first["persona"] == {"initial_message": "2026-12-11 please"}
    assert second["instruction"] == "Book 2026-12-18, say 2026-12-18"


def test_remote_cua_requires_chat_ingress_and_passes_certification_when_passed(
    tmp_path: Path,
) -> None:
    from fi.alk.harness.certification import (
        CertificationAuthoring,
        CertificationChecks,
        CertificationCompiler,
        CertificationRuntime,
        CertificationSource,
        CertificationStatus,
        CheckStatus,
        HarnessCertification,
        requires_chat_ingress,
        verify_runtime_certification,
    )
    from fi.alk.harness.job import (
        CUA_ENDPOINT,
        AgentConnection,
        RepositorySource,
        RuntimeIsolation,
        RuntimeRequirements,
        SourceKind,
    )
    from fi.alk.harness.repair_controller import RepairController

    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    (bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "agent": "cua-browser",
                "modality": "chat",
                "environment_needs": ["browser"],
                "surface": {
                    "sites": [
                        {
                            "name": "Portal",
                            "host": "portal.acme.test",
                            "mode": "simulated",
                            "purpose": "Billing portal",
                        }
                    ],
                    "desktop_apps": [],
                    "collateral_kinds": [],
                },
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    job = HarnessJob(
        job_id="job-cua-cert",
        run_id="run-cua-cert",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(
            kind=SourceKind.REMOTE, endpoint="https://agent.example.com/turn"
        ),
        agent=AgentConnection(connector=CUA_ENDPOINT, config={}),
        metadata={"generic_harness_v1": True, "browser_local_world": True},
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM),
    )
    assert requires_chat_ingress(job, bundle_dir) is True

    bundle_digest = "sha256:" + "a" * 64
    source_digest = "sha256:" + "b" * 64
    cert = HarnessCertification.create(
        status=CertificationStatus.CERTIFIED,
        source=CertificationSource(
            repository="https://agent.example.com",
            commit="none",
            digest=source_digest,
            schema_hash="sha256:" + "c" * 64,
        ),
        authoring=CertificationAuthoring(
            contract_hash="sha256:" + "d" * 64,
            world_ir_hash="sha256:" + "e" * 64,
            scenario_set_hash="sha256:" + "f" * 64,
        ),
        compiler=CertificationCompiler(
            version="compiler-v1",
            bundle_digest=bundle_digest,
        ),
        runtime=CertificationRuntime(snapshot="snapshot-r1", validation_attempts=1),
        checks=CertificationChecks(
            static=CheckStatus.PASSED,
            schema_and_seed=CheckStatus.PASSED,
            processes=CheckStatus.PASSED,
            chat_ingress=CheckStatus.PASSED,
            source_invariants=CheckStatus.PASSED,
            scenario_setup_ready="1/1",
            tool_contract="0/0",
            reset_equivalence=CheckStatus.PASSED,
            world_isolation=CheckStatus.PASSED,
        ),
        repairs=RepairController().history,
    )
    cert_path = tmp_path / "certification.json"
    cert_path.write_text(cert.model_dump_json(indent=2), encoding="utf-8")
    verified = verify_runtime_certification(
        cert_path,
        bundle_digest=bundle_digest,
        source_digest=source_digest,
        chat_ingress_required=True,
    )
    assert verified.checks.chat_ingress is CheckStatus.PASSED


def test_receipt_failure_cause_reaches_wire_and_omits_when_none() -> None:
    from fi.alk.harness.job import FailureCause

    async def scenario() -> None:
        capabilities = _capabilities()
        transport = FakeTransport()
        channel_state = ob.ChannelState()
        retry_policy = ob.RetryPolicy()
        tmp = Path(tempfile.mkdtemp(prefix="p10-receipt-cause-"))
        events_spool = ob.OutboundSpool(tmp / "spool", "events", sequenced=True)
        events_client = ob.EventsClient(
            capabilities,
            events_spool,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        results_client = ob.ResultsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        artifacts_client = ob.ArtifactsClient(
            capabilities,
            transport,
            retry_policy=retry_policy,
            channel_state=channel_state,
        )
        adapter = he.OutboundAdapter(
            capabilities,
            events_spool=events_spool,
            events_client=events_client,
            results_client=results_client,
            artifacts_client=artifacts_client,
            channel_state=channel_state,
        )

        await adapter.receipt(
            ResultReceipt(
                scenario_key="s-cause",
                scenario_id="platform-s-cause",
                scenario_attempt=1,
                world_index=0,
                status="errored",
                sub_goals=(),
                evaluations=(),
                call=None,
                failure=ReceiptFailure(
                    domain="infrastructure",
                    stage="running",
                    code="voice_dispatch_unacknowledged",
                    message="voice agent never acknowledged",
                    cause=FailureCause.VOICE_AGENT_NEVER_ANSWERED,
                ),
            )
        )
        await adapter.receipt(
            ResultReceipt(
                scenario_key="s-no-cause",
                scenario_id="platform-s-no-cause",
                scenario_attempt=1,
                world_index=0,
                status="errored",
                sub_goals=(),
                evaluations=(),
                call=None,
                failure=ReceiptFailure(
                    domain="agent",
                    stage="running",
                    code="call_failed",
                    message="generic call failure",
                ),
            )
        )
        with_cause = transport.receipts[("job-1", "s-cause")]
        without_cause = transport.receipts[("job-1", "s-no-cause")]
        assert with_cause["failure"]["cause"] == "voice_agent_never_answered"
        assert "cause" not in without_cause["failure"]

    asyncio.run(scenario())


def test_scheduler_forwards_voice_failure_causes_to_wire_receipt() -> None:
    from fi.alk.harness.hosted_scheduler import CallOutcome
    from fi.alk.harness.job import FailureCause

    class _NeverAnsweredRunner:
        async def run(self, *_args: Any, **_kwargs: Any) -> Any:
            raise CallAborted(
                "voice agent never acknowledged room dispatch",
                marker="voice_dispatch_unacknowledged",
                cause=FailureCause.VOICE_AGENT_NEVER_ANSWERED,
            )

    class _SilentSpokenRunner:
        async def run(self, *_args: Any, **_kwargs: Any) -> Any:
            return CallOutcome(
                calls=(),
                turns=0,
                started_at="2026-12-20T00:00:00.000Z",
                ended_at="2026-12-20T00:00:05.000Z",
                duration_ms=5000,
                evidence_collected=False,
                failure_cause=FailureCause.VOICE_AGENT_NEVER_SPOKE,
            )

    answered_harness = _build_harness(scenarios=[FakeScenario("s-ans", "id-ans", [])])
    answered_deps = replace(
        answered_harness.deps,
        build_call_runner=lambda *_a, **_kw: _NeverAnsweredRunner(),
    )
    asyncio.run(
        he.run_job(
            answered_harness.job_path,
            answered_harness.source,
            answered_harness.output,
            deps=answered_deps,
        )
    )
    answered_wire = answered_harness.transport.receipts[("job-1", "s-ans")]
    assert answered_wire["failure"]["code"] == "voice_dispatch_unacknowledged"
    assert answered_wire["failure"]["cause"] == "voice_agent_never_answered"

    silent_harness = _build_harness(scenarios=[FakeScenario("s-sil", "id-sil", [])])
    silent_deps = replace(
        silent_harness.deps,
        build_call_runner=lambda *_a, **_kw: _SilentSpokenRunner(),
    )
    asyncio.run(
        he.run_job(
            silent_harness.job_path,
            silent_harness.source,
            silent_harness.output,
            deps=silent_deps,
        )
    )
    silent_wire = silent_harness.transport.receipts[("job-1", "s-sil")]
    assert silent_wire["failure"]["code"] == "evidence_missing"
    assert silent_wire["failure"]["cause"] == "voice_agent_never_spoke"

    class _PureConversationScenario(FakeScenario):
        requires_tool_evidence: bool = False

    pure_harness = _build_harness(
        scenarios=[_PureConversationScenario("s-pure", "id-pure", [])]
    )
    pure_deps = replace(
        pure_harness.deps,
        build_call_runner=lambda *_a, **_kw: _SilentSpokenRunner(),
    )
    asyncio.run(
        he.run_job(
            pure_harness.job_path,
            pure_harness.source,
            pure_harness.output,
            deps=pure_deps,
        )
    )
    pure_wire = pure_harness.transport.receipts[("job-1", "s-pure")]
    assert pure_wire["failure"]["code"] == "evidence_missing"
    assert pure_wire["failure"]["cause"] == "voice_agent_never_spoke"


def test_run_job_fails_loud_on_fatal_or_required_missing_solvability_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fi.alk.harness.solvability import (
        PROCEDURAL_COVERAGE_FILE,
        PROCEDURAL_COVERAGE_SCHEMA_VERSION,
    )

    # 1. Fatal procedural-coverage.json on disk fails run_job with INFRASTRUCTURE domain even without env flag.
    fatal_harness = _build_harness(scenarios=[FakeScenario("s-1", "id-1", [])])
    work_dir = fatal_harness.output.parent
    cov_path = work_dir / "authoring" / "generic-harness" / PROCEDURAL_COVERAGE_FILE
    cov_path.parent.mkdir(parents=True, exist_ok=True)
    cov_path.write_text(
        json.dumps(
            {
                "schema_version": PROCEDURAL_COVERAGE_SCHEMA_VERSION,
                "k": 4,
                "total_variants": 3,
                "total_evaluated": 3,
                "kept_count": 0,
                "dropped_impossible_count": 0,
                "dropped_trivial_count": 0,
                "dropped_ungraded_count": 3,
                "runner_error": "infrastructure:call_failed: desktop terminated",
                "runner_fatal": True,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("ALK_REQUIRE_SOLVABILITY_COVERAGE", raising=False)
    exit_code = asyncio.run(
        he.run_job(
            fatal_harness.job_path,
            fatal_harness.source,
            fatal_harness.output,
            deps=fatal_harness.deps,
        )
    )
    assert exit_code == he.EXIT_OK
    assert fatal_harness.provisioner.provision_calls == 0
    fatal_terminal = fatal_harness.transport.terminal_events()
    assert len(fatal_terminal) == 1
    assert fatal_terminal[0]["payload"]["stage"] == "failed"
    assert fatal_terminal[0]["payload"]["failure"]["code"] == "solvability_coverage_failed"
    assert fatal_terminal[0]["payload"]["failure"]["domain"] == "infrastructure"
    assert_platform_reads(fatal_terminal[0]["payload"]["failure"])

    # 2. ALK_REQUIRE_SOLVABILITY_COVERAGE=1 with missing procedural-coverage.json on desktop CUA fails loud.
    req_harness = _build_harness(scenarios=[FakeScenario("s-2", "id-2", [])])
    (req_harness.bundle_dir / "contract.json").write_text(
        json.dumps(
            {
                "agent": "desktop_agent",
                "one_liner": "Operates desktop",
                "modality": "chat",
                "environment_needs": ["desktop"],
                "surface": None,
                "real_use_cases": ["Inspect windows"],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ALK_REQUIRE_SOLVABILITY_COVERAGE", "1")
    req_exit = asyncio.run(
        he.run_job(
            req_harness.job_path,
            req_harness.source,
            req_harness.output,
            deps=req_harness.deps,
        )
    )
    assert req_exit == he.EXIT_OK
    assert req_harness.provisioner.provision_calls == 0
    req_terminal = req_harness.transport.terminal_events()
    assert len(req_terminal) == 1
    assert req_terminal[0]["payload"]["stage"] == "failed"
    assert req_terminal[0]["payload"]["failure"]["code"] == "solvability_coverage_missing"
    assert req_terminal[0]["payload"]["failure"]["domain"] == "environment"
    assert_platform_reads(req_terminal[0]["payload"]["failure"])
