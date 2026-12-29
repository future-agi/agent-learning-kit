"""Regression tests for Bug #11: LangChain ``init_chat_model()`` gateway compatibility hook."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fi.alk.harness import bundle_author_v2 as ba
from fi.alk.harness import process_runtime as pr
from fi.alk.harness.instrumentation_evidence import uses_langchain_chat_models
from fi.alk.harness.job import HarnessJob
from fi.alk.harness.langchain_gateway_bootstrap import patch_chat_models


def _make_fake_module():
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def init_chat_model(model: Any = None, *, model_provider: Any = None, **kwargs: Any) -> dict[str, Any]:
        calls.append(((model,), {"model_provider": model_provider, **kwargs}))
        return {"model": model, "model_provider": model_provider, **kwargs}

    mod = types.ModuleType("fake_langchain_chat_models")
    mod.init_chat_model = init_chat_model  # type: ignore[attr-defined]
    return mod, calls


def test_rewrites_vertex_ai_provider_with_openai_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    mod, calls = _make_fake_module()
    patch_chat_models(mod)

    result = mod.init_chat_model("gemini-3.7-flash", model_provider="vertex_ai")

    assert result == {"model": "vertex_ai/gemini-3.7-flash", "model_provider": "openai"}
    assert len(calls) == 1


def test_rewrites_prefixed_vertex_ai_without_model_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    mod, _ = _make_fake_module()
    patch_chat_models(mod)

    result = mod.init_chat_model("vertex_ai/gemini-3.7-flash")
    assert result == {"model": "vertex_ai/gemini-3.7-flash", "model_provider": "openai"}


def test_rewrites_colon_vertex_ai_with_openai_api_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_BASE", "https://gateway.example/v1")
    mod, _ = _make_fake_module()
    patch_chat_models(mod)

    result = mod.init_chat_model("vertex_ai:gemini-3.8-flash")
    assert result == {"model": "vertex_ai/gemini-3.8-flash", "model_provider": "openai"}


def test_rewrites_vertex_ai_global_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    mod, _ = _make_fake_module()
    patch_chat_models(mod)

    result = mod.init_chat_model("gemini-3.7-flash", model_provider="vertex_ai_global")
    assert result == {"model": "vertex_ai_global/gemini-3.7-flash", "model_provider": "openai"}


def test_fail_closed_when_no_gateway_env_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    mod, _ = _make_fake_module()
    patch_chat_models(mod)

    result = mod.init_chat_model("gemini-3.7-flash", model_provider="vertex_ai")
    assert result == {"model": "gemini-3.7-flash", "model_provider": "vertex_ai"}


@pytest.mark.parametrize("url_key", ["base_url", "openai_api_base", "api_base"])
def test_fail_closed_when_caller_supplies_custom_base_url(
    monkeypatch: pytest.MonkeyPatch, url_key: str
) -> None:
    """Never rewrite provider to openai when the caller passes its own URL (would leak env OPENAI_API_KEY)."""
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    mod, _ = _make_fake_module()
    patch_chat_models(mod)

    result = mod.init_chat_model(
        "gemini-3.7-flash",
        model_provider="vertex_ai",
        **{url_key: "https://custom.example/v1"},
    )
    assert result == {
        "model": "gemini-3.7-flash",
        "model_provider": "vertex_ai",
        url_key: "https://custom.example/v1",
    }


@pytest.mark.parametrize(
    ("model", "provider"),
    [
        ("gpt-4o", "openai"),
        ("claude-3-5-sonnet", "anthropic"),
        ("gemini-2.5-pro", "google_vertexai"),
        ("vertex_ai/gemini-3.7-flash", "litellm"),
        (None, None),
        (None, "vertex_ai"),
    ],
)
def test_non_interference_for_valid_providers_and_configurable_fields(
    monkeypatch: pytest.MonkeyPatch, model: Any, provider: Any
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    mod, _ = _make_fake_module()
    patch_chat_models(mod)

    result = mod.init_chat_model(model, model_provider=provider)
    assert result == {"model": model, "model_provider": provider}


def test_patch_chat_models_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    mod, calls = _make_fake_module()
    patch_chat_models(mod)
    first_wrapped = mod.init_chat_model
    patch_chat_models(mod)
    assert mod.init_chat_model is first_wrapped

    mod.init_chat_model("gemini-3.7-flash", model_provider="vertex_ai")
    assert len(calls) == 1


@pytest.mark.parametrize("enabled", [True, False])
def test_subprocess_sitecustomize_lazy_hook(tmp_path: Path, enabled: bool) -> None:
    world_dir = tmp_path / "world"
    world_dir.mkdir()
    harness_dir = Path(pr.__file__).resolve().parent
    for src_name, dst_name in (
        ("livekit_tool_trace_bootstrap.py", "sitecustomize.py"),
        ("langchain_gateway_bootstrap.py", "langchain_gateway_bootstrap.py"),
        ("simulation_mark_bootstrap.py", "simulation_mark_bootstrap.py"),
        ("simulation_worker_events.py", "simulation_worker_events.py"),
        ("simulation_measure.py", "simulation_measure.py"),
    ):
        (world_dir / dst_name).write_bytes((harness_dir / src_name).read_bytes())

    site_pkg = tmp_path / "site_pkg"
    dist_info = site_pkg / "langchain-0.3.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: langchain\nVersion: 0.3.0\n")
    lc_chat = site_pkg / "langchain" / "chat_models"
    lc_chat.mkdir(parents=True)
    (site_pkg / "langchain" / "__init__.py").write_text("")
    (lc_chat / "base.py").write_text(
        "def init_chat_model(model=None, *, model_provider=None, **kwargs):\n"
        "    return {'model': model, 'model_provider': model_provider}\n"
    )
    (lc_chat / "__init__.py").write_text("from .base import init_chat_model\n")

    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": os.pathsep.join([str(world_dir), str(site_pkg)]),
        "OPENAI_BASE_URL": "https://gateway.example/v1",
    }
    if enabled:
        env["ALK_LANGCHAIN_GATEWAY_MODEL"] = "1"

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json\n"
                "from langchain.chat_models import init_chat_model\n"
                "print(json.dumps(init_chat_model('gemini-3.7-flash', model_provider='vertex_ai')))\n"
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    payload = json.loads(proc.stdout.strip())
    if enabled:
        assert payload == {
            "model": "vertex_ai/gemini-3.7-flash",
            "model_provider": "openai",
        }
    else:
        assert payload == {
            "model": "gemini-3.7-flash",
            "model_provider": "vertex_ai",
        }


def test_uses_langchain_chat_models_and_bundle_wiring(tmp_path: Path) -> None:
    lc_repo = tmp_path / "lc_repo"
    lc_repo.mkdir()
    (lc_repo / "pyproject.toml").write_text("[project]\nname='lc-agent'\nversion='0.1.0'\n")
    (lc_repo / "app.py").write_text(
        "from langchain.chat_models import init_chat_model\n"
        "def build(): return init_chat_model('gemini-3.7-flash', model_provider='vertex_ai')\n"
    )
    assert uses_langchain_chat_models(lc_repo) is True

    plain_repo = tmp_path / "plain_repo"
    plain_repo.mkdir()
    (plain_repo / "pyproject.toml").write_text("[project]\nname='plain'\nversion='0.1.0'\n")
    (plain_repo / "app.py").write_text("def hello(): return 'ok'\n")
    assert uses_langchain_chat_models(plain_repo) is False

    node_repo = tmp_path / "node_repo"
    node_repo.mkdir()
    (node_repo / "package.json").write_text('{"name":"node-agent","version":"1.0.0"}')
    (node_repo / "index.js").write_text("console.log('hi');\n")
    assert uses_langchain_chat_models(node_repo) is False

    gateway_job = HarnessJob(
        job_id="job-lc-1",
        run_id="run-lc-1",
        execution="local",
        source={"kind": "archive", "archive_artifact_id": "src-lc"},
        agent={"connector": "auto", "config": {"target_model": "vertex_ai/gemini-3.7-flash"}},
    )
    lc_plan = ba.resolve_environment_plan(
        lc_repo,
        gateway_job,
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "app.py"],
            "interface": {"kind": "http", "port": 8080, "path": "/chat"},
        },
    )
    lc_agent = next(p for p in lc_plan.processes if p.name == lc_plan.control_service)
    assert lc_agent.environment.get("ALK_LANGCHAIN_GATEWAY_MODEL") == "1"

    plain_job = HarnessJob(
        job_id="job-plain-1",
        run_id="run-plain-1",
        execution="local",
        source={"kind": "archive", "archive_artifact_id": "src-plain"},
        agent={"connector": "auto", "config": {"target_model": "vertex_ai/gemini-3.7-flash"}},
    )
    plain_plan = ba.resolve_environment_plan(
        plain_repo,
        plain_job,
        contract_modality="chat",
        contract_interface_kind="http",
        contract_runtime={
            "language": "python",
            "execution": "native",
            "command": ["python", "app.py"],
            "interface": {"kind": "http", "port": 8080, "path": "/chat"},
        },
    )
    plain_agent = next(p for p in plain_plan.processes if p.name == plain_plan.control_service)
    assert "ALK_LANGCHAIN_GATEWAY_MODEL" not in plain_agent.environment


def test_process_runtime_places_langchain_gateway_bootstrap_at_0444(
    tmp_path: Path,
) -> None:
    """Verify spawn_source_process stages langchain_gateway_bootstrap.py and sitecustomize.py at 0444."""
    from fi.alk.harness.bundle_v2 import ProcessUser, SourceProcess

    world_dir = tmp_path / "worlds" / "w0" / "agent"
    build_dir = tmp_path / "build" / "agent"
    build_dir.mkdir(parents=True)

    captured: dict[str, Any] = {}

    class _FakeHandle:
        pid = 12345

        def poll(self):
            return None

    def _fake_runner(argv, *, cwd, env, log_path, user=None, group=None):
        captured["env"] = env
        return _FakeHandle()

    process = SourceProcess(
        name="agent",
        working_directory=".",
        run_command=["python", "-c", "pass"],
        environment={"ALK_LANGCHAIN_GATEWAY_MODEL": "1"},
        user=ProcessUser.SVC_AGENT,
    )
    pr.spawn_source_process(
        process,
        build_dir=build_dir,
        world_dir=world_dir,
        world_index=0,
        port_plan=pr.PortPlan(
            ordinals={"agent": 0},
            job_shared=frozenset(),
            fixed_ports={},
            effective_instances=1,
            degraded_reason=None,
        ),
        configuration_addresses={},
        secret_values={},
        secret_purposes={},
        runner=_fake_runner,
    )

    hook_file = world_dir / "langchain_gateway_bootstrap.py"
    site_file = world_dir / "sitecustomize.py"
    assert hook_file.is_file()
    assert site_file.is_file()
    assert stat.S_IMODE(hook_file.stat().st_mode) == 0o444
    assert stat.S_IMODE(site_file.stat().st_mode) == 0o444
    assert hook_file.read_bytes() == Path(pr.__file__).with_name("langchain_gateway_bootstrap.py").read_bytes()
