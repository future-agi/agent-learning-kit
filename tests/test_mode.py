import pytest

from fi.alk._mode import Execution, ModeError, Telemetry, resolve


def test_defaults():
    mode = resolve(environ={})
    assert mode.execution is Execution.LOCAL
    assert mode.telemetry is Telemetry.AUTO
    assert mode.decided_by == {"execution": "default", "telemetry": "default"}


def test_argument_beats_env():
    assert resolve(telemetry="off", environ={"ALK_TELEMETRY": "on"}).telemetry is Telemetry.OFF


def test_alk_env_beats_legacy():
    assert resolve(environ={"ALK_TELEMETRY": "on", "AGENT_LEARNING_TELEMETRY": "off"}).telemetry is Telemetry.ON


@pytest.mark.parametrize("name,value", [
    ("AGENT_LEARNING_TELEMETRY", "off"),
    ("HARNESS_OBSERVABILITY", "off"),
    ("HARNESS_OBSERVABILITY", "0"),
])
def test_legacy_off_switches_force_off(name, value):
    mode = resolve(environ={name: value})
    assert mode.telemetry is Telemetry.OFF
    assert mode.decided_by["telemetry"] == name


def test_sync_local_maps_to_offline():
    mode = resolve(environ={"AGENT_LEARNING_SYNC": "local"})
    assert mode.telemetry is Telemetry.OFFLINE
    assert mode.decided_by["telemetry"] == "AGENT_LEARNING_SYNC"


@pytest.mark.parametrize("name,choices", [
    ("ALK_TELEMETRY", "auto, on, offline, off"),
    ("ALK_EXECUTION", "local, platform"),
])
def test_invalid_env_value_raises(name, choices):
    with pytest.raises(ModeError, match=f"^{name} must be one of {choices}$"):
        resolve(environ={name: "of"})


def test_values_are_case_and_space_insensitive():
    assert resolve(execution=" Platform ", environ={}).execution is Execution.PLATFORM
    assert resolve(environ={"ALK_TELEMETRY": " OFF "}).telemetry is Telemetry.OFF
