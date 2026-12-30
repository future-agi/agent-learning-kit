from __future__ import annotations

import asyncio
import itertools
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fi.alk.harness.bundle_v2 import BundleRuntimeV2, EvidenceSeam, RuntimeKindV2
from fi.simulate.runtime.spec import RuntimeRequirements
from urllib.request import urlopen

import pytest

from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
from fi.alk.harness.chat_readiness import (
    _chat_target_cause,
    _failure_code,
    probe_chat_ingress,
)
from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface
from fi.alk.harness.job import FailureCause
from fi.alk.harness.runtime_repair import (
    RuntimePlanPatch,
    _contract_hash,
    apply_runtime_plan_patch,
)


@pytest.fixture
def profile_app():
    state = {
        "profile": False,
        "calls": [],
        "status": None,
        "body": {"content": "Hello"},
        "delay": 0,
        "completed": threading.Event(),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"healthy")

        def do_POST(self):
            payload = json.loads(
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
            )
            state["calls"].append((self.path, payload))
            time.sleep(state["delay"])
            if self.path == "/profiles":
                state["profile"] = True
                status, body = 201, {"id": "profile"}
            else:
                status = state["status"] or (200 if state["profile"] else 404)
                body = (
                    state["body"]
                    if status == 200
                    else {"error": "missing profile secret123"}
                )
            self.send_response(status)
            self.send_header("Content-Length", str(len(json.dumps(body).encode())))
            self.end_headers()
            try:
                self.wfile.write(json.dumps(body).encode())
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                state["completed"].set()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", state
    server.shutdown()
    thread.join()
    server.server_close()


def interface(**changes):
    return RuntimeInterface(kind="http", path="/chat", port=8080, **changes)


def probe(tmp_path, url, **changes):
    args = dict(
        interface=interface(),
        endpoint=url,
        document={
            "scenario_key": "one",
            "instruction": "Do not send this",
            "persona": {"initial_message": "Hi there"},
        },
        authoring=tmp_path,
        candidate_hash="candidate",
        bundle_digest="bundle",
        secret_values={},
        redaction_values={"key": "secret123"},
        timeout=1,
    )
    args.update(changes)
    return probe_chat_ingress(**args)


def receipts(path):
    return [
        json.loads(p.read_text())
        for p in (path / "generic-harness/chat-readiness").glob("*.json")
    ]


@pytest.mark.parametrize("stream", ["stdout", "stderr", "both"])
@pytest.mark.parametrize("verbose", [False, True])
def test_command_failure_retains_both_streams_without_leaking_credentials(
    tmp_path, monkeypatch, capsys, stream, verbose
):
    import sys

    from fi.alk.harness.bundle_author_v2 import _subprocess_adapter_source

    secret = "first-secret-line\nsecond-secret-line"
    output = (
        "build progress\n" * 400 + "noise" * 1000 + "\n" + "X" * 1990 + secret + "\n"
        if verbose else secret + "\n"
    )
    statements = ["import sys"]
    for name in ("stdout", "stderr"):
        if stream in (name, "both"):
            statements.append(
                f"sys.{name}.write({output!r} + 'Configure the local provider ({name}).\\n')"
            )
    statements.append("sys.exit(1)")
    monkeypatch.setenv(
        "ALK_SUBPROCESS_COMMAND", json.dumps([sys.executable, "-c", ";".join(statements)])
    )
    namespace = {"__name__": "compiled_command_bridge"}
    exec(_subprocess_adapter_source(), namespace)
    server = ThreadingHTTPServer(("127.0.0.1", 0), namespace["Handler"])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(RuntimeValidationError) as failure:
            asyncio.run(probe(
                tmp_path, f"http://127.0.0.1:{server.server_port}",
                interface=RuntimeInterface(kind="command"),
                redaction_values={"credential": secret},
            ))
        evidence = str(failure.value) + json.dumps(receipts(tmp_path))
        assert "submitted command exited 1" in evidence
        for name in ("stdout", "stderr"):
            if stream in (name, "both"):
                assert f"Configure the local provider ({name})." in evidence
                assert f"{name}:" in evidence
        assert "first-secret-line" not in evidence
        assert "second-secret-line" not in evidence
        process_log = capsys.readouterr().err
        assert "first-secret-line" not in process_log
        assert "second-secret-line" not in process_log
        assert len(str(failure.value)) <= 4000
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_healthy_server_requires_profile_then_typed_runtime_patch_passes(
    tmp_path, profile_app
):
    url, state = profile_app
    with urlopen(url + "/health") as response:
        assert response.status == 200
    with pytest.raises(RuntimeValidationError) as error:
        asyncio.run(probe(tmp_path, url))
    assert error.value.diagnostics, str(error.value)
    assert error.value.diagnostics[0].code == "chat_ingress_configuration_invalid"
    assert receipts(tmp_path)[0]["trace"]["status_code"] == 404
    assert "secret123" not in json.dumps(receipts(tmp_path))
    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text('PROFILE_ROUTE = "/profiles"\n')
    contract = AgentContract(
        runtime=Runtime(
            language="python", command=["python", "app.py"], interface=interface()
        )
    )
    contract_path = tmp_path / "contract.json"
    contract_path.write_text(contract.model_dump_json())
    patched = contract.runtime.model_copy(
        update={
            "interface": interface(
                setup_requests=[{"path": "/profiles", "body_template": {}}]
            )
        }
    )
    apply_runtime_plan_patch(
        source,
        contract_path,
        RuntimePlanPatch(
            base_contract_hash=_contract_hash(contract),
            runtime=patched,
            evidence_paths=("app.py",),
            diagnostic_codes=("chat_ingress_configuration_invalid",),
            summary="Provision the source-owned profile before chat",
        ),
        allowed_diagnostic_codes={"chat_ingress_configuration_invalid"},
    )
    repaired = AgentContract.model_validate_json(contract_path.read_text())
    asyncio.run(probe(tmp_path, url, interface=repaired.runtime.interface))
    assert sorted(r["status"] for r in receipts(tmp_path)) == ["failed", "passed"]
    assert [path for path, _ in state["calls"]] == ["/chat", "/profiles", "/chat"]
    assert state["calls"][-1][1]["new_message"]["content"] == "Hi there"
    assert state["calls"][-1][1]["thread_id"] == "one"


def test_readiness_supplies_execution_id_without_authored_scenario(
    tmp_path, profile_app
):
    url, state = profile_app
    runtime = RuntimeInterface(
        kind="http",
        port=8080,
        path="/{{execution_id}}",
        setup_requests=[{"path": "/profiles", "body_template": {}}],
    )

    asyncio.run(probe(tmp_path, url, interface=runtime))

    assert [path for path, _ in state["calls"]] == ["/profiles", "/one"]


@pytest.mark.parametrize(
    "status,code",
    [
        (400, "chat_ingress_configuration_invalid"),
        (404, "chat_ingress_configuration_invalid"),
        (405, "chat_ingress_configuration_invalid"),
        (415, "chat_ingress_configuration_invalid"),
        (422, "chat_ingress_configuration_invalid"),
        (401, "credential_missing"),
        (403, "credential_missing"),
        (408, "external_service_unavailable"),
        (429, "external_service_unavailable"),
        (502, "external_service_unavailable"),
        (503, "external_service_unavailable"),
        (504, "external_service_unavailable"),
        (500, "chat_ingress_failed"),
    ],
)
def test_failure_routing(tmp_path, profile_app, status, code):
    url, state = profile_app
    state["status"] = status
    with pytest.raises(RuntimeValidationError) as error:
        asyncio.run(probe(tmp_path, url))
    assert error.value.diagnostics[0].code == code
    # The agent answered with an error status: that is no refusal and no timeout.
    assert error.value.cause is None


@pytest.fixture
def silent_or_closed_port(request):
    """A port whose agent accepts and never answers, or one that refuses the connection."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    if request.param == "silent":
        listener.listen()
    else:
        listener.close()  # nothing holds the port: the connection is refused
    try:
        yield url
    finally:
        listener.close()


@pytest.mark.parametrize(
    "silent_or_closed_port,cause",
    [
        ("silent", FailureCause.CHAT_TARGET_TIMEOUT),
        ("closed", FailureCause.CHAT_TARGET_REFUSED),
    ],
    indirect=["silent_or_closed_port"],
)
def test_ingress_names_a_silent_or_closed_agent_by_a_closed_cause(
    tmp_path, silent_or_closed_port, cause
):
    with pytest.raises(RuntimeValidationError) as error:
        asyncio.run(probe(tmp_path, silent_or_closed_port))
    assert error.value.cause is cause


def test_evidence_fetch_timeout_after_a_chat_answer_is_no_chat_target_cause():
    # The chat answered; only the completed-tool-events GET timed out.
    trace = {"timeout_error": True, "failure_stage": "tool_events", "status_code": 200}
    assert _chat_target_cause(trace) is None
    assert (
        _chat_target_cause({"timeout_error": True, "failure_stage": "http"})
        is FailureCause.CHAT_TARGET_TIMEOUT
    )


@pytest.mark.parametrize(
    "body,passed",
    [
        ({"content": "  "}, False),
        ({"error": "failed"}, False),
        ({"content": "I cannot do that"}, True),
        ({"tool_calls": [{"name": "lookup", "arguments": {}}]}, True),
    ],
)
def test_response_acceptance_without_tool_replay(tmp_path, profile_app, body, passed):
    url, state = profile_app
    state.update(profile=True, body=body)
    if passed:
        asyncio.run(probe(tmp_path, url))
    else:
        with pytest.raises(RuntimeValidationError):
            asyncio.run(probe(tmp_path, url))
    assert len(state["calls"]) == 1


def test_cancellation_drains_http_worker_before_return(tmp_path, profile_app):
    url, state = profile_app
    state.update(profile=True, delay=0.08)

    async def run():
        task = asyncio.create_task(probe(tmp_path, url))
        while not state["calls"]:
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state["completed"].is_set()

    asyncio.run(run())
    assert receipts(tmp_path)[0]["status"] == "cancelled"


def test_setup_and_chat_share_deadline(tmp_path, profile_app):
    url, state = profile_app
    state["delay"] = 0.07
    with pytest.raises(RuntimeValidationError) as error:
        asyncio.run(
            probe(
                tmp_path,
                url,
                interface=interface(setup_requests=[{"path": "/profiles"}]),
                timeout=0.1,
            )
        )
    assert error.value.diagnostics[0].code == "chat_ingress_timeout"
    assert error.value.diagnostics[0].retryable is True
    assert "0.1" in str(error.value)
    receipt = receipts(tmp_path)[0]
    assert receipt["status"] == "failed"
    assert receipt["timeout_seconds"] == 0.1
    assert receipt["trace"]["timeout_error"] is True


def test_readiness_prefers_broadest_generated_tool_workflow(tmp_path):
    from fi.alk.harness.authoring_runtime_validation import (
        _representative_chat_scenario,
    )

    bundle = tmp_path / "bundle"
    scenarios = [
        SimpleNamespace(scenario_key="explain", requires_tool_evidence=True),
        SimpleNamespace(scenario_key="edit", requires_tool_evidence=True),
        SimpleNamespace(scenario_key="chat", requires_tool_evidence=False),
    ]
    solutions = {
        "explain": ["think", "finish"],
        "edit": ["think", "file_editor", "terminal", "file_editor", "finish"],
        "chat": ["one", "two", "three", "four", "five", "six"],
    }
    for key, tools in solutions.items():
        folder = bundle / "scenarios" / key
        folder.mkdir(parents=True)
        (folder / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": key,
                    "solution": [{"tool": tool} for tool in tools],
                }
            )
        )

    selected = _representative_chat_scenario(scenarios, bundle)

    assert selected.scenario_key == "edit"


def _setup_validate_once_harness(
    tmp_path,
    monkeypatch,
    *,
    target_url: str,
    scenario_entries: list[tuple[str, str]],
    scenarios: list[Any],
    app_source: str = 'ROUTE = "/chat"\n',
    on_reset=None,
    on_close=None,
    on_invariants=None,
    on_freeze=None,
    expect_include_scenarios: bool | None = None,
):
    from fi.alk.harness import authoring_runtime_validation as validation
    from fi.alk.harness import (
        bundle_author_v2,
        certification,
        hosted_entrypoint,
        process_preflight,
        process_runtime,
        scenario_source,
        source_data_invariants,
    )

    source = tmp_path / "source"
    source.mkdir()
    (source / "app.py").write_text(app_source)
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    secrets = tmp_path / "secrets.json"
    secrets.write_text('{"key": "secret123"}')
    contract = AgentContract(
        runtime=Runtime(
            language="python", command=["python", "app.py"], interface=interface()
        )
    )
    contract_path = authoring / "contract.json"
    contract_path.write_text(contract.model_dump_json())

    calls: list[str] = []
    evidence: dict[str, Any] = {}

    class Store:
        RUNTIME_EVIDENCE = "runtime-evidence.json"
        CERTIFICATION = "certification.json"

        def __init__(self, root):
            pass

        def read_source_model(self):
            return SimpleNamespace(actions=(), fingerprint="schema", engine="none")

        def read_world_ir(self):
            return SimpleNamespace(fingerprint="world")

        def write_runtime_evidence(self, value):
            evidence["value"] = value

        def write_tool_certification(self, value):
            pass

        def write_action_certification(self, value):
            pass

        def write_repair_history(self, value):
            pass

    class Provider:
        def __init__(self, **kwargs):
            pass

        async def provision(self, manifest, **kwargs):
            calls.append("provision")
            artifacts = kwargs["work_directory"] / "artifacts"
            artifacts.mkdir()
            (artifacts / "build.json").write_text('{"conformance":true}')
            return [
                SimpleNamespace(
                    world_index=0,
                    endpoints={"target_http": SimpleNamespace(address=target_url)},
                )
            ]

        async def reset(self, *args, **kwargs):
            calls.append("reset")
            if on_reset is not None:
                on_reset()

        async def clone_world_database(self, *_args, **_kwargs):
            return None

        async def close(self, **kwargs):
            calls.append("close")
            if on_close is not None:
                on_close(kwargs["work_directory"], authoring)

    class World:
        def read_only(self):
            return self

        def state(self):
            return {}

        def checkpoint(self):
            return "baseline"

    class Factory:
        def __init__(self, work, bundle):
            pass

        async def create(self, *args, **kwargs):
            return World()

    def make_bundle(**kwargs):
        target = kwargs["output"]
        if expect_include_scenarios is not None:
            assert kwargs["include_scenarios"] is expect_include_scenarios
        target.mkdir(parents=True)
        (target / "contract.json").write_text(contract_path.read_text())
        for folder, key in scenario_entries:
            scenario_dir = target / f"scenarios/{folder}"
            scenario_dir.mkdir(parents=True)
            (scenario_dir / "scenario.json").write_text(json.dumps({"scenario_key": key}))
        return SimpleNamespace(
            digest="bundle",
            provenance=SimpleNamespace(source_digest="source"),
            runtime=BundleRuntimeV2(
                kind=RuntimeKindV2.PROCESS, evidence_seam=EvidenceSeam.HTTP_TOOL
            ),
        )

    async def invariants(*args, **kwargs):
        if on_invariants is not None:
            on_invariants(calls)
        return []

    async def check(*args, **kwargs):
        pass

    def freeze(*args):
        calls.append("freeze")
        if on_freeze is not None:
            on_freeze(evidence)

    monkeypatch.setattr(certification, "GenericHarnessArtifactStore", Store)
    monkeypatch.setattr(process_runtime, "ProcessRuntimeProvider", Provider)
    monkeypatch.setattr(hosted_entrypoint, "ProcessWorldFactory", Factory)
    monkeypatch.setattr(bundle_author_v2, "author_bundle_v2", make_bundle)
    monkeypatch.setattr(process_preflight, "preflight_bundle", lambda *a, **k: None)
    monkeypatch.setattr(scenario_source, "load_scenarios", lambda *a, **k: scenarios)
    monkeypatch.setattr(source_data_invariants, "author_invariants", invariants)
    monkeypatch.setattr(source_data_invariants, "check_invariants", check)
    monkeypatch.setattr(validation, "_freeze_certified_bundle", freeze)

    return SimpleNamespace(
        source=source,
        authoring=authoring,
        secrets=secrets,
        contract=contract,
        contract_path=contract_path,
        calls=calls,
        evidence=evidence,
    )


@pytest.mark.parametrize("readiness_only", [False, True])
@pytest.mark.parametrize("required_workflow", [False, True])
def test_validation_rejects_healthy_unprovisioned_chat_before_invariants(
    tmp_path, monkeypatch, profile_app, readiness_only, required_workflow
):
    from fi.alk.harness import authoring_runtime_validation as validation
    from fi.alk.harness import chat_readiness
    from fi.alk.harness.certification import CheckStatus
    from fi.alk.harness.process_diagnostics import retain_process_log

    url, state = profile_app
    scenario_entries = (
        []
        if readiness_only
        else (
            [("00-refusal", "refusal"), ("01-one", "one")]
            if required_workflow
            else [("one", "one")]
        )
    )

    def on_close(work, authoring_dir):
        log = work / "process.log"
        log.write_text("current attempt detail secret123")
        retain_process_log(
            log,
            work=work,
            destination=authoring_dir / "generic-harness",
            secrets={"key": "secret123"},
        )

    def on_invariants(recorded_calls):
        recorded_calls.append("invariants")
        assert state["profile"] is False

    def on_freeze(recorded_evidence):
        assert state["profile"] is False
        assert recorded_evidence["value"].checks.chat_ingress is CheckStatus.PASSED

    scenarios: list[Any] = []
    harness = _setup_validate_once_harness(
        tmp_path,
        monkeypatch,
        target_url=url,
        app_source='PROFILE_ROUTE = "/profiles"\n',
        scenario_entries=scenario_entries,
        scenarios=scenarios,
        on_reset=lambda: state.__setitem__("profile", False),
        on_close=on_close,
        on_invariants=on_invariants,
        on_freeze=on_freeze,
        expect_include_scenarios=not readiness_only,
    )
    source = harness.source
    authoring = harness.authoring
    secrets = harness.secrets
    contract = harness.contract
    contract_path = harness.contract_path
    calls = harness.calls
    evidence = harness.evidence

    if required_workflow:
        scenarios.append(
            SimpleNamespace(
                scenario_key="refusal",
                scenario_id="refusal-id",
                requires_tool_evidence=False,
                setup=lambda w: calls.append("refusal-setup"),
                ready=lambda w: True,
            )
        )
    scenarios.append(
        SimpleNamespace(
            scenario_key="one",
            scenario_id="scenario-id",
            requires_tool_evidence=required_workflow,
            setup=lambda w: calls.append("setup"),
            ready=lambda w: True,
        )
    )

    log_dir = authoring / "generic-harness/process-logs"
    log_dir.mkdir(parents=True)
    (log_dir / "old.log").write_text("unrelated old attempt")

    workflow_selections = []

    async def workflow(**kwargs):
        workflow_selections.append(kwargs["scenario"].scenario_key)
        assert kwargs["scenario"].requires_tool_evidence
        current = AgentContract.model_validate_json(contract_path.read_text())
        await probe(
            authoring,
            url,
            interface=current.runtime.interface,
            scenario_key=kwargs["scenario"].scenario_key,
        )

    monkeypatch.setattr(chat_readiness, "probe_chat_workflow", workflow)
    job = SimpleNamespace(
        source=SimpleNamespace(kind=None),
        agent=SimpleNamespace(secret_refs={}),
        metadata={"generic_harness_v1": True},
        scenario_count=2 if required_workflow else 1,
        runtime=RuntimeRequirements(),
        seed=0,
    )

    async def validate(*args):
        return await validation.validate_once(
            job, source, authoring, secrets_path=secrets, local_runtime=True,
            readiness_only=readiness_only,
        )

    with pytest.raises(RuntimeValidationError) as error:
        asyncio.run(validate())
    assert error.value.diagnostics, str(error.value)
    assert error.value.diagnostics[0].code == "chat_ingress_configuration_invalid"
    assert calls == (["provision", "reset", "close"] if readiness_only
                     else ["provision", "reset", "setup", "close"])
    assert "current attempt detail" in error.value.process_evidence
    assert "secret123" not in error.value.process_evidence
    assert "unrelated old attempt" not in error.value.process_evidence
    assert len(receipts(authoring)) == 1
    repaired_runtime = contract.runtime.model_copy(
        update={"interface": interface(setup_requests=[{"path": "/profiles"}])}
    )
    from fi.alk.harness import runtime_repair

    repairs = []

    async def request_patch(source_path, current_contract, diagnostics, **kwargs):
        assert "current attempt detail" in kwargs["guidance"]
        assert "secret123" not in kwargs["guidance"]
        assert "unrelated old attempt" not in kwargs["guidance"]
        repairs.append(tuple(item.code for item in diagnostics))
        return RuntimePlanPatch(
            base_contract_hash=_contract_hash(current_contract),
            runtime=repaired_runtime,
            evidence_paths=("app.py",),
            diagnostic_codes=("chat_ingress_configuration_invalid",),
            summary="Provision source profile",
        )

    monkeypatch.setattr(runtime_repair, "request_runtime_plan_patch", request_patch)
    asyncio.run(
        validation.validate_and_repair(
            job, source, authoring, validate=validate, readiness_only=readiness_only
        )
    )
    assert repairs == [("chat_ingress_configuration_invalid",)]
    if readiness_only:
        assert calls[-2:] == ["reset", "close"]
        assert "setup" not in calls and "invariants" not in calls and "freeze" not in calls
        assert evidence == {}
        assert not (authoring / "runtime-validation.json").exists()
        assert not (authoring / "generic-harness/certification.json").exists()
        assert not (authoring / "scenarios").exists()
        assert all("scenario_key" not in item for item in receipts(authoring))
        assert json.loads((authoring / "generic-harness/runtime-readiness.json").read_text())["reset"] == "equivalent"
        assert (authoring / "generic-harness/readiness-repair-history.json").exists()
    else:
        assert calls[-2:] == ["freeze", "close"]
    assert workflow_selections == (["one", "one", "one"] if required_workflow and not readiness_only else [])
    assert sorted(item["status"] for item in receipts(authoring)) == [
        "failed",
        "failed",
        "passed",
    ]


def test_declared_application_error_and_extraction_fail_terminal(tmp_path, profile_app):
    url, state = profile_app
    state.update(profile=True, body={"status": "error", "message": "failed secret123"})
    for target in (
        interface(
            failure_rule={
                "status_path": "status",
                "failure_values": ["error"],
                "message_path": "message",
            }
        ),
        interface(
            protocol="json_template", request_template={}, response_path="missing"
        ),
    ):
        with pytest.raises(RuntimeValidationError) as error:
            asyncio.run(probe(tmp_path, url, interface=target))
        assert error.value.diagnostics[0].code == "chat_ingress_failed"
    assert "secret123" not in json.dumps(receipts(tmp_path))


def test_response_path_must_select_chat_content_not_message_envelope(tmp_path, profile_app):
    url, state = profile_app
    state.update(profile=True, body={"response": {"role": "assistant", "content": "Hello"}})
    target = interface(protocol="json_template", request_template={}, response_path="response")
    with pytest.raises(RuntimeValidationError) as error:
        asyncio.run(probe(tmp_path, url, interface=target))
    assert error.value.diagnostics[0].code == "chat_ingress_failed"
    target = target.model_copy(update={"response_path": "response.content"})
    asyncio.run(probe(tmp_path, url, interface=target))
    assert len(state["calls"]) == 2


def test_json_template_refusal_path_sync():
    from fi.simulate.agent.wrappers.http import HTTPAgentWrapper

    wrapper = HTTPAgentWrapper(
        endpoint="http://127.0.0.1:8080/chat",
        protocol="json_template",
        request_template={"question": "{{new_message_content}}"},
        response_path="answer",
        refusal_path="refused",
    )
    assert (
        wrapper._agent_response_from_payload(
            {"answer": "", "refused": "Personal data is not available."}
        ).content
        == "Personal data is not available."
    )
    # Non-empty primary response_path is preferred over refusal_path.
    assert (
        wrapper._agent_response_from_payload(
            {"answer": "42 orgs", "refused": "ignored"}
        ).content
        == "42 orgs"
    )
    # Non-string values at refusal_path are ignored.
    for non_string in (False, True, 0, 123, {"reason": "x"}, ["x"]):
        assert (
            wrapper._agent_response_from_payload(
                {"answer": "", "refused": non_string}
            ).content
            == ""
        )
    # Omitted response_path key (e.g. Pydantic exclude_none=True) falls back to refusal_path.
    assert (
        wrapper._agent_response_from_payload(
            {"refused": "Cannot share PII."}
        ).content
        == "Cannot share PII."
    )
    # Missing response_path still raises ValueError when refusal_path is absent, empty, or non-string.
    for broken_body in (
        {"other": "x"},
        {"refused": ""},
        {"refused": False},
    ):
        with pytest.raises(ValueError, match="response_path segment not found"):
            wrapper._agent_response_from_payload(broken_body)

    # Arbitrary field name and nested path work with zero hard-coded key names.
    nested = HTTPAgentWrapper(
        endpoint="http://127.0.0.1:8080/chat",
        protocol="json_template",
        request_template={"question": "{{new_message_content}}"},
        response_path="data.answer",
        refusal_path="data.blocked_reason",
    )
    assert (
        nested._agent_response_from_payload(
            {"data": {"answer": "", "blocked_reason": "Policy violation."}}
        ).content
        == "Policy violation."
    )

    # Without refusal_path declared, sibling fields are never guessed.
    plain = HTTPAgentWrapper(
        endpoint="http://127.0.0.1:8080/chat",
        protocol="json_template",
        request_template={"question": "{{new_message_content}}"},
        response_path="answer",
    )
    assert (
        plain._agent_response_from_payload({"answer": "", "refused": "false"}).content
        == ""
    )


def test_json_template_refusal_path_async():
    from fi.simulate.agent.wrappers.http import (
        _extract_async_text,
        _launch_response_needs_completion,
    )

    # B2: final_output stays ahead of refusal_path on async responses.
    assert (
        _extract_async_text(
            {"answer": "", "refusal": "none", "final_output": "The total is 42."},
            response_path="answer",
            refusal_path="refusal",
            run_id=None,
        )
        == "The total is 42."
    )

    # B3: running / in_progress + null answer + refused (bool or string) keeps polling.
    for status in ("running", "in_progress"):
        assert (
            _launch_response_needs_completion(
                {"status": status, "answer": None, "refused": False},
                "answer",
                run_id="run-1",
                refusal_path="refused",
            )
            is True
        )
        assert (
            _launch_response_needs_completion(
                {"status": status, "answer": None, "refused": "false"},
                "answer",
                run_id="run-1",
                refusal_path="refused",
            )
            is True
        )

    # Completed async response with empty answer + non-empty refusal string completes cleanly.
    completed_refusal = {
        "status": "completed",
        "answer": "",
        "refused": "PII is not available.",
    }
    assert (
        _launch_response_needs_completion(
            completed_refusal,
            "answer",
            run_id="run-1",
            refusal_path="refused",
        )
        is False
    )
    assert (
        _extract_async_text(
            completed_refusal,
            response_path="answer",
            refusal_path="refused",
            run_id="run-1",
        )
        == "PII is not available."
    )

    # Async detail-fetch payload still in progress with refusal text does not return early text.
    in_progress_detail = {
        "status": "running",
        "answer": "",
        "refused": "Still checking policy.",
    }
    assert (
        _extract_async_text(
            in_progress_detail,
            response_path="answer",
            refusal_path="refused",
            run_id="run-1",
        )
        == ""
    )

    # Omitted response_path key on async completed vs running refusal payloads.
    completed_omitted_reply = {
        "status": "completed",
        "refused": "PII is not available.",
    }
    assert (
        _launch_response_needs_completion(
            completed_omitted_reply,
            "answer",
            run_id="run-1",
            refusal_path="refused",
        )
        is False
    )
    assert (
        _extract_async_text(
            completed_omitted_reply,
            response_path="answer",
            refusal_path="refused",
            run_id="run-1",
        )
        == "PII is not available."
    )
    running_omitted_reply = {
        "status": "running",
        "refused": "Still checking policy.",
    }
    assert (
        _launch_response_needs_completion(
            running_omitted_reply,
            "answer",
            run_id="run-1",
            refusal_path="refused",
        )
        is True
    )
    assert (
        _extract_async_text(
            running_omitted_reply,
            response_path="answer",
            refusal_path="refused",
            run_id="run-1",
        )
        == ""
    )


def test_json_template_refusal_path_probe(tmp_path, profile_app):
    url, state = profile_app
    target = interface(
        protocol="json_template",
        request_template={"question": "{{new_message_content}}"},
        response_path="answer",
        refusal_path="refused",
    )

    # Passes readiness when refusal string at refusal_path is non-empty (present or omitted answer key).
    for refusal_body in (
        {"answer": "", "refused": "Personal data is not available."},
        {"refused": "Personal data is not available."},
    ):
        state.update(profile=True, body=refusal_body)
        asyncio.run(probe(tmp_path, url, interface=target))

    # Real-empty-answer agent (empty string or boolean refused) still fails readiness.
    for empty_body in (
        {"answer": "", "refused": ""},
        {"answer": "", "refused": False},
    ):
        state.update(profile=True, body=empty_body)
        with pytest.raises(RuntimeValidationError) as error:
            asyncio.run(probe(tmp_path, url, interface=target))
        assert error.value.diagnostics[0].code == "chat_ingress_failed"

    # Without refusal_path, a string status field does not pass readiness.
    no_refusal_target = interface(
        protocol="json_template",
        request_template={"question": "{{new_message_content}}"},
        response_path="answer",
    )
    state.update(profile=True, body={"answer": "", "refused": "false"})
    with pytest.raises(RuntimeValidationError) as error:
        asyncio.run(probe(tmp_path, url, interface=no_refusal_target))
    assert error.value.diagnostics[0].code == "chat_ingress_failed"


def test_receipt_redaction_preserves_controller_identity(tmp_path, profile_app):
    url, state = profile_app
    with pytest.raises(RuntimeValidationError):
        asyncio.run(
            probe(
                tmp_path,
                url,
                candidate_hash="sha256:111",
                bundle_digest="sha256:123",
                redaction_values={"config": "1", "token": "secret123"},
            )
        )
    receipt = receipts(tmp_path)[0]
    assert receipt["candidate_hash"] == "sha256:111"
    assert receipt["bundle_digest"] == "sha256:123"
    assert receipt["diagnostic"]["code"] == "chat_ingress_configuration_invalid"
    assert "secret123" not in json.dumps(receipt)


@pytest.mark.parametrize(
    "calls,passed",
    [
        ([{}], False),
        ([{"name": " "}], False),
        ([{"name": "lookup", "arguments": "not-json"}], False),
        ([{"name": "lookup", "arguments": "[]"}], False),
        ([{"name": "lookup", "arguments": []}], False),
        ([{"name": "lookup"}, {}], False),
        ([{"name": "lookup"}], True),
        ([{"name": "lookup", "arguments": {"id": 1}}], True),
        ([{"function": {"name": "lookup", "arguments": '{"id":1}'}}], True),
    ],
)
@pytest.mark.parametrize("content", ["", "Here is the answer"])
def test_all_tool_calls_must_be_usable_even_with_text(
    tmp_path, profile_app, calls, passed, content
):
    url, state = profile_app
    state.update(profile=True, body={"content": content, "tool_calls": calls})
    if passed:
        asyncio.run(probe(tmp_path, url))
    else:
        with pytest.raises(RuntimeValidationError) as error:
            asyncio.run(probe(tmp_path, url))
        assert error.value.diagnostics[0].code == "chat_ingress_failed"
    assert len(state["calls"]) == 1


@pytest.mark.parametrize("recovers", [True, False])
def test_dependency_patch_repeats_identical_http_request_and_stops_without_new_evidence(tmp_path, profile_app, recovers):
    from fi.alk.harness.authoring_runtime_validation import validate_and_repair

    url, state = profile_app
    state.update(profile=True)
    source = tmp_path / "source"
    authoring = tmp_path / "authoring"
    source.mkdir()
    authoring.mkdir()
    (source / "app.py").write_text("# immutable source")
    (source / "pyproject.toml").write_text(
        '[project]\nname="fixture"\nversion="1"\n'
        '[project.optional-dependencies]\nrenamed_transport=["declared-package"]\n'
    )
    (authoring / "scenarios.json").write_text('{"original": true}')
    target = interface(protocol="json_template", request_template={"messages": "{{messages}}"}, response_path="response")
    contract = AgentContract(agent="fixture", runtime=Runtime(
        language="python", execution="native", command=["python", "app.py"], interface=target,
    ))
    (authoring / "contract.json").write_text(contract.model_dump_json())
    snapshots = {path: path.read_bytes() for path in source.iterdir()}
    repairs = []
    builds = []

    async def validate(_job, _source, _authoring):
        current = AgentContract.model_validate_json((authoring / "contract.json").read_text())
        builds.append(current.runtime.extras)
        state["body"] = (
            {"response": "Ready"} if current.runtime.extras and recovers
            else {"error": "Cannot import declared-package secret123"}
        )
        await probe(authoring, url, interface=current.runtime.interface, candidate_hash=_contract_hash(current))
        return 1

    async def repair(_phase, guidance):
        assert "Cannot import declared-package" in guidance
        assert "secret123" not in guidance
        repairs.append(guidance)
        current = AgentContract.model_validate_json((authoring / "contract.json").read_text())
        if current.runtime.extras:
            return None
        return RuntimePlanPatch(
            base_contract_hash=_contract_hash(contract),
            runtime=contract.runtime.model_copy(update={"extras": ["renamed_transport"]}),
            evidence_paths=("pyproject.toml",), diagnostic_codes=("chat_ingress_failed",),
            summary="Investigate the declared transport dependency group.",
        )

    run = validate_and_repair(SimpleNamespace(metadata={"generic_harness_v1": True}), source, authoring, validate=validate, repair=repair)
    if recovers:
        asyncio.run(run)
    else:
        with pytest.raises(RuntimeValidationError):
            asyncio.run(run)
    assert len(repairs) == (1 if recovers else 2)
    assert builds == [[], ["renamed_transport"]]
    assert len(state["calls"]) == 2
    assert state["calls"][0] == state["calls"][1]
    assert sorted(item["status"] for item in receipts(authoring)) == (["failed", "passed"] if recovers else ["failed", "failed"])
    assert (authoring / "generic-harness/runtime-plan-repair-1.json").is_file()
    assert all(path.read_bytes() == body for path, body in snapshots.items())
    assert (authoring / "scenarios.json").read_text() == '{"original": true}'


@pytest.mark.parametrize("kind,code,cause", [
    ("timeout", "chat_ingress_timeout", FailureCause.CHAT_TARGET_TIMEOUT),
    ("wrapped_timeout", "chat_ingress_timeout", FailureCause.CHAT_TARGET_TIMEOUT),
    ("url_error_text", "external_service_unavailable", FailureCause.CHAT_TARGET_REFUSED),
    ("connection", "external_service_unavailable", FailureCause.CHAT_TARGET_REFUSED),
    ("value_error_text", "chat_ingress_failed", None),
])
def test_ingress_classifies_timeout_type_not_message(
    tmp_path, monkeypatch, kind, code, cause
):
    import urllib.error
    import urllib.request

    errors = {
        "timeout": TimeoutError("deadline reached"),
        "wrapped_timeout": urllib.error.URLError(TimeoutError("deadline reached")),
        "url_error_text": urllib.error.URLError("timed out"),
        "connection": ConnectionError("timed out"),
        "value_error_text": ValueError("timed out"),
    }

    def fail(*args, **kwargs):
        raise errors[kind]

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fail)
    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(probe(tmp_path, "http://127.0.0.1:1"))
    assert failure.value.diagnostics[0].code == code
    assert failure.value.cause is cause
    receipt = receipts(tmp_path)[0]
    assert receipt["timeout_seconds"] == 1
    assert receipt["trace"]["timeout_error"] is (code == "chat_ingress_timeout")


@pytest.mark.parametrize(
    ("trace", "code"),
    [
        (
            {
                "failure_stage": "stream",
                "stream_reason": "sse_disconnect",
                "network_error": True,
            },
            "external_service_unavailable",
        ),
        (
            {"failure_stage": "stream", "stream_reason": "sse_content_type"},
            "chat_ingress_configuration_invalid",
        ),
        (
            {
                "failure_stage": "stream",
                "stream_reason": "sse_incomplete",
                "stream_completion_path_seen": False,
            },
            "chat_ingress_configuration_invalid",
        ),
        (
            {
                "failure_stage": "stream",
                "stream_reason": "sse_incomplete",
                "stream_completion_path_seen": True,
            },
            "chat_ingress_failed",
        ),
        (
            {
                "failure_stage": "http",
                "status_code": 503,
                "response_excerpt": "Agent invocation failed: No module named 'openai'",
            },
            "chat_ingress_failed",
        ),
        (
            {
                "failure_stage": "http",
                "status_code": 502,
                "error": "ModuleNotFoundError: No module named 'anthropic'",
            },
            "chat_ingress_failed",
        ),
        (
            {
                "failure_stage": "http",
                "status_code": 503,
                "response_excerpt": "upstream temporarily unavailable",
            },
            "external_service_unavailable",
        ),
        (
            {
                "failure_stage": "tool_events",
                "status_code": 503,
                "response_excerpt": "Agent invocation failed: No module named 'openai'",
            },
            "external_service_unavailable",
        ),
    ],
)
def test_ingress_classifies_stream_transport_failures(trace, code):
    assert _failure_code(trace) == code


@pytest.mark.parametrize("reset_mode", ["restore", "leave_mutated", "error"])
def test_internal_readiness_initializes_real_chat_and_requires_reset(tmp_path, profile_app, reset_mode):
    from fi.alk.harness.authoring_runtime_validation import _probe_runtime_readiness

    url, state = profile_app
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(runtime=Runtime(
        language="python", command=["python", "app.py"],
        interface=interface(setup_requests=[{"path": "/profiles"}]),
    ))

    trace_ticks = itertools.count(1)

    class World:
        def read_only(self):
            return self

        def state(self):
            return {
                "profiles": [{"present": state["profile"]}],
                "_alk_tool_trace": [{"at": next(trace_ticks)}],
            }

    class Factory:
        async def create(self, *args, **kwargs):
            return World()

    class Provider:
        async def reset(self, *args, **kwargs):
            if reset_mode == "error":
                raise RuntimeError("cannot reset")
            if reset_mode == "restore":
                state["profile"] = False

    async def run():
        await _probe_runtime_readiness(
            job=SimpleNamespace(seed=0), source=source, authoring=authoring,
            manifest=SimpleNamespace(digest="bundle"), contract=contract,
            provider=Provider(), runtime=SimpleNamespace(
                endpoints={"target_http": SimpleNamespace(address=url)}
            ), factory=Factory(), work=tmp_path, values={}, redactions={},
        )

    if reset_mode == "restore":
        asyncio.run(run())
    else:
        with pytest.raises(RuntimeValidationError, match="reset"):
            asyncio.run(run())
    assert [path for path, _ in state["calls"]] == ["/profiles", "/chat"]
    assert all("scenario_key" not in item for item in receipts(authoring))
    receipt = json.loads((authoring / "generic-harness/runtime-readiness.json").read_text())
    assert receipt["status"] == ("passed" if reset_mode == "restore" else "failed")
    assert not (authoring / "scenarios").exists()
    assert not (authoring / "runtime-validation.json").exists()


@pytest.mark.parametrize("reset_mode", ["error", "leave_mutated"])
def test_internal_readiness_preserves_probe_error_when_cleanup_reset_fails(
    tmp_path, monkeypatch, reset_mode
):
    from fi.alk.harness import chat_readiness
    from fi.alk.harness.authoring_runtime_validation import _probe_runtime_readiness

    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    contract = AgentContract(runtime=Runtime(
        language="python", command=["python", "app.py"],
        interface=interface(),
    ))
    mutated = False
    reset_calls = 0

    async def fail_probe(**kwargs):
        nonlocal mutated
        mutated = True
        raise RuntimeValidationError("runtime", "probe boom")

    monkeypatch.setattr(chat_readiness, "probe_chat_ingress", fail_probe)

    class World:
        def read_only(self):
            return self

        def state(self):
            return {"profiles": [{"mutated": mutated}]}

    class Factory:
        async def create(self, *args, **kwargs):
            return World()

    class Provider:
        async def reset(self, *args, **kwargs):
            nonlocal reset_calls
            reset_calls += 1
            if reset_mode == "error":
                raise RuntimeError("cleanup reset failed")

    with pytest.raises(RuntimeValidationError, match="probe boom"):
        asyncio.run(_probe_runtime_readiness(
            job=SimpleNamespace(seed=0), source=source, authoring=authoring,
            manifest=SimpleNamespace(digest="bundle"), contract=contract,
            provider=Provider(), runtime=SimpleNamespace(
                endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:9")}
            ), factory=Factory(), work=tmp_path, values={}, redactions={},
        ))
    assert reset_calls == 1
    receipt = json.loads((authoring / "generic-harness/runtime-readiness.json").read_text())
    assert receipt["status"] == "failed"
    assert receipt["reset"] == "failed"


def test_internal_readiness_keeps_the_cause_of_an_agent_that_crashes_on_reset(
    tmp_path, profile_app
):
    """The agent answered once, then exited when the reset restarted it."""
    from fi.alk.harness.authoring_runtime_validation import _probe_runtime_readiness
    from fi.alk.harness.process_runtime import ProcessRuntimeError

    url, _state = profile_app
    contract = AgentContract(runtime=Runtime(
        language="python", command=["python", "app.py"],
        interface=interface(setup_requests=[{"path": "/profiles"}]),
    ))

    class World:
        def read_only(self):
            return self

        def state(self):
            return {}

    class Factory:
        async def create(self, *args, **kwargs):
            return World()

    class Provider:
        async def reset(self, *args, **kwargs):
            raise ProcessRuntimeError(
                "depends_on", "spawn_failed", "agent: exited before started_check passed",
                process="agent", cause=FailureCause.AGENT_EXITED_BEFORE_READY,
            )

    with pytest.raises(RuntimeValidationError, match="reset") as failure:
        asyncio.run(_probe_runtime_readiness(
            job=SimpleNamespace(seed=0), source=tmp_path, authoring=tmp_path,
            manifest=SimpleNamespace(digest="bundle"), contract=contract,
            provider=Provider(), runtime=SimpleNamespace(
                endpoints={"target_http": SimpleNamespace(address=url)}
            ), factory=Factory(), work=tmp_path, values={}, redactions={},
        ))
    assert failure.value.cause is FailureCause.AGENT_EXITED_BEFORE_READY


def workflow_probe(tmp_path, url, **changes):
    from fi.alk.harness.chat_readiness import probe_chat_workflow

    bundle = tmp_path / "bundle"
    bundle.mkdir(exist_ok=True)
    contract = changes.pop("contract", AgentContract(
        runtime=Runtime(language="python", command=["python", "app.py"], interface=interface()),
    ))
    (bundle / "contract.json").write_text(contract.model_dump_json())
    scenario_dir = bundle / "scenarios" / "private"
    scenario_dir.mkdir(parents=True, exist_ok=True)
    (scenario_dir / "scenario.json").write_text(json.dumps({
        "scenario_key": "private", "name": "private", "instruction": "Look up the account",
    }))
    args = dict(
        job=SimpleNamespace(metadata={}, require_tool_workflow=True), source=tmp_path,
        bundle=bundle, authoring=tmp_path, work_directory=tmp_path,
        runtime=SimpleNamespace(
            metadata={"observation_mode": "native"}, world_index=0,
            endpoints={"target_http": SimpleNamespace(address=url, protocol="http")},
        ),
        scenario=SimpleNamespace(scenario_key="private", scenario_id="private-id"),
        candidate_hash="candidate", bundle_digest="bundle", secret_values={},
        redaction_values={"key": "secret123"}, timeout=1,
    )
    args.update(changes)
    if args["timeout"] is None:
        del args["timeout"]
    return probe_chat_workflow(**args)


def workflow_receipt(tmp_path):
    paths = list((tmp_path / "generic-harness/chat-readiness").glob("*/receipt.json"))
    assert len(paths) == 1
    return paths[0], json.loads(paths[0].read_text())


@pytest.mark.parametrize("credential", ["known-value", '{"enabled": true}'])
def test_private_tool_artifacts_preserve_json_lines_during_redaction(tmp_path, credential):
    from fi.alk.harness.chat_readiness import _PrivateWorkflowArtifacts
    from fi.alk.harness.outbound import ArtifactKind

    rows = [
        {"name": "lookup", "result": {"detail": "Client(api_key='unlisted-key', value='known-value')",
                                     "password": "unlisted-password", "active": True}},
        {"name": "finish", "arguments": ["known-value", {"access_token": "unlisted-token"}],
         "result": False},
    ]
    artifacts = _PrivateWorkflowArtifacts(tmp_path, {"credential": credential})
    path = asyncio.run(artifacts.upload_artifact(
        "\n".join(json.dumps(row) for row in rows).encode(), kind=ArtifactKind.TOOL_TRACE,
    ))
    text = Path(path).read_text()
    saved = [json.loads(line) for line in text.splitlines()]
    assert [row["name"] for row in saved] == ["lookup", "finish"]
    assert saved[0]["result"]["active"] == ("<redacted>" if "enabled" in credential else True)
    assert saved[1]["result"] is False
    assert saved[0]["result"]["password"] == "<redacted>"
    assert saved[1]["arguments"][1]["access_token"] == "<redacted>"
    assert all(value not in text for value in ("unlisted-key", "unlisted-password", "unlisted-token"))
    if credential == "known-value":
        assert "known-value" not in text
    assert Path(path).stat().st_mode & 0o777 == 0o600


def test_private_workflow_counts_a_returned_call_the_harness_ran_at_the_world(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.run.conversation import Exchange, Transcript

    url, state = profile_app
    state.update(
        profile=True,
        body={"content": "", "tool_calls": [{"id": "t-1", "name": "lookup_account", "arguments": {}}]},
    )

    async def conversation(target, *_args):
        async def answered(*_a, **_k):
            response = await sent(*_a, **_k)
            state["body"] = {"content": "Done"}  # once the harness has run the call
            return response

        sent = target._wrapper.call
        target._wrapper.call = answered
        reply = await target.say("Look up my account")
        return Transcript(
            exchanges=[Exchange("customer", "Look up my account"), Exchange("agent", reply)],
            calls=list(target.world.calls), ended="finished",
        )

    class World:
        calls: list = []

        def handle_tool_call(self, call):
            from fi.alk.harness.world.runtime import Call

            self.calls.append(Call(name=call["name"], arguments={}))
            return SimpleNamespace(content="{}")

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *_a: World())
    contract = AgentContract(
        runtime=Runtime(language="python", command=["python", "app.py"], interface=interface()),
        tools=[{"name": "lookup_account", "args": []}],
    )
    asyncio.run(workflow_probe(tmp_path, url, contract=contract))

    routing = json.loads((tmp_path / "generic-harness" / "tool-routing-observations.json").read_text())
    assert [(one["tool"], one["routed"]) for one in routing["tools"]] == [("lookup_account", True)]


@pytest.mark.parametrize("kind", ["trace", "transcript"])
@pytest.mark.parametrize("redactions", [None, {"credential": "x" * (1024 * 1024 + 1)}])
def test_private_json_artifacts_fail_closed_without_safe_credential_context(tmp_path, kind, redactions):
    from fi.alk.harness.chat_readiness import _PrivateWorkflowArtifacts
    from fi.alk.harness.outbound import ArtifactKind

    artifacts = _PrivateWorkflowArtifacts(tmp_path, redactions)
    path = asyncio.run(artifacts.upload_artifact(
        json.dumps({"messages": [{"content": "unknown-secret", "credential": "other-secret"}],
                    "success": True}, indent=2).encode(),
        kind=ArtifactKind(kind),
    ))
    text = Path(path).read_text()
    json.loads(text)
    assert "unknown-secret" not in text
    assert "other-secret" not in text
    assert "credential context" in text


@pytest.mark.parametrize("completed", [False, True])
def test_private_workflow_checks_executed_tools_after_clarification(
    tmp_path, profile_app, monkeypatch, completed
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.run.conversation import Exchange, Transcript

    url, state = profile_app
    state.update(profile=True, body={"content": "Which account? secret123"})
    observed = []

    async def conversation(target, *_args):
        first = await target.say("Look up my account")
        state["body"] = {"content": "The account is active secret123"}
        if completed:
            state["body"].update(
                tool_calls=[{"id": "lookup-1", "name": "lookup_account", "arguments": {"account_id": "A-1"}}],
                tool_responses=[{"tool_call_id": "lookup-1", "result": {"active": True}}],
            )
        second = await target.say("Account A-1")
        observed.extend(target.world.calls)
        return Transcript(
            exchanges=[Exchange("customer", "Look up my account"), Exchange("agent", first),
                       Exchange("customer", "Account A-1"), Exchange("agent", second)],
            calls=list(target.world.calls), ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    if completed:
        asyncio.run(workflow_probe(tmp_path, url))
        assert [(call.name, call.arguments, call.result) for call in observed] == [
            ("lookup_account", {"account_id": "A-1"}, {"active": True})
        ]
    else:
        with pytest.raises(RuntimeValidationError) as failure:
            asyncio.run(workflow_probe(tmp_path, url))
        assert failure.value.diagnostics[0].code == "chat_tool_evidence_unverified"
        assert failure.value.retryable_probe_candidate is True
        assert "Which account?" in str(failure.value)
        assert "secret123" not in str(failure.value)
    assert [request[1]["new_message"]["content"] for request in state["calls"]] == [
        "Look up my account", "Account A-1",
    ]
    receipt_path, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == ("passed" if completed else "failed")
    assert receipt["tool_call_count"] == int(completed)
    assert receipt["candidate_hash"] == "candidate"
    routing = tmp_path / "generic-harness" / "tool-routing-observations.json"
    if completed:
        # The callback ran the tool itself and the world received nothing: never routed.
        assert json.loads(routing.read_text())["tools"] == []
    else:
        assert not routing.exists()
    assert receipt["bundle_digest"] == "bundle"
    assert receipt["scenario_key"] == "private"
    assert receipt["turns"] == 4
    assert receipt_path.parent.stat().st_mode & 0o777 == 0o700
    for path in receipt_path.parent.iterdir():
        assert "secret123" not in path.read_text()
        assert path.stat().st_mode & 0o777 == 0o600
    assert any("transcript" in name for name in receipt["artifacts"])
    assert not (tmp_path / "results").exists()


def test_private_workflow_allows_unobserved_internal_tools_without_strict_requirement(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.run.conversation import Exchange, Transcript

    url, state = profile_app
    state.update(profile=True, body={"content": "The account is active"})

    async def conversation(target, *_args):
        answer = await target.say("Look up account A-1")
        return Transcript(
            exchanges=[
                Exchange("customer", "Look up account A-1"),
                Exchange("agent", answer),
            ],
            calls=[],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    asyncio.run(
        workflow_probe(
            tmp_path,
            url,
            job=SimpleNamespace(metadata={}, require_tool_workflow=False),
        )
    )

    _, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "passed"
    assert receipt["tool_evidence_status"] == "not_observed"


@pytest.mark.parametrize("handoffs", [0, 1])
def test_private_workflow_requires_evidence_for_executable_contract_tools(
    tmp_path, profile_app, monkeypatch, handoffs
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.contract import ToolEntry, ToolSpec
    from fi.alk.harness.run.conversation import Exchange, Transcript
    from fi.alk.harness.world.runtime import Call

    url, state = profile_app
    state.update(profile=True, body={"content": "The account is active"})

    async def conversation(target, *_args):
        answer = await target.say("Look up account A-1")
        # A worker's run is not a tool call, so it is no evidence for one.
        handed = [Call(name="Account worker", arguments={}, delegated_to="Account worker", handoff=True)]
        return Transcript(
            exchanges=[Exchange("customer", "Look up account A-1"), Exchange("agent", answer)],
            calls=handed[:handoffs], ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    contract = AgentContract(
        tools=[ToolSpec(name="lookup_account")],
        tool_entrypoints=[ToolEntry(
            tool="lookup_account", mode="import", module="agent.tools", callable="lookup_account",
        )],
        runtime=Runtime(language="python", command=["python", "app.py"], interface=interface()),
    )

    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(workflow_probe(
            tmp_path, url, contract=contract,
            job=SimpleNamespace(metadata={}, require_tool_workflow=False),
        ))
    assert failure.value.diagnostics[0].code == "chat_tool_evidence_unverified"
    assert failure.value.retryable_probe_candidate is True


def test_private_workflow_simulator_failed_raises_retryable_infra_not_unverified(
    tmp_path, profile_app, monkeypatch
):
    from platform_failure_rules import assert_platform_reads

    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.failure_file import write_failure_file
    from fi.alk.harness.job import FailureDomain, HarnessStage
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED, Transcript

    url, state = profile_app
    state.update(profile=True, body={"content": "The account is active"})
    bare_secret = "bare-provider-val-xyz999"

    async def conversation(_target, *_args):
        return Transcript(
            exchanges=[],
            calls=[],
            ended=SIMULATOR_FAILED,
            notices=[
                {
                    "code": "simulator_failed",
                    "message": (
                        "The simulated customer's model failed (simulator model did not answer: "
                        f"the model call failed (502): {bare_secret}), "
                        "so this trial cannot be graded."
                    ),
                }
            ],
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            workflow_probe(tmp_path, url, secret_values={"provider": bare_secret})
        )

    err = exc_info.value
    assert len(err.diagnostics) == 1
    diag = err.diagnostics[0]
    assert diag.code == "simulator_failed"
    assert diag.domain is FailureDomain.INFRASTRUCTURE
    assert diag.owner is RepairOwner.INFRASTRUCTURE
    assert diag.retryable is True
    assert err.retryable_probe_candidate is False
    assert err.failure is not None
    assert err.failure.domain is FailureDomain.INFRASTRUCTURE
    assert err.failure.stage is HarnessStage.VALIDATING_ENVIRONMENT
    assert err.failure.code == "simulator_failed"
    assert err.failure.retryable is True
    written_path = write_failure_file(err.failure, tmp_path / "failure-out")
    assert_platform_reads(json.loads(written_path.read_text(encoding="utf-8")))
    assert "Required tool evidence was not captured" not in str(err)
    assert "target noncompliance" not in str(err).lower()
    assert "simulated customer" in str(err).lower()
    assert "502" in str(err)
    assert bare_secret not in str(err)
    assert bare_secret not in err.failure.message
    assert "<untrusted_transcript>" not in str(err)
    assert "<untrusted_transcript>" not in err.failure.message
    receipt_path, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "failed"
    assert receipt["turns"] == 0
    assert receipt["tool_call_count"] == 0
    assert receipt["diagnostic"]["code"] == "simulator_failed"
    assert all(
        bare_secret not in path.read_text()
        for path in receipt_path.parent.iterdir()
        if path.is_file()
    )


def test_private_workflow_simulator_failed_truncates_oversized_message_for_platform(
    tmp_path, profile_app, monkeypatch
):
    from platform_failure_rules import assert_platform_reads

    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.failure_file import write_failure_file
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED, Transcript

    url, state = profile_app
    state.update(profile=True, body={"content": "Hello"})

    async def conversation(_target, *_args):
        return Transcript(
            exchanges=[],
            calls=[],
            ended=SIMULATOR_FAILED,
            notices=[{"code": "simulator_failed", "message": "502 " + ("x" * 2400) + "   "}],
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(workflow_probe(tmp_path, url))

    err = exc_info.value
    assert err.failure is not None
    assert len(err.failure.message) == 2000
    assert err.failure.message == err.failure.message.strip()
    written_path = write_failure_file(err.failure, tmp_path / "failure-out")
    assert_platform_reads(json.loads(written_path.read_text(encoding="utf-8")))


def test_private_workflow_simulator_failed_fails_even_without_tool_requirement(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.job import FailureDomain
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED, Transcript

    url, state = profile_app
    state.update(profile=True, body={"content": "Hello"})

    async def conversation(_target, *_args):
        return Transcript(exchanges=[], calls=[], ended=SIMULATOR_FAILED, notices=[])

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            workflow_probe(
                tmp_path,
                url,
                job=SimpleNamespace(metadata={}, require_tool_workflow=False),
            )
        )

    err = exc_info.value
    assert err.diagnostics[0].code == "simulator_failed"
    assert err.diagnostics[0].domain is FailureDomain.INFRASTRUCTURE
    assert err.diagnostics[0].owner is RepairOwner.INFRASTRUCTURE
    assert err.diagnostics[0].retryable is True
    assert err.failure is not None
    assert err.failure.domain is FailureDomain.INFRASTRUCTURE
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "failed"


def test_private_workflow_mid_conversation_simulator_failed_without_tools_raises_infra(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.job import FailureDomain
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED, Exchange, Transcript

    url, state = profile_app
    state.update(profile=True, body={"content": "Which account ID should I check?"})

    async def conversation(target, *_args):
        answer = await target.say("Check my account")
        return Transcript(
            exchanges=[
                Exchange("customer", "Check my account"),
                Exchange("agent", answer),
            ],
            calls=[],
            ended=SIMULATOR_FAILED,
            notices=[
                {
                    "code": "simulator_failed",
                    "message": "The simulated customer's model failed (502) on turn 1.",
                }
            ],
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(workflow_probe(tmp_path, url))

    err = exc_info.value
    assert err.diagnostics[0].code == "simulator_failed"
    assert err.diagnostics[0].domain is FailureDomain.INFRASTRUCTURE
    assert err.diagnostics[0].owner is RepairOwner.INFRASTRUCTURE
    assert err.diagnostics[0].retryable is True
    assert err.failure is not None
    assert err.failure.domain is FailureDomain.INFRASTRUCTURE
    assert "Required tool evidence was not captured" not in str(err)
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "failed"
    assert receipt["turns"] == 2
    assert receipt["tool_call_count"] == 0


def test_private_workflow_mid_conversation_simulator_failed_passes_without_tool_requirement(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED, Exchange, Transcript

    url, state = profile_app
    state.update(profile=True, body={"content": "Which account ID should I check?"})

    async def conversation(target, *_args):
        answer = await target.say("Check my account")
        return Transcript(
            exchanges=[
                Exchange("customer", "Check my account"),
                Exchange("agent", answer),
            ],
            calls=[],
            ended=SIMULATOR_FAILED,
            notices=[
                {
                    "code": "simulator_failed",
                    "message": "The simulated customer's model failed (502) on turn 1.",
                }
            ],
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    asyncio.run(
        workflow_probe(
            tmp_path,
            url,
            job=SimpleNamespace(metadata={}, require_tool_workflow=False),
        )
    )
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "passed"
    assert receipt["turns"] == 2
    assert receipt["tool_evidence_status"] == "not_observed"


def test_private_workflow_simulator_failed_after_captured_tool_evidence_passes(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.run.conversation import SIMULATOR_FAILED, Exchange, Transcript
    from fi.alk.harness.world.runtime import Call

    url, state = profile_app
    state.update(profile=True, body={"content": "Account A-1 is active."})

    async def conversation(_target, *_args):
        return Transcript(
            exchanges=[
                Exchange("customer", "Look up account A-1"),
                Exchange("agent", "Account A-1 is active."),
            ],
            calls=[Call(name="lookup_account", arguments={"id": "A-1"}, ok=True)],
            ended=SIMULATOR_FAILED,
            notices=[
                {
                    "code": "simulator_failed",
                    "message": "The simulated customer's model failed (502) on turn 2.",
                }
            ],
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    asyncio.run(workflow_probe(tmp_path, url))
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "passed"
    assert receipt["tool_call_count"] == 1
    assert receipt["turns"] == 2


def test_private_workflow_real_converse_actor_model_failed_raises_simulator_failed(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness.actor_model import ActorModelFailed
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.job import FailureDomain
    from fi.alk.harness.run import conversation as conversation_mod

    url, state = profile_app
    state.update(profile=True, body={"content": "Hello"})

    class FailingCustomer:
        spent_usd = 0.0
        simulator_tokens = (0, 0)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

        async def say(self, _prompt: str):
            raise ActorModelFailed(
                "simulator model did not answer: the model call failed (502): no detail given"
            )

    monkeypatch.setattr(
        conversation_mod, "customer_stage", lambda *args, **kwargs: FailingCustomer()
    )

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(workflow_probe(tmp_path, url))

    err = exc_info.value
    assert err.diagnostics[0].code == "simulator_failed"
    assert err.diagnostics[0].domain is FailureDomain.INFRASTRUCTURE
    assert err.diagnostics[0].owner is RepairOwner.INFRASTRUCTURE
    assert err.diagnostics[0].retryable is True
    assert err.failure is not None
    assert err.failure.domain is FailureDomain.INFRASTRUCTURE
    assert "502" in err.failure.message
    assert "Required tool evidence was not captured" not in str(err)


def test_private_workflow_genuine_noncompliance_still_raises_tool_evidence_unverified(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.diagnostics import RepairOwner
    from fi.alk.harness.job import FailureDomain
    from fi.alk.harness.run.conversation import Exchange, Transcript

    url, state = profile_app
    state.update(
        profile=True,
        body={"content": "I checked without tools (simulator_failed simulator-failed)."},
    )

    async def conversation(target, *_args):
        answer = await target.say("Look up account A-1")
        return Transcript(
            exchanges=[
                Exchange("customer", "Look up account A-1"),
                Exchange("agent", answer),
            ],
            calls=[],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(workflow_probe(tmp_path, url))

    err = exc_info.value
    assert err.diagnostics[0].code == "chat_tool_evidence_unverified"
    assert err.diagnostics[0].domain is FailureDomain.AGENT
    assert err.diagnostics[0].owner is RepairOwner.SOURCE
    assert err.retryable_probe_candidate is True
    assert "Required tool evidence was not captured" in str(err)


def test_private_workflow_allows_unobserved_construct_only_tools(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.contract import ToolEntry, ToolSpec
    from fi.alk.harness.run.conversation import Exchange, Transcript

    url, state = profile_app
    state.update(profile=True, body={"content": "The account is active"})

    async def conversation(target, *_args):
        answer = await target.say("Look up account A-1")
        return Transcript(
            exchanges=[Exchange("customer", "Look up account A-1"), Exchange("agent", answer)],
            calls=[], ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    contract = AgentContract(
        tools=[ToolSpec(name="lookup_account")],
        tool_entrypoints=[ToolEntry(
            tool="lookup_account", mode="construct", module="agent.tools",
            callable="AccountTools.lookup", factory="AccountTools()",
        )],
        runtime=Runtime(language="python", command=["python", "app.py"], interface=interface()),
    )

    asyncio.run(workflow_probe(
        tmp_path, url, contract=contract,
        job=SimpleNamespace(metadata={}, require_tool_workflow=False),
    ))
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["tool_evidence_status"] == "not_observed"


@pytest.mark.parametrize("status,code", [(401, "credential_missing"), (422, "chat_ingress_configuration_invalid")])
def test_private_workflow_preserves_transport_classification(tmp_path, profile_app, monkeypatch, status, code):
    from fi.alk.harness import chat_call_runner

    url, state = profile_app
    state["status"] = status

    async def conversation(target, *_args):
        await target.say("Look up my account")

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(workflow_probe(tmp_path, url))
    assert failure.value.diagnostics[0].code == code
    assert failure.value.cause is None
    receipt_path, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "failed"
    assert any("trace" in name for name in receipt["artifacts"])
    assert all("secret123" not in path.read_text() for path in receipt_path.parent.iterdir())


@pytest.mark.parametrize(
    "silent_or_closed_port,cause",
    [
        ("silent", FailureCause.CHAT_TARGET_TIMEOUT),
        ("closed", FailureCause.CHAT_TARGET_REFUSED),
    ],
    indirect=["silent_or_closed_port"],
)
def test_private_workflow_names_a_silent_or_closed_agent_by_a_closed_cause(
    tmp_path, monkeypatch, silent_or_closed_port, cause
):
    from fi.alk.harness import chat_call_runner

    monkeypatch.setenv("ALK_CHAT_TARGET_TIMEOUT_SECONDS", "1")

    async def conversation(target, *_args):
        await target.say("Look up my account")

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    with pytest.raises(RuntimeValidationError) as failure:
        # The workflow's own deadline outlasts one request's, as it does in production.
        asyncio.run(workflow_probe(tmp_path, silent_or_closed_port, timeout=10))
    assert failure.value.cause is cause


@pytest.mark.parametrize("cancel", [False, True])
def test_private_workflow_deadline_and_cancellation_keep_completed_evidence(tmp_path, profile_app, monkeypatch, cancel):
    import importlib

    conversation = importlib.import_module("fi.alk.harness.run.conversation")
    url, state = profile_app
    state.update(profile=True, body={
        "content": "The account is active secret123",
        "tool_calls": [{"id": "lookup-1", "name": "lookup_account", "arguments": {"account_id": "A-1"}}],
        "tool_responses": [{"tool_call_id": "lookup-1", "result": {"active": True, "credential": "secret123"}}],
    })
    started = asyncio.Event()
    closed = []

    class CustomerStage:
        spent_usd = 0.0
        simulator_tokens = (12, 4)

        def __init__(self, *_args, **_kwargs):
            self.opening = True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            closed.append(True)

        async def say(self, _message):
            if self.opening:
                self.opening = False
                return SimpleNamespace(text="Look up account A-1")
            # The agent's process wrote the span of the call, naming the worker that made it.
            span = {
                "name": "lookup_account",
                "arguments": "",
                "output": "",
                "is_error": False,
                "source": "otel",
                "agent_key": "Accounts worker",
                "agent_role": "Accounts worker",
                "at": 1.0,
            }
            # And a worker's run, which is no tool call.
            handoff = {
                "name": "Accounts worker",
                "arguments": {},
                "output": "done",
                "is_error": False,
                "source": "otel",
                "delegated_to": "Accounts worker",
                "kind": "handoff",
                "at": 2.0,
            }
            spans.write_text(json.dumps(span) + "\n" + json.dumps(handoff) + "\n")
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(conversation, "Stage", CustomerStage)
    spans = tmp_path / "agent-tool-calls.jsonl"
    runtime = SimpleNamespace(
        metadata={"observation_mode": "native", "tool_trace_path": str(spans)},
        world_index=0,
        endpoints={"target_http": SimpleNamespace(address=url, protocol="http")},
    )

    async def run():
        task = asyncio.create_task(
            workflow_probe(tmp_path, url, timeout=2, runtime=runtime)
        )
        if cancel:
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(RuntimeValidationError) as failure:
                await task
            assert failure.value.diagnostics[0].code == "chat_ingress_timeout"

    asyncio.run(run())
    assert len(state["calls"]) == 1
    assert closed == [True]
    assert started.is_set()
    receipt_path, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == ("cancelled" if cancel else "failed")
    assert receipt["tool_call_count"] == 1
    assert receipt["turns"] == 2
    transcript = next(receipt_path.parent.glob("transcript-*.json"))
    assert [
        {key: message[key] for key in ("role", "content")}
        for message in json.loads(transcript.read_text())["messages"]
    ] == [
        {"role": "user", "content": "Look up account A-1"},
        {"role": "assistant", "content": "The account is active <redacted>"},
    ]
    tool_trace = next(receipt_path.parent.glob("tool_trace-*.json"))
    call, handed = (json.loads(line) for line in tool_trace.read_text().splitlines())
    assert (handed["delegated_to"], handed["kind"], "handoff" in handed) == (
        "Accounts worker",
        "delegated",
        False,
    )
    assert call["name"] == "lookup_account"
    assert call["arguments"] == {"account_id": "A-1"}
    assert call["result"]["active"] is True
    assert call["worker_label"] == "Accounts worker"
    assert all("secret123" not in path.read_text() for path in receipt_path.parent.iterdir())


class _Python310Sys:
    """`sys` as a module's Python 3.10 gate sees it, so that branch runs on this interpreter."""

    version_info = (3, 10, 18, "final", 0)

    def __getattr__(self, name):
        import sys

        return getattr(sys, name)


class _Python310AsyncioTimeoutError(Exception):
    """`asyncio.TimeoutError` as Python 3.10 has it: a class of its own, which `except TimeoutError` does not catch."""


class _Python310Asyncio:
    """`asyncio` as a module sees it on Python 3.10: no 3.11-only names, and its own TimeoutError, which wait_for raises.

    On this interpreter `asyncio.TimeoutError` is the builtin TimeoutError, so a catch that names only one of them
    would pass every test here and still miss the timeout on a real 3.10."""

    TimeoutError = _Python310AsyncioTimeoutError

    @staticmethod
    async def wait_for(awaitable, timeout):
        import builtins

        try:
            return await asyncio.wait_for(awaitable, timeout)
        except (builtins.TimeoutError, asyncio.TimeoutError) as exc:
            raise _Python310AsyncioTimeoutError() from exc

    @staticmethod
    def ensure_future(awaitable):
        if asyncio.iscoroutine(awaitable):
            return _Python310Task(awaitable, loop=asyncio.get_running_loop())
        return asyncio.ensure_future(awaitable)

    def __getattr__(self, name):
        if name in ("Barrier", "Runner", "TaskGroup", "Timeout", "timeout", "timeout_at"):
            raise AttributeError(name)
        return getattr(asyncio, name)


class _Python310Task(asyncio.Task):
    """A task whose result() is 3.10's: on a cancelled task it raises a new CancelledError, with the one the coroutine
    ended with as its __context__, where 3.11+ raises that one itself."""

    def result(self):
        try:
            return super().result()
        except asyncio.CancelledError as ended:
            if not self.cancelled():
                raise
            fresh = asyncio.CancelledError()
            fresh.__context__ = ended
        raise fresh


def _force_python310(monkeypatch, *modules):
    """Run each module's Python 3.10 branches on this interpreter, against `asyncio` as 3.10 has it.

    The 3.10 deadline helper sees the same `asyncio`. A module without a version gate of its own still gets 3.10's
    `asyncio`, so the tasks it starts give results as 3.10's do."""
    from fi.alk.harness import _deadline

    python310 = _Python310Asyncio()
    for module in modules:
        monkeypatch.setattr(module, "sys", _Python310Sys(), raising=False)
        monkeypatch.setattr(module, "asyncio", python310)
    monkeypatch.setattr(_deadline, "asyncio", python310)


@pytest.mark.parametrize("cancel", [False, True])
def test_on_the_python310_branch_deadline_and_cancellation_keep_completed_evidence(
    tmp_path, profile_app, monkeypatch, cancel
):
    """The same deadline and cancellation, through the Python 3.10 deadline the readiness check uses there.

    The deadline raises 3.10's own asyncio.TimeoutError, so the check's catch must name it. On 3.10 a cancelled task's
    result() raises a new CancelledError: the chat call must pass on the one its conversation ended with, which carries
    the partial transcript, and the check must keep that one, as neither the timeout's cause nor the caller's cancel is
    it."""
    from fi.alk.harness import chat_call_runner, chat_readiness

    _force_python310(monkeypatch, chat_readiness, chat_call_runner)
    test_private_workflow_deadline_and_cancellation_keep_completed_evidence(tmp_path, profile_app, monkeypatch, cancel)


def test_on_the_python310_branch_a_tool_request_stays_within_its_deadline(tmp_path, monkeypatch):
    """A readiness tool request through the Python 3.10 deadline: each agent call is slow and returns another tool
    call, so `say()` would call the agent eight times; the 3.10 deadline must end the request inside its bound, after
    the agent was asked."""
    from fi.alk.harness import call_runner, chat_call_runner, tool_routing
    from fi.alk.harness.tool_routing import TOOL_ROUTING, record_tool_routing
    from fi.alk.harness.world.runtime import Call

    _force_python310(monkeypatch, tool_routing)
    contract = AgentContract.model_validate(
        {
            "agent": "shop",
            "tools": [
                {"name": "lookup_order", "args": ["order_id"], "arg_values": {"order_id": ["A-1"]}},
                {"name": "get_hours"},
            ],
            "tool_entrypoints": [
                {"tool": "lookup_order", "mode": "service", "service": "tools-api", "endpoint": "/orders/lookup"},
                {"tool": "get_hours", "mode": "import", "module": "m", "callable": "f"},
            ],
        }
    )
    proxied = SimpleNamespace(endpoints={"tool_proxy": object()})
    calls = []

    class Slow:
        async def call(self, agent_input):
            calls.append(1)
            await asyncio.sleep(0.2)
            return SimpleNamespace(
                content="",
                tool_calls=[{"id": f"c{len(calls)}", "name": "get_hours", "arguments": {}}],
                tool_responses=[],
                metadata={},
            )

    class World:
        def __init__(self):
            self.calls = []

        def handle_tool_call(self, call):
            self.calls.append(Call(name=call["name"], arguments={}, ok=True, refused=False, at=10.0))
            return SimpleNamespace(content="{}")

    monkeypatch.setattr(tool_routing, "create_chat_wrapper", lambda *a, **k: Slow())
    monkeypatch.setattr(chat_call_runner, "tool_world", lambda *a, **k: World())
    monkeypatch.setattr(call_runner, "collect_file_tool_calls", lambda runtime: ())
    monkeypatch.setattr(call_runner, "collect_tool_trace_calls", lambda runtime: ())
    record_tool_routing(tmp_path, "s-1", contract, proxied, received=[], reported=[])
    started = time.monotonic()
    asyncio.run(
        tool_routing.request_uncovered_tools(
            interface=None,
            endpoint="http://agent",
            runtime=proxied,
            contract=contract,
            authoring=tmp_path,
            bundle=tmp_path,
            source=None,
            secret_values={},
            candidate_hash="sha256:one",
            budget=0.5,
            timeout=0.5,
        )
    )

    assert time.monotonic() - started < 1.0
    # Asked, then stopped: a deadline that failed before the request was sent would leave no call.
    assert 1 <= len(calls) < 8
    body = json.loads((tmp_path / "generic-harness" / TOOL_ROUTING).read_text())
    assert {"tool": "lookup_order", "reason": "request_failed"} in body["unobserved"]


def test_the_python310_deadline_keeps_a_cancel_that_lands_as_the_child_finishes():
    """On 3.10 `asyncio.wait_for` would hand back the child's answer here, and a stopped check would write `passed`."""
    from fi.alk.harness._deadline import within_py310

    async def run():
        caller = None

        async def child():
            # The caller is cancelled in the same turn of the loop as the child finishes.
            caller.cancel()
            return "answer"

        async def call():
            return await within_py310(child(), 5)

        caller = asyncio.create_task(call())
        with pytest.raises(asyncio.CancelledError):
            await caller

    asyncio.run(run())


@pytest.mark.parametrize("outside_cancel", [False, True], ids=["deadline", "cancelled-from-outside"])
def test_the_python310_deadline_cancels_the_child_and_waits_for_its_cleanup(outside_cancel):
    from fi.alk.harness._deadline import within_py310

    cleaned = []

    async def child():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)  # Cleanup that itself waits.
            cleaned.append(True)
            raise

    async def run():
        if outside_cancel:
            task = asyncio.create_task(within_py310(child(), 30))
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(asyncio.TimeoutError) as caught:
                await within_py310(child(), 0.05)
            assert isinstance(caught.value.__cause__, asyncio.CancelledError)
        assert cleaned == [True]

    asyncio.run(run())
    assert asyncio.run(within_py310(asyncio.sleep(0, "answer"), 1)) == "answer"


def test_native_http_200_failure_rule_unlocks_existing_setup_repair(tmp_path, profile_app):
    from fi.alk.harness.contract import RuntimeConfigFile, RuntimeHttpFailureRule
    from fi.alk.harness.runtime_repair import validate_runtime_plan_patch

    url, state = profile_app
    state.update(profile=True, body={
        "choices": [{"message": {"role": "assistant", "content": "Configuration failed"},
                     "finish_reason": "error"}],
        "error": {"message": "Wrong region secret123"},
    })
    (tmp_path / "app.py").write_text(
        'REGION = "global"\n'
        'FAILED_RESPONSE = {"choices": [{"finish_reason": "error"}], '
        '"error": {"message": "Wrong region"}}\n'
    )
    contract = AgentContract(runtime=Runtime(
        language="python", command=["python", "app.py"],
        config_files={".env": RuntimeConfigFile(values={"REGION": "wrong"})},
        interface=interface(protocol="openai_chat", model="existing-profile"),
    ))
    asyncio.run(probe(tmp_path, url, interface=contract.runtime.interface))
    runtime = contract.runtime.model_copy(deep=True)
    runtime.interface.failure_rule = RuntimeHttpFailureRule(
        status_path="choices.0.finish_reason", failure_values=["error"],
        message_path="error.message",
    )
    patch = RuntimePlanPatch(
        base_contract_hash=_contract_hash(contract), runtime=runtime,
        evidence_paths=("app.py",), diagnostic_codes=("chat_tool_evidence_unverified",),
        summary="Recognize the source-defined failure response before repairing setup.",
    )
    observed = validate_runtime_plan_patch(
        tmp_path, contract, patch, allowed_diagnostic_codes={"chat_tool_evidence_unverified"},
    )
    with pytest.raises(RuntimeValidationError) as error:
        asyncio.run(probe(tmp_path, url, interface=observed.runtime.interface))
    assert error.value.diagnostics[0].code == "chat_ingress_failed"
    assert state["calls"][0][1] == state["calls"][1][1]
    runtime = observed.runtime.model_copy(deep=True)
    runtime.config_files[".env"].values["REGION"] = "global"
    patch = patch.model_copy(update={
        "base_contract_hash": _contract_hash(observed), "runtime": runtime,
        "diagnostic_codes": (error.value.diagnostics[0].code,),
        "summary": "Correct the source-defined region without changing the agent.",
    })
    repaired = validate_runtime_plan_patch(
        tmp_path, observed, patch, allowed_diagnostic_codes={"chat_ingress_failed"},
    )
    assert repaired.runtime.config_files[".env"].values == {"REGION": "global"}
    assert repaired.runtime.interface == observed.runtime.interface
    assert repaired.runtime.command == contract.runtime.command
    assert "secret123" not in json.dumps(receipts(tmp_path))
    assert sorted(item["status"] for item in receipts(tmp_path)) == ["failed", "passed"]


@pytest.mark.parametrize(
    "calls, passed",
    [
        # Every call stopped before the world: an unknown tool, and a tool that broke on our side.
        ([dict(ok=False, refused=True, refusal_code="unknown_tool"),
          dict(ok=False, error="TypeError: handle() missing 1 required positional argument")], False),
        # Bare failed call with no error or refusal code must not degrade to bare "failed".
        ([dict(ok=False)], False),
        # Refused by the door because the agent may not take that action: nothing ran either.
        ([dict(ok=False, refused=True, refusal_code="not_permitted")], False),
        # The world's own rule said no: the tool ran, so the binding works.
        ([dict(ok=False, refused=True, refusal_code="world_rule")], True),
        # A worker's call refused at the door for that worker's limits came through its bound channel.
        ([dict(ok=False, refused=True, refusal_code="not_permitted", worker_id="refund")], True),
        ([dict(ok=False, refused=True, refusal_code="deadline_passed", worker_id="refund")], True),
        # A channel no worker owns is a binding problem.
        ([dict(ok=False, refused=True, refusal_code="identity_conflict", worker_id="refund")], False),
        # One call ran among failures.
        ([dict(ok=False, refused=True, refusal_code="unknown_tool"), dict(ok=True, result={"active": True})], True),
    ],
)
def test_private_workflow_fails_when_no_tool_call_reached_the_world(
    tmp_path, profile_app, monkeypatch, calls, passed
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.contract import ToolEntry, ToolSpec
    from fi.alk.harness.run.conversation import Exchange, Transcript
    from fi.alk.harness.world.runtime import Call

    url, state = profile_app
    state.update(profile=True, body={"content": "The account is active"})

    async def conversation(target, *_args):
        answer = await target.say("Look up account A-1")
        return Transcript(
            exchanges=[Exchange("customer", "Look up account A-1"), Exchange("agent", answer)],
            calls=[Call(name="lookup_account", arguments={"account_id": "A-1"}, **one) for one in calls],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    contract = AgentContract(
        tools=[ToolSpec(name="lookup_account")],
        tool_entrypoints=[ToolEntry(
            tool="lookup_account", mode="import", module="agent.tools", callable="lookup_account",
        )],
        runtime=Runtime(language="python", command=["python", "app.py"], interface=interface()),
    )
    probe = workflow_probe(
        tmp_path, url, contract=contract, job=SimpleNamespace(metadata={}, require_tool_workflow=False),
    )
    if passed:
        asyncio.run(probe)
    else:
        with pytest.raises(RuntimeValidationError) as failure:
            asyncio.run(probe)
        assert failure.value.diagnostics[0].code == "chat_tool_evidence_unverified"
        assert failure.value.retryable_probe_candidate is False
        assert failure.value.cause is None
        assert "stopped before the world ran it" in str(failure.value)
        if calls == [dict(ok=False)]:
            assert "lookup_account: no error given" in str(failure.value)
            assert ": failed" not in str(failure.value)
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == ("passed" if passed else "failed")


def test_private_workflow_names_factory_created_tool_and_sets_typed_reason(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.contract import ToolEntry, ToolSpec
    from fi.alk.harness.failure_reasons import ReasonCode, reason_of
    from fi.alk.harness.run.conversation import Exchange, Transcript
    from fi.alk.harness.tool_binding import Binding, ToolBinding
    from fi.alk.harness.world.runtime import Call

    source = tmp_path / "source"
    tools_file = source / "src" / "tools.ts"
    tools_file.parent.mkdir(parents=True, exist_ok=True)
    tools_file.write_text(
        """import { defineTool } from "@futureagi/omega";

export function createTools(backend: unknown, state: unknown) {
  return [
    defineTool({ name: "verify_requester", handler: async () => ({ ok: false }) }),
  ];
}
""",
        encoding="utf-8",
    )

    url, state = profile_app
    state.update(profile=True, body={"content": "I could not verify your identity"})

    async def conversation(target, *_args):
        answer = await target.say("Check my leave balance")
        return Transcript(
            exchanges=[
                Exchange("customer", "Check my leave balance"),
                Exchange("agent", answer),
            ],
            calls=[
                Call(name="verify_requester", arguments={"employee_id": "E-1"}, ok=False),
                Call(name="verify_requester", arguments={"employee_id": "E-1"}, ok=False),
            ],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    contract = AgentContract(
        tools=[ToolSpec(name="verify_requester")],
        tool_entrypoints=[
            ToolEntry(
                tool="verify_requester",
                mode="import",
                module="src/tools.ts",
                callable="createTools",
            )
        ],
        runtime=Runtime(
            language="node",
            command=["node", "dist/index.js"],
            interface=interface(),
        ),
    )

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            workflow_probe(
                tmp_path,
                url,
                contract=contract,
                source=source,
                job=SimpleNamespace(metadata={}, require_tool_workflow=False),
            )
        )

    err = exc_info.value
    assert err.cause is FailureCause.TOOL_NOT_BOUND
    assert err.diagnostics[0].code == "chat_tool_evidence_unverified"
    assert "stopped before the world ran it" in str(err)
    assert "verify_requester: factory-created" in str(err)
    assert "src/tools.ts:3" in str(err)
    assert "Node/TypeScript" in str(err)

    typed = reason_of(err)
    assert typed is not None
    assert typed.code is ReasonCode.TOOL_NOT_BOUND
    assert typed.tools == (
        ToolBinding(
            tool="verify_requester",
            code=Binding.FACTORY_CREATED,
            path="src/tools.ts",
            line=3,
        ),
    )
    assert typed.candidates == ("src/tools.ts",)


def test_secret_named_tool_error_is_not_swallowed_by_field_redactor():
    """Bug #37: a tool whose name contains a _SECRET_FIELD keyword (e.g. get_secret, verify_token)
    must not trigger _FIELD in sanitize_diagnostic and wipe out its error detail and trailing
    guidance, while still redacting real secrets inside the error text."""
    from fi._diagnostics import sanitize_diagnostic
    from fi.alk.harness.chat_readiness import _tool_not_bound_failure
    from fi.alk.harness.contract import AgentContract, Runtime, ToolEntry, ToolSpec
    from fi.alk.harness.world.runtime import Call

    contract = AgentContract(
        agent="password-agent",
        one_liner="Password game",
        modality="chat",
        tools=[
            ToolSpec(name="get_secret", args=["password"], description="Return secret word"),
            ToolSpec(name="verify_token", args=["token"], description="Verify token"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="get_secret",
                mode="import",
                module="server_agents.password_agent",
                callable="get_secret",
            ),
        ],
        runtime=Runtime(language="python", command=["python", "agent_server.py"]),
    )

    # Branch 1: CALL_FAILED (detail contains both real error and a secret value that must still redact).
    raw_call_failed, _ = _tool_not_bound_failure(
        contract,
        [
            Call(
                name="get_secret",
                arguments={"password": "apple"},
                ok=False,
                error="ValueError: Incorrect password (token sk-secret-value-9999 rejected)",
            )
        ],
        source=None,
    )
    sanitized_call_failed = sanitize_diagnostic(
        raw_call_failed, {"OPENAI_API_KEY": "sk-secret-value-9999"}
    )
    assert "get_secret -> ValueError: Incorrect password" in sanitized_call_failed
    assert "Inspect how the agent's tools are bound to the world." in sanitized_call_failed
    assert "sk-secret-value-9999" not in sanitized_call_failed

    # Branch 2: NO_ENTRYPOINT (no entrypoint declared for verify_token).
    raw_no_entry, _ = _tool_not_bound_failure(
        contract,
        [Call(name="verify_token", arguments={}, ok=False, error="unreached")],
        source=None,
    )
    sanitized_no_entry = sanitize_diagnostic(raw_no_entry, {})
    assert "verify_token -> no implementation entrypoint was found" in sanitized_no_entry
    assert "The world binds a Python agent's tools" in sanitized_no_entry


def test_private_workflow_bound_tool_failure_keeps_cause_none_and_surfaces_error(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.contract import ToolEntry, ToolSpec
    from fi.alk.harness.failure_reasons import reason_of
    from fi.alk.harness.run.conversation import Exchange, Transcript
    from fi.alk.harness.world.runtime import Call

    source = tmp_path / "source"
    tools_file = source / "agent" / "tools.py"
    tools_file.parent.mkdir(parents=True, exist_ok=True)
    tools_file.write_text("def lookup_account(account_id: str):\n    return {}\n", encoding="utf-8")

    url, state = profile_app
    state.update(profile=True, body={"content": "Sorry, failed"})

    async def conversation(target, *_args):
        answer = await target.say("Look up A-1")
        return Transcript(
            exchanges=[Exchange("customer", "Look up A-1"), Exchange("agent", answer)],
            calls=[
                Call(
                    name="lookup_account",
                    arguments={"account_id": "A-1"},
                    ok=False,
                    error="connection refused by backend",
                )
            ],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    contract = AgentContract(
        tools=[ToolSpec(name="lookup_account")],
        tool_entrypoints=[
            ToolEntry(
                tool="lookup_account",
                mode="import",
                module="agent.tools",
                callable="lookup_account",
            )
        ],
        runtime=Runtime(language="python", command=["python", "app.py"], interface=interface()),
    )

    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            workflow_probe(
                tmp_path,
                url,
                contract=contract,
                source=source,
                job=SimpleNamespace(metadata={}, require_tool_workflow=False),
            )
        )

    err = exc_info.value
    assert err.cause is None
    assert "lookup_account: connection refused by backend" in str(err)
    assert reason_of(err) is None


def test_tool_not_bound_failure_strips_platform_unsafe_monorepo_and_long_paths(
    tmp_path,
):
    import re

    from fi.alk.harness.chat_readiness import _tool_not_bound_failure
    from fi.alk.harness.contract import ToolEntry, ToolSpec
    from fi.alk.harness.failure_reasons import (
        Binding,
        ReasonCode,
        ToolBinding,
        build_failure_cause_payload,
    )
    from fi.alk.harness.world.runtime import Call

    source = tmp_path / "source"
    scoped_rel = "packages/@acme/hr/src/tools.ts"
    paren_rel = "src/app/(agents)/tools.ts"
    long_rel = f"packages/{'a' * 126}/tools.ts"  # 144 chars
    assert len(long_rel) == 144

    for rel, tool_name in (
        (scoped_rel, "verify_requester"),
        (paren_rel, "get_leave_balance"),
        (long_rel, "submit_payroll"),
    ):
        target = source / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            f'export function createTools(ctx) {{ return [defineTool({{ name: "{tool_name}" }})]; }}\n',
            encoding="utf-8",
        )

    contract = AgentContract(
        runtime=Runtime(language="node", command=["node", "dist/index.js"]),
        tools=[
            ToolSpec(name="verify_requester"),
            ToolSpec(name="get_leave_balance"),
            ToolSpec(name="submit_payroll"),
        ],
        tool_entrypoints=[
            ToolEntry(
                tool="verify_requester",
                mode="unreachable",
                module=scoped_rel,
                callable="createTools",
            ),
            ToolEntry(
                tool="get_leave_balance",
                mode="unreachable",
                module=paren_rel,
                callable="createTools",
            ),
            ToolEntry(
                tool="submit_payroll",
                mode="unreachable",
                module=long_rel,
                callable="createTools",
            ),
        ],
    )
    calls = [
        Call(name="verify_requester", arguments={}, ok=False),
        Call(name="get_leave_balance", arguments={}, ok=False),
        Call(name="submit_payroll", arguments={}, ok=False),
    ]

    _message, reason = _tool_not_bound_failure(contract, calls, source)

    assert reason.code is ReasonCode.TOOL_NOT_BOUND
    assert reason.candidates == ()
    assert reason.evidence == ()
    assert reason.tools == (
        ToolBinding(tool="verify_requester", code=Binding.FACTORY_CREATED),
        ToolBinding(tool="get_leave_balance", code=Binding.FACTORY_CREATED),
        ToolBinding(tool="submit_payroll", code=Binding.FACTORY_CREATED),
    )

    payload = build_failure_cause_payload(
        FailureCause.TOOL_NOT_BOUND.value, reason, kit_version="0.1.0"
    )
    platform_safe_path = re.compile(r"^[A-Za-z0-9_./:-]{1,128}$")
    assert payload["reason"]["code"] == "tool_not_bound"
    assert payload["tools"] == [
        {"name": "verify_requester", "binding": "factory_created"},
        {"name": "get_leave_balance", "binding": "factory_created"},
        {"name": "submit_payroll", "binding": "factory_created"},
    ]
    for cand in payload["reason"]["candidates"]:
        assert platform_safe_path.fullmatch(cand)
    for ev in payload["evidence"]:
        assert platform_safe_path.fullmatch(ev["path"])
    for item in payload["tools"]:
        if "path" in item:
            assert platform_safe_path.fullmatch(item["path"])


def test_an_aborted_readiness_call_counts_its_tool_calls_not_its_hand_offs(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.hosted_scheduler import CallAborted, CallOutcome
    from fi.alk.harness.world.runtime import Call

    url, _state = profile_app
    calls = (
        Call(name="lookup_account", arguments={}, ok=True),
        Call(
            name="Accounts worker",
            arguments={},
            delegated_to="Accounts worker",
            handoff=True,
        ),
    )

    async def aborted(self, *_args):
        partial = CallOutcome(
            calls=calls, turns=1, messages=(), started_at="", ended_at="", duration_ms=0
        )
        raise CallAborted("the target stopped", partial=partial)

    monkeypatch.setattr(chat_call_runner.HostedChatCallRunner, "run", aborted)
    with pytest.raises(RuntimeValidationError):
        asyncio.run(workflow_probe(tmp_path, url))
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["tool_call_count"] == 1


def test_the_readiness_call_reads_calls_from_the_bundle_s_own_evidence_seam(tmp_path, monkeypatch):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.bundle_v2 import EvidenceSeam
    from fi.alk.harness.world.runtime import Call

    seen = {}

    class Runner:
        def __init__(self, _artifacts, context):
            seen["seam"] = context.evidence_seam
            self._contract = None
            self.received = []

        async def run(self, _scenario, _runtime):
            return SimpleNamespace(calls=(Call(name="issue_refund", arguments={}),), turns=1)

    monkeypatch.setattr(chat_call_runner, "HostedChatCallRunner", Runner)
    asyncio.run(workflow_probe(tmp_path, "http://x", evidence_seam=EvidenceSeam.TOOL_TRACE))
    assert seen["seam"] is EvidenceSeam.TOOL_TRACE
    assert workflow_receipt(tmp_path)[1]["status"] == "passed"


@pytest.mark.parametrize(
    ("config", "budget", "deadline"),
    [
        # No reply deadline of its own: the conversation keeps today's 300 s.
        ({}, None, "300s"),
        # One reply deadline per turn (the scenario's 10), within the build's budget.
        ({"chat_call_timeout_seconds": 60}, None, "600s"),
        ({"chat_call_timeout_seconds": 900}, None, "3300s"),
        ({"chat_call_timeout_seconds": 900}, "1200", "1200s"),
        # A short reply deadline never shortens the conversation below the default.
        ({"chat_call_timeout_seconds": 20}, None, "300s"),
    ],
)
def test_the_private_workflow_keeps_the_agent_s_chat_call_timeout_within_the_budget(
    tmp_path, monkeypatch, config, budget, deadline
):
    from fi.alk.harness import chat_call_runner

    if budget is not None:
        monkeypatch.setenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", budget)
    else:
        monkeypatch.delenv("ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS", raising=False)

    async def past_deadline(self, scenario, runtime):
        raise TimeoutError

    monkeypatch.setattr(chat_call_runner.HostedChatCallRunner, "run", past_deadline)
    job = SimpleNamespace(metadata={}, require_tool_workflow=True, agent=SimpleNamespace(config=config))
    with pytest.raises(RuntimeValidationError) as failure:
        # No timeout given: the probe's own default stands unless the agent sets one.
        asyncio.run(workflow_probe(tmp_path, "http://127.0.0.1:1", job=job, timeout=None))
    assert failure.value.diagnostics[0].code == "chat_ingress_timeout"
    assert f"exceeded its {deadline} deadline" in failure.value.diagnostics[0].redacted_message
    _path, receipt = workflow_receipt(tmp_path)
    assert receipt["timeout_seconds"] == float(deadline[:-1])


def _traced_unreachable_contract():
    """An Agents SDK reading's shape: the tool is held by the framework, so `unreachable`, and it
    names the module and the def where the kit watches it (TH-8800)."""
    from fi.alk.harness.contract import ToolEntry, ToolSpec

    return AgentContract(
        tools=[ToolSpec(name="lookup_account")],
        tool_entrypoints=[ToolEntry(
            tool="lookup_account", mode="unreachable", module="agent", callable="lookup_account",
        )],
        # A callback contract, as the bundler binds `unreachable` entries only on that route: a
        # command would wire the framework observer and bind nothing.
        runtime=Runtime(
            language="python", command=[], execution="auto",
            interface=RuntimeInterface(kind="callable", protocol="fi.alk"),
        ),
    )


def test_a_traced_unreachable_tool_never_makes_evidence_required(tmp_path, profile_app, monkeypatch):
    """A binding that records nothing can't raise `chat_tool_evidence_unverified`: readiness passes
    as `not_observed`, as it does today."""
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.contract import has_executable_tool_workflow
    from fi.alk.harness.run.conversation import Exchange, Transcript

    contract = _traced_unreachable_contract()
    assert not has_executable_tool_workflow(contract, include_construct=False)
    url, state = profile_app
    state.update(profile=True, body={"content": "The account is active"})

    async def conversation(target, *_args):
        answer = await target.say("Look up account A-1")
        return Transcript(
            exchanges=[Exchange("customer", "Look up account A-1"), Exchange("agent", answer)],
            calls=[], ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    asyncio.run(workflow_probe(
        tmp_path, url, contract=contract,
        job=SimpleNamespace(metadata={}, require_tool_workflow=False),
    ))
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "passed"
    assert receipt["tool_evidence_status"] == "not_observed"
    assert receipt["tool_call_count"] == 0


def test_a_traced_unreachable_tool_that_is_called_is_graded_and_observed(tmp_path, profile_app, monkeypatch):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.run.conversation import Exchange, Transcript
    from fi.alk.harness.world.runtime import Call

    url, state = profile_app
    state.update(profile=True, body={"content": "The account is active"})

    async def conversation(target, *_args):
        answer = await target.say("Look up account A-1")
        return Transcript(
            exchanges=[Exchange("customer", "Look up account A-1"), Exchange("agent", answer)],
            calls=[Call(name="lookup_account", arguments={"account_id": "A-1"}, result={"active": True})],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)
    asyncio.run(workflow_probe(
        tmp_path, url, contract=_traced_unreachable_contract(),
        job=SimpleNamespace(metadata={}, require_tool_workflow=False),
    ))
    _, receipt = workflow_receipt(tmp_path)
    assert receipt["status"] == "passed"
    assert receipt["tool_call_count"] == 1
    assert "tool_evidence_status" not in receipt


def test_private_workflow_tool_events_abort_is_not_retryable_probe_candidate(
    tmp_path, profile_app, monkeypatch
):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.hosted_scheduler import CallAborted
    from fi.alk.harness.outbound import ArtifactKind

    url, _state = profile_app

    async def fake_run(self, _scenario, _runtime):
        await self._adapter.upload_artifact(
            json.dumps({"failure_stage": "tool_events", "status_code": 400}).encode("utf-8"),
            kind=ArtifactKind.TRACE,
        )
        raise CallAborted("tool events endpoint rejected request")

    monkeypatch.setattr(chat_call_runner.HostedChatCallRunner, "run", fake_run)
    with pytest.raises(RuntimeValidationError) as failure:
        asyncio.run(workflow_probe(tmp_path, url))
    assert failure.value.diagnostics[0].code == "chat_tool_evidence_unverified"
    assert failure.value.retryable_probe_candidate is False


@pytest.mark.parametrize(
    ("script", "expected_probes", "expected_error_code", "expected_error_key", "expect_freeze"),
    [
        (
            {"a": ("chat_tool_evidence_unverified", True), "b": None},
            ["a", "b"],
            None,
            None,
            True,
        ),
        (
            {
                "a": ("chat_tool_evidence_unverified", True),
                "b": ("chat_tool_evidence_unverified", True),
                "d": ("chat_tool_evidence_unverified", True),
            },
            ["a", "b", "d"],
            "chat_tool_evidence_unverified",
            "d",
            False,
        ),
        (
            {"a": ("chat_tool_evidence_unverified", False), "b": None},
            ["a"],
            "chat_tool_evidence_unverified",
            "a",
            False,
        ),
        (
            {
                "a": ("chat_tool_evidence_unverified", True),
                "b": ("chat_tool_evidence_unverified", False),
                "d": ("chat_tool_evidence_unverified", True),
            },
            ["a", "b"],
            "chat_tool_evidence_unverified",
            "b",
            False,
        ),
        (
            {"a": ("chat_ingress_configuration_invalid", False), "b": None},
            ["a"],
            "chat_ingress_configuration_invalid",
            "a",
            False,
        ),
    ],
    ids=[
        "skip_then_pass",
        "all_skip",
        "binding_failure_stops",
        "skip_then_binding_failure_stops",
        "non_retry_stops",
    ],
)
def test_seal_workflow_probe_falls_through_candidates_on_missing_tool_evidence(
    tmp_path,
    monkeypatch,
    script,
    expected_probes,
    expected_error_code,
    expected_error_key,
    expect_freeze,
):
    from fi.alk.harness import authoring_runtime_validation as validation
    from fi.alk.harness import chat_readiness, tool_routing
    from fi.alk.harness.certification import CheckStatus
    from fi.alk.harness.diagnostics import HarnessDiagnostic, HarnessStage

    probes: list[str] = []
    scenarios: list[Any] = []
    harness = _setup_validate_once_harness(
        tmp_path,
        monkeypatch,
        target_url="http://127.0.0.1:9999",
        scenario_entries=[(key, key) for key in ("a", "b", "c", "d")],
        scenarios=scenarios,
    )
    calls = harness.calls
    scenarios.extend(
        SimpleNamespace(
            scenario_key=key,
            scenario_id=f"{key}-id",
            requires_tool_evidence=True,
            setup=lambda w, _k=key: calls.append(f"setup:{_k}"),
            ready=lambda w: True,
        )
        for key in ("a", "b", "c", "d")
    )

    async def noop_uncovered(*args, **kwargs):
        return None

    async def fake_workflow(**kwargs):
        key = kwargs["scenario"].scenario_key
        probes.append(key)
        calls.append(f"probe:{key}")
        outcome = script.get(key)
        if outcome is not None:
            code, retryable_probe_candidate = outcome
            raise validation.RuntimeValidationError(
                "environment",
                f"probe failed on {key}: {code}",
                diagnostics=(
                    HarnessDiagnostic.create(
                        stage=HarnessStage.CONNECTING_AGENT,
                        component="chat_ingress",
                        code=code,
                        message=f"failed on {key}",
                    ),
                ),
                retryable_probe_candidate=retryable_probe_candidate,
            )

    monkeypatch.setattr(chat_readiness, "probe_chat_workflow", fake_workflow)
    monkeypatch.setattr(tool_routing, "request_uncovered_tools", noop_uncovered)

    job = SimpleNamespace(
        source=SimpleNamespace(kind=None),
        agent=SimpleNamespace(secret_refs={}),
        metadata={"generic_harness_v1": True},
        scenario_count=4,
        runtime=RuntimeRequirements(),
        seed=0,
    )

    if expected_error_code is None:
        asyncio.run(
            validation.validate_once(
                job,
                harness.source,
                harness.authoring,
                secrets_path=harness.secrets,
                local_runtime=True,
            )
        )
        assert harness.evidence["value"].checks.chat_ingress is CheckStatus.PASSED
    else:
        with pytest.raises(validation.RuntimeValidationError) as exc_info:
            asyncio.run(
                validation.validate_once(
                    job,
                    harness.source,
                    harness.authoring,
                    secrets_path=harness.secrets,
                    local_runtime=True,
                )
            )
        assert exc_info.value.diagnostics[0].code == expected_error_code
        assert f"failed on {expected_error_key}" in str(exc_info.value)

    assert probes == expected_probes
    assert ("freeze" in calls) is expect_freeze
    probe_indices = [calls.index(f"probe:{key}") for key in expected_probes]
    for first, second in zip(probe_indices, probe_indices[1:]):
        assert "reset" in calls[first:second]
    if expected_error_code is not None:
        assert "reset" not in calls[probe_indices[-1] :]


def test_chat_workflow_sends_scenario_request_variables_and_surfaces_tool_error(tmp_path, monkeypatch):
    from fi.alk.harness import chat_call_runner
    from fi.alk.harness.contract import ToolEntry, ToolSpec
    from fi.alk.harness.run.conversation import Exchange, Transcript

    received = []
    valid_employees = {"E001", "E004"}

    class DeskHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            received.append(payload)
            req_id = str(payload.get("requester_id") or "")
            if req_id in valid_employees:
                body = {
                    "reply": f"Verified {req_id}; you have 12 annual leave days left.",
                    "tool_calls": [
                        {
                            "tool": "verify_requester",
                            "args": {"employee_id": req_id},
                            "ok": True,
                            "result": {"ok": True, "employee_id": req_id},
                        }
                    ],
                }
            else:
                body = {
                    "reply": "I could not verify your employee id.",
                    "tool_calls": [
                        {
                            "tool": "verify_requester",
                            "args": {"employee_id": req_id},
                            "ok": False,
                            "reason": "Directory verification refused",
                            "result": {"ok": False, "code": "E_NOT_FOUND"},
                        }
                    ],
                }
            encoded = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), DeskHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        async def conversation(target, *_args):
            answer = await target.say("What is my leave balance?")
            return Transcript(
                exchanges=[
                    Exchange("customer", "What is my leave balance?"),
                    Exchange("agent", answer),
                ],
                calls=list(target.world.calls),
                ended="finished",
            )

        monkeypatch.setattr(chat_call_runner, "_drive_conversation", conversation)

        completed = {
            "items_path": "tool_calls",
            "name_path": "tool",
            "arguments_path": "args",
            "result_path": "result",
            "error_path": "reason",
            "result_error_path": "",
        }
        # 1. Misbound thread_id surfaces row['error'] (distinct from result) with chat_tool_evidence_unverified.
        bad_dir = tmp_path / "bad"
        bad_dir.mkdir()
        bad_contract = AgentContract(
            tools=[ToolSpec(name="verify_requester")],
            tool_entrypoints=[
                ToolEntry(
                    tool="verify_requester",
                    mode="import",
                    module="hr_backend",
                    callable="verifyRequester",
                )
            ],
            runtime=Runtime(
                language="node",
                command=["node", "server.mjs"],
                interface=RuntimeInterface(
                    kind="http",
                    protocol="json_template",
                    port=8080,
                    path="/chat",
                    request_template={
                        "conversation_id": "{{thread_id}}",
                        "requester_id": "{{thread_id}}",
                        "message": "{{new_message_content}}",
                    },
                    response_path="reply",
                    completed_tools=completed,
                ),
            ),
        )
        with pytest.raises(RuntimeValidationError) as exc_info:
            asyncio.run(workflow_probe(bad_dir, url, contract=bad_contract))
        assert exc_info.value.diagnostics[0].code == "chat_tool_evidence_unverified"
        assert "Directory verification refused" in str(exc_info.value)

        # 2. Declared request_variables + scenario variables passes E004 and clears validation.
        good_dir = tmp_path / "good"
        good_dir.mkdir()
        good_contract = AgentContract(
            tools=[ToolSpec(name="verify_requester")],
            tool_entrypoints=[
                ToolEntry(
                    tool="verify_requester",
                    mode="import",
                    module="hr_backend",
                    callable="verifyRequester",
                )
            ],
            runtime=Runtime(
                language="node",
                command=["node", "server.mjs"],
                interface=RuntimeInterface(
                    kind="http",
                    protocol="json_template",
                    port=8080,
                    path="/chat",
                    request_variables={"requester_id": "E001"},
                    request_template={
                        "conversation_id": "{{thread_id}}",
                        "requester_id": "{{requester_id}}",
                        "message": "{{new_message_content}}",
                    },
                    response_path="reply",
                    completed_tools=completed,
                ),
            ),
        )
        bundle = good_dir / "bundle"
        scenario_dir = bundle / "scenarios" / "private"
        scenario_dir.mkdir(parents=True, exist_ok=True)
        (bundle / "contract.json").write_text(good_contract.model_dump_json())
        (scenario_dir / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": "private",
                    "name": "private",
                    "instruction": "HIDDEN_SIMULATOR_SCRIPT_DO_NOT_LEAK",
                    "persona": {"name": "Tomasz Reyes"},
                    "variables": {"requester_id": "E004", "simulator_only_slot": "SECRET_SLOT"},
                }
            )
        )
        from fi.alk.harness.chat_readiness import probe_chat_workflow

        asyncio.run(
            probe_chat_workflow(
                job=SimpleNamespace(metadata={}, require_tool_workflow=True),
                source=good_dir,
                bundle=bundle,
                authoring=good_dir,
                work_directory=good_dir,
                runtime=SimpleNamespace(
                    metadata={"observation_mode": "native"},
                    world_index=0,
                    endpoints={"target_http": SimpleNamespace(address=url, protocol="http")},
                ),
                scenario=SimpleNamespace(scenario_key="private", scenario_id="private-id"),
                candidate_hash="candidate",
                bundle_digest="bundle",
                secret_values={},
                redaction_values={},
                timeout=2,
            )
        )
        assert received[-1]["requester_id"] == "E004"
        assert "HIDDEN_SIMULATOR_SCRIPT_DO_NOT_LEAK" not in json.dumps(received)
        assert "SECRET_SLOT" not in json.dumps(received)
        _, receipt = workflow_receipt(good_dir)
        assert receipt["status"] == "passed"
        assert receipt["tool_call_count"] == 1

        # 2b. HostedChatTarget never forwards simulator persona/instruction or undeclared variables.
        alk_seen = []

        class AlkCaptureWrapper:
            async def call(self, inp):
                alk_seen.append(inp)
                from fi.simulate.agent.wrapper import AgentResponse

                return AgentResponse(content="ok", metadata={"external_agent": {"success": True}})

        from fi.alk.harness.chat_call_runner import HostedChatTarget

        target = HostedChatTarget(
            wrapper=AlkCaptureWrapper(),
            contract=good_contract,
            world=SimpleNamespace(calls=[]),
            scenario_key="private",
            scenario_id="private-id",
            scenario_variables={"requester_id": "E004", "simulator_only_slot": "SECRET_SLOT"},
        )
        asyncio.run(target.say("Hi"))
        assert alk_seen[-1].persona is None
        assert alk_seen[-1].situation is None
        assert alk_seen[-1].variables == {"requester_id": "E004"}

        # 2c. RepositoryChatTarget filters scenario_variables to declared request_variables only.
        from fi.alk.harness.run.targets import RepositoryChatTarget

        repo_target = RepositoryChatTarget(
            good_contract,
            SimpleNamespace(calls=[]),
            world_root=good_dir,
            scenario_name="private",
            scenario_variables={"requester_id": "E004", "simulator_only_slot": "SECRET_SLOT"},
        )
        assert repo_target._scenario_variables == {"requester_id": "E004"}

        # 3. Pre-scenario ingress probe (document=None) falls back to the contract default (E001).
        asyncio.run(
            probe(
                good_dir,
                url,
                interface=good_contract.runtime.interface,
                document=None,
                opening_message="Hi",
            )
        )
        assert received[-1]["requester_id"] == "E001"

        # 3b. Scenario-bound ingress probe (document provided) fails closed when missing requester_id
        # and never sends the default E001 over the wire.
        before_missing_probe = len(received)
        with pytest.raises(RuntimeValidationError, match="requester_id"):
            asyncio.run(
                probe(
                    good_dir,
                    url,
                    interface=good_contract.runtime.interface,
                    document={"scenario_key": "missing-vars", "variables": {}},
                    opening_message="Hi",
                )
            )
        assert len(received) == before_missing_probe

        # 4. Validation gate catches scenarios missing required request_variables and routes to phase=scenarios.
        from fi.alk.harness.authoring_runtime_validation import _require_scenario_request_variables

        missing_bundle = good_dir / "missing_bundle"
        missing_sdir = missing_bundle / "scenarios" / "private"
        missing_sdir.mkdir(parents=True, exist_ok=True)
        (missing_sdir / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": "private",
                    "name": "private",
                    "instruction": "Check leave balance",
                    "variables": {},
                }
            )
        )
        with pytest.raises(RuntimeValidationError) as missing_exc:
            _require_scenario_request_variables(
                [SimpleNamespace(scenario_key="private")],
                missing_bundle,
                SimpleNamespace(metadata={}),
                good_contract.runtime.interface,
            )
        assert missing_exc.value.phase == "scenarios"
        assert "requester_id" in str(missing_exc.value)
        assert "private" in str(missing_exc.value)

        # Confirm phase=scenarios routes to RepairAction.PATCH_SCENARIOS and passes after repair.
        from fi.alk.harness.authoring_runtime_validation import _fallback_diagnostic
        from fi.alk.harness.repair_controller import (
            CandidateObservation,
            RepairAction,
            RepairController,
            RepairPhase,
        )

        decision = RepairController().decide(
            CandidateObservation(
                candidate_hash="cand-1",
                phase=RepairPhase.SCENARIOS,
                diagnostics=(_fallback_diagnostic(missing_exc.value, authoring=good_dir),),
            )
        )
        assert decision.action is RepairAction.PATCH_SCENARIOS

        (missing_sdir / "scenario.json").write_text(
            json.dumps(
                {
                    "scenario_key": "private",
                    "name": "private",
                    "instruction": "Check leave balance",
                    "variables": {"requester_id": "E004"},
                }
            )
        )
        _require_scenario_request_variables(
            [SimpleNamespace(scenario_key="private")],
            missing_bundle,
            SimpleNamespace(metadata={}),
            good_contract.runtime.interface,
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_bug26_probe_chat_ingress_rejects_raw_jsonrpc_error_and_allows_prose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #26: probe_chat_ingress must fail loud on HTTP 200 raw JSON-RPC 2.0 error envelopes."""
    from fi.alk.harness import chat_readiness
    from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
    from fi.alk.harness.contract import RuntimeInterface

    acp_error = (
        '{"jsonrpc":"2.0","id":null,"error":{"code":-32600,'
        '"message":"Invalid request","data":"first ACP message must be an initialize request"}}'
    )

    class _FakeWrapper:
        def __init__(self, reply_text: str) -> None:
            self._reply_text = reply_text

        async def call(self, _agent_input):
            return SimpleNamespace(
                content=self._reply_text,
                tool_calls=[],
                metadata={"external_agent": {"success": True, "status_code": 200}},
            )

    interface = RuntimeInterface(kind="command")
    monkeypatch.setattr(
        chat_readiness, "create_chat_wrapper", lambda *_a, **_kw: _FakeWrapper(acp_error)
    )
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            chat_readiness.probe_chat_ingress(
                interface=interface,
                endpoint="http://127.0.0.1:8080",
                authoring=tmp_path,
                candidate_hash="cand-1",
                bundle_digest="bundle-1",
                secret_values={},
                redaction_values={},
            )
        )
    assert exc_info.value.diagnostics[0].code == "chat_ingress_failed"
    assert "JSON-RPC 2.0 protocol error" in str(exc_info.value)

    # Prose quoting JSON-RPC passes ingress cleanly.
    prose = f"Here is a JSON-RPC example:\n{acp_error}"
    monkeypatch.setattr(
        chat_readiness, "create_chat_wrapper", lambda *_a, **_kw: _FakeWrapper(prose)
    )
    asyncio.run(
        chat_readiness.probe_chat_ingress(
            interface=interface,
            endpoint="http://127.0.0.1:8080",
            authoring=tmp_path,
            candidate_hash="cand-1",
            bundle_digest="bundle-1",
            secret_values={},
            redaction_values={},
        )
    )

    # Workflow transcript detector catches all-JSON-RPC-error transcripts and allows mixed/prose transcripts.
    bad_transcript = json.dumps(
        {
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": acp_error},
                {"role": "user", "content": "Retry?"},
                {"role": "assistant", "content": acp_error},
            ]
        }
    )
    assert chat_readiness._jsonrpc_protocol_workflow_error(bad_transcript) is not None
    good_transcript = json.dumps(
        {
            "messages": [
                {"role": "user", "content": "Show JSON-RPC error"},
                {"role": "assistant", "content": prose},
            ]
        }
    )
    assert chat_readiness._jsonrpc_protocol_workflow_error(good_transcript) is None


@pytest.mark.parametrize(
    ("status", "excerpt", "expected"),
    [
        # Exact fastapi-with-fatmcp-agent Bug #42 incident payload
        (
            503,
            '{"detail": "无法连接到MCP SSE服务器: Failed to connect using <SSE(url=\'http://localhost:8001/sse\')>: unhandled errors in a TaskGroup (1 sub-exception)"}',
            "local_companion_service_unavailable",
        ),
        (
            502,
            "httpx.ConnectError: All connection attempts failed (http://127.0.0.1:8001/sse)",
            "local_companion_service_unavailable",
        ),
        (
            503,
            "ConnectionError: Failed to connect to http://127.0.1.1:8001/mcp",
            "local_companion_service_unavailable",
        ),
        (
            503,
            "Failed to connect using <SSE(url='http://[::1]:8001/sse')>",
            "local_companion_service_unavailable",
        ),
        (
            503,
            "Error: connect ECONNREFUSED ::1:8001",
            "local_companion_service_unavailable",
        ),
        (
            504,
            "Unable to connect to http://0.0.0.0:8001/sse",
            "local_companion_service_unavailable",
        ),
        (
            503,
            "Connection refused: http://host.docker.internal:8001/sse",
            "local_companion_service_unavailable",
        ),
        (
            503,
            'connection to server at "127.0.0.1", port 8001 failed: Connection refused',
            "local_companion_service_unavailable",
        ),
        (
            503,
            "Connect call failed ('127.0.0.1', 8001)",
            "local_companion_service_unavailable",
        ),
        # Real external hosts and spoofed loopback-prefix domains MUST remain external_service_unavailable
        (
            503,
            "Failed to connect using <SSE(url='https://api.example.com/sse')>",
            "external_service_unavailable",
        ),
        (
            503,
            "Failed to connect to https://localhost.example.com/sse",
            "external_service_unavailable",
        ),
        (
            503,
            "Failed to connect to https://evil-localhost.com/sse",
            "external_service_unavailable",
        ),
        (
            503,
            "Failed to connect to http://127.0.0.1.evil.com:8001/sse",
            "external_service_unavailable",
        ),
        (
            503,
            "Connection refused: 2001:db8::1",
            "external_service_unavailable",
        ),
        (
            503,
            "Connection refused: ::1:abcd",
            "external_service_unavailable",
        ),
        # Proxy errors through ALK's loopback egress proxy MUST remain external_service_unavailable
        (
            502,
            "ProxyError: Cannot connect to proxy http://127.0.0.1:41234",
            "external_service_unavailable",
        ),
        (
            502,
            "Tunnel connection failed: 502 via 127.0.0.1:41234",
            "external_service_unavailable",
        ),
        # Unrelated loopback mention on a different line from an external failure MUST remain external_service_unavailable
        (
            503,
            "Failed to connect to https://api.openai.com/v1\nListening on http://127.0.0.1:8080",
            "external_service_unavailable",
        ),
    ],
)
def test_failure_code_classifies_local_companion_vs_external_outage(
    status: int, excerpt: str, expected: str
) -> None:
    trace = {
        "status_code": status,
        "failure_stage": "http",
        "network_error": False,
        "error": f"HTTP {status}",
        "response_excerpt": excerpt,
    }
    assert _failure_code(trace) == expected


def test_failure_code_excludes_harness_owned_loopback_ports() -> None:
    from types import SimpleNamespace

    from fi.alk.harness import chat_readiness
    from fi.alk.harness.process_runtime import (
        EnvironmentRuntime,
        RuntimeEndpoint,
        RuntimeState,
    )

    runtime = EnvironmentRuntime(
        runtime_id="rt-1",
        world_index=0,
        bundle_digest="d" * 64,
        state=RuntimeState.READY,
        endpoints={
            "postgres": RuntimeEndpoint(
                capability="postgres",
                protocol="tcp",
                address="postgresql://postgres:pw@127.0.0.1:14002/world",
                tool_address="postgresql://tool:pw@127.0.0.1:14002/world",
                door_address="postgresql://door:pw@127.0.0.1:14003/world",
            ),
            "door": RuntimeEndpoint(
                capability="door",
                protocol="http",
                address="http://127.0.0.1:15010",
            ),
            "mock_api": RuntimeEndpoint(
                capability="mock_api",
                protocol="http",
                address="http://127.0.0.1:15011",
            ),
            "agent": RuntimeEndpoint(
                capability="agent",
                protocol="http",
                address="http://127.0.0.1:15001",
            ),
        },
    )
    runtime._egress_proxy = SimpleNamespace(
        server=SimpleNamespace(server_address=("127.0.0.1", 41234))
    )

    excluded = chat_readiness._runtime_harness_loopback_ports(
        runtime,
        endpoint="http://127.0.0.1:15001/api/agent/process",
        interface=SimpleNamespace(port=8080),
    )
    assert {14002, 14003, 15010, 15011, 15001, 41234, 8080} <= excluded

    # Harness-owned Postgres (psycopg & asyncpg formats), door, proxy, and agent ports stay retryable.
    for excerpt in (
        'connection to server at "127.0.0.1", port 14002 failed: Connection refused',
        "Connect call failed ('127.0.0.1', 14002)",
        "Connection refused: http://127.0.0.1:15010/call",
        "Cannot connect to host 127.0.0.1:41234",
        "Connection refused to 127.0.0.1",  # portless ambiguous error fails safe when excluded non-empty
    ):
        trace = {
            "status_code": 503,
            "failure_stage": "http",
            "network_error": False,
            "response_excerpt": excerpt,
        }
        assert _failure_code(trace, excluded_ports=excluded) == "external_service_unavailable", (
            excerpt
        )

    # Unmanaged companion MCP server on port 8001 routes to local_companion_service_unavailable
    # (retried first for slow-starting companions, then escalated to runtime repair!).
    companion_trace = {
        "status_code": 503,
        "failure_stage": "http",
        "network_error": False,
        "response_excerpt": (
            "Failed to connect using <SSE(url='http://localhost:8001/sse')>: "
            "unhandled errors in a TaskGroup"
        ),
    }
    assert (
        _failure_code(companion_trace, excluded_ports=excluded)
        == "local_companion_service_unavailable"
    )

    # network_error=True and stage='tool_events' remain external_service_unavailable even for port 8001.
    assert (
        _failure_code(
            {**companion_trace, "network_error": True}, excluded_ports=excluded
        )
        == "external_service_unavailable"
    )
    assert (
        _failure_code(
            {**companion_trace, "failure_stage": "tool_events"}, excluded_ports=excluded
        )
        == "external_service_unavailable"
    )


def test_local_companion_service_unavailable_retries_then_escalates_to_runtime_repair() -> None:
    """Bug #42 P1-2: slow-starting companion retries first, then escalates to runtime repair."""
    from fi.alk.harness.authoring_runtime_validation import _needs_runtime_plan_repair
    from fi.alk.harness.diagnostics import HarnessDiagnostic
    from fi.alk.harness.job import HarnessStage
    from fi.alk.harness.repair_controller import (
        CandidateObservation,
        RepairAction,
        RepairBudgets,
        RepairController,
        RepairPhase,
    )

    diag = HarnessDiagnostic.create(
        stage=HarnessStage.CONNECTING_AGENT,
        component="chat_ingress",
        code="local_companion_service_unavailable",
        message="Failed to connect using <SSE(url='http://localhost:8001/sse')>",
    )
    assert diag.retryable is True
    assert _needs_runtime_plan_repair((diag,)) is True

    controller = RepairController(
        RepairBudgets(infrastructure_retries_per_candidate=2, environment_patches=4)
    )
    obs = CandidateObservation(
        candidate_hash="cand-companion",
        phase=RepairPhase.ENVIRONMENT,
        diagnostics=(diag,),
    )
    # First two failures retry infrastructure (allows a slow-starting companion to boot).
    assert controller.decide(obs).action is RepairAction.RETRY_INFRASTRUCTURE
    assert controller.decide(obs).action is RepairAction.RETRY_INFRASTRUCTURE
    # Third failure (retries exhausted) escalates to runtime repair instead of rejecting.
    decision = controller.decide(obs)
    assert decision.action is RepairAction.PATCH_ENVIRONMENT


def test_probe_chat_workflow_handler_child_abort_before_runner_assignment_no_unbound_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #42 P1-1: CallAborted from handler_child_for before runner init raises RuntimeValidationError."""
    from types import SimpleNamespace

    from fi.alk.harness import chat_readiness
    from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
    from fi.alk.harness.call_runner import CallAborted

    def _boom(*_a, **_kw):
        raise CallAborted("handler child could not start", code="handler_world_unscoped")

    monkeypatch.setattr("fi.alk.harness.chat_call_runner.handler_child_for", _boom)

    authoring = tmp_path / "authoring"
    authoring.mkdir()
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    scenario = SimpleNamespace(scenario_key="sc-1", name="sc-1")
    job = SimpleNamespace(require_tool_workflow=False)
    runtime = SimpleNamespace(endpoints={}, _egress_proxy=None)

    with pytest.raises(RuntimeValidationError, match="handler child could not start"):
        asyncio.run(
            chat_readiness.probe_chat_workflow(
                job=job,
                source=tmp_path,
                bundle=bundle,
                authoring=authoring,
                work_directory=tmp_path,
                scenario=scenario,
                runtime=runtime,
                candidate_hash="cand-1",
                bundle_digest="bundle-1",
                secret_values={},
                redaction_values={},
            )
        )
