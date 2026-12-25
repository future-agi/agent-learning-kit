from __future__ import annotations

import builtins
import json
import os
import sys
import types
from pathlib import Path

import pytest

from fi import agentcc
from fi.alk import _mode
from fi.alk.harness import backends, cli
from fi.alk.harness.provision import ProvisionedEnvironment

EXPECTED_MESSAGE = (
    "no model key: gemini-3.7-flash runs through Agent Command Center, and AGENTCC_API_KEY is not set.\n"
    "Run `export AGENTCC_API_KEY=...` and try again"
)


class _ReachedStage(Exception):
    pass


@pytest.fixture(autouse=True)
def _clean_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    stripped = {
        "AGENTCC_API_KEY",
        "AGENTCC_BASE_URL",
        "ALK_AUTHORING_GATEWAY_API_KEY",
        "ALK_SPEND_JOURNAL",
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "ALK_HARNESS",
        "ALK_HARNESS_MODEL",
        "ALK_GOOGLE_ADK_EXPLICITLY_APPROVED_BY_USER",
        "ALK_EXECUTION",
        "ALK_TELEMETRY",
        "AGENT_LEARNING_TELEMETRY",
        "ALK_HOSTED_EXECUTION",
        "ALK_REPOSITORY_ENV_NAMES",
        *_mode.PLATFORM_KEY_NAMES,
    }
    for name in stripped:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(agentcc, "_keeps_authoring_ledger", False)


@pytest.mark.parametrize("command", ["auto", "author", "understand", "build", "scenarios"])
def test_model_commands_exit_2_without_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    source = tmp_path / "agent"
    source.mkdir()
    out = tmp_path / "out"

    if command in {"build", "scenarios"}:
        out.mkdir()
        (out / "session.json").write_text(json.dumps({"source": str(source)}), encoding="utf-8")

    def forbid_prompt(*_args, **_kwargs):
        pytest.fail("must not prompt for a model key on stdin")

    def forbid_stage(*_args, **_kwargs):
        pytest.fail(f"{command} must stop before starting any stage")

    monkeypatch.setattr(builtins, "input", forbid_prompt)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "open_stage", forbid_stage)
    monkeypatch.setattr(cli, "build_stage", forbid_stage)
    monkeypatch.setattr(cli, "scenario_stage", forbid_stage)
    monkeypatch.setattr(cli, "_auto_stages", forbid_stage)

    argv_by_command = {
        "auto": ["auto", "--path", str(source), "--out", str(out)],
        "author": ["author", "--path", str(source), "--out", str(out)],
        "understand": ["understand", "--name", "demo", "--path", str(source), "--out", str(out)],
        "build": ["build", "--name", "demo", "--out", str(out)],
        "scenarios": ["scenarios", "--name", "demo", "--out", str(out)],
    }

    assert cli.main(argv_by_command[command]) == 2
    assert capsys.readouterr().err.strip() == EXPECTED_MESSAGE
    if command in {"auto", "author", "understand"}:
        assert not out.exists()


@pytest.mark.parametrize("command", ["auto", "understand", "build", "scenarios"])
def test_model_commands_load_agent_dotenv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    source = tmp_path / "agent"
    source.mkdir()
    (source / ".env").write_text("AGENTCC_API_KEY=dotenv-test-key\n", encoding="utf-8")
    out = tmp_path / "out"

    if command == "auto":
        monkeypatch.setenv("ALK_LEGACY_LANE", "1")
        seen: list[str | None] = []

        async def fake_auto_stages(*_args, **_kwargs) -> int:
            seen.append(os.environ.get("AGENTCC_API_KEY"))
            return 0

        monkeypatch.setattr(cli, "_auto_stages", fake_auto_stages)
        assert cli.main(["auto", "--path", str(source), "--out", str(out)]) == 0
        assert seen == ["dotenv-test-key"]
        return

    if command == "understand":
        seen = []

        def stop_at_stage(*_args, **_kwargs):
            seen.append(os.environ.get("AGENTCC_API_KEY"))
            raise _ReachedStage

        monkeypatch.setattr(cli, "open_stage", stop_at_stage)
        with pytest.raises(_ReachedStage):
            cli.main(["understand", "--name", "demo", "--path", str(source), "--out", str(out)])
        assert seen == ["dotenv-test-key"]
        return

    out.mkdir()
    (out / "session.json").write_text(json.dumps({"source": str(source)}), encoding="utf-8")
    rc = cli.main([command, "--name", "demo", "--out", str(out)])
    err = capsys.readouterr().err
    assert rc == 1
    assert "No contract at" in err
    assert "no model key:" not in err
    assert os.environ.get("AGENTCC_API_KEY") == "dotenv-test-key"


def test_blank_key_in_dotenv_still_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "agent"
    source.mkdir()
    (source / ".env").write_text("AGENTCC_API_KEY=   \n", encoding="utf-8")
    out = tmp_path / "out"

    assert cli.main(["auto", "--path", str(source), "--out", str(out)]) == 2
    assert capsys.readouterr().err.strip() == EXPECTED_MESSAGE
    assert not out.exists()


def test_gateway_env_pair_satisfies_model_key_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "agent"
    source.mkdir()
    out = tmp_path / "out"
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", "https://gateway.example")
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", "gateway-test-key")
    monkeypatch.setenv("ALK_LEGACY_LANE", "1")
    called = []

    async def fake_auto_stages(*_args, **_kwargs) -> int:
        called.append(True)
        return 0

    monkeypatch.setattr(cli, "_auto_stages", fake_auto_stages)
    assert cli.main(["auto", "--path", str(source), "--out", str(out)]) == 0
    assert called == [True]


def test_custom_model_flag_named_in_missing_key_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "agent"
    source.mkdir()

    assert (
        cli.main(
            [
                "understand",
                "--name",
                "demo",
                "--path",
                str(source),
                "--model",
                "gemini-4-flash",
            ]
        )
        == 2
    )
    assert capsys.readouterr().err.strip() == (
        "no model key: gemini-4-flash runs through Agent Command Center, and AGENTCC_API_KEY is not set.\n"
        "Run `export AGENTCC_API_KEY=...` and try again"
    )


def test_alk_harness_model_without_key_exits_2(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = tmp_path / "agent"
    source.mkdir()
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-3.7-flash")

    assert cli.main(["auto", "--path", str(source), "--out", str(tmp_path / "out")]) == 2
    assert "AGENTCC_API_KEY" in capsys.readouterr().err


def test_platform_submit_auto_does_not_require_local_model_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fi.alk.harness import submit as submit_module

    source = tmp_path / "agent"
    source.mkdir()
    monkeypatch.setenv("FI_API_KEY", "shell-key")
    monkeypatch.setenv("FI_SECRET_KEY", "shell-secret")
    submitted = []

    async def fake_submit(**kwargs) -> int:
        submitted.append(kwargs["source"])
        return 0

    monkeypatch.setattr(submit_module, "submit", fake_submit)
    assert (
        cli.main(
            [
                "auto",
                "--path",
                str(source),
                "--out",
                str(tmp_path / "out"),
                "--on",
                "platform",
            ]
        )
        == 0
    )
    assert submitted == [source.resolve()]


def test_sessions_runs_without_model_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["sessions", "--out", str(tmp_path)]) == 0
    assert "no model key:" not in capsys.readouterr().err


def test_ui_runs_without_model_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    served: list[tuple[str, int, str | None]] = []

    async def fake_serve_async(*, host: str, port: int, sessions_dir: str | None) -> int:
        served.append((host, port, sessions_dir))
        return 0

    fake_module = types.ModuleType("fi.alk.harness.ui.server")
    fake_module.serve_async = fake_serve_async  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fi.alk.harness.ui.server", fake_module)

    assert cli.main(["ui", "--host", "127.0.0.1", "--port", "8799", "--sessions-dir", str(tmp_path)]) == 0
    assert served == [("127.0.0.1", 8799, str(tmp_path))]
    assert "no model key:" not in capsys.readouterr().err


def test_gate_runs_without_model_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fi.alk.harness import launch_gate

    monkeypatch.setattr(launch_gate, "audit_run", lambda *_args, **_kwargs: {"passed": True})
    assert cli.main(["gate", "--run-dir", str(tmp_path)]) == 0
    assert "no model key:" not in capsys.readouterr().err


def test_environment_status_and_down_run_without_model_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = tmp_path / "session"
    ProvisionedEnvironment(
        source=str(tmp_path),
        compose_file=str(tmp_path / "compose.yml"),
        project="demo-env",
        running=True,
    ).save(out)

    assert cli.main(["environment", "status", "--out", str(out)]) == 0
    captured = capsys.readouterr()
    assert "state: running" in captured.out
    assert "no model key:" not in captured.err

    monkeypatch.setattr("fi.alk.harness.provision.stop", lambda _destination: True)
    assert cli.main(["environment", "down", "--out", str(out)]) == 0
    captured = capsys.readouterr()
    assert "environment stopped:" in captured.out
    assert "no model key:" not in captured.err


def test_backends_resolve_still_works_without_model_key() -> None:
    backend = backends.resolve()
    assert backend.name == "claude"
    assert backend.can_drive(backend.default_model) is False
