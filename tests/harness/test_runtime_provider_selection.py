"""Tests for selectable RuntimeProvider registration, validation, CLI, and executor wiring."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import cli, executor, local_certified_runtime
from fi.alk.harness.bundle import EnvironmentBundle
from fi.alk.harness.job import (
    AgentConnection,
    ExecutionMode,
    HarnessJob,
    RepositorySource,
    SourceKind,
)
from fi.alk.harness.runtime import (
    DEFAULT_RUNTIME_PROVIDER,
    RUNTIME_PROVIDER_ENV,
    EnvironmentRuntime,
    RuntimeEndpoint,
    RuntimeProviderError,
    RuntimeState,
    available_runtime_providers,
    register_runtime_provider,
    resolve_runtime_provider,
    unregister_runtime_provider,
    validate_runtime_provider,
)


class _RecordingProvider:
    """Minimal valid RuntimeProvider that records lifecycle calls."""

    def __init__(self, name: str = "recording") -> None:
        self.name = name
        self.calls: list[str] = []

    async def provision(
        self,
        bundle: EnvironmentBundle,
        *,
        source: Path,
        work_directory: Path,
        contract=None,
    ) -> EnvironmentRuntime:
        self.calls.append("provision")
        return EnvironmentRuntime(
            runtime_id="rt-recording-1",
            provider=self.name,
            bundle_digest=getattr(bundle, "digest", "sha256:test"),
            state=RuntimeState.READY,
            endpoints={
                "agent": RuntimeEndpoint(
                    capability="agent",
                    protocol="http",
                    address="http://127.0.0.1:9000",
                )
            },
        )

    async def reset(
        self,
        env_runtime: EnvironmentRuntime,
        *,
        work_directory: Path,
        keep_processes: bool = False,
    ) -> None:
        self.calls.append("reset")

    async def healthy(
        self, env_runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> bool:
        self.calls.append("healthy")
        return True

    async def close(
        self, env_runtime: EnvironmentRuntime, *, work_directory: Path
    ) -> None:
        self.calls.append("close")


def _sample_job(source: Path, *, generic: bool = True) -> HarnessJob:
    return HarnessJob(
        job_id="job-rp-1",
        run_id="run-rp-1",
        execution=ExecutionMode.LOCAL,
        source=RepositorySource(
            kind=SourceKind.LOCAL_REPOSITORY,
            local_path=str(source),
        ),
        agent=AgentConnection(connector="auto"),
        scenario_count=1,
        metadata={"agent_name": "demo", "generic_harness_v1": generic},
    )


def test_default_runtime_provider_is_local(monkeypatch):
    monkeypatch.delenv(RUNTIME_PROVIDER_ENV, raising=False)
    name, provider = resolve_runtime_provider()
    assert name == DEFAULT_RUNTIME_PROVIDER == "local"
    assert provider is None
    assert DEFAULT_RUNTIME_PROVIDER in available_runtime_providers()


def test_register_and_select_named_provider_by_arg_and_env(monkeypatch):
    monkeypatch.delenv(RUNTIME_PROVIDER_ENV, raising=False)
    created: list[_RecordingProvider] = []

    def factory() -> _RecordingProvider:
        inst = _RecordingProvider("custom-k8s")
        created.append(inst)
        return inst

    register_runtime_provider("custom-k8s", factory)
    try:
        assert "custom-k8s" in available_runtime_providers()

        monkeypatch.setenv(RUNTIME_PROVIDER_ENV, "custom-k8s")
        name_env, prov_env = resolve_runtime_provider()
        assert name_env == "custom-k8s"
        assert isinstance(prov_env, _RecordingProvider)

        name_override, prov_override = resolve_runtime_provider("local")
        assert name_override == "local"
        assert prov_override is None

        monkeypatch.delenv(RUNTIME_PROVIDER_ENV, raising=False)
        name_explicit, prov_explicit = resolve_runtime_provider("custom-k8s")
        assert name_explicit == "custom-k8s"
        assert isinstance(prov_explicit, _RecordingProvider)
        assert len(created) == 2
    finally:
        unregister_runtime_provider("custom-k8s")


def test_register_rejects_invalid_reserved_and_duplicate_names():
    with pytest.raises(RuntimeProviderError) as bad_name:
        register_runtime_provider("Bad Name!", _RecordingProvider)
    assert bad_name.value.code == "invalid_runtime_provider_name"

    with pytest.raises(RuntimeProviderError) as reserved:
        register_runtime_provider("local", _RecordingProvider)
    assert reserved.value.code == "reserved_runtime_provider_name"

    register_runtime_provider("dup-test", _RecordingProvider)
    try:
        with pytest.raises(RuntimeProviderError) as dup:
            register_runtime_provider("dup-test", _RecordingProvider)
        assert dup.value.code == "duplicate_runtime_provider"

        register_runtime_provider("dup-test", _RecordingProvider, replace=True)
    finally:
        unregister_runtime_provider("dup-test")


def test_unknown_and_incompatible_providers_fail_fast():
    with pytest.raises(RuntimeProviderError) as unknown:
        resolve_runtime_provider("nonexistent-provider")
    assert unknown.value.code == "unknown_runtime_provider"
    assert "nonexistent-provider" in str(unknown.value)

    class _MissingClose:
        name = "broken"

        async def provision(self, *args, **kwargs): ...
        async def reset(self, *args, **kwargs): ...
        async def healthy(self, *args, **kwargs): ...

    with pytest.raises(RuntimeProviderError) as missing:
        validate_runtime_provider(_MissingClose())
    assert missing.value.code == "incompatible_runtime_provider"
    assert "close" in str(missing.value)

    class _SyncProvision:
        name = "sync-only"

        def provision(self, *args, **kwargs): ...
        async def reset(self, *args, **kwargs): ...
        async def healthy(self, *args, **kwargs): ...
        async def close(self, *args, **kwargs): ...

    with pytest.raises(RuntimeProviderError) as sync_only:
        validate_runtime_provider(_SyncProvision())
    assert sync_only.value.code == "incompatible_runtime_provider"
    assert "provision" in str(sync_only.value)

    class _BlankName(_RecordingProvider):
        def __init__(self) -> None:
            super().__init__(name="   ")

    with pytest.raises(RuntimeProviderError) as blank:
        validate_runtime_provider(_BlankName())
    assert blank.value.code == "incompatible_runtime_provider"


def test_executor_rejects_unknown_provider_before_authoring_or_provisioning(
    tmp_path, monkeypatch
):
    source = tmp_path / "repo"
    source.mkdir()
    output = tmp_path / "out"
    called = {"auto": 0, "certified": 0}

    async def fake_auto(args):
        called["auto"] += 1
        return 0

    async def fake_certified(*args, **kwargs):
        called["certified"] += 1
        return 0, 1

    monkeypatch.setattr(cli, "_auto", fake_auto)
    monkeypatch.setattr(local_certified_runtime, "run_local_certified", fake_certified)

    with pytest.raises(RuntimeProviderError) as exc_info:
        asyncio.run(
            executor.HarnessExecutor().run(
                _sample_job(source),
                source=source,
                output=output,
                runtime_provider="does-not-exist",
            )
        )
    assert exc_info.value.code == "unknown_runtime_provider"
    assert called == {"auto": 0, "certified": 0}


def test_executor_passes_selected_provider_and_lifecycle_runs(tmp_path, monkeypatch):
    source = tmp_path / "repo"
    source.mkdir()
    output = tmp_path / "out"
    output.mkdir()
    provider = _RecordingProvider("custom-sim")
    captured: dict[str, object] = {}

    register_runtime_provider("custom-sim", lambda: provider)
    try:

        async def fake_auto(args):
            return 0

        async def fake_certified(job, *, source, authoring, runtime_provider=None):
            captured["provider"] = runtime_provider
            assert runtime_provider is provider
            rt = await runtime_provider.provision(
                SimpleNamespace(digest="sha256:abc"),
                source=source,
                work_directory=authoring,
            )
            assert await runtime_provider.healthy(rt, work_directory=authoring) is True
            await runtime_provider.close(rt, work_directory=authoring)
            return 0, 1

        monkeypatch.setattr(cli, "_auto", fake_auto)
        monkeypatch.setattr(
            local_certified_runtime, "run_local_certified", fake_certified
        )

        status = asyncio.run(
            executor.HarnessExecutor(runtime_provider="custom-sim").run(
                _sample_job(source),
                source=source,
                output=output,
            )
        )
        assert status.stage.value == "completed"
        assert captured["provider"] is provider
        assert provider.calls == ["provision", "healthy", "close"]
    finally:
        unregister_runtime_provider("custom-sim")


def test_cli_parser_and_auto_fail_fast_on_unknown_runtime_provider(
    tmp_path, capsys, monkeypatch
):
    parser = cli.build_parser()
    parsed = parser.parse_args(
        ["auto", "--path", str(tmp_path), "--runtime-provider", "custom-k8s"]
    )
    assert parsed.runtime_provider == "custom-k8s"

    exec_called = {"run": 0}

    async def fail_if_called(*args, **kwargs):
        exec_called["run"] += 1
        raise AssertionError(
            "HarnessExecutor.run must not be called on unknown provider"
        )

    monkeypatch.setattr(executor.HarnessExecutor, "run", fail_if_called)

    ns = argparse.Namespace(
        path=str(tmp_path),
        name="demo",
        kind="repo",
        out=str(tmp_path / "out"),
        count=1,
        model=None,
        run_model=None,
        certified=True,
        parallelism=1,
        secret_env=[],
        egress_host=[],
        runtime_provider="unknown-cli-provider",
    )
    rc = asyncio.run(cli._auto(ns))
    captured = capsys.readouterr()
    assert rc == 2
    assert "unknown-cli-provider" in captured.err
    assert exec_called["run"] == 0
