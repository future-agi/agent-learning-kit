"""TH-14401: scenarios must declare at least one task sub-goal; worker-only sub_goals are rejected."""

from __future__ import annotations

from pathlib import Path

from fi.alk.harness import scenario_tools as tools_module
from fi.alk.harness.catalogue import Catalogue, SubGoal, worker_subjects_note
from fi.alk.harness.contract import AgentContract, DeclaredWorker
from fi.alk.harness.prove import Proof
from fi.alk.harness.scenario import Scenario, validate_scenario
from fi.alk.harness.scenario_tools import accept_scenario, worker_without_task_problem


def _catalogue() -> Catalogue:
    return Catalogue(
        sub_goals=[
            SubGoal(name="caller_got_answer", what="The caller received the answer.", judged="Final reply."),
            SubGoal(
                name="task_explicit",
                what="The refund was recorded.",
                judged="World state.",
                subject="task",
            ),
            SubGoal(
                name="worker_checked_policy",
                what="The billing worker checked policy.",
                judged="Worker tool calls.",
                subject="worker:billing",
            ),
            SubGoal(
                name="worker_no_forbidden_write",
                what="The shipping worker did not call refund.",
                judged="Worker tool calls.",
                subject="worker:shipping",
            ),
        ]
    )


def _scenario(name: str, sub_goals: list[str]) -> Scenario:
    return Scenario(
        name=name,
        tests="Whether the coordinator answers using worker output.",
        instruction="Ask the coordinator to check billing policy for order 1043.",
        sub_goals=sub_goals,
    )


def test_validate_scenario_rejects_worker_only_sub_goals():
    problems = validate_scenario(
        _scenario("worker_only", ["worker_checked_policy", "worker_no_forbidden_write"]),
        _catalogue(),
        {},
        allow_empty_solution=True,
    )

    assert len(problems) == 1
    assert "0 'task' sub-goals" in problems[0]
    assert "Available 'task' sub-goals: caller_got_answer, task_explicit" in problems[0]


def test_validate_scenario_accepts_mixed_task_and_worker_sub_goals():
    catalogue = _catalogue()
    # Default/omitted subject ("task") + worker sub-goal.
    assert (
        validate_scenario(
            _scenario("mixed_default_task", ["caller_got_answer", "worker_checked_policy"]),
            catalogue,
            {},
            allow_empty_solution=True,
        )
        == []
    )
    # Explicit subject="task" + worker sub-goal.
    assert (
        validate_scenario(
            _scenario("mixed_explicit_task", ["task_explicit", "worker_checked_policy"]),
            catalogue,
            {},
            allow_empty_solution=True,
        )
        == []
    )


def test_validate_scenario_allows_shared_and_separate_workers_when_task_present(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(tools_module, "native_runtime", lambda _root: True)
    monkeypatch.setattr(
        tools_module,
        "prove",
        lambda *_args, **_kwargs: Proof(ready=True, solvable=True, vacuous=False, judged_only=True),
    )
    contract = AgentContract(
        agent="coordinator",
        workers=[
            DeclaredWorker(id="billing", name="Billing", binding="shared"),
            DeclaredWorker(
                id="shipping",
                name="Shipping",
                binding="separate",
                address_env="SHIPPING_TOOLS_URL",
            ),
        ],
    )
    (tmp_path / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")

    # Shared-worker sub-goal alongside a task sub-goal is not refused.
    assert (
        validate_scenario(
            _scenario("shared_with_task", ["caller_got_answer", "worker_checked_policy"]),
            _catalogue(),
            {},
            allow_empty_solution=True,
        )
        == []
    )

    accepted_shared = accept_scenario(
        {
            "name": "shared_worker_submit",
            "tests": "Whether the coordinator checks billing policy.",
            "instruction": "Ask the coordinator to check billing policy for order 1043.",
            "sub_goals": ["caller_got_answer", "worker_checked_policy"],
        },
        world_root=tmp_path,
        catalogue=_catalogue(),
        kept=[],
        allow_empty_solution=True,
        persist=False,
    )
    assert accepted_shared.get("is_error") is not True, accepted_shared

    accepted_separate = accept_scenario(
        {
            "name": "channelled_worker_submit",
            "tests": "Whether the shipping worker avoids forbidden writes.",
            "instruction": "Ask the coordinator to check shipping status for order 1043.",
            "sub_goals": ["caller_got_answer", "worker_no_forbidden_write"],
        },
        world_root=tmp_path,
        catalogue=_catalogue(),
        kept=[],
        allow_empty_solution=True,
        persist=False,
    )
    assert accepted_separate.get("is_error") is not True, accepted_separate


def test_accept_scenario_rejects_worker_only_and_allows_as_it_was_restore(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(tools_module, "native_runtime", lambda _root: True)
    monkeypatch.setattr(
        tools_module,
        "prove",
        lambda *_args, **_kwargs: Proof(ready=True, solvable=True, vacuous=False, judged_only=True),
    )
    contract = AgentContract(
        agent="coordinator",
        workers=[DeclaredWorker(id="billing", name="Billing", binding="shared")],
    )
    (tmp_path / "contract.json").write_text(contract.model_dump_json(), encoding="utf-8")

    payload = {
        "name": "saved_worker_only",
        "tests": "Whether the billing worker checks policy.",
        "instruction": "Ask the coordinator to check billing policy for order 1043.",
        "sub_goals": ["worker_checked_policy"],
    }

    rejected = accept_scenario(
        payload,
        world_root=tmp_path,
        catalogue=_catalogue(),
        kept=[],
        allow_empty_solution=True,
        persist=False,
    )
    assert rejected.get("is_error") is True
    assert "0 'task' sub-goals" in rejected["content"][0]["text"]

    restored_from_payload = accept_scenario(
        {**payload, "as_it_was": True},
        world_root=tmp_path,
        catalogue=_catalogue(),
        kept=[],
        allow_empty_solution=True,
        persist=False,
    )
    assert restored_from_payload.get("is_error") is not True, restored_from_payload

    restored_from_flag = accept_scenario(
        payload,
        world_root=tmp_path,
        catalogue=_catalogue(),
        kept=[],
        allow_empty_solution=True,
        persist=False,
        restoring_as_saved=True,
    )
    assert restored_from_flag.get("is_error") is not True, restored_from_flag


def test_sub_goal_worker_strips_whitespace():
    sg = SubGoal(
        name="spaced_worker",
        what="Worker x ran.",
        judged="Worker tool calls.",
        subject="worker: x",
    )
    assert sg.worker == "x"

    cat = Catalogue(
        sub_goals=[
            SubGoal(name="caller_got_answer", what="Caller got answer.", judged="Final reply."),
            sg,
        ]
    )
    problem = worker_without_task_problem("only_spaced_worker", ["spaced_worker"], cat)
    assert "0 'task' sub-goals" in problem


def test_worker_subjects_note_guides_separate_vs_shared_workers():
    empty_contract = AgentContract(agent="solo", workers=[])
    assert worker_subjects_note(empty_contract) == ""

    separate_only = AgentContract(
        agent="coordinator",
        workers=[
            DeclaredWorker(
                id="shipping",
                name="Shipping",
                binding="separate",
                address_env="SHIPPING_TOOLS_URL",
            )
        ],
    )
    sep_note = worker_subjects_note(separate_only)
    assert "`worker:shipping`" in sep_note
    assert "separate" in sep_note.lower()
    assert "task" in sep_note.lower()
    assert "shared" not in sep_note.lower()

    shared_only = AgentContract(
        agent="coordinator",
        workers=[DeclaredWorker(id="billing", name="Billing", binding="shared")],
    )
    shared_note = worker_subjects_note(shared_only)
    assert "`worker:billing`" not in shared_note
    assert "billing" in shared_note
    assert "shared" in shared_note.lower()
    assert "task" in shared_note.lower()

    mixed = AgentContract(
        agent="coordinator",
        workers=[
            DeclaredWorker(id="billing", name="Billing", binding="shared"),
            DeclaredWorker(
                id="shipping",
                name="Shipping",
                binding="separate",
                address_env="SHIPPING_TOOLS_URL",
            ),
        ],
    )
    mixed_note = worker_subjects_note(mixed)
    assert "`worker:shipping`" in mixed_note
    assert "`worker:billing`" not in mixed_note
    assert "billing" in mixed_note
    assert "shared" in mixed_note.lower()
