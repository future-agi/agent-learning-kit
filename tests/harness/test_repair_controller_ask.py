from __future__ import annotations

from pathlib import Path

import pytest

from fi.alk.harness.diagnostics import (
    DiagnosticLocation,
    HarnessDiagnostic,
    RepairOwner,
)
from fi.alk.harness.failure_reasons import FailureReason, ReasonCode
from fi.alk.harness.generated_runtime import _NATIVE_PYTHONS
from fi.alk.harness.input_requests import (
    InputAnswer,
    InputPolicy,
    InputType,
    NODE_LOCKFILE_OPTIONS,
    question_id,
)
from fi.alk.harness.job import HarnessStage
from fi.alk.harness.repair_controller import (
    CandidateObservation,
    RepairAction,
    RepairBudgets,
    RepairController,
    RepairPhase,
)


def _source_observation(
    candidate_hash: str = "cand-1", code: str = "tool_schema_mismatch"
) -> CandidateObservation:
    return CandidateObservation(
        candidate_hash=candidate_hash,
        phase=RepairPhase.RUNTIME,
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.BUILDING_ENVIRONMENT,
                component="runtime",
                code=code,
                message="source issue",
            ),
        ),
    )


def _write_pyproject_with_extras(root: Path, extras: list[str]) -> None:
    lines = ["[project]", 'name = "demo"', "[project.optional-dependencies]"]
    for extra in extras:
        lines.append(f'{extra} = ["httpx>=0.27"]')
    (root / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    (
        "reason_factory",
        "expected_type",
        "expected_subject",
        "expected_secret",
        "expected_options",
    ),
    [
        (
            lambda _root: FailureReason(
                code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
                owner=RepairOwner.SOURCE,
                candidates=("AMAP_API_KEY",),
                evidence=(
                    DiagnosticLocation(source_path="trip_planner/tools.py", line=18),
                ),
            ),
            InputType.SUPPLY_MISSING_ENV_VAR,
            "AMAP_API_KEY",
            True,
            (),
        ),
        (
            lambda _root: FailureReason(
                code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
                owner=RepairOwner.SOURCE,
                candidates=("APP_REGION",),
                evidence=(DiagnosticLocation(source_path="app/config.py", line=9),),
            ),
            InputType.SUPPLY_MISSING_ENV_VAR,
            "APP_REGION",
            False,
            (),
        ),
        (
            lambda _root: FailureReason(
                code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
                owner=RepairOwner.SOURCE,
                candidates=("main_cli.py", "main_server.py"),
            ),
            InputType.CHOOSE_ENTRYPOINT,
            "entrypoint",
            False,
            ("main_cli.py", "main_server.py"),
        ),
        (
            lambda _root: FailureReason(
                code=ReasonCode.CALLBACK_ENTRYPOINT_AMBIGUOUS,
                owner=RepairOwner.SOURCE,
                candidates=("app_a:agent_callback", "app_b:agent_callback"),
            ),
            InputType.CHOOSE_ENTRYPOINT,
            "entrypoint",
            False,
            ("app_a:agent_callback", "app_b:agent_callback"),
        ),
        (
            lambda _root: FailureReason(
                code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
                owner=RepairOwner.SOURCE,
            ),
            InputType.CHOOSE_BUILD_OVERRIDE,
            "node_lockfile",
            False,
            NODE_LOCKFILE_OPTIONS,
        ),
        (
            lambda _root: FailureReason(
                code=ReasonCode.PYTHON_VERSION_UNSUPPORTED,
                owner=RepairOwner.SOURCE,
            ),
            InputType.CHOOSE_BUILD_OVERRIDE,
            "python_version",
            False,
            tuple(sorted(_NATIVE_PYTHONS)),
        ),
        (
            lambda root: FailureReason(
                code=ReasonCode.GENERATED_RUNTIME_EXTRA_OMITTED,
                owner=RepairOwner.SOURCE,
                candidates=("voice",),
                evidence=(DiagnosticLocation(source_path="pyproject.toml", line=4),),
            ),
            InputType.CHOOSE_BUILD_OVERRIDE,
            "python_extras",
            False,
            ("mcp", "voice"),
        ),
    ],
)
def test_ask_fires_before_reject_for_every_c2_mapping(
    tmp_path: Path,
    reason_factory,
    expected_type: InputType,
    expected_subject: str,
    expected_secret: bool,
    expected_options: tuple[str, ...],
) -> None:
    _write_pyproject_with_extras(tmp_path, ["voice", "mcp"])
    (tmp_path / "trip_planner").mkdir()
    (tmp_path / "trip_planner" / "tools.py").write_text(
        "\n" * 17 + "KEY = os.environ['AMAP_API_KEY']\n", encoding="utf-8"
    )
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "config.py").write_text(
        "\n" * 8 + "REGION = os.getenv('APP_REGION')\n", encoding="utf-8"
    )
    (tmp_path / "main_cli.py").write_text("print('cli')\n", encoding="utf-8")
    (tmp_path / "main_server.py").write_text("print('server')\n", encoding="utf-8")
    (tmp_path / "app_a.py").write_text(
        "def agent_callback(msg):\n    return msg\n", encoding="utf-8"
    )
    (tmp_path / "app_b.py").write_text(
        "def agent_callback(msg):\n    return msg\n", encoding="utf-8"
    )
    policy = InputPolicy(enabled=True, warm_seconds=600)
    controller = RepairController(RepairBudgets(), input_policy=policy)

    decision = controller.decide(
        _source_observation(),
        reason=reason_factory(tmp_path),
        source=tmp_path,
    )

    assert decision.action is RepairAction.ASK
    assert decision.request is not None
    assert decision.request.type is expected_type
    assert decision.request.subject == expected_subject
    assert decision.request.secret is expected_secret
    assert decision.request.options == expected_options
    # Budgets remain completely untouched after ASK.
    history = controller.history
    assert history.compiler_candidates_used == 0
    assert history.runtime_patches_used == 0
    assert history.environment_patches_used == 0
    assert history.scenario_patches_used == 0


def test_answered_question_does_not_ask_again(tmp_path: Path) -> None:
    qid = question_id(InputType.CHOOSE_BUILD_OVERRIDE, "node_lockfile")
    policy = InputPolicy(
        enabled=True,
        warm_seconds=600,
        answered={
            qid: {
                "type": InputType.CHOOSE_BUILD_OVERRIDE.value,
                "subject": "node_lockfile",
                "value": "ignore_and_resolve",
            }
        },
    )
    controller = RepairController(RepairBudgets(), input_policy=policy)
    reason = FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC,
        owner=RepairOwner.SOURCE,
    )

    decision = controller.decide(_source_observation(), reason=reason, source=tmp_path)
    assert decision.action is RepairAction.REJECT
    assert decision.request is None


def test_secret_relaunch_still_missing_rejects_and_never_asks_or_patches(
    tmp_path: Path,
) -> None:
    qid = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "AMAP_API_KEY")
    policy = InputPolicy(
        enabled=True,
        warm_seconds=600,
        answered={
            qid: {
                "type": InputType.SUPPLY_MISSING_ENV_VAR.value,
                "subject": "AMAP_API_KEY",
                "value": None,
                "secret_ref_alias": "AMAP_API_KEY",
            }
        },
    )
    controller = RepairController(RepairBudgets(), input_policy=policy)
    reason = FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("AMAP_API_KEY",),
        evidence=(DiagnosticLocation(source_path="app.py", line=4),),
    )
    # Even if the fallback diagnostic has AUTHORING ownership, a previously supplied
    # missing env var must REJECT immediately rather than ask again or patch.
    authoring_obs = CandidateObservation(
        candidate_hash="cand-relaunch",
        phase=RepairPhase.RUNTIME,
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.BUILDING_ENVIRONMENT,
                component="runtime_validation",
                code="generated_runtime_plan_invalid",
                message="KeyError: 'AMAP_API_KEY'",
            ),
        ),
    )
    decision = controller.decide(authoring_obs, reason=reason, source=tmp_path)
    assert decision.action is RepairAction.REJECT
    assert decision.request is None
    assert controller.history.runtime_patches_used == 0
    assert controller.history.environment_patches_used == 0


def test_third_question_gets_reject_and_budgets_untouched(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("print('a')\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("print('b')\n", encoding="utf-8")
    policy = InputPolicy(enabled=True, warm_seconds=600)
    controller = RepairController(RepairBudgets(), input_policy=policy)

    r1 = FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC, owner=RepairOwner.SOURCE
    )
    r2 = FailureReason(
        code=ReasonCode.PYTHON_VERSION_UNSUPPORTED, owner=RepairOwner.SOURCE
    )
    r3 = FailureReason(
        code=ReasonCode.GENERATED_RUNTIME_ENTRYPOINT_AMBIGUOUS,
        owner=RepairOwner.SOURCE,
        candidates=("a.py", "b.py"),
    )

    d1 = controller.decide(_source_observation("c1"), reason=r1, source=tmp_path)
    assert d1.action is RepairAction.ASK
    assert d1.request is not None
    policy.apply(
        InputAnswer(
            question_id=d1.request.question_id,
            action="answer",
            value="ignore_and_resolve",
        )
    )

    d2 = controller.decide(_source_observation("c2"), reason=r2, source=tmp_path)
    assert d2.action is RepairAction.ASK
    assert d2.request is not None
    policy.apply(
        InputAnswer(
            question_id=d2.request.question_id,
            action="answer",
            value="3.12",
        )
    )

    d3 = controller.decide(_source_observation("c3"), reason=r3, source=tmp_path)
    assert d3.action is RepairAction.REJECT
    assert d3.request is None

    history = controller.history
    assert history.compiler_candidates_used == 0
    assert history.runtime_patches_used == 0
    assert history.environment_patches_used == 0
    assert history.scenario_patches_used == 0


def test_capability_disabled_never_asks(tmp_path: Path) -> None:
    policy = InputPolicy(enabled=False, warm_seconds=600)
    controller = RepairController(RepairBudgets(), input_policy=policy)
    reason = FailureReason(
        code=ReasonCode.NPM_LOCKFILE_OUT_OF_SYNC, owner=RepairOwner.SOURCE
    )

    decision = controller.decide(_source_observation(), reason=reason, source=tmp_path)
    assert decision.action is RepairAction.REJECT
    assert decision.request is None

    # Exact ALK-1 parity: when capability is disabled, even pre-populated build_inputs
    # does not force REJECT on an authoring-owned diagnostic.
    qid = question_id(InputType.SUPPLY_MISSING_ENV_VAR, "AMAP_API_KEY")
    disabled_with_answered = InputPolicy(
        enabled=False,
        answered={
            qid: {
                "type": InputType.SUPPLY_MISSING_ENV_VAR.value,
                "subject": "AMAP_API_KEY",
                "value": None,
                "secret_ref_alias": "AMAP_API_KEY",
            }
        },
    )
    ctrl2 = RepairController(RepairBudgets(), input_policy=disabled_with_answered)
    authoring_obs = CandidateObservation(
        candidate_hash="cand-disabled",
        phase=RepairPhase.RUNTIME,
        diagnostics=(
            HarnessDiagnostic.create(
                stage=HarnessStage.BUILDING_ENVIRONMENT,
                component="runtime_validation",
                code="generated_runtime_plan_invalid",
                message="KeyError: 'AMAP_API_KEY'",
            ),
        ),
    )
    env_reason = FailureReason(
        code=ReasonCode.RUNTIME_ENV_VAR_MISSING,
        owner=RepairOwner.SOURCE,
        candidates=("AMAP_API_KEY",),
    )
    decision2 = ctrl2.decide(authoring_obs, reason=env_reason, source=tmp_path)
    assert decision2.action is RepairAction.PATCH_ENVIRONMENT
