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


def test_legacy_off_switch_forces_off():
    mode = resolve(environ={"AGENT_LEARNING_TELEMETRY": "off"})
    assert mode.telemetry is Telemetry.OFF
    assert mode.decided_by["telemetry"] == "AGENT_LEARNING_TELEMETRY"


@pytest.mark.parametrize("value", ["off", "0"])
def test_harness_observability_only_controls_tracing(value):
    # The platform sets it off in every hosted sandbox; it must not switch off the mark hook or reporting.
    assert resolve(environ={"HARNESS_OBSERVABILITY": value}).telemetry is Telemetry.AUTO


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


@pytest.mark.parametrize("arguments,message", [
    ({"telemetry": "on"}, "telemetry=on needs FI_API_KEY and FI_SECRET_KEY"),
    ({"execution": "platform"}, "--on platform needs FI_API_KEY and FI_SECRET_KEY"),
])
def test_require_keys_on_without_keys(arguments, message):
    from fi.alk._mode import require_keys

    with pytest.raises(ModeError, match=message):
        require_keys(resolve(**arguments, environ={}), environ={})


@pytest.mark.parametrize("api,secret", [
    ("HARNESS_PLATFORM_API_KEY", "HARNESS_PLATFORM_SECRET_KEY"),
    ("FI_API_KEY", "FI_SECRET_KEY"),
    ("FUTURE_AGI_API_KEY", "AGENT_LEARNING_SECRET_KEY"),
])
def test_keys_present_requires_both_non_repository_names(api, secret):
    from fi.alk._mode import keys_present

    env = {api: "test-key", secret: "test-secret"}
    assert keys_present(env)
    assert not keys_present({api: "test-key"})
    env["ALK_REPOSITORY_ENV_NAMES"] = secret
    assert not keys_present(env)


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_env_value_is_unset(blank):
    # CI passes `ALK_TELEMETRY: ${{ vars.ALK_TELEMETRY }}` through as "" when the variable is not defined.
    assert resolve(environ={"ALK_TELEMETRY": blank, "ALK_EXECUTION": blank}) == resolve(environ={})
    mode = resolve(environ={"ALK_TELEMETRY": blank, "AGENT_LEARNING_TELEMETRY": "off"})
    assert mode.telemetry is Telemetry.OFF
    assert mode.decided_by["telemetry"] == "AGENT_LEARNING_TELEMETRY"
