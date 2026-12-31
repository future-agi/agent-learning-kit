"""Changes the person made to a design proposal on the review page, sent with the approval."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from fi.alk.harness.design.edits import (
    MOST_RULE_CHARS,
    Answer,
    DesignEditError,
    apply_edits,
    describe_changes,
    offer,
    proposal_digest,
)
from fi.alk.harness.design.tools import APPROVE, DesignTools, settle_proposal
from fi.alk.harness.design.workspace import (
    Proposal,
    load_design,
    open_design,
    save_design,
)
from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime
from fi.alk.harness.chat_policy import load_chat_policy

from test_hosted_conversation import QuestionClient

PROPOSAL = Proposal(
    one_liner="Hotel desk",
    summary="Guests book and cancel.",
    records=["hotels (id TEXT PK)", "bookings (id TEXT PK)"],
    tools=["search_hotels(city)", "cancel_booking(id)"],
    rules=["Only confirmed bookings can be cancelled.", "Quote rates in euros."],
    people=["Hotel guest", "Prospective guest"],
    use_cases=["Search hotels", "Cancel a booking"],
    modality="chat",
)


def _sent(*edits, digest=None):
    return {
        "proposal_digest": digest or proposal_digest(PROPOSAL),
        "edits": list(edits),
    }


def _pending(workspace):
    design = open_design(workspace, name="desk")
    save_design(workspace, design.model_copy(update={"pending_proposal": PROPOSAL}))


def test_removals_and_a_reworded_rule_apply_exactly():
    edited = apply_edits(
        PROPOSAL,
        _sent(
            {"op": "remove", "section": "tools", "index": 1},
            {"op": "remove", "section": "records", "index": 0},
            {"op": "remove", "section": "people", "index": 1},
            {"op": "remove", "section": "use_cases", "index": 0},
            {
                "op": "edit",
                "section": "rules",
                "index": 1,
                "text": "  Quote rates in euros, with the sign.  ",
            },
            {"op": "remove", "section": "rules", "index": 0},
        ),
    )
    assert edited.tools == ["search_hotels(city)"]
    assert edited.records == ["bookings (id TEXT PK)"]
    assert edited.people == ["Hotel guest"]
    assert edited.use_cases == ["Cancel a booking"]
    assert edited.rules == ["Quote rates in euros, with the sign."]
    assert edited.one_liner == PROPOSAL.one_liner


def test_no_edits_leave_the_proposal_as_it_was():
    assert apply_edits(PROPOSAL, _sent()) == PROPOSAL


@pytest.mark.parametrize(
    ("sent", "code"),
    [
        (_sent(digest="sha256:other"), "design_edits_stale"),
        (
            _sent({"op": "remove", "section": "tools", "index": 5}),
            "design_edit_unknown",
        ),
        (
            _sent({"op": "remove", "section": "tools", "index": -1}),
            "design_edit_unknown",
        ),
        (
            _sent({"op": "remove", "section": "tools", "index": True}),
            "design_edit_unknown",
        ),
        (
            _sent({"op": "remove", "section": "summary", "index": 0}),
            "design_edits_invalid",
        ),
        (
            _sent({"op": "edit", "section": "tools", "index": 0, "text": "x"}),
            "design_edits_invalid",
        ),
        (
            _sent({"op": "edit", "section": "rules", "index": 0, "text": "  "}),
            "design_edits_invalid",
        ),
        (
            _sent(
                {
                    "op": "edit",
                    "section": "rules",
                    "index": 0,
                    "text": "x" * (MOST_RULE_CHARS + 1),
                }
            ),
            "design_edits_invalid",
        ),
        (
            _sent(
                {"op": "remove", "section": "rules", "index": 0},
                {"op": "remove", "section": "rules", "index": 0},
            ),
            "design_edits_invalid",
        ),
        (
            _sent(
                {"op": "remove", "section": "use_cases", "index": 0},
                {"op": "remove", "section": "use_cases", "index": 1},
            ),
            "design_keep_one_use_case",
        ),
        (
            {"proposal_digest": proposal_digest(PROPOSAL), "edits": "all"},
            "design_edits_invalid",
        ),
        ("remove everything", "design_edits_invalid"),
    ],
)
def test_changes_that_do_not_fit_the_proposal_are_refused(sent, code):
    with pytest.raises(DesignEditError) as refused:
        apply_edits(PROPOSAL, sent)
    assert refused.value.code == code


CASE = {
    "id": "source-case-cancel",
    "policy_reference": "Only confirmed bookings can be cancelled.",
    "starting_facts": [
        {
            "source_id": "bookings",
            "record_id": "b1",
            "field": "status",
            "value": "confirmed",
        }
    ],
    "citations": [{"source_id": "booking-policy", "page": 1, "row": None}],
}
EVIDENCE = {"cases": [CASE], "documents": [], "records": []}


@pytest.mark.parametrize(
    "edit",
    [
        {"op": "remove", "section": "rules", "index": 0},
        {
            "op": "edit",
            "section": "rules",
            "index": 0,
            "text": "Cancel only confirmed bookings.",
        },
        {"op": "remove", "section": "records", "index": 1},
    ],
)
def test_an_item_backing_an_approved_source_case_is_locked(edit):
    with pytest.raises(DesignEditError) as refused:
        apply_edits(PROPOSAL, _sent(edit), EVIDENCE)
    assert refused.value.code == "design_edit_source_locked"
    assert "source review" in refused.value.message


def test_items_no_source_case_rests_on_are_still_removable():
    edited = apply_edits(
        PROPOSAL,
        _sent(
            {"op": "remove", "section": "rules", "index": 1},
            {"op": "remove", "section": "records", "index": 0},
            {"op": "remove", "section": "tools", "index": 1},
        ),
        EVIDENCE,
    )
    assert edited.rules == ["Only confirmed bookings can be cancelled."]
    assert edited.records == ["bookings (id TEXT PK)"]


def test_a_rule_restating_the_numbered_item_a_case_comes_from_is_locked():
    item = "1. Only confirmed bookings can be cancelled. Refunds take five days."
    proposal = PROPOSAL.model_copy(
        update={"rules": [item[3:], "Quote rates in euros."]}
    )
    evidence = {
        "cases": [{**CASE, "citations": []}],
        "documents": [
            {
                "source": "booking-policy",
                "metadata": {"page": 2},
                "content": f"Bookings\n\n{item}\n2. Quote rates in euros.",
            }
        ],
    }
    sent = {
        "proposal_digest": proposal_digest(proposal),
        "edits": [{"op": "remove", "section": "rules", "index": 0}],
    }
    with pytest.raises(DesignEditError) as refused:
        apply_edits(proposal, sent, evidence)
    assert refused.value.code == "design_edit_source_locked"
    sent["edits"] = [{"op": "remove", "section": "rules", "index": 1}]
    assert apply_edits(proposal, sent, evidence).rules == [item[3:]]


def test_a_design_from_reviewed_sources_refuses_a_locked_edit_and_stays_pending(
    tmp_path,
):
    import hashlib
    import json

    from fi.alk.harness.design.reviewed_sources import EVIDENCE as EVIDENCE_FILE
    from fi.alk.harness.design.workspace import ReviewedSourcePin

    body = json.dumps(EVIDENCE).encode()
    (tmp_path / EVIDENCE_FILE).write_bytes(body)
    design = open_design(tmp_path, name="desk")
    pin = ReviewedSourcePin(
        id="snap", digest="d", evidence_digest=hashlib.sha256(body).hexdigest()
    )
    save_design(
        tmp_path,
        design.model_copy(
            update={"pending_proposal": PROPOSAL, "reviewed_source": pin}
        ),
    )
    with pytest.raises(DesignEditError) as refused:
        settle_proposal(
            tmp_path, APPROVE, _sent({"op": "remove", "section": "rules", "index": 0})
        )
    assert refused.value.code == "design_edit_source_locked"
    assert load_design(tmp_path).pending_proposal == PROPOSAL
    assert settle_proposal(
        tmp_path, APPROVE, _sent({"op": "remove", "section": "rules", "index": 1})
    )
    assert load_design(tmp_path).proposal.rules == [
        "Only confirmed bookings can be cancelled."
    ]


def test_a_rule_of_exactly_the_limit_is_kept():
    text = "y" * MOST_RULE_CHARS
    edited = apply_edits(
        PROPOSAL, _sent({"op": "edit", "section": "rules", "index": 0, "text": text})
    )
    assert edited.rules[0] == text


def test_approving_with_edits_approves_the_edited_proposal(tmp_path):
    _pending(tmp_path)
    assert settle_proposal(
        tmp_path, APPROVE, _sent({"op": "remove", "section": "tools", "index": 0})
    )
    design = load_design(tmp_path)
    assert design.pending_proposal is None
    assert design.proposal is not None
    assert design.proposal.tools == ["cancel_booking(id)"]
    assert design.stage == "world"


def test_refused_edits_leave_the_proposal_pending(tmp_path):
    _pending(tmp_path)
    with pytest.raises(DesignEditError):
        settle_proposal(tmp_path, APPROVE, _sent(digest="sha256:other"))
    design = load_design(tmp_path)
    assert design.pending_proposal == PROPOSAL
    assert design.proposal is None


def test_an_approval_without_edits_still_approves_the_proposal_as_proposed(tmp_path):
    _pending(tmp_path)
    assert settle_proposal(tmp_path, "Build this")
    assert load_design(tmp_path).proposal == PROPOSAL


def test_edits_sent_with_a_change_request_change_nothing(tmp_path):
    _pending(tmp_path)
    assert not settle_proposal(
        tmp_path,
        "Change something",
        _sent({"op": "remove", "section": "tools", "index": 0}),
    )
    assert load_design(tmp_path).proposal is None


class EditingClient(QuestionClient):
    def __init__(self, edits):
        super().__init__(reply="approve")
        self.edits = edits

    async def commands(self):
        commands = await super().commands()
        commands[0]["payload"]["design_edits"] = self.edits
        return commands


def _runtime(tmp_path, client):
    policy_path = tmp_path / "policy.yaml"
    policy_path.write_text(
        "schema_version: 1\nharness_chat:\n  enabled: true\n  lifecycle:\n    request_user_input: true\n"
    )
    return HostedChatRuntime(
        client=client,
        policy=load_chat_policy(policy_path),
        workspace=tmp_path,
        source=tmp_path,
        job={"metadata": {"design": {}}},
    )


def test_the_question_offers_edits_and_the_reply_brings_them_back(tmp_path):
    _pending(tmp_path)
    edits = _sent({"op": "remove", "section": "people", "index": 0})
    client = EditingClient(edits)
    answer = asyncio.run(
        _runtime(tmp_path, client)._approve_design(
            "Approve?", [{"id": "approve", "label": "Build this"}]
        )
    )
    question = next(
        event for event in client.events if event["kind"] == "question_requested"
    )
    assert question["payload"]["design_edits"] == offer(PROPOSAL)
    assert question["payload"]["design_edits"]["proposal_digest"] == proposal_digest(
        PROPOSAL
    )
    assert answer == Answer("approve", edits)


def test_a_reply_without_edits_reads_as_before(tmp_path):
    _pending(tmp_path)
    client = QuestionClient(reply="Build this")
    answer = asyncio.run(
        _runtime(tmp_path, client)._approve_design(
            "Approve?", [{"id": "approve", "label": "Build this"}]
        )
    )
    assert answer == Answer("Build this", None)


def test_a_resumed_question_offers_edits_and_applies_them(tmp_path):
    import json

    from fi.alk.harness.design.tools import PENDING_QUESTION

    _pending(tmp_path)
    (tmp_path / PENDING_QUESTION).write_text(
        json.dumps(
            {
                "message_id": "m1",
                "question": "Approve?",
                "options": ["Build this: Approve"],
            }
        )
    )
    client = EditingClient(_sent({"op": "remove", "section": "use_cases", "index": 1}))
    said = asyncio.run(_runtime(tmp_path, client)._resume_question())
    question = next(
        event for event in client.events if event["kind"] == "question_requested"
    )
    assert question["payload"]["design_proposal"] == PROPOSAL.model_dump()
    assert question["payload"]["design_edits"]["proposal_digest"] == proposal_digest(
        PROPOSAL
    )
    assert "removed from use_cases: Cancel a booking" in said
    assert load_design(tmp_path).proposal.use_cases == ["Search hotels"]


def _answered(client):
    return next(
        event["payload"]
        for event in client.events
        if event["kind"] == "question_answered"
    )


def test_refused_edits_reach_the_platform_with_their_code(tmp_path):
    _pending(tmp_path)
    client = EditingClient(_sent(digest="sha256:other"))
    asyncio.run(
        _runtime(tmp_path, client)._approve_design(
            "Approve?", [{"id": "approve", "label": "Build this"}]
        )
    )
    assert _answered(client)["design_edits_refused"] == {
        "code": "design_edits_stale",
        "message": "The changes were made to a different version of the design.",
    }


def test_edits_that_apply_answer_the_question_without_a_refusal(tmp_path):
    _pending(tmp_path)
    client = EditingClient(_sent({"op": "remove", "section": "people", "index": 0}))
    asyncio.run(
        _runtime(tmp_path, client)._approve_design(
            "Approve?", [{"id": "approve", "label": "Build this"}]
        )
    )
    assert "design_edits_refused" not in _answered(client)


def test_a_resumed_question_reports_refused_edits_with_their_code(tmp_path):
    import json

    from fi.alk.harness.design.tools import PENDING_QUESTION

    _pending(tmp_path)
    (tmp_path / PENDING_QUESTION).write_text(
        json.dumps(
            {
                "message_id": "m1",
                "question": "Approve?",
                "options": ["Build this: Approve"],
            }
        )
    )
    client = EditingClient(
        _sent(
            {"op": "remove", "section": "use_cases", "index": 0},
            {"op": "remove", "section": "use_cases", "index": 1},
        )
    )
    asyncio.run(_runtime(tmp_path, client)._resume_question())
    assert _answered(client)["design_edits_refused"]["code"] == (
        "design_keep_one_use_case"
    )
    assert load_design(tmp_path).pending_proposal == PROPOSAL


def _tools(workspace, answer):
    async def approve(_question, _options):
        return answer

    return DesignTools(
        workspace,
        None,
        SimpleNamespace(modality=None),
        approve=approve,
        postgres_dsn=lambda: "",
        output=workspace / "out",
        view_proof=None,
    )


def _proposed(workspace, answer):
    open_design(workspace, name="desk")
    result = asyncio.run(
        _tools(workspace, answer).propose_design(PROPOSAL.model_dump())
    )
    return result["content"][0]["text"], result.get("is_error")


def test_the_builder_is_told_to_build_the_edited_design(tmp_path):
    text, failed = _proposed(
        tmp_path,
        Answer("approve", _sent({"op": "remove", "section": "tools", "index": 1})),
    )
    assert not failed
    assert "removed from tools: cancel_booking(id)" in text
    assert "search_hotels(city)" in text
    assert load_design(tmp_path).proposal.tools == ["search_hotels(city)"]


def test_the_builder_proposes_again_when_the_edits_do_not_apply(tmp_path):
    text, _failed = _proposed(tmp_path, Answer("approve", _sent(digest="sha256:other")))
    assert load_design(tmp_path).proposal is None


def test_a_plain_answer_still_approves_as_before(tmp_path):
    text, _failed = _proposed(tmp_path, "Build this")
    assert "removed from" not in text
    assert load_design(tmp_path).proposal == PROPOSAL


def test_the_tool_and_the_resumed_question_send_one_approved_message(tmp_path):
    import json

    from fi.alk.harness.design.tools import PENDING_QUESTION, approved_with_changes

    edits = _sent({"op": "remove", "section": "tools", "index": 1})
    built = PROPOSAL.model_copy(update={"tools": ["search_hotels(city)"]})
    expected = approved_with_changes("desk", PROPOSAL, built, edits)

    text, _failed = _proposed(tmp_path / "tool", Answer("approve", edits))
    assert text == expected

    resumed = tmp_path / "resumed"
    _pending(resumed)
    (resumed / PENDING_QUESTION).write_text(
        json.dumps(
            {
                "message_id": "m1",
                "question": "Approve?",
                "options": ["Build this: Approve"],
            }
        )
    )
    said = asyncio.run(_runtime(resumed, EditingClient(edits))._resume_question())
    assert said.endswith("\n" + expected + "]")


def test_resumed_parked_question_mints_fresh_message_id_and_updates_pending_file(
    tmp_path,
):
    import json
    from types import SimpleNamespace

    from fi.alk.harness.design.tools import PENDING_QUESTION

    _pending(tmp_path)
    old_id = "3995c63b-a762-4e08-a00a-ffe6dc806dab"
    (tmp_path / PENDING_QUESTION).write_text(
        json.dumps(
            {
                "message_id": old_id,
                "question": "Approve?",
                "options": ["Build this: Approve"],
            }
        ),
        encoding="utf-8",
    )

    async def noop():
        return None

    park_runtime = SimpleNamespace(
        workspace=tmp_path,
        backend_name="",
        _checkpoint=noop,
        job={"metadata": {"design": {"name": "desk", "attempt_id": "attempt-1"}}},
    )
    asyncio.run(HostedChatRuntime._park_design(park_runtime, []))
    parked = json.loads((tmp_path / PENDING_QUESTION).read_text(encoding="utf-8"))
    assert parked["parked"] is True

    client = QuestionClient(reply="Build this")
    said = asyncio.run(_runtime(tmp_path, client)._resume_question())
    question = next(
        event for event in client.events if event["kind"] == "question_requested"
    )
    assert question["message_id"] != old_id
    assert "The design is approved: build it." in said
    assert not (tmp_path / PENDING_QUESTION).exists()


def test_direct_ask_mints_fresh_message_id_after_park_but_reuses_when_unparked(
    tmp_path,
):
    import json

    from fi.alk.harness.design.tools import PENDING_QUESTION

    _pending(tmp_path)
    # 1. Unparked same-attempt recovery keeps the existing message_id.
    (tmp_path / PENDING_QUESTION).write_text(
        json.dumps(
            {
                "message_id": "same-attempt-id",
                "question": "Approve?",
                "options": ["Build this"],
            }
        ),
        encoding="utf-8",
    )
    client1 = QuestionClient(reply="Build this")
    asyncio.run(
        _runtime(tmp_path, client1)._ask(
            "propose_design",
            {"question": "Approve?", "options": ["Build this"]},
            None,
        )
    )
    q1 = next(e for e in client1.events if e["kind"] == "question_requested")
    assert q1["message_id"] == "same-attempt-id"

    # 2. Parked question forces a fresh message_id even on direct propose_design re-ask.
    (tmp_path / PENDING_QUESTION).write_text(
        json.dumps(
            {
                "message_id": "closed-phase-a-id",
                "question": "Approve?",
                "options": ["Build this"],
                "parked": True,
            }
        ),
        encoding="utf-8",
    )
    client2 = QuestionClient(reply="Build this")
    asyncio.run(
        _runtime(tmp_path, client2)._ask(
            "propose_design",
            {"question": "Approve?", "options": ["Build this"]},
            None,
        )
    )
    q2 = next(e for e in client2.events if e["kind"] == "question_requested")
    assert q2["message_id"] != "closed-phase-a-id"


def _rule_changes(*changes):
    proposal = PROPOSAL.model_copy(
        update={
            "rules": [
                "Quote rates in euros.",
                "Only confirmed bookings can be cancelled.",
            ]
        }
    )
    return proposal, {
        "proposal_digest": proposal_digest(proposal),
        "edits": list(changes),
    }


def test_a_removal_and_a_rewording_in_one_approval_are_each_described():
    proposal, sent = _rule_changes(
        {"op": "remove", "section": "rules", "index": 1},
        {
            "op": "edit",
            "section": "rules",
            "index": 0,
            "text": "Quote rates in euros, with the sign.",
        },
    )
    assert describe_changes(proposal, sent).splitlines() == [
        "- rule reworded from: Quote rates in euros.",
        "  to: Quote rates in euros, with the sign.",
        "- removed from rules: Only confirmed bookings can be cancelled.",
    ]


def test_a_reworded_rule_alone_is_not_described_as_removed():
    proposal, sent = _rule_changes(
        {
            "op": "edit",
            "section": "rules",
            "index": 1,
            "text": "Cancel only confirmed bookings.",
        }
    )
    assert describe_changes(proposal, sent).splitlines() == [
        "- rule reworded from: Only confirmed bookings can be cancelled.",
        "  to: Cancel only confirmed bookings.",
    ]


def test_a_duplicate_item_removed_once_is_described():
    proposal = PROPOSAL.model_copy(update={"people": ["guest", "guest"]})
    sent = {
        "proposal_digest": proposal_digest(proposal),
        "edits": [{"op": "remove", "section": "people", "index": 0}],
    }
    assert describe_changes(proposal, sent) == "- removed from people: guest"


def test_a_record_only_sharing_part_of_a_source_name_is_not_locked():
    from fi.alk.harness.design.reviewed_sources import source_backed

    proposal = PROPOSAL.model_copy(
        update={"records": ["booking_notes (id TEXT PK)", "booking (id TEXT PK)"]}
    )
    evidence = {"cases": [{"starting_facts": [{"source_id": "bookings.csv"}]}]}
    assert source_backed(proposal, evidence) == {("records", 1)}


def test_resumed_design_with_dependencies_explains_unapproved_reason(tmp_path):
    import json

    from fi.alk.harness.design.__main__ import _resumed
    from fi.alk.harness.design.tools import PENDING_QUESTION

    dep_proposal = PROPOSAL.model_copy(update={"dependencies": ["Stripe API"]})

    # 1. HostedChatRuntime._resume_question path
    ws1 = tmp_path / "hosted"
    open_design(ws1, name="desk")
    save_design(ws1, load_design(ws1).model_copy(update={"pending_proposal": dep_proposal}))
    (ws1 / PENDING_QUESTION).write_text(
        json.dumps(
            {
                "message_id": "m1",
                "question": "Approve design?",
                "options": ["Simulate in world tables", "Omit them"],
                "parked": True,
            }
        ),
        encoding="utf-8",
    )
    client = QuestionClient(reply="Build this: Approve the design and start building")
    said = asyncio.run(_runtime(ws1, client)._resume_question())
    assert "The design is approved" not in said
    assert "cannot be approved while dependencies remain listed (Stripe API)" in said
    assert "dependencies=[]" in said

    # 2. design.__main__._resumed path
    ws2 = tmp_path / "cli"
    open_design(ws2, name="desk")
    save_design(ws2, load_design(ws2).model_copy(update={"pending_proposal": dep_proposal}))
    (ws2 / PENDING_QUESTION).write_text(
        json.dumps(
            {
                "question": "Approve design?",
                "options": ["Simulate in world tables", "Omit them"],
            }
        ),
        encoding="utf-8",
    )

    class _FakePerson:
        workspace = ws2
        parked = False

        async def answer(self, _question: str, _options: list) -> str:
            return "Simulate in world tables"

    said_cli = asyncio.run(_resumed(_FakePerson()))  # type: ignore[arg-type]
    assert "The design is approved" not in said_cli
    assert "simulate the listed dependencies (Stripe API)" in said_cli
    assert "dependencies=[]" in said_cli
