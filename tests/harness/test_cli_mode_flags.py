import os

import pytest

from fi.alk import _mode
from fi.alk.harness import cli


@pytest.fixture(autouse=True)
def isolated_mode(monkeypatch):
    monkeypatch.setattr(os, "environ", {
        name: value for name, value in os.environ.items()
        if name not in {
            "ALK_EXECUTION", "ALK_TELEMETRY", "AGENT_LEARNING_TELEMETRY",
            "HARNESS_OBSERVABILITY", "AGENT_LEARNING_SYNC", "ALK_REPOSITORY_ENV_NAMES",
            *_mode.PLATFORM_KEY_NAMES,
        }
    })

    async def noop(args):
        return 0

    monkeypatch.setattr(cli, "_run", noop)


def test_local_only_exports_off():
    assert cli.main(["run", "--name", "x", "--local-only"]) == 0
    assert os.environ["ALK_EXECUTION"] == "local"
    assert os.environ["ALK_TELEMETRY"] == "off"
    assert os.environ["AGENT_LEARNING_TELEMETRY"] == "off"


def test_cli_rejects_unknown_on_value():
    with pytest.raises(SystemExit) as error:
        cli.main(["run", "--name", "x", "--on", "cloud"])
    assert error.value.code == 2


def test_local_only_conflicts_with_on_platform():
    with pytest.raises(SystemExit) as error:
        cli.main(["run", "--name", "x", "--local-only", "--on", "platform"])
    assert error.value.code == 2


@pytest.mark.parametrize("telemetry", ["auto", "on", "offline"])
def test_local_only_conflicts_with_telemetry(telemetry):
    with pytest.raises(SystemExit) as error:
        cli.main(["run", "--name", "x", "--local-only", "--telemetry", telemetry])
    assert error.value.code == 2


def test_env_invalid_value_exits_2(monkeypatch, capsys):
    monkeypatch.setenv("ALK_TELEMETRY", "bogus")
    assert cli.main(["run", "--name", "x"]) == 2
    assert "must be one of" in capsys.readouterr().err


def test_configure_accepts_mode(monkeypatch):
    from fi.alk import config, configure

    monkeypatch.setattr(config, "_CONFIG", config.AgentLearningConfig())
    configure(telemetry="offline")
    assert _mode.current().telemetry is _mode.Telemetry.OFFLINE
    assert os.environ["AGENT_LEARNING_SYNC"] == "local"


@pytest.mark.parametrize("stage,required", [("run", ["--name", "x"]), ("simulate", ["--name", "x"]), ("auto", ["--path", "."])])
def test_mode_flags_available(stage, required):
    args = cli.build_parser().parse_args([stage, *required, "--on", "local", "--telemetry", "off"])
    assert args.on == "local"
    assert args.telemetry == "off"
