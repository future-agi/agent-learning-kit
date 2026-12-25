"""Regression tests for Bug #18: static rejection and local check_ready parity for authoring-only world attrs."""

from __future__ import annotations

import pytest

from fi.alk.harness.catalogue import Catalogue, SubGoal
from fi.alk.harness.folder import check_ready
from fi.alk.harness.scenario import AUTHORING_ONLY_WORLD_ATTRS, Scenario, validate_scenario


def _catalogue() -> Catalogue:
    return Catalogue(
        sub_goals=[
            SubGoal(
                name="task_done",
                what="The agent completes the requested task.",
                kind="deterministic",
            )
        ]
    )


def _scenario(*, setup_code: str = "", ready_code: str = "") -> Scenario:
    return Scenario(
        name="clinic_triage_check",
        tests="Verifies clinic triage readiness.",
        instruction="Verify clinic triage state.",
        sub_goals=["task_done"],
        solution=[
            {"tool": "lookup_patient", "args": {}},
            {"tool": "check_triage", "args": {}},
        ],
        setup_code=setup_code,
        ready_code=ready_code,
    )


@pytest.mark.parametrize(
    ("code", "expected_attr"),
    [
        ("def ready(world):\n    world.runtime_tools.clear()\n    return None\n", "runtime_tools"),
        ("def ready(world):\n    return None if world.handlers else 'missing'\n", "handlers"),
        ("def ready(world):\n    getattr(world, 'runtime_tools')\n    return None\n", "runtime_tools"),
        ("def ready(w):\n    w.runtime_tools.clear()\n    return None\n", "runtime_tools"),
        ("def ready(world):\n    return world.endpoint_for('x')\n", "endpoint_for"),
        ("def ready(world):\n    return world.forward('x')\n", "forward"),
        ("def ready(world):\n    return world.local_runtime_tools\n", "local_runtime_tools"),
    ],
)
def test_validate_scenario_rejects_authoring_only_world_attrs_in_ready_code(
    code: str, expected_attr: str
) -> None:
    problems = validate_scenario(_scenario(ready_code=code), _catalogue(), {})
    assert any(expected_attr in problem and "ready_code" in problem for problem in problems), problems


def test_validate_scenario_rejects_authoring_only_world_attrs_in_setup_code() -> None:
    code = "def setup(world):\n    world.runtime_tools.clear()\n"
    problems = validate_scenario(_scenario(setup_code=code), _catalogue(), {})
    assert any("runtime_tools" in problem and "setup_code" in problem for problem in problems), problems


def test_validate_scenario_accepts_valid_runtime_world_methods() -> None:
    ready_code = (
        "def ready(world):\n"
        "    state = world.state()\n"
        "    _ = world.read_file('notes.txt')\n"
        "    _ = world.query('SELECT 1')\n"
        "    _ = world.request('target_http', 'GET', '/health')\n"
        "    _ = world.observe('status', {})\n"
        "    return None if state else 'empty'\n"
    )
    problems = validate_scenario(_scenario(ready_code=ready_code), _catalogue(), {})
    assert problems == []


def test_check_ready_hides_authoring_only_attrs_on_local_world_proxy() -> None:
    class _FakeLocalGeneratedWorld:
        def __init__(self) -> None:
            self.runtime_tools = {"t": object()}
            self.local_runtime_tools = {"t": object()}
            self.handlers = {"h": object()}
            self._state = {"patients": [{"id": "P1"}]}

        def state(self):
            return self._state

        def endpoint_for(self, name: str) -> str:
            return f"http://localhost/{name}"

        def forward(self, name: str) -> None:
            return None

    world = _FakeLocalGeneratedWorld()

    # Valid world.state() access works cleanly.
    ok_scenario = _scenario(
        ready_code="def ready(world):\n    return None if world.state()['patients'] else 'empty'\n"
    )
    ok_outcome = check_ready(ok_scenario, world)  # type: ignore[arg-type]
    assert ok_outcome.ok is True
    assert ok_outcome.broken is False

    # Dynamic/aliased access to every authoring-only attribute fails immediately as broken (AttributeError).
    for attr in sorted(AUTHORING_ONLY_WORLD_ATTRS):
        bad_scenario = _scenario(
            ready_code=(
                "def ready(world):\n"
                f"    key = ''.join({list(attr)!r})\n"
                "    _ = getattr(world, key)\n"
                "    return None\n"
            )
        )
        outcome = check_ready(bad_scenario, world)  # type: ignore[arg-type]
        assert outcome.ok is False, attr
        assert outcome.broken is True, attr
        assert "AttributeError" in outcome.said, outcome.said
