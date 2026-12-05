"""An impossible reviewed pairing must stop for a decision, not loop or lose failed cases."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fi.alk.harness.adaptation import workbench as module
from fi.alk.harness.adaptation.workbench import Workbench
from fi.alk.harness.binding_proof import BindingProofV1
from fi.alk.harness.releases import BindingMode

SHA = "sha256:" + "ab" * 32


@pytest.fixture
def bench(tmp_path, monkeypatch):
    w = Workbench.__new__(Workbench)
    w.output = tmp_path
    w.mode = BindingMode.TOOL_ROUTED
    w.draft = SimpleNamespace(trajectories={})
    w.binding = SimpleNamespace(digest=SHA)
    w.target_root = tmp_path
    w.postgres_dsn = ""
    w.proof = None
    w.verdicts = {}
    w.conflicts = []
    w.declined = ""
    w.failed_proofs = 0
    w.recovery = None
    w.done = False
    w.finished_marker = None
    w.releases = []
    w.pairing = {"lock_card": "lock_and_dispute", "create_dispute": "lock_and_dispute"}
    monkeypatch.setattr(
        w, "_suite_for_target", lambda: (tmp_path, SimpleNamespace(digest=SHA), False)
    )
    return w


def proof(*, passed=False):
    return BindingProofV1.model_validate(
        {
            "binding": {"digest": SHA},
            "suite": {"digest": SHA},
            "environment": {"digest": SHA},
            "passed": passed,
            "scenarios": {
                "z-lock-only": {
                    "status": "proved" if passed else "failed",
                    "reason": ""
                    if passed
                    else "create_dispute rolls back lock_card: no caller transaction",
                },
                "valid-dispute": {"status": "proved"},
                **{
                    f"a-unsupported-{i}": {
                        "status": "unscorable",
                        "reason": "missing handoff",
                    }
                    for i in range(88)
                },
            },
        }
    )


def test_repeat_failure_pauses_and_preserves_failed_cases_and_pairing(
    bench, monkeypatch
):
    from unittest.mock import Mock

    prove = Mock(return_value=proof())
    monkeypatch.setattr(module, "prove_binding_on", prove)
    passed, message = bench.run_proof()
    assert not passed and bench.recovery is None
    assert "1 proved, 1 failed, 88 unscorable" in message
    assert "z-lock-only: failed" in message and "a-unsupported-" not in message
    bench.run_proof()
    assert bench.recovery["failed"][0]["scenario_key"] == "z-lock-only"
    assert bench.verdicts["z-lock-only"].status == "failed"
    assert not bench.submit_binding({"binding": {}})[0]
    bench.run_proof()
    assert prove.call_count == 2
    assert bench.pairing == {
        "lock_card": "lock_and_dispute",
        "create_dispute": "lock_and_dispute",
    }
    assert not bench._proved(SHA)
    assert (
        json.loads((bench.output / module.STATE).read_text())["recovery"]
        == bench.recovery
    )


def test_user_retry_requires_fresh_proof_then_normal_approval(bench, monkeypatch):
    monkeypatch.setattr(module, "prove_binding_on", lambda *a, **k: proof())
    bench.run_proof()
    bench.run_proof()
    ask = AsyncMock(return_value="Try repairing this mapping")
    assert not asyncio.run(bench.finish(ask))[0]
    assert bench.recovery is None and bench.failed_proofs == 0
    assert not bench._proved(SHA)
    monkeypatch.setattr(module, "prove_binding_on", lambda *a, **k: proof(passed=True))
    assert bench.run_proof()[0]
    assert bench.unfinished() == []
    assert not bench.done  # A proof is not approval or a sealed adaptation.


@pytest.mark.parametrize(
    "answer", ["yes", "drop the failed cases", "change create_dispute to None", ""]
)
def test_free_text_cannot_approve_or_change_pairing(bench, answer):
    bench.pause_for_help("Combined tool cannot lock only.")
    original = dict(bench.pairing)
    assert not asyncio.run(bench.resolve_blocker(AsyncMock(return_value=answer)))[0]
    assert bench.recovery and not bench.done and bench.pairing == original
    assert bench.unfinished()


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        ("Change mapping or agent", "adaptation_revision_requested"),
        ("Cancel adaptation", "adaptation_declined"),
    ],
)
def test_user_can_end_attempt_without_sealing(bench, answer, code):
    bench.pause_for_help("Combined tool cannot lock only.")
    asyncio.run(bench.resolve_blocker(AsyncMock(return_value=answer)))
    result = json.loads((bench.output / module.RESULT).read_text())
    assert (
        bench.done
        and result["status"] == "failed"
        and result["failure"]["code"] == code
    )
    assert not (bench.output / module.BINDING_PROOF).exists()


def test_retry_budget_and_pending_decision_survive_reload(bench):
    bench.failed_proofs = 2
    bench.pause_for_help("Cannot satisfy lock-only.")
    saved = dict(bench.recovery)
    bench.recovery = None
    bench.failed_proofs = 0
    bench._restore()
    assert bench.failed_proofs == 2 and bench.recovery == saved
    assert not bench.run_proof()[0]


def test_help_before_proof_does_not_report_zero_as_a_measured_result(bench):
    bench.pause_for_help("The revised combined tool cannot lock only.")
    assert bench.recovery["proof_checked"] is False
    assert "This binding has no completed proof yet." in bench.recovery_question()
    assert "0 proved; 0 failed" not in bench.recovery_question()


def test_tool_pauses_automatically_without_relying_on_model_to_ask(bench, monkeypatch):
    from fi.alk.harness import backends

    captured = {}

    def tool(name, description, schema):
        def register(fn):
            captured[name] = fn
            return fn

        return register

    monkeypatch.setattr(backends, "tool", tool)
    monkeypatch.setattr(backends, "tool_server", lambda **kwargs: kwargs)
    monkeypatch.setattr(module, "prove_binding_on", lambda *a, **k: proof())
    ask = AsyncMock(return_value="drop the failures")
    module.binding_server(bench, ask)
    asyncio.run(captured["run_proof"]({}))
    ask.assert_not_awaited()
    asyncio.run(captured["run_proof"]({}))
    ask.assert_awaited_once()
    assert bench.recovery and bench.verdicts["z-lock-only"].status == "failed"
    # A model trying to end the attempt is still required to ask the person.
    ask.return_value = "Cancel adaptation"
    asyncio.run(captured["stop_adaptation"]({"reason": "cannot bind"}))
    assert bench.done and ask.await_count == 2


def test_proof_execution_errors_also_stop_for_input(bench, monkeypatch):
    def unavailable(*args, **kwargs):
        raise module.ReleaseError("proof_unavailable", "database unavailable")

    monkeypatch.setattr(module, "prove_binding_on", unavailable)
    bench.run_proof()
    assert bench.recovery is None
    bench.run_proof()
    assert (
        bench.recovery["reason"]
        == "Proof could not finish: proof_unavailable: database unavailable"
    )
    assert not bench._proved(SHA)
