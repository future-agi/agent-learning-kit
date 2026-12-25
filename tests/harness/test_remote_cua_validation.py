"""Tests for Layer 3 remote CUA endpoint build-time validation probe (TH-15460)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from fi.alk.harness import authoring_entrypoint
from fi.alk.harness import authoring_runtime_validation as arv
from fi.alk.harness import failure_record
from fi.alk.harness.certification import CheckStatus, GenericHarnessArtifactStore
from fi.alk.harness.diagnostics import RepairOwner
from fi.alk.harness.failure_file import FAILURE_FILE
from fi.alk.harness.job import (
    CUA_ENDPOINT,
    AgentConnection,
    ExecutionMode,
    FailureDomain,
    HarnessJob,
    HarnessStage,
    RepositorySource,
    RuntimeIsolation,
    RuntimeRequirements,
    SourceKind,
)
from fi.alk.harness.source_model import SourceModel
from fi.alk.harness.surface_agent import CUA_ENDPOINT_TOKEN_SECRET, EndpointSurfacePolicy

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeBrowser:
    width = 1280
    height = 800

    def __init__(self) -> None:
        self.url = "https://portal.acme.test/"
        self.clicked: list[str] = []

    def screenshot(self) -> bytes:
        return _PNG_1X1

    def current_url(self) -> str:
        return self.url

    def a11y_tree(self, max_nodes: int = 250) -> list[dict[str, Any]]:
        return [{"role": "button", "name": "Approve"}]

    def click_selector(self, selector: str) -> bool:
        self.clicked.append(selector)
        return True


class _FakeProvider:
    def __init__(self) -> None:
        self.resets = 0

    async def reset(self, runtime: Any, *, work_directory: Path) -> None:
        self.resets += 1


class _FakeFactory:
    def __init__(self, *, browser: Any = None, desktop: Any = None) -> None:
        self._browser = browser
        self._desktop = desktop

    async def create(self, runtime: Any, *, rng: Any) -> Any:
        return SimpleNamespace(
            browser_session=self._browser,
            desktop_session=self._desktop,
        )


def _patch_endpoint_transport(
    monkeypatch: pytest.MonkeyPatch, transport: httpx.AsyncBaseTransport
) -> None:
    orig_init = EndpointSurfacePolicy.__init__

    def _patched_init(self: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("transport", transport)
        orig_init(self, *args, **kwargs)

    monkeypatch.setattr(EndpointSurfacePolicy, "__init__", _patched_init)


def _cua_job(
    *,
    endpoint: str = "https://agent.example.com/turn",
    metadata: dict[str, Any] | None = None,
    scenario_count: int = 1,
) -> HarnessJob:
    return HarnessJob(
        job_id="job-cua-val",
        run_id="run-cua-val",
        execution=ExecutionMode.HOSTED,
        source=RepositorySource(kind=SourceKind.REMOTE, endpoint=endpoint),
        agent=AgentConnection(connector=CUA_ENDPOINT, config={}),
        scenario_count=scenario_count,
        metadata={
            "generic_harness_v1": True,
            "browser_local_world": True,
            **(metadata or {}),
        },
        runtime=RuntimeRequirements(isolation=RuntimeIsolation.DEDICATED_VM),
    )


def _scenario(key: str = "sc-1", instruction: str = "Approve invoice INV-1") -> Any:
    return SimpleNamespace(
        scenario_key=key,
        source_scenario_key=key,
        instruction=instruction,
    )


def test_probe_remote_cua_endpoint_passes_on_valid_200_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "actions": [{"tool": "browser_click", "arguments": {"selector": "#approve"}}],
                "done": False,
                "message": "Clicking approve",
            },
        )

    _patch_endpoint_transport(monkeypatch, httpx.MockTransport(handler))
    browser = _FakeBrowser()
    provider = _FakeProvider()
    status = asyncio.run(
        arv._probe_remote_cua_endpoint(
            job=_cua_job(),
            bundle=tmp_path,
            provider=provider,
            runtime=SimpleNamespace(world_index=0, endpoints={}),
            factory=_FakeFactory(browser=browser),
            work=tmp_path,
            scenarios=[_scenario()],
            target_secret_values={CUA_ENDPOINT_TOKEN_SECRET: "tok-secret-123"},
        )
    )
    assert status is CheckStatus.PASSED
    assert provider.resets == 1
    assert browser.clicked == ["#approve"]
    assert len(seen_headers) == 1
    assert seen_headers[0]["authorization"] == "Bearer tok-secret-123"
    assert seen_headers[0]["x-fi-episode-id"].startswith("validate-")


@pytest.mark.parametrize("status_code", [401, 403])
def test_probe_remote_cua_endpoint_maps_401_403_to_auth_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    _patch_endpoint_transport(
        monkeypatch,
        httpx.MockTransport(lambda _req: httpx.Response(status_code, text="unauthorized")),
    )
    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_FakeBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={CUA_ENDPOINT_TOKEN_SECRET: "tok-secret-xyz"},
            )
        )
    exc = exc_info.value
    assert exc.failure is not None
    assert exc.failure.domain is FailureDomain.AGENT
    assert exc.failure.code == "cua_endpoint_auth_failed"
    assert exc.failure.retryable is False
    assert len(exc.diagnostics) == 1
    assert exc.diagnostics[0].owner is RepairOwner.AGENT
    assert exc.diagnostics[0].code == "cua_endpoint_auth_failed"


def test_probe_remote_cua_endpoint_maps_connect_error_and_500_to_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    def connect_fail(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connection refused", request=request)

    _patch_endpoint_transport(monkeypatch, httpx.MockTransport(connect_fail))
    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_FakeBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={},
            )
        )
    assert attempts == 2
    assert exc_info.value.failure is not None
    assert exc_info.value.failure.code == "cua_endpoint_unreachable"
    assert exc_info.value.failure.domain is FailureDomain.AGENT
    assert exc_info.value.failure.retryable is True
    assert exc_info.value.diagnostics[0].owner is RepairOwner.AGENT

    _patch_endpoint_transport(
        monkeypatch, httpx.MockTransport(lambda _req: httpx.Response(500, text="boom"))
    )
    with pytest.raises(arv.RuntimeValidationError) as exc_500:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_FakeBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={},
            )
        )
    assert exc_500.value.failure is not None
    assert exc_500.value.failure.code == "cua_endpoint_unreachable"


def test_probe_remote_cua_endpoint_maps_timeout_to_cua_endpoint_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    _patch_endpoint_transport(monkeypatch, httpx.MockTransport(read_timeout))
    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_FakeBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={},
            )
        )
    assert exc_info.value.failure is not None
    assert exc_info.value.failure.code == "cua_endpoint_timeout"
    assert exc_info.value.failure.domain is FailureDomain.AGENT
    assert exc_info.value.failure.retryable is True
    assert exc_info.value.diagnostics[0].owner is RepairOwner.AGENT


def test_probe_remote_cua_endpoint_turns_zero_distinguishes_act_deadline_and_observe_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Policy act stalls past episode deadline (turns == 0, status == "deadline_exceeded")
    # -> agent-attributed cua_endpoint_timeout.
    async def _slow_post(self: Any, **_k: Any) -> bytes:
        await asyncio.sleep(0.3)
        return b'{"actions":[],"done":true}'

    monkeypatch.setattr(EndpointSurfacePolicy, "_post_with_cap", _slow_post)
    with pytest.raises(arv.RuntimeValidationError) as act_exc:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_FakeBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={},
                deadline_s=0.05,
            )
        )
    assert act_exc.value.failure is not None
    assert act_exc.value.failure.domain is FailureDomain.AGENT
    assert act_exc.value.failure.code == "cua_endpoint_timeout"

    # 2. Sandbox observe stalls past deadline (turns == 0, status == "observe_timeout")
    # -> platform-attributed error (no agent failure, non-retryable INFRASTRUCTURE diagnostic).
    class _StalledBrowser(_FakeBrowser):
        def screenshot(self) -> bytes:
            time.sleep(0.3)
            return super().screenshot()

    with pytest.raises(arv.RuntimeValidationError) as obs_exc:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_StalledBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={},
                deadline_s=0.05,
            )
        )
    assert obs_exc.value.failure is not None
    assert obs_exc.value.failure.domain is FailureDomain.INFRASTRUCTURE
    assert obs_exc.value.failure.stage is HarnessStage.VALIDATING_ENVIRONMENT
    assert obs_exc.value.failure.code == "cua_surface_unavailable"
    assert obs_exc.value.failure.retryable is False
    assert len(obs_exc.value.diagnostics) == 1
    assert obs_exc.value.diagnostics[0].owner is RepairOwner.INFRASTRUCTURE
    assert obs_exc.value.diagnostics[0].retryable is False

    # 3. Sandbox observe consumes most of the probe deadline (exceeding its reserved observe
    # budget) -> still attributed to platform infrastructure, never to the customer's endpoint.
    class _SlowObserveBrowser(_FakeBrowser):
        def screenshot(self) -> bytes:
            time.sleep(0.08)
            return super().screenshot()

    with pytest.raises(arv.RuntimeValidationError) as slow_obs_exc:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_SlowObserveBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={},
                deadline_s=0.10,
            )
        )
    assert slow_obs_exc.value.failure is not None
    assert slow_obs_exc.value.failure.domain is FailureDomain.INFRASTRUCTURE
    assert slow_obs_exc.value.failure.stage is HarnessStage.VALIDATING_ENVIRONMENT
    assert slow_obs_exc.value.failure.code == "cua_surface_unavailable"
    assert slow_obs_exc.value.failure.retryable is False
    assert len(slow_obs_exc.value.diagnostics) == 1
    assert slow_obs_exc.value.diagnostics[0].owner is RepairOwner.INFRASTRUCTURE
    assert slow_obs_exc.value.diagnostics[0].retryable is False


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="not-json"),
        httpx.Response(200, json={"actions": [], "done": True, "extra_key": 1}),
        httpx.Response(
            200,
            json={
                "actions": [
                    {"tool": "browser_click", "arguments": {"selector": f"#b{i}"}}
                    for i in range(11)
                ],
                "done": False,
            },
        ),
        httpx.Response(
            200,
            json={
                "actions": [{"tool": "shell_exec", "arguments": {"cmd": "id"}}],
                "done": False,
            },
        ),
    ],
)
def test_probe_remote_cua_endpoint_maps_protocol_violations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response: httpx.Response
) -> None:
    _patch_endpoint_transport(
        monkeypatch, httpx.MockTransport(lambda _req: response)
    )
    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_FakeBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={},
            )
        )
    assert exc_info.value.failure is not None
    assert exc_info.value.failure.code == "cua_endpoint_protocol_error"
    assert exc_info.value.failure.domain is FailureDomain.AGENT
    assert exc_info.value.failure.retryable is False
    assert exc_info.value.diagnostics[0].owner is RepairOwner.AGENT


def test_probe_remote_cua_endpoint_no_surface_is_non_repairable_platform_error(
    tmp_path: Path,
) -> None:
    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=None, desktop=None),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={},
            )
        )
    assert "surface_unavailable" in str(exc_info.value)
    assert exc_info.value.failure is not None
    assert exc_info.value.failure.domain is FailureDomain.INFRASTRUCTURE
    assert exc_info.value.failure.stage is HarnessStage.VALIDATING_ENVIRONMENT
    assert exc_info.value.failure.code == "cua_surface_unavailable"
    assert exc_info.value.failure.retryable is False
    assert len(exc_info.value.diagnostics) == 1
    assert exc_info.value.diagnostics[0].owner is RepairOwner.INFRASTRUCTURE
    assert exc_info.value.diagnostics[0].retryable is False

    # failure_record writes domain="harness" (never "agent") so Platform never misattributes
    # sandbox surface failures as user_actionable / agent_crashed_on_start.
    rec_path = tmp_path / "work-failure.json"
    recorded = failure_record.record("runtime", exc_info.value, path=rec_path)
    assert recorded is not None
    assert recorded["domain"] == "harness"
    assert recorded["code"] == "cua_surface_unavailable"
    assert recorded["stage"] == "validating_environment"
    persisted = json.loads(rec_path.read_text(encoding="utf-8"))
    assert persisted["domain"] == "harness"
    assert persisted["code"] == "cua_surface_unavailable"

    # Confirm validate_and_repair rejects immediately with 0 repair rounds.
    source = tmp_path / "src"
    source.mkdir()
    authoring = tmp_path / "auth"
    authoring.mkdir()
    repairs = 0

    async def _fail_validate(*_a: Any, **_k: Any) -> Any:
        raise exc_info.value

    async def _spy_repair(*_a: Any, **_k: Any) -> int:
        nonlocal repairs
        repairs += 1
        return 0

    with pytest.raises(arv.RuntimeValidationError):
        asyncio.run(
            arv.validate_and_repair(
                _cua_job(), source, authoring, validate=_fail_validate, repair=_spy_repair
            )
        )
    assert repairs == 0


def test_probe_remote_cua_endpoint_redacts_token_everywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_token = "super-secret-cua-token-987654"

    def leak_token(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with token {secret_token}", request=request)

    _patch_endpoint_transport(monkeypatch, httpx.MockTransport(leak_token))
    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        asyncio.run(
            arv._probe_remote_cua_endpoint(
                job=_cua_job(),
                bundle=tmp_path,
                provider=_FakeProvider(),
                runtime=SimpleNamespace(world_index=0, endpoints={}),
                factory=_FakeFactory(browser=_FakeBrowser()),
                work=tmp_path,
                scenarios=[_scenario()],
                target_secret_values={CUA_ENDPOINT_TOKEN_SECRET: secret_token},
            )
        )
    exc = exc_info.value
    assert secret_token not in str(exc)
    assert exc.failure is not None
    assert secret_token not in exc.failure.message
    assert secret_token not in exc.diagnostics[0].redacted_message


def test_authoring_entrypoint_writes_failure_file_with_zero_repairs_on_cua_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"
    output.mkdir()
    (output / "contract.json").write_text(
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
    job = _cua_job()
    job_path = tmp_path / "job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")

    validate_calls = 0
    repair_calls = 0

    async def _failing_validate_once(*_a: Any, **_k: Any) -> Any:
        nonlocal validate_calls
        validate_calls += 1
        raise arv._remote_cua_probe_error(
            "cua_endpoint_auth_failed",
            "cua_endpoint authentication failed (HTTP 401)",
            secrets=("tok-123456",),
        )

    async def _spy_repair(*_a: Any, **_k: Any) -> int:
        nonlocal repair_calls
        repair_calls += 1
        return 0

    async def _fake_auto(_ns: Any) -> int:
        return 0

    orig_validate_and_repair = arv.validate_and_repair

    async def _wrapped_validate_and_repair(*args: Any, **kwargs: Any) -> Any:
        kwargs["validate"] = _failing_validate_once
        kwargs["repair"] = _spy_repair
        return await orig_validate_and_repair(*args, **kwargs)

    monkeypatch.setattr(authoring_entrypoint, "_auto", _fake_auto)
    monkeypatch.setattr(
        authoring_entrypoint, "_persist_authored_scenario_count", lambda *_a, **_k: None
    )
    monkeypatch.setattr(arv, "validate_and_repair", _wrapped_validate_and_repair)

    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        authoring_entrypoint.main(
            [str(job_path), "--source", str(source), "--output", str(output)],
            validate_runtime=True,
        )

    assert validate_calls == 1
    assert repair_calls == 0
    assert exc_info.value.failure is not None
    assert exc_info.value.failure.code == "cua_endpoint_auth_failed"

    # authoring_entrypoint itself wrote FAILURE_FILE with the agent-domain failure.
    written = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert written["domain"] == "agent"
    assert written["code"] == "cua_endpoint_auth_failed"


def test_validate_once_readiness_only_returns_zero_without_provisioning_for_cua_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    job = _cua_job()

    def _must_not_run(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("readiness_only must short-circuit before provisioning")

    monkeypatch.setattr(arv, "_probe_runtime_readiness", _must_not_run)
    monkeypatch.setattr(arv, "_runtime_provider", _must_not_run)
    monkeypatch.setattr("fi.alk.harness.bundle_author_v2.author_bundle_v2", _must_not_run)

    result = asyncio.run(
        arv.validate_once(
            job,
            source,
            authoring,
            secrets_path=tmp_path / "secrets.json",
            local_runtime=True,
            readiness_only=True,
        )
    )
    assert result == 0


def test_validate_once_generic_dispatches_remote_cua_probe_resets_world_and_certifies_chat_ingress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    authoring = tmp_path / "authoring"
    authoring.mkdir()
    (authoring / "contract.json").write_text(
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
    with sqlite3.connect(authoring / "world.sqlite") as database:
        database.execute("CREATE TABLE invoices (id TEXT PRIMARY KEY)")
        database.execute("INSERT INTO invoices VALUES ('INV-1')")
    sc_dir = authoring / "scenarios" / "sc-1"
    (sc_dir / "checks").mkdir(parents=True)
    (sc_dir / "scenario.json").write_text(
        json.dumps(
            {
                "name": "Approve invoice",
                "instruction": "Approve invoice INV-1.",
                "sub_goals": ["works"],
            }
        ),
        encoding="utf-8",
    )
    (sc_dir / "setup.py").write_text("def setup(world):\n    return None\n", encoding="utf-8")
    (sc_dir / "ready.py").write_text("def ready(world):\n    return None\n", encoding="utf-8")
    (sc_dir / "checks" / "works.py").write_text(
        "def check(world, calls):\n    return None\n", encoding="utf-8"
    )
    secrets_file = tmp_path / "secrets.json"
    secrets_file.write_text("{}", encoding="utf-8")

    events: list[str] = []
    browser = _FakeBrowser()

    def _mock_turn(_request: httpx.Request) -> httpx.Response:
        events.append("probe_post")
        return httpx.Response(200, json={"actions": [], "done": True, "message": "ok"})

    _patch_endpoint_transport(monkeypatch, httpx.MockTransport(_mock_turn))

    class _FakeWorld:
        def __init__(self) -> None:
            self.browser_session = browser
            self.desktop_session = None

        def read_only(self) -> "_FakeWorld":
            return self

        def state(self) -> dict[str, Any]:
            return {"invoices": [{"id": "INV-1"}]}

        def checkpoint(self) -> dict[str, Any]:
            return self.state()

        def restore(self, _snap: Any) -> None:
            return None

        def events(self) -> list[dict[str, Any]]:
            return []

    class _FakeWorldFactory:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        async def create(self, _runtime: Any, *, rng: Any) -> _FakeWorld:
            return _FakeWorld()

    class _FakeRuntimeProvider:
        def world_surface(self, _world_index: int) -> tuple[Any, Any]:
            return (browser, None)

        async def provision(
            self, _manifest: Any, *, work_directory: Path, **_kwargs: Any
        ) -> list[Any]:
            from fi.alk.harness.world_ir import WorldIR

            store = GenericHarnessArtifactStore(authoring / "generic-harness")
            model = SourceModel.create(source_digest="sha256:" + "0" * 64, engine="postgres")
            store.write_source_model(model)
            store.write_world_ir(
                WorldIR.create(source_model_fingerprint=model.fingerprint, tables=())
            )
            artifacts = work_directory / "artifacts"
            artifacts.mkdir(parents=True, exist_ok=True)
            (artifacts / "build.json").write_text(
                json.dumps({"conformance": True, "supported_parallelism": 1}),
                encoding="utf-8",
            )
            # No target_http endpoint: proves the generic branch skips target_http for remote CUA.
            return [SimpleNamespace(world_index=0, endpoints={})]

        async def clone_world_database(self, *_a: Any, **_k: Any) -> None:
            return None

        async def reset(self, _runtime: Any, *, work_directory: Path, **_kwargs: Any) -> None:
            events.append("reset")

        async def close(self, **_kwargs: Any) -> None:
            return None

    async def _fake_certify_surface(**_kwargs: Any) -> tuple[bool, str | None, tuple[str, ...]]:
        return (True, None, ())

    async def _forbid_chat_probe(*_a: Any, **_k: Any) -> None:
        raise AssertionError("probe_chat_ingress must not run for remote CUA")

    monkeypatch.setattr(arv, "_runtime_provider", lambda *_a, **_k: _FakeRuntimeProvider())
    monkeypatch.setattr(arv, "_certify_surface", _fake_certify_surface)
    monkeypatch.setattr("fi.alk.harness.hosted_entrypoint.ProcessWorldFactory", _FakeWorldFactory)
    monkeypatch.setattr("fi.alk.harness.chat_readiness.probe_chat_ingress", _forbid_chat_probe)

    from functools import partial

    outcome = asyncio.run(
        arv.validate_and_repair(
            _cua_job(),
            source,
            authoring,
            validate=partial(
                arv.validate_once,
                secrets_path=secrets_file,
                local_runtime=True,
            ),
        )
    )
    assert isinstance(outcome, arv.ValidationRepairOutcome)
    # Probe ran, and at least one world reset happened strictly AFTER the probe POST.
    assert "probe_post" in events
    probe_idx = events.index("probe_post")
    assert "reset" in events[probe_idx + 1 :]

    # Remote CUA with SQL business tables records not_applicable without calling LLM review.
    invariants_doc = json.loads(
        (authoring / "source-data-invariants.json").read_text(encoding="utf-8")
    )
    assert invariants_doc["status"] == "not_applicable"
    assert invariants_doc["checks"] == []
    assert "cua_endpoint" in invariants_doc["reason"]

    evidence_doc = json.loads(
        (authoring / "generic-harness" / "runtime-evidence.json").read_text(
            encoding="utf-8"
        )
    )
    assert evidence_doc["checks"]["chat_ingress"] == "passed"
    assert evidence_doc["checks"]["source_invariants"] == "not_applicable"
    assert any("cua_endpoint" in note for note in evidence_doc["limitations"])

    cert_doc = json.loads(
        (authoring / "generic-harness" / "certification.json").read_text(
            encoding="utf-8"
        )
    )
    assert cert_doc["checks"]["chat_ingress"] == "passed"
    assert cert_doc["checks"]["source_invariants"] == "not_applicable"


def test_authoring_entrypoint_writes_infrastructure_failure_file_on_cua_surface_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    output = tmp_path / "output"
    output.mkdir()
    (output / "contract.json").write_text(
        json.dumps(
            {
                "agent": "cua-desktop",
                "modality": "chat",
                "environment_needs": ["desktop"],
                "surface": {"sites": [], "desktop_apps": [], "collateral_kinds": []},
                "tools": [],
            }
        ),
        encoding="utf-8",
    )
    job = _cua_job(metadata={"surface_works_by": "screen", "desktop_environment": {"width": 1280, "height": 800}})
    job_path = tmp_path / "job.json"
    job_path.write_text(job.model_dump_json(), encoding="utf-8")

    repair_calls = 0

    async def _failing_validate_once(*_a: Any, **_k: Any) -> Any:
        raise arv._remote_cua_platform_error(
            "surface_observe_failed: RuntimeError: Neither scrot nor ffmpeg could capture X11 screenshot"
        )

    async def _spy_repair(*_a: Any, **_k: Any) -> int:
        nonlocal repair_calls
        repair_calls += 1
        return 0

    async def _fake_auto(_ns: Any) -> int:
        return 0

    orig_validate_and_repair = arv.validate_and_repair

    async def _wrapped_validate_and_repair(*args: Any, **kwargs: Any) -> Any:
        kwargs["validate"] = _failing_validate_once
        kwargs["repair"] = _spy_repair
        return await orig_validate_and_repair(*args, **kwargs)

    monkeypatch.setattr(authoring_entrypoint, "_auto", _fake_auto)
    monkeypatch.setattr(
        authoring_entrypoint, "_persist_authored_scenario_count", lambda *_a, **_k: None
    )
    monkeypatch.setattr(arv, "validate_and_repair", _wrapped_validate_and_repair)
    work_failure = tmp_path / "work-failure.json"
    monkeypatch.setattr(failure_record, "FAILURE_RECORD", work_failure)

    with pytest.raises(arv.RuntimeValidationError) as exc_info:
        authoring_entrypoint.main(
            [str(job_path), "--source", str(source), "--output", str(output)],
            validate_runtime=True,
        )

    assert repair_calls == 0
    assert exc_info.value.failure is not None
    assert exc_info.value.failure.domain is FailureDomain.INFRASTRUCTURE
    assert exc_info.value.failure.code == "cua_surface_unavailable"
    assert exc_info.value.failure.retryable is False

    written = json.loads((output / FAILURE_FILE).read_text(encoding="utf-8"))
    assert written["domain"] == "infrastructure"
    assert written["stage"] == "validating_environment"
    assert written["code"] == "cua_surface_unavailable"
    assert written["retryable"] is False

    rec = json.loads(work_failure.read_text(encoding="utf-8"))
    assert rec["domain"] == "harness"
    assert rec["stage"] == "validating_environment"
    assert rec["code"] == "cua_surface_unavailable"
