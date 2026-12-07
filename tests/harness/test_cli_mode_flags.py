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
            "ALK_HOSTED_EXECUTION",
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


@pytest.mark.parametrize("opt_in", [["--telemetry", "auto"], "env"])
def test_notice_printed_once_on_keyed_auto(monkeypatch, capsys, opt_in):
    monkeypatch.setenv("FI_API_KEY", "test-key")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    monkeypatch.setenv("HARNESS_PLATFORM_URL", "https://user:password@report.example/path?token=private")
    if opt_in == "env":
        monkeypatch.setenv("ALK_TELEMETRY", "auto")
        opt_in = []
    assert cli.main(["run", "--name", "x", *opt_in]) == 0
    assert capsys.readouterr().err.splitlines() == [
        "Reporting to report.example · use --local-only to stop"
    ]


@pytest.mark.parametrize("mode,keys", [("off", True), ("offline", True), ("on", True), ("auto", False)])
def test_no_notice_when_off_or_no_keys(monkeypatch, capsys, mode, keys):
    if keys:
        monkeypatch.setenv("FI_API_KEY", "test-key")
        monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    assert cli.main(["run", "--name", "x", "--telemetry", mode]) == 0
    assert "Reporting to" not in capsys.readouterr().err


def _subcommands():
    parser = cli.build_parser()
    sub = next(action for action in parser._actions if action.choices and "run" in action.choices)
    return {name: one for name, one in sub.choices.items() if name not in {"sessions", "list"}}


@pytest.mark.parametrize("stage", sorted(_subcommands()))
def test_every_harness_subcommand_takes_the_mode_flags(stage):
    options = _subcommands()[stage]._option_string_actions
    assert {"--on", "--telemetry", "--local-only"} <= set(options)


def test_author_local_only_exports_no_traces(monkeypatch, tmp_path):
    from fi.alk.harness import observability

    monkeypatch.setenv("FI_API_KEY", "test-key")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    seen = []

    async def authoring(args):
        seen.append((args.authoring_only, observability.enabled()))
        return 0

    monkeypatch.setattr(cli, "_auto", authoring)
    monkeypatch.setattr(cli, "build_parser", _rebinding(cli.build_parser, authoring))
    assert cli.main(["author", "--path", str(tmp_path), "--out", str(tmp_path / "out"), "--local-only"]) == 0
    assert seen == [(True, False)]
    assert os.environ["ALK_TELEMETRY"] == "off"


def _rebinding(build, run):
    """build_parser binds `_auto` at definition time; point the author stage at the stub."""
    def rebuilt():
        parser = build()
        sub = next(action for action in parser._actions if action.choices and "author" in action.choices)
        sub.choices["author"].set_defaults(run=run)
        return parser
    return rebuilt


@pytest.mark.parametrize("argv", [["run", "--name", "x"], ["simulate", "--name", "x"], ["author", "--path", ".", "--out", "o"]])
@pytest.mark.parametrize("via_env", [False, True])
def test_on_platform_outside_auto_fails_clearly(argv, monkeypatch, capsys, via_env):
    if via_env:
        monkeypatch.setenv("ALK_EXECUTION", "platform")
    else:
        argv = [*argv, "--on", "platform"]
    with pytest.raises(SystemExit) as error:
        cli.main(argv)
    assert error.value.code == 2
    assert "`--on platform` is only supported by `harness auto`" in capsys.readouterr().err


def test_hosted_execution_can_run_the_local_worker_command(monkeypatch):
    monkeypatch.setenv("ALK_HOSTED_EXECUTION", "1")
    monkeypatch.setenv("FI_API_KEY", "test-key")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    assert cli.main(["run", "--name", "x"]) == 0
    assert os.environ["ALK_EXECUTION"] == "platform"


def test_keyed_default_says_the_run_stays_local_and_how_to_opt_in(monkeypatch, capsys):
    monkeypatch.setenv("FI_API_KEY", "test-key")
    monkeypatch.setenv("FI_SECRET_KEY", "test-secret")
    assert cli.main(["run", "--name", "x"]) == 0
    assert capsys.readouterr().err.splitlines() == [
        "This run stays local · use --telemetry auto to report it to Future AGI"
    ]
    assert os.environ["ALK_TELEMETRY"] == "offline"


def test_unkeyed_default_prints_nothing(capsys):
    assert cli.main(["run", "--name", "x"]) == 0
    assert capsys.readouterr().err == ""
