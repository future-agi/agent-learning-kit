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
    w.environment_tools = []
    w.profile = SimpleNamespace(agent_tools=[])
    w.base_suite = SimpleNamespace(scenarios=[])
    w.suite_root = tmp_path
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


def _missing_approval(bench, monkeypatch, *, renamed=False):
    from fi.alk.harness.bindings import MappedToolBinding

    schema = {
        "type": "object",
        "properties": {"channel": {}, "text": {}, "approval_id": {}},
        "required": ["approval_id"],
    }
    bench.environment_tools = [
        SimpleNamespace(name="slack_send_message", parameters=schema)
    ]
    fields = {"channel": {}, "text": {}}
    if renamed:
        fields["approval_token"] = {}
    bench.profile = SimpleNamespace(
        agent_tools=[
            {
                "name": "post_reply",
                "parameters": {"type": "object", "properties": fields},
            }
        ]
    )
    bench.pairing = {"slack_send_message": "post_reply"}
    args = {"channel": {"arg": "channel"}, "text": {"arg": "text"}}
    if renamed:
        args["approval_id"] = {"arg": "approval_token"}
    bench.binding.tools = [
        MappedToolBinding.model_validate(
            {
                "agent_tool": "post_reply",
                "steps": [
                    {"id": "send", "tool": "slack_send_message", "arguments": args}
                ],
            }
        )
    ]
    bench.base_suite = SimpleNamespace(
        scenarios=[SimpleNamespace(key="approval", path="scenarios/approval")]
    )
    bench.suite_root = bench.output
    monkeypatch.setattr(
        module,
        "read_folder",
        lambda *args: SimpleNamespace(
            solution=[
                SimpleNamespace(
                    tool="slack_send_message",
                    arguments={
                        "channel": "support",
                        "text": "Approved",
                        "approval_id": "A123",
                    },
                )
            ],
            alternatives=[],
        ),
    )


def test_missing_field_offers_change_or_cancel_without_repeating_proof(
    bench, monkeypatch
):
    from unittest.mock import Mock

    _missing_approval(bench, monkeypatch)
    failed = proof().model_copy(
        update={"scenarios": {"approval": proof().scenarios["z-lock-only"]}}
    )
    prove = Mock(return_value=failed)
    monkeypatch.setattr(module, "prove_binding_on", prove)
    assert not bench.run_proof()[0]
    ask = AsyncMock(return_value="Try repairing this mapping")
    asyncio.run(bench.resolve_blocker(ask))
    assert ask.call_args.args[1] == ["Change mapping or agent", "Cancel adaptation"]
    assert "approval_id" in ask.call_args.args[0]
    assert bench.recovery  # A stale client cannot authorize an impossible repair.
    assert not bench.run_proof()[0]
    prove.assert_called_once()
    bench.recovery = None
    bench._restore()
    assert bench.recovery["repairable"] is False
    ask.return_value = "Cancel adaptation"
    asyncio.run(bench.resolve_blocker(ask))
    assert bench.stop_code() == "adaptation_declined"
    bench.declined = ""
    bench._restore()
    assert bench.stop_code() == "adaptation_declined"


def test_a_declared_argument_rename_is_repairable(bench, monkeypatch):
    _missing_approval(bench, monkeypatch, renamed=True)
    bench.pause_for_help("Repair the mapping's output format.")
    ask = AsyncMock(return_value="Try repairing this mapping")
    asyncio.run(bench.resolve_blocker(ask))
    assert "Try repairing this mapping" in ask.call_args.args[1]
    assert bench.recovery is None


def test_no_tools_for_any_route_does_not_offer_repair(bench, monkeypatch):
    _missing_approval(bench, monkeypatch)
    bench.pairing = {"slack_send_message": None}
    bench.pause_for_help("No tool can send the reply.")
    ask = AsyncMock(return_value="Change mapping or agent")
    asyncio.run(bench.resolve_blocker(ask))
    assert ask.call_args.args[1] == ["Change mapping or agent", "Cancel adaptation"]
    assert bench.done


def test_unpaired_cases_do_not_prevent_repairing_a_supported_route(bench, monkeypatch):
    _missing_approval(bench, monkeypatch, renamed=True)
    bench.base_suite.scenarios.append(
        SimpleNamespace(key="unsupported", path="scenarios/unsupported")
    )
    supported = module.read_folder(bench.suite_root, "approval")
    monkeypatch.setattr(
        module,
        "read_folder",
        lambda root, name: (
            supported
            if name == "approval"
            else SimpleNamespace(
                solution=[SimpleNamespace(tool="missing_tool", arguments={})],
                alternatives=[],
            )
        ),
    )
    bench.pause_for_help("Repair response formatting.")
    assert bench.recovery["repairable"] is True


@pytest.mark.parametrize("failed_at", [0, 3])
def test_cli_adaptation_does_not_nudge_a_failed_model_turn(
    bench, monkeypatch, failed_at
):
    from fi.alk.harness import builder
    from fi.alk.harness.adaptation.__main__ import _with_session

    class Session:
        calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def say(self, message):
            failed = self.calls == failed_at
            self.calls += 1
            return SimpleNamespace(
                outcome="failed" if failed else "success",
                error="quota exceeded" if failed else "",
            )

    session = Session()
    monkeypatch.setattr(builder, "open_for_adapting", lambda *args, **kwargs: session)
    monkeypatch.setattr(bench, "unfinished", lambda: ["needs proof"])
    asyncio.run(_with_session(bench, AsyncMock()))
    assert session.calls == failed_at + 1
    result = json.loads((bench.output / module.RESULT).read_text())
    assert result["failure"]["code"] == "model_call_failed"
    assert "quota exceeded" in result["failure"]["message"]


def test_hardcoded_reference_value_does_not_add_a_missing_capability(
    bench, monkeypatch
):
    from fi.alk.harness.bindings import Value

    _missing_approval(bench, monkeypatch)
    bench.binding.tools[0].steps[0].arguments["approval_id"] = Value(const="A123")
    bench.pause_for_help("Approval cannot be supplied.")
    assert bench.recovery["repairable"] is False
    assert "approval_id" in str(bench.recovery["capability_gaps"])


def test_declared_schema_default_does_not_require_an_agent_argument(bench, monkeypatch):
    from fi.alk.harness.bindings import Value

    _missing_approval(bench, monkeypatch)
    bench.environment_tools[0].parameters["properties"]["approval_id"]["default"] = (
        "A123"
    )
    bench.binding.tools[0].steps[0].arguments["approval_id"] = Value(const="A123")
    bench.pause_for_help("Repair response formatting.")
    assert bench.recovery["repairable"] is True


def test_no_binding_does_not_prejudge_an_argument_rename(bench, monkeypatch):
    _missing_approval(bench, monkeypatch, renamed=True)
    bench.binding = None
    assert bench.capability_gaps() == []


def test_optional_constant_is_not_a_capability_gap(bench, monkeypatch):
    from fi.alk.harness.bindings import Value

    _missing_approval(bench, monkeypatch, renamed=True)
    bench.binding.tools[0].steps[0].arguments["channel"] = Value(const="support")
    bench.profile.agent_tools[0]["parameters"]["properties"].pop("channel")
    assert bench.capability_gaps() == []


def test_fixture_cannot_fabricate_an_approval(bench, monkeypatch):
    from fi.alk.harness.bindings import Value

    _missing_approval(bench, monkeypatch)
    bench.binding.fixtures = {"approval": "A123"}
    bench.binding.tools[0].steps[0].arguments["approval_id"] = Value(fixture="approval")
    bench.pause_for_help("Approval cannot be supplied.")
    assert bench.recovery["repairable"] is False


def test_proof_can_identify_an_optional_required_input(bench, monkeypatch):
    _missing_approval(bench, monkeypatch)
    bench.environment_tools[0].parameters["required"] = []
    assert bench.capability_gaps() == []
    bench.verdicts = {
        "approval": SimpleNamespace(
            status="failed", reason="approval_id must be supplied"
        )
    }
    assert "approval_id" in str(bench.capability_gaps())


@pytest.mark.parametrize("persisted", ["result", "recovery", "invalid"])
def test_restarted_adaptation_never_buys_a_nudge_before_loading_state(
    tmp_path, persisted
):
    from fi.alk.harness.adaptation.hosted import ADAPTATION_DIRECTORY
    from fi.alk.harness.hosted_chat_entrypoint import HostedChatRuntime as Runtime

    runtime = Runtime.__new__(Runtime)
    runtime.workspace = tmp_path
    runtime.workbench = None
    runtime._build_is_over = lambda: False
    runtime._adapting = lambda: True
    output = tmp_path / ADAPTATION_DIRECTORY
    output.mkdir()
    if persisted == "result":
        (output / module.RESULT).write_text('{"status":"failed"}')
    else:
        (output / module.STATE).write_text(
            '{"recovery":{"repairable":false}}'
            if persisted == "recovery"
            else "invalid"
        )
    assert asyncio.run(runtime._carry_on()) is False


@pytest.mark.parametrize(
    ("outcome", "detail", "code"),
    [
        ("read_loop", "repeated unchanged reads", "read_loop"),
        ("call_budget_spent", "", "call_budget_spent"),
        ("failed", "Reached maximum number of turns (200)", "max_turns_exceeded"),
        ("failed", "provider quota exceeded", "model_call_failed"),
    ],
)
def test_session_limits_keep_specific_failure_codes(outcome, detail, code):
    from fi.alk.harness.adaptation.errors import turn_failure_code

    assert turn_failure_code(outcome, detail) == code


def test_a_pause_reads_each_sealed_scenario_only_once(bench, monkeypatch):
    from unittest.mock import Mock

    _missing_approval(bench, monkeypatch)
    read = Mock(wraps=module.read_folder)
    monkeypatch.setattr(module, "read_folder", read)
    bench.pause_for_help("Missing approval.")
    asyncio.run(
        bench.resolve_blocker(AsyncMock(return_value="Try repairing this mapping"))
    )
    bench.capability_gaps()
    assert read.call_count == 1


@pytest.mark.parametrize("value", [{"const": "A123"}, {"fixture": "approval"}])
def test_fixture_seals_but_cannot_make_a_missing_approval_repairable(
    bench, monkeypatch, value
):
    from fi.alk.harness.bindings import AgentTool, Value, binding_problems

    _missing_approval(bench, monkeypatch)
    bench.binding.tools[0].steps[0].arguments["approval_id"] = Value.model_validate(
        value
    )
    bench.binding.fixtures = {"approval": "A123"}
    problems = binding_problems(
        agent_tools=[
            AgentTool(
                name="post_reply",
                description="Reply",
                parameters=bench.profile.agent_tools[0]["parameters"],
                admission="routed",
            )
        ],
        tools=bench.binding.tools,
        fixtures={"approval": "A123"},
        aliases={},
        environment_tools=bench.environment_tools,
    )
    if "const" in value:
        assert any("approval_id" in problem for problem in problems)
    else:
        assert problems == []
    assert bench.capability_gaps()
