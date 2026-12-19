"""Tests asserting typed adopted-state refusals from setup and ready at validate_once."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from fi.alk.harness import authoring_runtime_validation as validation
from fi.alk.harness.authoring_runtime_validation import RuntimeValidationError
from fi.alk.harness.world.errors import WorldUsageError


def _load_setup_harness():
    path = Path(__file__).with_name("test_chat_readiness.py")
    spec = importlib.util.spec_from_file_location("_test_chat_readiness_helper", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._setup_validate_once_harness


_setup_validate_once_harness = _load_setup_harness()


class _AdoptedStateRefusal(WorldUsageError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _run_validate_once_with_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scenario: SimpleNamespace,
) -> tuple[RuntimeValidationError, Path]:
    from fi.alk.harness.job import RuntimeRequirements

    harness = _setup_validate_once_harness(
        tmp_path,
        monkeypatch,
        target_url="http://127.0.0.1:8080/chat",
        scenario_entries=[(scenario.scenario_key, "hello")],
        scenarios=[scenario],
    )
    job = SimpleNamespace(
        source=SimpleNamespace(kind=None),
        agent=SimpleNamespace(secret_refs={}),
        metadata={"generic_harness_v1": True},
        scenario_count=1,
        runtime=RuntimeRequirements(),
        seed=0,
    )
    with pytest.raises(RuntimeValidationError) as exc_info:
        asyncio.run(
            validation.validate_once(
                job,
                harness.source,
                harness.authoring,
                secrets_path=harness.secrets,
                local_runtime=True,
            )
        )
    return exc_info.value, harness.authoring


def test_validate_once_preserves_adopted_state_refusal_from_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _refusing_setup(_world) -> None:
        raise _AdoptedStateRefusal(
            "adopted_state_non_json",
            "adopted state must be plain JSON",
        )

    scenario = SimpleNamespace(
        scenario_key="sc-setup-refusal",
        setup=_refusing_setup,
        ready=lambda _world: True,
    )

    err, authoring = _run_validate_once_with_scenario(
        tmp_path, monkeypatch, scenario=scenario
    )

    assert err.failure is not None
    assert err.failure.code == "adopted_state_non_json"
    assert err.failure.details["scenario_key"] == "sc-setup-refusal"
    assert err.failure.details["phase"] == "setup"
    assert "adopted_state_non_json" in str(err)
    passed_file = authoring / "generic-harness" / "setup-checks-passed.json"
    assert not passed_file.exists() or "sc-setup-refusal" not in passed_file.read_text()


def test_validate_once_preserves_adopted_state_refusal_from_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _refusing_ready(_world) -> bool:
        raise _AdoptedStateRefusal(
            "adopted_state_read_only",
            "adopted state cannot be mutated in ready",
        )

    scenario = SimpleNamespace(
        scenario_key="sc-ready-refusal",
        setup=lambda _world: None,
        ready=_refusing_ready,
    )

    err, authoring = _run_validate_once_with_scenario(
        tmp_path, monkeypatch, scenario=scenario
    )

    assert err.failure is not None
    assert err.failure.code == "adopted_state_read_only"
    assert err.failure.details["scenario_key"] == "sc-ready-refusal"
    assert err.failure.details["phase"] == "ready"
    assert "adopted_state_read_only" in str(err)
    passed_file = authoring / "generic-harness" / "setup-checks-passed.json"
    assert not passed_file.exists() or "sc-ready-refusal" not in passed_file.read_text()
