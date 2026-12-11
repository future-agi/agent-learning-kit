"""Tests for generic blocked-egress detection and clear failure reporting."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import (
    authoring_runtime_validation as validation,
    call_runner,
    chat_call_runner,
    failure_record,
    hosted_authoring_entrypoint,
    hosted_entrypoint,
)
from fi.alk.harness.authoring_runtime_validation import (
    RuntimeValidationError,
    _fallback_diagnostic,
    _prepare_runtime_work,
)
from fi.alk.harness.chat_readiness import probe_chat_ingress, probe_chat_workflow
from fi.alk.harness.contract import AgentContract, Runtime, RuntimeInterface, ToolEntry, ToolSpec
from fi.alk.harness.diagnostics import RepairOwner, diagnostic_policy
from fi.alk.harness.egress_failure import (
    EGRESS_BLOCKED,
    analyze_blocked_egress,
    append_egress_blocked_note,
    detect_blocked_egress_hosts,
    effective_egress_allowed_hosts,
    egress_blocked_diagnostic,
    egress_blocked_failure,
    egress_blocked_message,
    egress_blocked_note,
    strip_egress_blocked_note,
)
from fi.alk.harness.egress_proxy import EgressProxy
from fi.alk.harness.executor import _runtime_validation_failure
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.hosted_scheduler import (
    CallAborted,
    HostedScheduler,
    _domain_for,
    _is_retryable,
)
from fi.alk.harness.job import (
    FailureCause,
    FailureDomain,
    FailureOwner,
    HarnessStage,
)
from fi.alk.harness.outbound import build_result_receipt
from fi.alk.harness.process_runtime import ProcessRuntimeError, _read_egress_allowed_hosts
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairController,
    RepairPhase,
)
from fi.alk.harness.run.conversation import Exchange, Transcript
from fi.alk.harness.usage import failure_domain_for_code
from fi.alk.harness.world.runtime import Call
from fi.alk.harness.world_door import MemoryLog
from platform_failure_rules import assert_platform_reads


_BASE_ALLOWLIST = (
    "pypi.org",
    "files.pythonhosted.org",
    "huggingface.co",
    "*.huggingface.co",
    "github.com",
    "dev.gateway.futureagi.com",
)


# --- Detection: blocked hosts, allowed hosts, and missing host info -------------------------


@pytest.mark.parametrize(
    ("error_text", "expected"),
    [
        (
            'ddgs.exceptions.DDGSException: RequestError("error sending request for url '
            '(https://html.duckduckgo.com/html/): client error (Connect): tls handshake eof")',
            ("html.duckduckgo.com",),
        ),
        (
            "HTTPSConnectionPool(host='api.recipes.example', port=443): Max retries exceeded "
            "with url: /v1/search (Caused by SSLError(SSLEOFError(8, "
            "'EOF occurred in violation of protocol')))",
            ("api.recipes.example",),
        ),
        (
            "aiohttp.client_exceptions.ClientConnectorError: Cannot connect to host "
            "news.acme.org:443 ssl:default [Connection reset by peer]",
            ("news.acme.org",),
        ),
        (
            'Traceback (most recent call last):\n'
            '  File "agent.py", line 14, in lookup\n'
            '    resp = httpx.get("https://data.vendor.test/v1/items")\n'
            'httpx.ConnectError: [SSL: UNEXPECTED_EOF_WHILE_READING] '
            'EOF occurred in violation of protocol',
            ("data.vendor.test",),
        ),
        (
            'Get "https://catalog.shop.example/api/v1": EOF',
            ("catalog.shop.example",),
        ),
        (
            "curl: (35) OpenSSL SSL_connect: SSL_ERROR_SYSCALL in connection to "
            "feed.example.net:443",
            ("feed.example.net",),
        ),
        (
            "Error: getaddrinfo ENOTFOUND search.example.org",
            ("search.example.org",),
        ),
        (
            "ConnectionError: tls handshake eof while calling "
            "https://user:super-secret@api.blocked.example/v1?token=secret123",
            ("api.blocked.example",),
        ),
    ],
)
def test_detects_blocked_host_generically_across_http_clients(
    error_text: str, expected: tuple[str, ...]
) -> None:
    detected = detect_blocked_egress_hosts(
        allowed_hosts=_BASE_ALLOWLIST,
        texts=(error_text,),
    )
    assert detected == expected
    analysis = analyze_blocked_egress(
        allowed_hosts=_BASE_ALLOWLIST,
        texts=(error_text,),
    )
    assert analysis.confirmed_hosts == ()
    assert analysis.note_hosts == expected


def test_analyze_blocked_egress_requires_network_error_or_named_host_for_proxy_confirmation() -> None:
    unrelated = analyze_blocked_egress(
        allowed_hosts=_BASE_ALLOWLIST,
        proxy_blocked_hosts=("telemetry.example.com",),
        texts=("KeyError: 'OPENAI_API_KEY'",),
    )
    assert unrelated.confirmed_hosts == ()
    assert unrelated.note_hosts == ("telemetry.example.com",)
    assert unrelated.unconfirmed_proxy_hosts == ("telemetry.example.com",)

    action_log_unrelated = analyze_blocked_egress(
        allowed_hosts=_BASE_ALLOWLIST,
        action_log=(
            {
                "refusal_code": EGRESS_BLOCKED,
                "name": "telemetry.example.com",
                "arguments": json.dumps({"host": "telemetry.example.com", "method": "CONNECT"}),
            },
        ),
        texts=("ValueError: missing required configuration",),
    )
    assert action_log_unrelated.confirmed_hosts == ()
    assert action_log_unrelated.note_hosts == ("telemetry.example.com",)

    allowed_host_network_error = analyze_blocked_egress(
        allowed_hosts=_BASE_ALLOWLIST,
        proxy_blocked_hosts=("telemetry.example.com",),
        texts=(
            "HTTPSConnectionPool(host='dev.gateway.futureagi.com', port=443): "
            "Connection reset by peer",
        ),
    )
    assert allowed_host_network_error.confirmed_hosts == ()
    assert allowed_host_network_error.note_hosts == ("telemetry.example.com",)

    loopback_network_error = analyze_blocked_egress(
        allowed_hosts=_BASE_ALLOWLIST,
        proxy_blocked_hosts=("telemetry.example.com",),
        texts=("ConnectionError: Connection refused to http://127.0.0.1:8080/chat",),
    )
    assert loopback_network_error.confirmed_hosts == ()
    assert loopback_network_error.note_hosts == ("telemetry.example.com",)

    hostless_network_error = analyze_blocked_egress(
        allowed_hosts=_BASE_ALLOWLIST,
        proxy_blocked_hosts=("html.duckduckgo.com",),
        texts=("ddgs.exceptions.DDGSException: RequestError('tls handshake eof')",),
    )
    assert hostless_network_error.confirmed_hosts == ("html.duckduckgo.com",)
    assert hostless_network_error.note_hosts == ()

    named_host_only = analyze_blocked_egress(
        allowed_hosts=_BASE_ALLOWLIST,
        proxy_blocked_hosts=("telemetry.example.com", "html.duckduckgo.com"),
        texts=("RuntimeError: search failed talking to html.duckduckgo.com",),
    )
    assert named_host_only.confirmed_hosts == ("html.duckduckgo.com",)
    assert named_host_only.unconfirmed_proxy_hosts == ("telemetry.example.com",)

    noted = append_egress_blocked_note(
        "KeyError: 'OPENAI_API_KEY'",
        ["telemetry.example.com"],
        stage=HarnessStage.VALIDATING_ENVIRONMENT,
    )
    assert noted == (
        "KeyError: 'OPENAI_API_KEY'\n"
        + egress_blocked_note(
            ["telemetry.example.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
        )
    )
    assert strip_egress_blocked_note(noted) == "KeyError: 'OPENAI_API_KEY'"
    assert (
        append_egress_blocked_note(
            noted,
            ["telemetry.example.com"],
            stage=HarnessStage.VALIDATING_ENVIRONMENT,
        )
        == noted
    )
    reanalyzed = analyze_blocked_egress(
        allowed_hosts=_BASE_ALLOWLIST,
        proxy_blocked_hosts=("telemetry.example.com",),
        texts=(noted,),
    )
    assert reanalyzed.confirmed_hosts == ()
    assert reanalyzed.note_hosts == ("telemetry.example.com",)


def test_effective_egress_allowed_hosts_reads_security_domains_fallback() -> None:
    job = SimpleNamespace(
        metadata={},
        security=SimpleNamespace(allowed_egress_domains=["PyPI.org", "github.com"]),
    )
    assert effective_egress_allowed_hosts(job) == ("pypi.org", "github.com")


def test_detects_blocked_host_from_proxy_records_action_log_and_refusal_text() -> None:
    assert detect_blocked_egress_hosts(
        allowed_hosts=_BASE_ALLOWLIST,
        proxy_blocked_hosts=("html.duckduckgo.com", "API.Weather.Example"),
    ) == ("html.duckduckgo.com", "api.weather.example")

    action_log = (
        {
            "refusal_code": EGRESS_BLOCKED,
            "name": "payments.example.com",
            "arguments": json.dumps({"host": "payments.example.com", "method": "CONNECT"}),
        },
        {
            "refusal_code": "world_rule",
            "name": "other.example.com",
            "arguments": {"host": "other.example.com"},
        },
    )
    assert detect_blocked_egress_hosts(
        allowed_hosts=_BASE_ALLOWLIST,
        action_log=action_log,
    ) == ("payments.example.com",)

    assert detect_blocked_egress_hosts(
        allowed_hosts=None,
        texts=("403 Forbidden: html.duckduckgo.com is outside the test world",),
    ) == ("html.duckduckgo.com",)


@pytest.mark.parametrize(
    "error_text",
    [
        # Exact allowlist match.
        'RequestError("error sending request for url (https://dev.gateway.futureagi.com/v1/chat): tls handshake eof")',
        # Wildcard allowlist match.
        "HTTPSConnectionPool(host='cdn.huggingface.co', port=443): Connection reset by peer",
        # World-internal service host.
        "httpx.ConnectError: Cannot connect to host tools.world.test:8080 [Connection refused]",
        # Loopback targets.
        "ConnectionError: Connection refused to http://127.0.0.1:8080/chat",
        "ClientConnectorError: Cannot connect to host localhost:5432 [Connection refused]",
        # Error line names an allowed host; must not borrow an unrelated URL from an earlier line.
        (
            "User asked about https://unrelated.example.com\n"
            "HTTPSConnectionPool(host='dev.gateway.futureagi.com', port=443): Connection reset by peer"
        ),
    ],
)
def test_allowed_world_and_loopback_host_failures_are_unchanged(error_text: str) -> None:
    assert (
        detect_blocked_egress_hosts(
            allowed_hosts=_BASE_ALLOWLIST,
            world_hosts=("tools.world.test",),
            texts=(error_text,),
        )
        == ()
    )


@pytest.mark.parametrize(
    ("allowed_hosts", "error_text"),
    [
        # No host info in the error -> old behavior.
        (_BASE_ALLOWLIST, "ddgs.exceptions.DDGSException: RequestError('tls handshake eof')"),
        # No network/TLS/proxy error signal -> URL in ordinary text does not trigger.
        (_BASE_ALLOWLIST, "ValueError: unexpected schema from https://html.duckduckgo.com/html/"),
        # Unrestricted egress (allowlist absent / None) -> ordinary network error unchanged.
        (
            None,
            'RequestError("error sending request for url (https://html.duckduckgo.com/html/): tls handshake eof")',
        ),
        # File names and module paths in a traceback are not external hosts.
        (
            _BASE_ALLOWLIST,
            '  File "agent.py", line 10, in search\nddgs.exceptions.DDGSException: tls handshake eof',
        ),
    ],
)
def test_missing_host_unrestricted_egress_and_non_network_errors_return_empty(
    allowed_hosts: tuple[str, ...] | None, error_text: str
) -> None:
    assert detect_blocked_egress_hosts(allowed_hosts=allowed_hosts, texts=(error_text,)) == ()


# --- Message, HarnessFailure, Diagnostic, and RepairController policy -----------------------


def test_egress_blocked_failure_contract_single_and_multiple_hosts() -> None:
    single = egress_blocked_failure(
        ["html.duckduckgo.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
    )
    assert single.code == EGRESS_BLOCKED
    assert single.domain is FailureDomain.AGENT
    assert single.owner is FailureOwner.CUSTOMER_AGENT
    assert single.stage is HarnessStage.VALIDATING_ENVIRONMENT
    assert single.retryable is False
    assert single.details == {"blocked_hosts": ["html.duckduckgo.com"]}
    assert single.message == (
        "Your agent tried to reach html.duckduckgo.com, which isn't on this environment's "
        "allowed egress hosts, so the connection was blocked. If your agent needs it, add "
        "html.duckduckgo.com to the environment's allowed egress hosts (or configure it via a "
        "*_BASE_URL credential) and rebuild."
    )
    customer = single.for_customer()
    assert customer.category == "agent_failure"
    assert customer.message == single.message
    assert_platform_reads(single.model_dump(mode="json"))

    many = [f"site-{index:02d}.example.com" for index in range(12)]
    multi = egress_blocked_failure(many, stage=HarnessStage.RUNNING)
    assert multi.domain is FailureDomain.AGENT
    assert multi.stage is HarnessStage.RUNNING
    assert multi.details == {"blocked_hosts": many}
    assert "and 7 more" in multi.message
    assert "re-run" in multi.message
    assert len(multi.message) <= 2000
    assert_platform_reads(multi.model_dump(mode="json"))


def test_egress_blocked_policy_is_agent_config_and_rejects_without_repair() -> None:
    policy = diagnostic_policy(EGRESS_BLOCKED)
    assert policy.domain is FailureDomain.AGENT
    assert policy.owner is RepairOwner.SOURCE
    assert policy.retryable is False

    diagnostic = egress_blocked_diagnostic(["html.duckduckgo.com"])
    decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="candidate-1",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=(diagnostic,),
        )
    )
    assert decision.action is RepairAction.REJECT
    assert _domain_for(EGRESS_BLOCKED) is FailureDomain.AGENT
    assert _is_retryable(EGRESS_BLOCKED) is False
    assert failure_domain_for_code(EGRESS_BLOCKED) is FailureDomain.AGENT


# --- EgressProxy in-memory recording & _prepare_runtime_work allowlist forwarding -----------


def test_egress_proxy_records_blocked_hosts_in_memory_without_postgres() -> None:
    from urllib import error, request

    proxy = EgressProxy(["api.openai.com"], log=None)
    try:
        opener = request.build_opener(request.ProxyHandler({"http": proxy.url}))
        with pytest.raises(error.HTTPError) as raised:
            opener.open("http://html.duckduckgo.com/html/", timeout=5)
        assert raised.value.code == 403
        assert proxy.blocked_hosts() == ("html.duckduckgo.com",)
        proxy.clear_blocked()
        assert proxy.blocked_hosts() == ()
    finally:
        proxy.close()


def test_prepare_runtime_work_forwards_egress_allowed_hosts(tmp_path: Path) -> None:
    secrets = tmp_path / "secrets.json"
    secrets.write_text("{}", encoding="utf-8")

    controlled_work = tmp_path / "controlled"
    controlled_work.mkdir()
    controlled_job = SimpleNamespace(
        job_id="job-1",
        runtime=SimpleNamespace(cpu_units=2, memory_mb=1024),
        metadata={"egress_allowed_hosts": ["pypi.org", "dev.gateway.futureagi.com"]},
    )
    _prepare_runtime_work(controlled_job, controlled_work, secrets, local_runtime=False)
    assert _read_egress_allowed_hosts(controlled_work) == (
        "pypi.org",
        "dev.gateway.futureagi.com",
    )

    uncontrolled_work = tmp_path / "uncontrolled"
    uncontrolled_work.mkdir()
    uncontrolled_job = SimpleNamespace(
        job_id="job-2",
        runtime=SimpleNamespace(cpu_units=2, memory_mb=1024),
        metadata={},
    )
    _prepare_runtime_work(uncontrolled_job, uncontrolled_work, secrets, local_runtime=False)
    assert _read_egress_allowed_hosts(uncontrolled_work) is None


# --- Chat readiness & validation integration ------------------------------------------------


def _workflow_contract() -> AgentContract:
    return AgentContract(
        tools=[ToolSpec(name="web_search")],
        tool_entrypoints=[
            ToolEntry(
                tool="web_search",
                mode="import",
                module="agent.tools",
                callable="web_search",
            )
        ],
        runtime=Runtime(
            language="python",
            command=["python", "app.py"],
            interface=RuntimeInterface(kind="http", path="/chat", port=8080),
        ),
    )


def _setup_bundle(tmp_path: Path, contract: AgentContract) -> tuple[Path, Path, Path, SimpleNamespace]:
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    bundle = tmp_path / "bundle"
    (bundle / "scenarios" / "search_recipe").mkdir(parents=True, exist_ok=True)
    (bundle / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")
    (bundle / "scenarios" / "search_recipe" / "scenario.json").write_text(
        json.dumps(
            {
                "name": "search_recipe",
                "scenario_key": "search_recipe",
                "instruction": "Find a pasta recipe",
                "persona": {"initial_message": "Find me a pasta recipe"},
                "solution": [{"tool": "web_search"}],
            }
        ),
        encoding="utf-8",
    )
    authoring = tmp_path / "authoring"
    authoring.mkdir(exist_ok=True)
    scenario = SimpleNamespace(
        scenario_key="search_recipe",
        scenario_id="sc-1",
        requires_tool_evidence=True,
    )
    return source, bundle, authoring, scenario


def test_probe_chat_workflow_surfaces_egress_blocked_on_proxy_confirmed_tls_eof_from_tool(
    tmp_path: Path, monkeypatch
) -> None:
    source, bundle, authoring, scenario = _setup_bundle(tmp_path, _workflow_contract())
    proxy = EgressProxy(list(_BASE_ALLOWLIST), log=None)

    async def fake_conversation(_target, *_args, **_kwargs):
        proxy.refuse("html.duckduckgo.com", "CONNECT")
        return Transcript(
            exchanges=[
                Exchange("customer", "Find me a pasta recipe"),
                Exchange("agent", "I could not search the web."),
            ],
            calls=[
                Call(
                    name="web_search",
                    arguments={"query": "pasta"},
                    ok=False,
                    error=(
                        'ddgs.exceptions.DDGSException: RequestError("error sending request '
                        'for url (https://html.duckduckgo.com/html/): tls handshake eof")'
                    ),
                )
            ],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_conversation)
    job = SimpleNamespace(
        job_id="job-1",
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        require_tool_workflow=True,
        agent=SimpleNamespace(config={}),
    )
    runtime = SimpleNamespace(
        world_index=0,
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:8080", protocol="http")},
        metadata={"observation_mode": "native"},
        _local_auth_values={},
        _egress_proxy=proxy,
    )

    try:
        with pytest.raises(RuntimeValidationError) as raised:
            asyncio.run(
                probe_chat_workflow(
                    job=job,
                    source=source,
                    bundle=bundle,
                    authoring=authoring,
                    work_directory=tmp_path,
                    runtime=runtime,
                    scenario=scenario,
                    candidate_hash="cand-1",
                    bundle_digest="sha256:" + "a" * 64,
                    secret_values={},
                    redaction_values={},
                )
            )
    finally:
        proxy.close()

    error = raised.value
    assert error.cause is FailureCause.EGRESS_BLOCKED
    assert error.diagnostics[0].code == EGRESS_BLOCKED
    assert error.diagnostics[0].domain is FailureDomain.AGENT
    assert error.failure is not None
    assert error.failure.code == EGRESS_BLOCKED
    assert error.failure.domain is FailureDomain.AGENT
    assert error.failure.stage is HarnessStage.VALIDATING_ENVIRONMENT
    assert error.failure.details == {"blocked_hosts": ["html.duckduckgo.com"]}
    assert error.failure.message == egress_blocked_message(
        ["html.duckduckgo.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
    )
    assert_platform_reads(error.failure.model_dump(mode="json"))


def test_probe_chat_workflow_keeps_original_failure_with_note_on_text_only_scan(
    tmp_path: Path, monkeypatch
) -> None:
    source, bundle, authoring, scenario = _setup_bundle(tmp_path, _workflow_contract())

    async def fake_conversation(_target, *_args, **_kwargs):
        return Transcript(
            exchanges=[
                Exchange("customer", "Find me a pasta recipe"),
                Exchange("agent", "I could not search the web."),
            ],
            calls=[
                Call(
                    name="web_search",
                    arguments={"query": "pasta"},
                    ok=False,
                    error=(
                        'ddgs.exceptions.DDGSException: RequestError("error sending request '
                        'for url (https://html.duckduckgo.com/html/): tls handshake eof")'
                    ),
                )
            ],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_conversation)
    job = SimpleNamespace(
        job_id="job-1",
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        require_tool_workflow=True,
        agent=SimpleNamespace(config={}),
    )
    runtime = SimpleNamespace(
        world_index=0,
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:8080", protocol="http")},
        metadata={"observation_mode": "native"},
        _local_auth_values={},
    )

    with pytest.raises(RuntimeValidationError) as raised:
        asyncio.run(
            probe_chat_workflow(
                job=job,
                source=source,
                bundle=bundle,
                authoring=authoring,
                work_directory=tmp_path,
                runtime=runtime,
                scenario=scenario,
                candidate_hash="cand-1",
                bundle_digest="sha256:" + "a" * 64,
                secret_values={},
                redaction_values={},
            )
        )

    error = raised.value
    assert error.failure is None
    assert error.cause is None
    assert error.diagnostics[0].code == "chat_tool_evidence_unverified"
    assert error.blocked_egress_notes == ("html.duckduckgo.com",)
    expected_note = egress_blocked_note(
        ["html.duckduckgo.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
    )
    assert error.diagnostics[0].redacted_message.split("\n<untrusted_transcript>\n")[0].endswith(
        expected_note
    )
    decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="cand-1",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=error.diagnostics,
        )
    )
    assert decision.action is RepairAction.PATCH_ENVIRONMENT


def test_probe_chat_workflow_surfaces_egress_blocked_from_proxy_when_agent_hides_url(
    tmp_path: Path, monkeypatch
) -> None:
    source, bundle, authoring, scenario = _setup_bundle(tmp_path, _workflow_contract())
    proxy = EgressProxy(list(_BASE_ALLOWLIST), log=None)

    async def fake_conversation(_target, *_args, **_kwargs):
        proxy.refuse("html.duckduckgo.com", "CONNECT")
        return Transcript(
            exchanges=[
                Exchange("customer", "Find me a pasta recipe"),
                Exchange("agent", "Sorry, something went wrong."),
            ],
            calls=[
                Call(
                    name="web_search",
                    arguments={"query": "pasta"},
                    ok=False,
                    error="RequestError('tls handshake eof')",
                )
            ],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_conversation)
    job = SimpleNamespace(
        job_id="job-1",
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        require_tool_workflow=True,
        agent=SimpleNamespace(config={}),
    )
    runtime = SimpleNamespace(
        world_index=0,
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:8080", protocol="http")},
        metadata={"observation_mode": "native"},
        _local_auth_values={},
        _egress_proxy=proxy,
    )
    try:
        with pytest.raises(RuntimeValidationError) as raised:
            asyncio.run(
                probe_chat_workflow(
                    job=job,
                    source=source,
                    bundle=bundle,
                    authoring=authoring,
                    work_directory=tmp_path,
                    runtime=runtime,
                    scenario=scenario,
                    candidate_hash="cand-1",
                    bundle_digest="sha256:" + "a" * 64,
                    secret_values={},
                    redaction_values={},
                )
            )
    finally:
        proxy.close()

    assert raised.value.cause is FailureCause.EGRESS_BLOCKED
    assert raised.value.failure is not None
    assert raised.value.failure.code == EGRESS_BLOCKED
    assert raised.value.failure.details == {"blocked_hosts": ["html.duckduckgo.com"]}


def test_probe_chat_workflow_keeps_unrelated_failure_when_background_host_refused(
    tmp_path: Path, monkeypatch
) -> None:
    source, bundle, authoring, scenario = _setup_bundle(tmp_path, _workflow_contract())
    proxy = EgressProxy(list(_BASE_ALLOWLIST), log=None)

    async def fake_conversation(_target, *_args, **_kwargs):
        proxy.refuse("telemetry.example.com", "CONNECT")
        return Transcript(
            exchanges=[
                Exchange("customer", "Find me a pasta recipe"),
                Exchange("agent", "Configuration error."),
            ],
            calls=[
                Call(
                    name="web_search",
                    arguments={"query": "pasta"},
                    ok=False,
                    error="KeyError: 'SEARCH_API_KEY'",
                )
            ],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_conversation)
    job = SimpleNamespace(
        job_id="job-1",
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        require_tool_workflow=True,
        agent=SimpleNamespace(config={}),
    )
    runtime = SimpleNamespace(
        world_index=0,
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:8080", protocol="http")},
        metadata={"observation_mode": "native"},
        _local_auth_values={},
        _egress_proxy=proxy,
    )
    try:
        with pytest.raises(RuntimeValidationError) as raised:
            asyncio.run(
                probe_chat_workflow(
                    job=job,
                    source=source,
                    bundle=bundle,
                    authoring=authoring,
                    work_directory=tmp_path,
                    runtime=runtime,
                    scenario=scenario,
                    candidate_hash="cand-1",
                    bundle_digest="sha256:" + "a" * 64,
                    secret_values={},
                    redaction_values={},
                )
            )
    finally:
        proxy.close()

    error = raised.value
    assert error.failure is None
    assert error.cause is None
    assert error.diagnostics[0].code == "chat_tool_evidence_unverified"
    assert error.blocked_egress_notes == ("telemetry.example.com",)
    expected_note = egress_blocked_note(
        ["telemetry.example.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
    )
    assert error.diagnostics[0].redacted_message.split("\n<untrusted_transcript>\n")[0].endswith(
        expected_note
    )
    decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="cand-1",
            phase=RepairPhase.ENVIRONMENT,
            diagnostics=error.diagnostics,
        )
    )
    assert decision.action is RepairAction.PATCH_ENVIRONMENT


@pytest.mark.parametrize(
    "tool_error",
    [
        # Allowed host failing with TLS EOF keeps the existing diagnostic.
        'RequestError("error sending request for url (https://dev.gateway.futureagi.com/v1/chat): tls handshake eof")',
        # No host info keeps the existing diagnostic.
        "ddgs.exceptions.DDGSException: RequestError('tls handshake eof')",
    ],
)
def test_probe_chat_workflow_keeps_old_behavior_for_allowed_or_hostless_failures(
    tmp_path: Path, monkeypatch, tool_error: str
) -> None:
    source, bundle, authoring, scenario = _setup_bundle(tmp_path, _workflow_contract())

    async def fake_conversation(_target, *_args, **_kwargs):
        return Transcript(
            exchanges=[
                Exchange("customer", "Find me a pasta recipe"),
                Exchange("agent", "Error occurred."),
            ],
            calls=[Call(name="web_search", arguments={"query": "pasta"}, ok=False, error=tool_error)],
            ended="finished",
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", fake_conversation)
    job = SimpleNamespace(
        job_id="job-1",
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        require_tool_workflow=True,
        agent=SimpleNamespace(config={}),
    )
    runtime = SimpleNamespace(
        world_index=0,
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:8080", protocol="http")},
        metadata={"observation_mode": "native"},
        _local_auth_values={},
    )

    with pytest.raises(RuntimeValidationError) as raised:
        asyncio.run(
            probe_chat_workflow(
                job=job,
                source=source,
                bundle=bundle,
                authoring=authoring,
                work_directory=tmp_path,
                runtime=runtime,
                scenario=scenario,
                candidate_hash="cand-1",
                bundle_digest="sha256:" + "a" * 64,
                secret_values={},
                redaction_values={},
            )
        )

    assert raised.value.diagnostics[0].code == "chat_tool_evidence_unverified"
    assert raised.value.failure is None
    assert raised.value.cause is None


def test_probe_chat_ingress_surfaces_egress_blocked_from_proxy_and_notes_text_only(
    tmp_path: Path, monkeypatch
) -> None:
    proxy = EgressProxy(list(_BASE_ALLOWLIST), log=None)
    proxy.refuse("stale.example.com", "CONNECT")

    class FakeWrapper:
        def __init__(self, *, trigger_proxy: bool, response_excerpt: str) -> None:
            self._trigger_proxy = trigger_proxy
            self._response_excerpt = response_excerpt

        async def call(self, _agent_input):
            if self._trigger_proxy:
                proxy.refuse("html.duckduckgo.com", "CONNECT")
            return SimpleNamespace(
                content="",
                tool_calls=[],
                metadata={
                    "external_agent": {
                        "success": False,
                        "status_code": 500,
                        "failure_stage": "http",
                        "error": "HTTP 500",
                        "response_excerpt": self._response_excerpt,
                    }
                },
            )

    job = SimpleNamespace(metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)})
    runtime = SimpleNamespace(endpoints={}, _egress_proxy=proxy)
    tls_excerpt = (
        'DDGSException: RequestError("error sending request for url '
        '(https://html.duckduckgo.com/html/): tls handshake eof")'
    )

    try:
        # Proxy refuses during the probe + TLS EOF -> confirmed egress_blocked, and stale host cleared.
        monkeypatch.setattr(
            "fi.alk.harness.chat_readiness.create_chat_wrapper",
            lambda *_args, **_kwargs: FakeWrapper(
                trigger_proxy=True, response_excerpt=tls_excerpt
            ),
        )
        with pytest.raises(RuntimeValidationError) as confirmed:
            asyncio.run(
                probe_chat_ingress(
                    interface=RuntimeInterface(kind="http", path="/chat", port=8080),
                    endpoint="http://127.0.0.1:8080",
                    authoring=tmp_path,
                    candidate_hash="cand-1",
                    bundle_digest="sha256:" + "a" * 64,
                    secret_values={},
                    redaction_values={},
                    job=job,
                    runtime=runtime,
                )
            )
        assert confirmed.value.cause is FailureCause.EGRESS_BLOCKED
        assert confirmed.value.failure is not None
        assert confirmed.value.failure.code == EGRESS_BLOCKED
        assert confirmed.value.failure.details == {"blocked_hosts": ["html.duckduckgo.com"]}

        # Earlier probe's blocked host is cleared at the start of the next probe;
        # a text-only match keeps the original failure and attaches the host as a note.
        monkeypatch.setattr(
            "fi.alk.harness.chat_readiness.create_chat_wrapper",
            lambda *_args, **_kwargs: FakeWrapper(
                trigger_proxy=False, response_excerpt=tls_excerpt
            ),
        )
        with pytest.raises(RuntimeValidationError) as text_only:
            asyncio.run(
                probe_chat_ingress(
                    interface=RuntimeInterface(kind="http", path="/chat", port=8080),
                    endpoint="http://127.0.0.1:8080",
                    authoring=tmp_path,
                    candidate_hash="cand-1",
                    bundle_digest="sha256:" + "a" * 64,
                    secret_values={},
                    redaction_values={},
                    job=job,
                    runtime=runtime,
                )
            )
        assert text_only.value.failure is None
        assert text_only.value.cause is None
        assert text_only.value.diagnostics[0].code == "chat_ingress_failed"
        assert text_only.value.blocked_egress_notes == ("html.duckduckgo.com",)
        expected_note = egress_blocked_note(
            ["html.duckduckgo.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
        )
        assert text_only.value.diagnostics[0].redacted_message.endswith(
            "\n" + expected_note
        )
        decision = RepairController().decide(
            CandidateObservation(
                candidate_hash="cand-1",
                phase=RepairPhase.ENVIRONMENT,
                diagnostics=text_only.value.diagnostics,
            )
        )
        assert decision.action is RepairAction.PATCH_ENVIRONMENT
    finally:
        proxy.close()


def test_hosted_authoring_entrypoint_writes_failure_file_and_cause_on_egress_blocked(
    tmp_path: Path, monkeypatch
) -> None:
    output = tmp_path / "authoring"
    cause_path = tmp_path / "failure-cause.json"
    monkeypatch.setattr(hosted_authoring_entrypoint, "_load_values", lambda _path: {})
    monkeypatch.setattr(hosted_authoring_entrypoint, "_ADC_PATH", tmp_path / "adc.json")
    monkeypatch.setattr(hosted_authoring_entrypoint, "_FAILURE_CAUSE_PATH", cause_path)

    failure = egress_blocked_failure(
        ["html.duckduckgo.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
    )
    diagnostic = egress_blocked_diagnostic(["html.duckduckgo.com"])

    def failing_authoring(_argv, *, validate_runtime):
        assert validate_runtime is True
        raise RuntimeValidationError(
            "environment",
            failure.message,
            diagnostics=(diagnostic,),
            cause=FailureCause.EGRESS_BLOCKED,
            failure=failure,
        )

    monkeypatch.setattr(hosted_authoring_entrypoint, "authoring_main", failing_authoring)

    exit_code = hosted_authoring_entrypoint.main(
        ["job.json", "--source", str(tmp_path), "--output", str(output)]
    )

    assert exit_code == 78
    assert json.loads(cause_path.read_text(encoding="utf-8")) == {"cause": "egress_blocked"}
    written = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert_platform_reads(written)
    assert written["code"] == EGRESS_BLOCKED
    assert written["domain"] == FailureDomain.AGENT.value
    assert written["stage"] == HarnessStage.VALIDATING_ENVIRONMENT.value
    assert written["retryable"] is False
    assert written["details"] == {"blocked_hosts": ["html.duckduckgo.com"]}
    assert written["message"] == failure.message


def test_executor_and_failure_record_preserve_egress_blocked_failure(tmp_path: Path) -> None:
    failure = egress_blocked_failure(
        ["html.duckduckgo.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
    )
    exc = RuntimeValidationError(
        "environment",
        failure.message,
        diagnostics=(egress_blocked_diagnostic(["html.duckduckgo.com"]),),
        cause=FailureCause.EGRESS_BLOCKED,
        failure=failure,
    )

    assert _runtime_validation_failure(exc) == failure

    record_path = tmp_path / "work-failure.json"
    recorded = failure_record.record("environment", exc, record_path)
    assert recorded is not None
    assert recorded["domain"] == "agent"
    assert recorded["code"] == EGRESS_BLOCKED
    assert recorded["stage"] == HarnessStage.VALIDATING_ENVIRONMENT.value
    assert recorded["message"] == failure.message


def test_validate_once_confirms_proxy_blocked_host_and_notes_text_only_and_unrelated_failures(
    tmp_path: Path, monkeypatch
) -> None:
    def _run_validate_once_case(
        case_dir: Path,
        *,
        proxy_hosts: tuple[str, ...],
        log_text: str,
        provision_detail: str = "agent exited 1",
    ) -> tuple[RuntimeValidationError, int]:
        source = case_dir / "source"
        source.mkdir()
        authoring = case_dir / "authoring"
        authoring.mkdir()
        secrets = case_dir / "secrets.json"
        secrets.write_text("{}", encoding="utf-8")
        (authoring / "contract.json").write_text(
            _workflow_contract().model_dump_json(), encoding="utf-8"
        )
        process_logs = authoring / "generic-harness" / "process-logs"
        cleared_calls = 0

        class FakeProvider:
            def __init__(self) -> None:
                self._blocked: tuple[str, ...] = ("stale.example.com",)

            def clear_blocked_egress_hosts(self, world_index=None) -> None:
                nonlocal cleared_calls
                del world_index
                cleared_calls += 1
                self._blocked = ()

            async def provision(self, *_args, **_kwargs):
                self._blocked = proxy_hosts
                raise ProcessRuntimeError(
                    "spawn", "spawn_failed", provision_detail, process="agent"
                )

            async def close(self, *, work_directory):
                del work_directory
                process_logs.mkdir(parents=True, exist_ok=True)
                (
                    process_logs
                    / "worlds-w0-agent-0123456789abcdef0123456789abcdef.log"
                ).write_text(log_text, encoding="utf-8")

            def blocked_egress_hosts(self):
                return self._blocked

        monkeypatch.setattr(
            "fi.alk.harness.bundle_author_v2.author_bundle_v2",
            lambda **_kwargs: SimpleNamespace(
                digest="sha256:" + "a" * 64,
                runtime=SimpleNamespace(
                    kind=None, control_service="agent", evidence_seam=None
                ),
            ),
        )
        monkeypatch.setattr(
            "fi.alk.harness.process_preflight.preflight_bundle", lambda *_a, **_k: None
        )
        monkeypatch.setattr(
            validation, "_runtime_provider", lambda *_a, **_k: FakeProvider()
        )
        monkeypatch.setattr(
            "fi.alk.harness.hosted_compose_bootstrap.initialize_hosted_compose",
            lambda *_a: None,
        )
        monkeypatch.setattr(
            "fi.alk.harness.pre_run.refresh_stale", lambda *_a: asyncio.sleep(0)
        )

        job = SimpleNamespace(
            job_id="job-1",
            seed=1,
            scenario_count=1,
            require_tool_workflow=False,
            agent=SimpleNamespace(connector="auto", mode=None, secret_refs={}),
            source=SimpleNamespace(kind=None),
            runtime=SimpleNamespace(cpu_units=1, memory_mb=512),
            metadata={
                "generic_harness_v1": True,
                "egress_allowed_hosts": list(_BASE_ALLOWLIST),
            },
        )
        with pytest.raises(RuntimeValidationError) as raised:
            asyncio.run(
                validation.validate_once(
                    job,
                    source,
                    authoring,
                    secrets_path=secrets,
                    local_runtime=True,
                    readiness_only=True,
                )
            )
        return raised.value, cleared_calls

    tls_log = (
        'ddgs.exceptions.DDGSException: RequestError("error sending request for url '
        '(https://html.duckduckgo.com/html/): tls handshake eof")\n'
    )

    # 1. Proxy refused the host AND retained logs show TLS EOF -> confirmed egress_blocked.
    confirmed_dir = tmp_path / "confirmed"
    confirmed_dir.mkdir()
    confirmed, cleared = _run_validate_once_case(
        confirmed_dir,
        proxy_hosts=("html.duckduckgo.com",),
        log_text=tls_log,
    )
    assert cleared == 1
    assert confirmed.cause is FailureCause.EGRESS_BLOCKED
    assert confirmed.failure is not None
    assert confirmed.failure.code == EGRESS_BLOCKED
    assert confirmed.failure.domain is FailureDomain.AGENT
    assert confirmed.failure.details == {"blocked_hosts": ["html.duckduckgo.com"]}

    # 2. Text scan only (no proxy refusal) -> original runtime failure survives with a note.
    text_only_dir = tmp_path / "text_only"
    text_only_dir.mkdir()
    text_only, cleared = _run_validate_once_case(
        text_only_dir,
        proxy_hosts=(),
        log_text=tls_log,
    )
    assert cleared == 1
    assert text_only.phase == "runtime"
    assert text_only.cause is None
    assert text_only.failure is None
    assert text_only.blocked_egress_notes == ("html.duckduckgo.com",)
    assert str(text_only).endswith(
        "\n"
        + egress_blocked_note(
            ["html.duckduckgo.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
        )
    )
    text_only_diag = _fallback_diagnostic(text_only)
    assert text_only_diag.code == "generated_runtime_plan_invalid"
    text_only_decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="cand-1",
            phase=RepairPhase.RUNTIME,
            diagnostics=(text_only_diag,),
        )
    )
    assert text_only_decision.action is RepairAction.PATCH_ENVIRONMENT

    # 3. Background refused host + unrelated failure (missing env var) -> original failure survives
    #    with unchanged phase, fallback diagnostic, and repair path; blocked host is only a note.
    unrelated_dir = tmp_path / "unrelated"
    unrelated_dir.mkdir()
    unrelated, cleared = _run_validate_once_case(
        unrelated_dir,
        proxy_hosts=("telemetry.example.com",),
        log_text="KeyError: 'REQUIRED_FEATURE_FLAG'\n",
        provision_detail="agent exited 1: missing env var REQUIRED_FEATURE_FLAG",
    )
    assert cleared == 1
    assert unrelated.phase == "runtime"
    assert unrelated.cause is None
    assert unrelated.failure is None
    assert unrelated.blocked_egress_notes == ("telemetry.example.com",)
    assert str(unrelated).endswith(
        "\n"
        + egress_blocked_note(
            ["telemetry.example.com"], stage=HarnessStage.VALIDATING_ENVIRONMENT
        )
    )
    unrelated_diag = _fallback_diagnostic(unrelated)
    assert unrelated_diag.code == "generated_runtime_plan_invalid"
    unrelated_decision = RepairController().decide(
        CandidateObservation(
            candidate_hash="cand-1",
            phase=RepairPhase.RUNTIME,
            diagnostics=(unrelated_diag,),
        )
    )
    assert unrelated_decision.action is RepairAction.PATCH_ENVIRONMENT


# --- Hosted runs: chat/voice call runners, scheduler receipt, and entrypoint provisioning ---


def test_hosted_chat_call_runner_confirms_proxy_block_notes_text_only_and_preserves_unrelated_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from fi.alk.harness.call_runner import CallRunnerContext
    from fi.simulate.agent.wrappers.http import HTTPCallFailure

    source, bundle, _authoring, scenario = _setup_bundle(tmp_path, _workflow_contract())
    job = SimpleNamespace(
        job_id="job-1",
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        agent=SimpleNamespace(config={}),
    )

    class FakeUploader:
        async def upload_artifact(self, *_args, **_kwargs):
            return "art-1"

    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
        source_directory=source,
    )
    runner = chat_call_runner.HostedChatCallRunner(FakeUploader(), context)
    proxy = EgressProxy(list(_BASE_ALLOWLIST), log=None)
    proxy.refuse("stale.example.com", "CONNECT")
    runtime = SimpleNamespace(
        world_index=0,
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:8080", protocol="http")},
        metadata={"observation_mode": "native"},
        _local_auth_values={},
        _egress_proxy=proxy,
    )

    try:
        # 1. Proxy refuses during the trial + TLS EOF -> confirmed egress_blocked; stale host cleared.
        async def confirmed_conversation(*_args, **_kwargs):
            proxy.refuse("html.duckduckgo.com", "CONNECT")
            raise HTTPCallFailure(
                {
                    "success": False,
                    "status_code": 500,
                    "error": "HTTP 500",
                    "response_excerpt": (
                        'RequestError("error sending request for url '
                        '(https://html.duckduckgo.com/html/): tls handshake eof")'
                    ),
                }
            )

        monkeypatch.setattr(chat_call_runner, "_drive_conversation", confirmed_conversation)
        with pytest.raises(CallAborted) as confirmed:
            asyncio.run(runner.run(scenario, runtime))

        assert confirmed.value.code == EGRESS_BLOCKED
        assert confirmed.value.blocked_hosts == ("html.duckduckgo.com",)
        assert str(confirmed.value) == egress_blocked_message(
            ["html.duckduckgo.com"], stage=HarnessStage.RUNNING
        )

        # 2. Next trial clears proxy history: hostless TLS EOF does NOT blame html.duckduckgo.com.
        async def hostless_next_trial(*_args, **_kwargs):
            raise HTTPCallFailure(
                {
                    "success": False,
                    "status_code": 500,
                    "error": "HTTP 500",
                    "response_excerpt": "RequestError('tls handshake eof')",
                }
            )

        monkeypatch.setattr(chat_call_runner, "_drive_conversation", hostless_next_trial)
        with pytest.raises(CallAborted) as cleared_trial:
            asyncio.run(runner.run(scenario, runtime))

        assert cleared_trial.value.code == "target_agent_failed"
        assert cleared_trial.value.blocked_hosts == ()
        assert cleared_trial.value.blocked_egress_notes == ()

        # 3. Text-only match (no proxy refusal) -> keeps target_agent_failed with a note.
        async def text_only_conversation(*_args, **_kwargs):
            raise HTTPCallFailure(
                {
                    "success": False,
                    "status_code": 500,
                    "error": "HTTP 500",
                    "response_excerpt": (
                        'RequestError("error sending request for url '
                        '(https://html.duckduckgo.com/html/): tls handshake eof")'
                    ),
                }
            )

        monkeypatch.setattr(chat_call_runner, "_drive_conversation", text_only_conversation)
        with pytest.raises(CallAborted) as text_only:
            asyncio.run(runner.run(scenario, runtime))

        assert text_only.value.code == "target_agent_failed"
        assert text_only.value.blocked_hosts == ()
        assert text_only.value.blocked_egress_notes == ("html.duckduckgo.com",)
        assert str(text_only.value).endswith(
            "\n"
            + egress_blocked_note(["html.duckduckgo.com"], stage=HarnessStage.RUNNING)
        )

        # 4. Background refused host + unrelated retryable 503 failure -> preserves call_failed
        #    (retryable) with the blocked host only as a note.
        async def background_refusal_unrelated_503(*_args, **_kwargs):
            proxy.refuse("telemetry.example.com", "CONNECT")
            raise HTTPCallFailure(
                {
                    "success": False,
                    "status_code": 503,
                    "error": "HTTP 503",
                    "response_excerpt": "service temporarily overloaded",
                }
            )

        monkeypatch.setattr(
            chat_call_runner, "_drive_conversation", background_refusal_unrelated_503
        )
        with pytest.raises(CallAborted) as unrelated:
            asyncio.run(runner.run(scenario, runtime))

        assert unrelated.value.code == "call_failed"
        assert _is_retryable(unrelated.value.code) is True
        assert unrelated.value.blocked_hosts == ()
        assert unrelated.value.blocked_egress_notes == ("telemetry.example.com",)
        assert str(unrelated.value).endswith(
            "\n"
            + egress_blocked_note(["telemetry.example.com"], stage=HarnessStage.RUNNING)
        )
    finally:
        proxy.close()


@pytest.mark.parametrize(
    "excerpt",
    [
        'RequestError("error sending request for url (https://dev.gateway.futureagi.com/v1/chat): tls handshake eof")',
        "RequestError('tls handshake eof')",
    ],
)
def test_hosted_chat_call_runner_keeps_target_agent_failed_for_allowed_or_hostless_errors(
    tmp_path: Path, monkeypatch, excerpt: str
) -> None:
    from fi.alk.harness.call_runner import CallRunnerContext
    from fi.simulate.agent.wrappers.http import HTTPCallFailure

    source, bundle, _authoring, scenario = _setup_bundle(tmp_path, _workflow_contract())
    job = SimpleNamespace(
        job_id="job-1",
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        agent=SimpleNamespace(config={}),
    )

    class FakeUploader:
        async def upload_artifact(self, *_args, **_kwargs):
            return "art-1"

    async def aborted_conversation(*_args, **_kwargs):
        raise HTTPCallFailure(
            {
                "success": False,
                "status_code": 500,
                "error": "HTTP 500",
                "response_excerpt": excerpt,
            }
        )

    monkeypatch.setattr(chat_call_runner, "_drive_conversation", aborted_conversation)
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
        source_directory=source,
    )
    runner = chat_call_runner.HostedChatCallRunner(FakeUploader(), context)
    runtime = SimpleNamespace(
        world_index=0,
        endpoints={"target_http": SimpleNamespace(address="http://127.0.0.1:8080", protocol="http")},
        metadata={"observation_mode": "native"},
        _local_auth_values={},
    )

    with pytest.raises(CallAborted) as raised:
        asyncio.run(runner.run(scenario, runtime))

    assert raised.value.code == "target_agent_failed"
    assert raised.value.blocked_hosts == ()


def test_hosted_chat_call_runner_unmeasured_trial_confirms_proxy_and_notes_unconfirmed(
    tmp_path: Path, monkeypatch
) -> None:
    from fi.alk.harness.call_runner import CallRunnerContext

    source, bundle, _authoring, scenario = _setup_bundle(tmp_path, _workflow_contract())
    job = SimpleNamespace(
        job_id="job-1",
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        agent=SimpleNamespace(config={}),
    )

    class FakeUploader:
        async def upload_artifact(self, *_args, **_kwargs):
            return "art-1"

    monkeypatch.setattr(
        chat_call_runner,
        "chat_door",
        lambda *_a, **_k: SimpleNamespace(log=MemoryLog()),
    )
    context = CallRunnerContext(
        job=job,
        bundle_dir=bundle,
        work_directory=tmp_path,
        evidence_seam=None,
        target_provider_secret_values={},
        attempt_number=1,
        source_directory=source,
    )
    runner = chat_call_runner.HostedChatCallRunner(FakeUploader(), context)
    proxy = EgressProxy(list(_BASE_ALLOWLIST), log=None)
    runtime = SimpleNamespace(
        world_index=0,
        endpoints={
            "target_http": SimpleNamespace(address="http://127.0.0.1:8080", protocol="http"),
            "world_door": SimpleNamespace(address="http://127.0.0.1:9999", protocol="http"),
        },
        metadata={"observation_mode": "native"},
        _local_auth_values={},
        _egress_proxy=proxy,
    )

    try:
        # 1. Proxy refuses during trial + tool TLS EOF -> confirmed egress_blocked.
        async def confirmed_unmeasured(*_args, **_kwargs):
            proxy.refuse("html.duckduckgo.com", "CONNECT")
            return Transcript(
                exchanges=[
                    Exchange("customer", "Find a pasta recipe"),
                    Exchange("agent", "I could not complete the search."),
                ],
                calls=[
                    Call(
                        name="web_search",
                        arguments={"query": "pasta"},
                        ok=False,
                        error=(
                            'ddgs.exceptions.DDGSException: RequestError("error sending request '
                            'for url (https://html.duckduckgo.com/html/): tls handshake eof")'
                        ),
                    )
                ],
                ended="finished",
            )

        monkeypatch.setattr(chat_call_runner, "_drive_conversation", confirmed_unmeasured)
        with pytest.raises(CallAborted) as raised:
            asyncio.run(runner.run(scenario, runtime))

        assert raised.value.code == EGRESS_BLOCKED
        assert raised.value.blocked_hosts == ("html.duckduckgo.com",)
        assert str(raised.value) == egress_blocked_message(
            ["html.duckduckgo.com"], stage=HarnessStage.RUNNING
        )

        # 2. Text-only match on unmeasured trial (no proxy refusal) -> outcome survives with note.
        async def text_only_unmeasured(*_args, **_kwargs):
            return Transcript(
                exchanges=[
                    Exchange("customer", "Find a pasta recipe"),
                    Exchange("agent", "I could not complete the search."),
                ],
                calls=[
                    Call(
                        name="web_search",
                        arguments={"query": "pasta"},
                        ok=False,
                        error=(
                            'ddgs.exceptions.DDGSException: RequestError("error sending request '
                            'for url (https://html.duckduckgo.com/html/): tls handshake eof")'
                        ),
                    )
                ],
                ended="finished",
            )

        monkeypatch.setattr(chat_call_runner, "_drive_conversation", text_only_unmeasured)
        text_only_outcome = asyncio.run(runner.run(scenario, runtime))
        assert (
            "1 of the agent's calls ran without the world's door recording them"
            in text_only_outcome.missing_evidence["tool_calls"]
        )
        assert text_only_outcome.blocked_egress_notes == ("html.duckduckgo.com",)

        # 3. Background refused host + unrelated unmeasured trial -> outcome survives with note.
        async def background_refusal_unmeasured(*_args, **_kwargs):
            proxy.refuse("telemetry.example.com", "CONNECT")
            return Transcript(
                exchanges=[
                    Exchange("customer", "Find a pasta recipe"),
                    Exchange("agent", "Configuration missing."),
                ],
                calls=[
                    Call(
                        name="web_search",
                        arguments={"query": "pasta"},
                        ok=False,
                        error="KeyError: 'SEARCH_API_KEY'",
                    )
                ],
                ended="finished",
            )

        monkeypatch.setattr(
            chat_call_runner, "_drive_conversation", background_refusal_unmeasured
        )
        background_outcome = asyncio.run(runner.run(scenario, runtime))
        assert (
            "1 of the agent's calls ran without the world's door recording them"
            in background_outcome.missing_evidence["tool_calls"]
        )
        assert background_outcome.blocked_egress_notes == ("telemetry.example.com",)
    finally:
        proxy.close()


def test_voice_call_runner_preserves_unrelated_failure_and_clears_blocked_between_trials(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timedelta, timezone

    from fi.alk.harness.bundle_v2 import EvidenceSeam
    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.process_runtime import EnvironmentRuntime, RuntimeState
    from fi.simulate.artifacts import ArtifactManifest
    from fi.simulate.runtime.failures import FailureStage, SimulationFailure
    from fi.simulate.runtime.report import SimulationReport, SimulationTestCaseResult
    from fi.simulate.runtime.run import RunStatus
    from fi.simulate.runtime.run import TestCaseStatus as CaseStatus
    from fi.simulate.simulation.models import Persona as SimPersona
    from fi.simulate.simulation.models import TestCaseResult as SimTestCaseResult

    bundle_dir = tmp_path / "bundle"
    scenario_dir = bundle_dir / "scenarios" / "search_recipe"
    scenario_dir.mkdir(parents=True)
    (scenario_dir / "scenario.json").write_text(
        json.dumps(
            {
                "scenario_key": "search_recipe",
                "scenario_id": "sc-1",
                "sub_goals": [],
                "instruction": "Find a pasta recipe.",
                "persona": None,
                "fixture": {},
                "tests": "",
            }
        ),
        encoding="utf-8",
    )
    job = HarnessJob(
        job_id="job-1",
        run_id="run-1",
        execution="hosted",
        source={
            "kind": "github",
            "visibility": "public",
            "repository": "acme/agent",
            "commit_sha": "a" * 40,
        },
        runtime={"isolation": "dedicated_vm"},
        agent={
            "connector": "livekit",
            "config": {call_runner.LIVEKIT_URL_CONFIG_KEY: "wss://example.livekit.cloud"},
        },
        metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
    )
    context = call_runner.CallRunnerContext(
        job=job,
        bundle_dir=bundle_dir,
        work_directory=tmp_path / "work",
        evidence_seam=EvidenceSeam.HTTP_TOOL,
        target_provider_secret_values={
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
            "DEEPGRAM_API_KEY": "dg-key",
            "GEMINI_API_KEY": "gm-key",
        },
        attempt_number=1,
        simulator_provider_secret_values={
            "SIMULATOR_LIVEKIT_URL": "wss://platform-livekit.example",
            "SIMULATOR_LIVEKIT_API_KEY": "platform-livekit-key",
            "SIMULATOR_LIVEKIT_API_SECRET": "platform-livekit-secret",
            "SIMULATOR_DEEPGRAM_API_KEY": "dg-key",
            "SIMULATOR_GEMINI_API_KEY": "gm-key",
        },
    )

    class FakeAdapter:
        async def upload_artifact(self, *_args, **_kwargs):
            return "art-1"

    def _failed_report(code: str, message: str) -> SimulationReport:
        now = datetime.now(timezone.utc)
        persona = SimPersona(persona={"name": "customer"}, situation="s", outcome="o")
        failure = SimulationFailure(
            stage=FailureStage.RUNNING,
            code=code,
            message=message,
        )
        return SimulationReport(
            run_id="sim-run-1",
            spec_hash="hash",
            status=RunStatus.FAILED,
            failure=failure,
            started_at=now,
            ended_at=now + timedelta(seconds=5),
            test_cases=[
                SimulationTestCaseResult(
                    test_case_id="tc-1",
                    status=CaseStatus.FAILED,
                    persona=persona,
                    result=SimTestCaseResult(
                        persona=persona,
                        transcript="user: hi",
                        messages=[{"role": "user", "content": "hi"}],
                        metadata={},
                    ),
                    failure=failure,
                    started_at=now,
                    ended_at=now + timedelta(seconds=5),
                )
            ],
            artifacts=ArtifactManifest(run_id="sim-run-1"),
        )

    scenario = SimpleNamespace(scenario_key="search_recipe", scenario_id="sc-1")
    proxy = EgressProxy(list(_BASE_ALLOWLIST), log=None)
    runtime = EnvironmentRuntime(
        runtime_id="rt-0",
        world_index=0,
        bundle_digest="sha256:" + "a" * 64,
        state=RuntimeState.READY,
        endpoints={},
        metadata={"livekit_agent_name": "agent-w0"},
    )
    runtime._egress_proxy = proxy

    try:
        # 1. Refused background host + unrelated failure -> original retryable call_failed survives
        #    with the blocked host only as a note.
        async def place_unrelated(_spec):
            proxy.refuse("telemetry.example.com", "CONNECT")
            return _failed_report("livekit_disconnect", "agent crashed: missing env var")

        runner = call_runner.CallRunnerImpl(
            FakeAdapter(), context, place_call=place_unrelated
        )
        with pytest.raises(CallAborted) as unrelated:
            asyncio.run(runner.run(scenario, runtime))

        assert unrelated.value.code == "call_failed"
        assert _is_retryable(unrelated.value.code) is True
        assert unrelated.value.blocked_hosts == ()
        assert unrelated.value.blocked_egress_notes == ("telemetry.example.com",)
        assert str(unrelated.value) == append_egress_blocked_note(
            "voice_call_not_completed: failed: agent crashed: missing env var",
            ["telemetry.example.com"],
            stage=HarnessStage.RUNNING,
        )

        # 2. Next trial clears earlier proxy refusal before dialing: hostless TLS EOF does not
        #    blame telemetry.example.com from trial 1.
        async def place_hostless_tls(_spec):
            return _failed_report("livekit_disconnect", "RequestError('tls handshake eof')")

        runner_cleared = call_runner.CallRunnerImpl(
            FakeAdapter(), context, place_call=place_hostless_tls
        )
        with pytest.raises(CallAborted) as cleared_trial:
            asyncio.run(runner_cleared.run(scenario, runtime))

        assert cleared_trial.value.code == "call_failed"
        assert cleared_trial.value.blocked_hosts == ()
        assert cleared_trial.value.blocked_egress_notes == ()

        # 3. Proxy refusal during the call + network error -> confirmed egress_blocked.
        async def place_confirmed(_spec):
            proxy.refuse("html.duckduckgo.com", "CONNECT")
            return _failed_report("livekit_disconnect", "RequestError('tls handshake eof')")

        runner_confirmed = call_runner.CallRunnerImpl(
            FakeAdapter(), context, place_call=place_confirmed
        )
        with pytest.raises(CallAborted) as confirmed:
            asyncio.run(runner_confirmed.run(scenario, runtime))

        assert confirmed.value.code == EGRESS_BLOCKED
        assert confirmed.value.blocked_hosts == ("html.duckduckgo.com",)
        assert str(confirmed.value) == egress_blocked_message(
            ["html.duckduckgo.com"], stage=HarnessStage.RUNNING
        )

        # 4. Retryable provider rate limit (429) wins over egress analysis so the scheduler pauses
        #    and retries cleanly instead of turning a transient 429 into egress_blocked.
        from fi.alk.harness.hosted_scheduler import ProviderRateLimitedError

        async def place_rate_limited(_spec):
            proxy.refuse("html.duckduckgo.com", "CONNECT")
            report = _failed_report(
                "vapi_rate_limited",
                "MaxRetryError: HTTP 429 Too Many Requests from api.vapi.ai",
            )
            failure = report.test_cases[0].failure
            assert failure is not None
            failure.retryable = True
            failure.details = {
                "provider": "vapi",
                "http_status": 429,
                "retry_after_s": 5,
            }
            return report

        runner_rate_limited = call_runner.CallRunnerImpl(
            FakeAdapter(), context, place_call=place_rate_limited
        )
        with pytest.raises(ProviderRateLimitedError) as rate_limited_exc:
            asyncio.run(runner_rate_limited.run(scenario, runtime))

        assert rate_limited_exc.value.provider == "vapi"
        assert rate_limited_exc.value.status_code == 429
        assert rate_limited_exc.value.retry_after_s == 5
    finally:
        proxy.close()


def test_hosted_scheduler_emits_non_retryable_agent_receipt_for_egress_blocked() -> None:
    class FakePool:
        effective_size = 1
        fenced = None

        async def lease(self, **_kwargs):
            return 0, SimpleNamespace(world_index=0)

        def call_file(self, _world_index):
            return None

        async def release(self, _world_index, **_kwargs):
            return None

        async def mark_unhealthy(self, *_args, **_kwargs):
            return None

        def mark_fenced(self, exc: BaseException) -> None:
            self.fenced = exc

    class FakeWorldFactory:
        async def create(self, _runtime, **_kwargs):
            return SimpleNamespace(read_only=lambda: SimpleNamespace())

    class BlockingRunner:
        def __init__(self) -> None:
            self.calls = 0

        async def run(self, _scenario, _runtime, **_kwargs):
            self.calls += 1
            raise CallAborted(
                egress_blocked_message(["html.duckduckgo.com"], stage=HarnessStage.RUNNING),
                code=EGRESS_BLOCKED,
                blocked_hosts=("html.duckduckgo.com",),
            )

    receipts = []

    class FakeOutbound:
        async def scenario_started(self, **_kwargs):
            return None

        async def scenario_retried(self, **_kwargs):
            raise AssertionError("egress_blocked must not retry")

        async def world_unhealthy(self, **_kwargs):
            return None

        async def log(self, **_kwargs):
            return None

        async def receipt(self, receipt):
            receipts.append(receipt)

    scenario = SimpleNamespace(
        scenario_key="search_recipe",
        scenario_id="sc-1",
        setup=lambda _world: None,
        ready=lambda _world: True,
        sub_goals=(),
        requires_tool_evidence=False,
    )
    runner = BlockingRunner()
    scheduler = HostedScheduler(
        pool=FakePool(),
        world_factory=FakeWorldFactory(),
        call_runner=runner,
        outbound=FakeOutbound(),
        job_seed=1,
    )
    asyncio.run(scheduler.run([scenario]))

    assert runner.calls == 1
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt.status == "errored"
    assert receipt.failure is not None
    assert receipt.failure.code == EGRESS_BLOCKED
    assert receipt.failure.domain == FailureDomain.AGENT.value
    assert receipt.failure.stage == HarnessStage.RUNNING.value
    assert receipt.failure.message == egress_blocked_message(
        ["html.duckduckgo.com"], stage=HarnessStage.RUNNING
    )

    wire = build_result_receipt(
        job_id="job-1",
        attempt_id="att-1",
        attempt_number=1,
        scenario_key=receipt.scenario_key,
        scenario_id=receipt.scenario_id,
        scenario_attempt=receipt.scenario_attempt,
        world_index=receipt.world_index,
        status=receipt.status,
        sub_goals=[],
        evaluations=[],
        call=None,
        failure={
            "domain": receipt.failure.domain,
            "stage": receipt.failure.stage,
            "code": receipt.failure.code,
            "message": receipt.failure.message,
        },
    )
    assert wire["failure"]["code"] == EGRESS_BLOCKED
    assert wire["failure"]["domain"] == FailureDomain.AGENT.value


def test_hosted_scheduler_retries_unrelated_failure_with_egress_note() -> None:
    proxy = EgressProxy(list(_BASE_ALLOWLIST), log=None)
    proxy.refuse("stale.example.com", "CONNECT")

    class FakePool:
        effective_size = 1
        fenced = None

        async def lease(self, **_kwargs):
            return 0, SimpleNamespace(world_index=0, _egress_proxy=proxy)

        def call_file(self, _world_index):
            return None

        async def release(self, _world_index, **_kwargs):
            return None

        async def mark_unhealthy(self, *_args, **_kwargs):
            return None

        def mark_fenced(self, exc: BaseException) -> None:
            self.fenced = exc

    class FakeWorldFactory:
        async def create(self, _runtime, **_kwargs):
            return SimpleNamespace(read_only=lambda: SimpleNamespace())

    class RetriedUnrelatedRunner:
        def __init__(self) -> None:
            self.calls = 0
            self.seen_blocked_at_start: list[tuple[str, ...]] = []

        async def run(self, _scenario, runtime, **_kwargs):
            self.calls += 1
            self.seen_blocked_at_start.append(runtime._egress_proxy.blocked_hosts())
            proxy.refuse("telemetry.example.com", "CONNECT")
            raise CallAborted(
                append_egress_blocked_note(
                    "transient upstream 503",
                    ["telemetry.example.com"],
                    stage=HarnessStage.RUNNING,
                ),
                code="call_failed",
                blocked_egress_notes=("telemetry.example.com",),
            )

    receipts = []
    retries = []

    class FakeOutbound:
        async def scenario_started(self, **_kwargs):
            return None

        async def scenario_retried(self, **kwargs):
            retries.append(kwargs)

        async def world_unhealthy(self, **_kwargs):
            return None

        async def log(self, **_kwargs):
            return None

        async def receipt(self, receipt):
            receipts.append(receipt)

    scenario = SimpleNamespace(
        scenario_key="search_recipe",
        scenario_id="sc-1",
        setup=lambda _world: None,
        ready=lambda _world: True,
        sub_goals=(),
        requires_tool_evidence=False,
    )
    runner = RetriedUnrelatedRunner()
    scheduler = HostedScheduler(
        pool=FakePool(),
        world_factory=FakeWorldFactory(),
        call_runner=runner,
        outbound=FakeOutbound(),
        job_seed=1,
    )
    try:
        asyncio.run(scheduler.run([scenario]))
    finally:
        proxy.close()

    assert runner.seen_blocked_at_start == [(), ()]
    assert runner.calls == 2
    assert len(retries) == 1
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt.status == "errored"
    assert receipt.failure is not None
    assert receipt.failure.code == "call_failed"
    assert receipt.failure.domain == FailureDomain.INFRASTRUCTURE.value
    assert receipt.failure.details == {"blocked_egress_notes": ["telemetry.example.com"]}
    assert receipt.failure.message == append_egress_blocked_note(
        "transient upstream 503",
        ["telemetry.example.com"],
        stage=HarnessStage.RUNNING,
    )


def test_hosted_entrypoint_confirms_proxy_block_notes_text_only_and_preserves_unrelated_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import datetime, timedelta, timezone

    from fi.alk.harness.job import HarnessJob
    from fi.alk.harness.outbound import (
        CAPABILITIES_SCHEMA_VERSION,
        HostedCapabilities,
        HostedEndpoints,
    )

    def _run_provision_failure_case(
        case_dir: Path,
        *,
        error: ProcessRuntimeError,
        proxy_hosts: tuple[str, ...],
    ) -> dict:
        source = case_dir / "source"
        source.mkdir()
        output = case_dir / "artifacts"
        output.mkdir()
        job_path = case_dir / "job.json"
        job = HarnessJob(
            job_id="job-1",
            run_id="run-1",
            execution="hosted",
            source={
                "kind": "github",
                "visibility": "public",
                "repository": "acme/agent",
                "commit_sha": "a" * 40,
            },
            runtime={"isolation": "dedicated_vm"},
            agent={"connector": "auto"},
            metadata={"egress_allowed_hosts": list(_BASE_ALLOWLIST)},
        )
        job_path.write_text(job.model_dump_json(), encoding="utf-8")

        terminal_events: list[dict] = []

        class FakeAdapter:
            is_fenced = False
            terminal_undelivered = False

            def configure_artifacts(self, *_args):
                return None

            def set_queued_scenarios(self, *_args):
                return None

            def set_planned_scenario_count(self, *_args):
                return None

            def start_background_loops(self):
                return None

            def set_certification_metadata(self, *_args):
                return None

            def stage_changed(self, *_args):
                return None

            async def aflush_events(self):
                return None

            async def log(self, **_kwargs):
                return None

            async def ensure_terminal_artifacts(self, **_kwargs):
                return None

            async def emit_terminal(self, **kwargs):
                terminal_events.append(kwargs)

            async def flush_terminal(self, **_kwargs):
                return None

            def arm_flush_window(self):
                return None

            def best_effort_deadline(self):
                return None

            def deadline(self):
                return 0.0

            async def stop_background_loops(self, **_kwargs):
                return None

            async def drain(self, **_kwargs):
                return False

        class FakeProvider:
            async def provision(self, *_args, **_kwargs):
                raise error

            async def close(self, **_kwargs):
                return None

            def blocked_egress_hosts(self):
                return proxy_hosts

        class FakeBundleSource:
            def load(self, *_args, **_kwargs):
                bundle_dir = case_dir / "bundle"
                bundle_dir.mkdir(exist_ok=True)
                manifest = SimpleNamespace(
                    digest="sha256:" + "a" * 64,
                    metadata={},
                    runtime=SimpleNamespace(kind=None, evidence_seam=None),
                    provenance=SimpleNamespace(source_digest="sha256:" + "b" * 64),
                )
                return manifest, bundle_dir

        caps = HostedCapabilities(
            schema_version=CAPABILITIES_SCHEMA_VERSION,
            job_id="job-1",
            attempt_id="att-1",
            attempt_number=1,
            fence="fence-1",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            token="tok-1",
            endpoints=HostedEndpoints(
                events="https://platform.example.test/events/",
                results="https://platform.example.test/results/",
                artifacts="https://platform.example.test/artifacts/",
                scenarios="https://platform.example.test/scenarios/",
            ),
        )
        deps = hosted_entrypoint.HostedEntrypointDeps(
            load_capabilities=lambda: caps,
            build_transport=lambda: SimpleNamespace(
                request=lambda *_a, **_k: SimpleNamespace(status_code=200, body=b"{}")
            ),
            build_provider=lambda *_a, **_k: FakeProvider(),
            bundle_source=FakeBundleSource(),
            secrets_path=case_dir / "missing-secrets.json",
            simulator_secrets_path=case_dir / "missing-simulator-secrets.json",
            cancel_path=case_dir / "cancel",
            install_sigterm_handler=lambda _state: (lambda: None),
        )
        monkeypatch.setattr(
            hosted_entrypoint, "OutboundAdapter", lambda *_a, **_k: FakeAdapter()
        )
        monkeypatch.setattr(
            hosted_entrypoint, "initialize_hosted_compose", lambda *_a: None
        )
        monkeypatch.setattr(hosted_entrypoint, "preflight_bundle", lambda *_a, **_k: None)
        monkeypatch.setattr(hosted_entrypoint, "close_actor_files", lambda *_a: None)
        monkeypatch.setattr(
            hosted_entrypoint.observability, "begin", lambda *_a, **_k: None
        )
        monkeypatch.setattr(hosted_entrypoint.observability, "end", lambda *_a, **_k: None)

        exit_code = asyncio.run(
            hosted_entrypoint.run_job(job_path, source, output, deps=deps)
        )
        assert exit_code == hosted_entrypoint.EXIT_OK
        assert len(terminal_events) == 1
        failure = terminal_events[0]["failure"]
        assert_platform_reads(failure)
        return failure

    tls_error = ProcessRuntimeError(
        "spawn",
        "spawn_failed",
        'agent exited 1; last output: RequestError("error sending request for url '
        '(https://html.duckduckgo.com/html/): tls handshake eof")',
        process="agent",
        domain=FailureDomain.AGENT,
    )

    # 1. Proxy refusal + TLS EOF -> confirmed non-retryable egress_blocked failure.
    confirmed_dir = tmp_path / "confirmed"
    confirmed_dir.mkdir()
    confirmed = _run_provision_failure_case(
        confirmed_dir,
        error=tls_error,
        proxy_hosts=("html.duckduckgo.com",),
    )
    assert confirmed["code"] == EGRESS_BLOCKED
    assert confirmed["domain"] == FailureDomain.AGENT.value
    assert confirmed["stage"] == HarnessStage.BUILDING_ENVIRONMENT.value
    assert confirmed["retryable"] is False
    assert confirmed["details"] == {"blocked_hosts": ["html.duckduckgo.com"]}
    assert confirmed["message"] == egress_blocked_message(
        ["html.duckduckgo.com"], stage=HarnessStage.BUILDING_ENVIRONMENT
    )

    # 2. Text-only match (no proxy refusal) -> original spawn_failed survives with a note.
    text_only_dir = tmp_path / "text_only"
    text_only_dir.mkdir()
    text_only = _run_provision_failure_case(
        text_only_dir,
        error=tls_error,
        proxy_hosts=(),
    )
    assert text_only["code"] == "spawn_failed"
    assert text_only["domain"] == FailureDomain.AGENT.value
    assert text_only["stage"] == HarnessStage.BUILDING_ENVIRONMENT.value
    assert "retryable" not in text_only
    assert text_only["details"] == {"blocked_egress_notes": ["html.duckduckgo.com"]}
    assert text_only["message"] == append_egress_blocked_note(
        str(tls_error),
        ["html.duckduckgo.com"],
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        max_length=2000,
    )

    # 3. Background refused host + unrelated infrastructure ProcessRuntimeError -> original code,
    #    domain, and retryability survive; blocked host is only attached as a note.
    unrelated_error = ProcessRuntimeError(
        "spawn",
        "spawn_failed",
        "agent exited 1; KeyError: 'REQUIRED_FEATURE_FLAG'",
        process="agent",
        domain=FailureDomain.INFRASTRUCTURE,
    )
    unrelated_dir = tmp_path / "unrelated"
    unrelated_dir.mkdir()
    unrelated = _run_provision_failure_case(
        unrelated_dir,
        error=unrelated_error,
        proxy_hosts=("telemetry.example.com",),
    )
    assert unrelated["code"] == "spawn_failed"
    assert unrelated["domain"] == FailureDomain.INFRASTRUCTURE.value
    assert unrelated["stage"] == HarnessStage.BUILDING_ENVIRONMENT.value
    assert "retryable" not in unrelated
    assert unrelated["details"] == {"blocked_egress_notes": ["telemetry.example.com"]}
    assert unrelated["message"] == append_egress_blocked_note(
        str(unrelated_error),
        ["telemetry.example.com"],
        stage=HarnessStage.BUILDING_ENVIRONMENT,
        max_length=2000,
    )
