"""The cloud chat engine hands the agent its conversation in the agent's own roles.

The engine keeps the conversation itself: the simulated customer's messages (the
opening from the initiate call and each turn's output) are "user", and the agent's
own replies are "assistant". The roles the platform returns cannot be mapped
instead, because they do not say who spoke:

- The initiate call returns the customer's opening as "user", in both
  message_history and output_message, whatever the chat provider.
- Under the default "futureagi" provider a turn's message_history is the
  provider's transcript (customer "user", agent "assistant"), then the agent's
  reply as the engine sent it ("user"), then the output ("user").
- Under Vapi the transcript is the other way round: customer "assistant",
  agent "user".

The agent's tool calls stay in its history only when a tool message answering them
came back with the reply: the next customer message follows directly, and
OpenAI-format endpoints reject an unanswered tool call or an orphan tool message.
The platform still gets every tool call and tool response.

The agent is called only when the customer spoke last. A turn with no output adds no
customer message: the platform's history then ends with the engine's own input, so it
holds no new customer turn. The conversation ends with a status, "completed" when the
agent already answered and "failed" when it never could, never left ongoing.

These tests drive CloudEngine._handle_single_execution_inner with a fake API that
replays those response shapes, and check what the agent receives on every turn.
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path

import pytest

from fi.simulate.agent.wrapper import AgentInput, AgentResponse, AgentWrapper
from fi.simulate.simulation.engines.cloud import CloudEngine

CALL_ID = "call-execution-1"


def customer(n: int, role: str = "user") -> dict:
    """The simulated customer's nth message, with the role the platform gives it."""
    return {"role": role, "content": f"customer message {n}"}


def reply(n: int, role: str = "user") -> dict:
    """The agent's nth reply, with the role the platform gives it."""
    return {"role": role, "content": f"agent reply {n}"}


# What the agent should see: the customer as "user", its own replies as "assistant".
def U(n: int) -> dict:
    return customer(n, role="user")


def A(n: int) -> dict:
    return reply(n, role="assistant")


def turn(new: int, *messages: dict) -> dict:
    """One recorded agent call: the whole history, and the customer's latest message."""
    return {"messages": list(messages), "new_message": U(new)}


# The three agent calls of a conversation that ends after the agent's third reply.
THREE_TURNS = [
    turn(1, U(1)),
    turn(2, U(1), A(1), U(2)),
    turn(3, U(1), A(1), U(2), A(2), U(3)),
]


class FakeApi:
    """Replays the platform's send-message results in order and records the engine's calls."""

    def __init__(self, results: list[dict]):
        self._results = list(results)
        self.sent: list[dict] = []
        self.statuses: list[tuple] = []

    async def send_chat_message(
        self, call_execution_id, messages=None, metrics=None, initiate_chat=False
    ):
        assert call_execution_id == CALL_ID
        self.sent.append(
            {"initiate_chat": initiate_chat, "messages": copy.deepcopy(messages)}
        )
        return {"result": self._results.pop(0)}

    async def update_call_execution_status(self, call_execution_id, status, ended_reason=None):
        self.statuses.append((call_execution_id, status, ended_reason))
        return {}


class RecordingAgent(AgentWrapper):
    """Records what the engine hands the agent, and replies "agent reply <n>".

    Given responses, it returns those in order instead.
    """

    def __init__(self, responses: list | None = None):
        self.calls: list[dict] = []
        self._responses = list(responses or [])

    async def call(self, input: AgentInput) -> str | AgentResponse:
        self.calls.append(
            {
                "messages": copy.deepcopy(input.messages),
                "new_message": copy.deepcopy(input.new_message),
            }
        )
        if self._responses:
            return self._responses.pop(0)
        return reply(len(self.calls))["content"]


NO_REPLY = "The simulated customer did not reply"


def run_conversation(
    results: list[dict], responses: list | None = None, statuses: list[tuple] = ()
) -> tuple[list[dict], FakeApi]:
    engine = CloudEngine(api_key="test-key", secret_key="test-secret")
    engine._using_simulator_attributes = None
    engine.api = FakeApi(results)
    agent = RecordingAgent(responses)

    asyncio.run(engine._handle_single_execution_inner(CALL_ID, agent))

    # The engine catches its own errors and reports them as a status update; a test
    # whose conversation broke must not pass on whatever was recorded before that.
    assert engine.api.statuses == list(statuses)
    assert engine.api._results == []
    return agent.calls, engine.api


def initiate() -> dict:
    """The initiate result: the customer's opening as "user" in both fields."""
    return {"message_history": [customer(1)], "output_message": [customer(1)], "chat_ended": False}


@pytest.mark.parametrize(
    "initiate_result",
    [
        initiate(),
        {"output_message": [customer(1)]},
        {"outputMessage": customer(1)},
    ],
    ids=["history-and-output", "output-list-only", "output-dict-only"],
)
def test_the_customers_opening_reaches_the_agent_as_user(initiate_result):
    calls, _ = run_conversation(
        [
            initiate_result,
            # The default provider's result after the agent's first reply.
            {
                "message_history": [customer(1), reply(1), customer(2)],
                "output_message": [customer(2)],
            },
            {
                "message_history": [
                    customer(1),
                    reply(1, role="assistant"),
                    customer(2),
                    reply(2),
                    customer(3),
                ],
                "output_message": [customer(3)],
                "chat_ended": True,
            },
        ]
    )

    assert calls[0] == turn(1, U(1))
    assert calls[1] == turn(2, U(1), A(1), U(2))
    assert len(calls) == 2


def test_the_default_provider_conversation_alternates_customer_and_agent():
    calls, api = run_conversation(
        [
            initiate(),
            # Each result: the provider's transcript (customer "user", agent "assistant"),
            # the agent's reply as sent ("user"), then the customer's next message ("user").
            {
                "message_history": [customer(1), reply(1), customer(2)],
                "output_message": [customer(2)],
                "chat_ended": False,
            },
            {
                "message_history": [
                    customer(1),
                    reply(1, role="assistant"),
                    customer(2),
                    reply(2),
                    customer(3),
                ],
                "output_message": customer(3),
                "chat_ended": False,
            },
            {
                "message_history": [
                    customer(1),
                    reply(1, role="assistant"),
                    customer(2),
                    reply(2, role="assistant"),
                    customer(3),
                    reply(3),
                    customer(4),
                ],
                "output_message": [customer(4)],
                "chat_ended": True,
            },
        ]
    )

    assert calls == THREE_TURNS
    # The agent's replies still go to the platform as "user".
    assert [call["messages"] for call in api.sent] == [None, [reply(1)], [reply(2)], [reply(3)]]


def test_the_vapi_conversation_alternates_customer_and_agent():
    calls, _ = run_conversation(
        [
            initiate(),
            # Vapi's transcript: the customer is "assistant", the agent "user".
            {
                "message_history": [customer(1, "assistant"), reply(1), customer(2, "assistant")],
                "output_message": [customer(2, "assistant")],
                "chat_ended": False,
            },
            {
                "messageHistory": [
                    customer(1, "assistant"),
                    reply(1),
                    customer(2, "assistant"),
                    reply(2),
                    customer(3, "assistant"),
                ],
                "outputMessage": customer(3, "assistant"),
                "chatEnded": False,
            },
            {
                "message_history": [
                    customer(1, "assistant"),
                    reply(1),
                    customer(2, "assistant"),
                    reply(2),
                    customer(3, "assistant"),
                    reply(3),
                    customer(4, "assistant"),
                ],
                "output_message": [customer(4, "assistant")],
                "chat_ended": True,
            },
        ]
    )

    assert calls == THREE_TURNS


@pytest.mark.parametrize(
    "result",
    [
        # The platform's shape: the transcript, then the agent's reply as the engine sent it.
        {"message_history": [customer(1), reply(1)]},
        # A tail with the same words as the customer's last message is still no output.
        {"message_history": [customer(1), {"role": "user", "content": "customer message 1"}]},
        # A history ending with a customer-looking message is still not an output.
        {"message_history": [customer(1), reply(1), customer(2)]},
        {"message_history": [customer(1, "assistant"), reply(1), customer(2, "assistant")]},
        {"message_history": [customer(1), reply(1), {"role": "tool", "content": "lookup result"}]},
        {"message_history": [customer(1), reply(1), {"role": "user", "content": ""}]},
        {"chat_ended": False},
    ],
    ids=["echoed-reply", "same-words", "futureagi-tail", "vapi-tail", "tool-last", "empty-last", "no-history"],
)
def test_without_an_output_the_agent_is_not_called_again(result):
    calls, api = run_conversation([initiate(), result], statuses=[(CALL_ID, "completed", NO_REPLY)])

    # The agent was not handed its own reply (or anything else) as the new message:
    # with nothing from the customer, the conversation ends with a status.
    assert calls == [turn(1, U(1))]
    assert [call["messages"] for call in api.sent] == [None, [reply(1)]]


def test_an_opening_with_no_customer_message_fails_the_call_instead_of_leaving_it_ongoing():
    calls, _ = run_conversation(
        [{"message_history": [{"role": "system", "content": "simulator note"}]}],
        statuses=[(CALL_ID, "failed", NO_REPLY)],
    )

    assert calls == []


LOOKUP = {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
REFUND = {"id": "call_2", "type": "function", "function": {"name": "refund", "arguments": "{}"}}
LOOKUP_RESULT = {"role": "tool", "tool_call_id": "call_1", "content": "lookup result"}


def after_one_tool_turn(response: AgentResponse) -> tuple[list[dict], FakeApi]:
    """The agent answers the opening with `response`, then the customer replies once."""
    return run_conversation(
        [
            initiate(),
            {"message_history": [customer(1), reply(1), customer(2)], "output_message": [customer(2)]},
            {"output_message": [customer(3)], "chat_ended": True},
        ],
        responses=[response],
    )


def test_answered_tool_calls_and_their_tool_messages_stay_in_the_agents_history():
    calls, api = after_one_tool_turn(
        AgentResponse(content="agent reply 1", tool_calls=[LOOKUP], tool_responses=[LOOKUP_RESULT])
    )

    assert calls[1] == {
        "messages": [
            U(1),
            {"role": "assistant", "content": "agent reply 1", "tool_calls": [LOOKUP]},
            LOOKUP_RESULT,
            U(2),
        ],
        "new_message": U(2),
    }
    assert len(calls) == 2
    # The platform gets the tool call and the tool message.
    assert api.sent[1]["messages"] == [
        {"role": "user", "content": "agent reply 1", "tool_calls": [LOOKUP]},
        LOOKUP_RESULT,
    ]


def test_an_unanswered_tool_call_is_left_out_of_the_agents_history():
    # As the http wrapper's openai_chat protocol returns it: tool calls, no tool responses.
    calls, api = after_one_tool_turn(AgentResponse(content="agent reply 1", tool_calls=[LOOKUP]))

    # No assistant tool call without its tool message before the next customer message.
    assert calls[1] == turn(2, U(1), A(1), U(2))
    # The platform still gets the tool call.
    assert api.sent[1]["messages"] == [
        {"role": "user", "content": "agent reply 1", "tool_calls": [LOOKUP]},
    ]


def test_tool_outputs_in_metadata_keep_only_the_calls_they_answer():
    calls, api = after_one_tool_turn(
        AgentResponse(
            content="agent reply 1",
            tool_calls=[LOOKUP, REFUND],
            metadata={
                "tool_outputs": [
                    {"call_id": "call_1", "output": {"found": True}},
                    # Answers no call the agent made.
                    {"call_id": "call_9", "output": "stray"},
                ]
            },
        )
    )

    assert calls[1]["messages"] == [
        U(1),
        {"role": "assistant", "content": "agent reply 1", "tool_calls": [LOOKUP]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"found": true}'},
        U(2),
    ]
    # The platform still gets every tool call and every tool output.
    assert api.sent[1]["messages"] == [
        {"role": "user", "content": "agent reply 1", "tool_calls": [LOOKUP, REFUND]},
        {"role": "tool", "tool_call_id": "call_1", "content": '{"found": true}'},
        {"role": "tool", "tool_call_id": "call_9", "content": "stray"},
    ]


def test_system_tool_and_empty_messages_never_reach_the_agent():
    calls, _ = run_conversation(
        [
            {
                "message_history": [
                    {"role": "system", "content": "simulator instructions"},
                    {"role": "user", "content": ""},
                    customer(1),
                    {"role": "tool", "content": "lookup result"},
                ],
            },
            {
                "message_history": [customer(1), reply(1), customer(2)],
                "output_message": [
                    {"role": "system", "content": "simulator note"},
                    {"role": "tool", "tool_call_id": "t1", "content": "lookup result"},
                    {"role": "assistant", "content": ""},
                    {"role": "user", "content": ""},
                    customer(2),
                ],
            },
            {"output_message": [customer(3)], "chat_ended": True},
        ]
    )

    assert calls == THREE_TURNS[:2]
    for call in calls:
        for message in call["messages"]:
            assert message["role"] in ("user", "assistant")
            assert message["content"]


def test_customer_messages_are_user_whatever_role_the_platform_gives():
    from fi.simulate.simulation.engines.cloud import _customer_messages

    assert _customer_messages(
        [
            customer(1, "assistant"),
            customer(2, "user"),
            {"content": "customer message 3"},
            {"role": "system", "content": "simulator instructions"},
            {"role": "tool", "content": "lookup result"},
            {"role": "user", "content": ""},
            {"role": "assistant", "content": None},
            "not a message",
        ]
    ) == [U(1), U(2), U(3)]


def test_customer_messages_takes_a_single_message_or_none():
    from fi.simulate.simulation.engines.cloud import _customer_messages

    assert _customer_messages(customer(1, "assistant")) == [U(1)]
    assert _customer_messages(None) == []


def test_ci_runs_this_file():
    workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "sdk-smoke.yml"
    assert "tests/test_cloud_engine_history_roles.py" in workflows.read_text(encoding="utf-8")



# --- The old Simulate API warns before it is removed -----------------------------------------
# Kept in this file because CI runs it (see test_ci_runs_this_file); the studio imports are local
# so this file's existing tests never depend on them.

_SUNSET = "no earlier than 1 February 2027"


class _SunsetStop(Exception):
    pass


def _sunset_config():
    from types import SimpleNamespace

    return SimpleNamespace(
        api_key="key", secret_key="secret", api_url="https://platform.example"
    )


def _legacy_warnings(caught):
    return [one for one in caught if issubclass(one.category, FutureWarning)]


def test_sunset_messages_name_the_date_and_the_replacement():
    from fi.simulate import _sunset

    for message in (
        _sunset.CLOUD_TEST_RUNNER,
        _sunset.STUDIO_SCENARIO_GENERATION,
        _sunset.STUDIO_SCENARIO_PULL,
    ):
        assert _SUNSET in message
        assert "Environments" in message
    assert "local text and LiveKit modes are not affected" in _sunset.CLOUD_TEST_RUNNER


def test_sunset_cloud_mode_warns_before_it_calls_the_platform(monkeypatch):
    from fi.simulate.simulation.engines import cloud

    def refuse(*_args, **_kwargs):
        raise _SunsetStop

    monkeypatch.setattr(cloud, "APIRoutes", refuse)
    engine = CloudEngine("key", "secret", "https://platform.example")

    with pytest.warns(FutureWarning, match=_SUNSET), pytest.raises(_SunsetStop):
        asyncio.run(engine.run(run_id="run-1", agent_callback=lambda *_: "hi"))


def test_sunset_test_runner_warning_names_the_callers_line(monkeypatch):
    import warnings

    from fi.simulate.simulation import runner as runner_module
    from fi.simulate.simulation.engines import cloud

    def refuse(*_args, **_kwargs):
        raise _SunsetStop

    monkeypatch.setattr(cloud, "APIRoutes", refuse)
    runner = runner_module.TestRunner("key", "secret", "https://platform.example")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(_SunsetStop):
            asyncio.run(runner.run_test(run_id="run-1", agent_callback=lambda *_: "hi"))

    legacy = _legacy_warnings(caught)
    assert len(legacy) == 1
    # A coroutine's callers are the kit's runner and asyncio; the warning skips both.
    assert legacy[0].filename == __file__


def test_sunset_cloud_mode_argument_errors_do_not_warn():
    import warnings

    engine = CloudEngine("key", "secret", "https://platform.example")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(ValueError):
            asyncio.run(engine.run(agent_callback=lambda *_: "hi"))

    assert _legacy_warnings(caught) == []


def test_sunset_generating_a_scenario_warns_once(monkeypatch):
    import warnings

    from fi.alk.studio import _generate
    from fi.simulate import _sunset

    def request_json(url, _headers, *, method="GET", payload=None, timeout=30.0):
        return {"results": [{"id": "scenario-123", "name": "repeatable"}]}

    def fetch(scenario_id, **_kwargs):
        # The real fetch_scenario warns too; inside generate_scenario it must stay quiet.
        _sunset.warn_legacy_simulate(_sunset.STUDIO_SCENARIO_GENERATION)
        return "reused-scenario"

    monkeypatch.setattr(_generate, "_request_json", request_json)
    monkeypatch.setattr(_generate, "fetch_scenario", fetch)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        result = _generate.generate_scenario(
            _generate.PlatformScenarioRequest(
                name="repeatable", platform_agent_definition_id="agent-123"
            ),
            config=_sunset_config(),
        )

    assert result == "reused-scenario"
    legacy = _legacy_warnings(caught)
    assert [str(one.message) for one in legacy] == [_sunset.STUDIO_SCENARIO_GENERATION]
    # Attributed to the caller, not to the studio module.
    assert legacy[0].filename == __file__


def test_sunset_fetching_a_scenario_warns_on_its_own():
    from fi.alk.studio import _generate

    with pytest.warns(FutureWarning, match=_SUNSET), pytest.raises(ValueError):
        _generate.fetch_scenario("  ", config=_sunset_config())


def test_sunset_pulling_scenarios_warns(monkeypatch):
    from fi.alk.studio import _download

    def get_json(url, headers, *, timeout=30.0):
        raise _SunsetStop

    monkeypatch.setattr(_download, "_get_json", get_json)

    with pytest.warns(FutureWarning, match="Pulling platform scenarios"):
        with pytest.raises(_SunsetStop):
            _download.pull_scenarios(config=_sunset_config())


def test_sunset_quiet_block_restores_warnings_after_it():
    import warnings

    from fi.simulate import _sunset

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with _sunset.legacy_simulate_warned():
            _sunset.warn_legacy_simulate(_sunset.CLOUD_TEST_RUNNER)
        _sunset.warn_legacy_simulate(_sunset.CLOUD_TEST_RUNNER)

    assert len(_legacy_warnings(caught)) == 1


# --- `fi run` counts an evaluation with no result as a failure -------------------------------
# Kept in this file because CI runs it (see test_ci_runs_this_file); the CLI imports are local
# so this file's existing tests never depend on them.


def _no_result_rows(count, name="g"):
    return [{"name": name, "output": None, "runtime": 0} for _ in range(count)]


def _assert_on(results, *conditions, template="g"):
    from fi.cli.assertions import AssertionEvaluator

    config = {"assertions": [{"template": template, "conditions": list(conditions)}]}
    return AssertionEvaluator({"eval_results": results}, config).evaluate_all()


def test_rows_with_no_result_fail_a_score_assertion_instead_of_leaving_the_average():
    rows = _no_result_rows(9) + [{"name": "g", "output": 0.9, "runtime": 5}]

    report = _assert_on(rows, "avg_score >= 0.8")

    assert report.failed == 1
    assert "9 of 10" in report.outcomes[0].message


def test_a_template_with_no_results_fails_its_assertions_instead_of_skipping():
    from fi.cli.assertions import AssertionEvaluator, AssertionResult

    only_errors = _assert_on(_no_result_rows(3), "avg_score >= 0.8", "runtime_avg < 100")
    never_ran = _assert_on([], "pass_rate >= 0.5")

    assert [o.result for o in only_errors.outcomes] == [AssertionResult.FAILED] * 2
    assert all("produced no result" in o.message for o in only_errors.outcomes)
    assert [o.result for o in never_ran.outcomes] == [AssertionResult.FAILED]
    # on_fail still applies, and rows that ran but are not scores still skip a score assertion.
    warned = AssertionEvaluator(
        {"eval_results": _no_result_rows(2)},
        {"assertions": [{"template": "g", "conditions": ["avg_score >= 0.8"], "on_fail": "warn"}]},
    ).evaluate_all()
    labels = _assert_on([{"name": "g", "output": "yes", "runtime": 1}], "avg_score >= 0.8")
    assert (warned.failed, warned.warnings) == (0, 1)
    assert labels.outcomes[0].result == AssertionResult.SKIPPED


def test_hybrid_run_without_keys_exits_non_zero_for_a_cloud_only_template(tmp_path, monkeypatch):
    import json

    from typer.testing import CliRunner

    from fi.cli.assertions import ExitCode
    from fi.cli.main import app

    monkeypatch.delenv("FI_API_KEY", raising=False)
    monkeypatch.delenv("FI_SECRET_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data.json"
    data.write_text(json.dumps([{"input": "q", "output": "a", "context": "c"}]), encoding="utf-8")

    result = CliRunner().invoke(
        app,
        ["run", "--mode", "hybrid", "-e", "groundedness", "-d", str(data), "--no-save", "-q"],
    )

    # A crash also exits 1; the CLI must have chosen the code itself.
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == ExitCode.EVALUATION_ERROR, result.output


@pytest.mark.parametrize("quiet", [[], ["-q"]], ids=["default", "quiet"])
def test_an_evaluation_that_raises_exits_non_zero(tmp_path, monkeypatch, quiet):
    import json

    from typer.testing import CliRunner

    from fi.cli.assertions import ExitCode
    from fi.cli.main import app
    from fi.evals.local import HybridEvaluator

    def evaluate(self, **kwargs):
        raise RuntimeError("metric exploded")

    monkeypatch.setattr(HybridEvaluator, "evaluate", evaluate)
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data.json"
    data.write_text(json.dumps([{"response": "hello world"}]), encoding="utf-8")

    result = CliRunner().invoke(
        app, ["run", "--mode", "local", "-e", "contains", "-d", str(data), "--no-save", *quiet]
    )

    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == ExitCode.EVALUATION_ERROR, result.output
    summary = "1 of 1 evaluation(s) produced no result"
    if quiet:
        # Quiet mode still says why it failed, on stderr only.
        assert summary in result.stderr
        assert "metric exploded" in result.stderr
        assert "produced no result" not in result.stdout
    else:
        # Otherwise the error and the summary panel go to the console, on stdout.
        assert summary in result.stdout
        assert "metric exploded" in result.stdout
        assert "produced no result" not in result.stderr


class _FailingJudge:
    """A local LLM whose judge fails: it raises, or returns OllamaLLM.judge's own error result."""

    def __init__(self, fails_by: str):
        self.fails_by = fails_by
        self.calls = 0

    def is_available(self):
        return True

    def judge(self, **kwargs):
        self.calls += 1
        if self.fails_by == "raises":
            raise RuntimeError("judge exploded")
        return {
            "score": 0.0,
            "passed": False,
            "reason": "Evaluation failed: judge exploded",
            "error": True,
        }


@pytest.mark.parametrize("fails_by", ["raises", "error-result"])
def test_a_local_judge_error_is_no_result_and_exits_non_zero(tmp_path, monkeypatch, fails_by):
    import json

    from typer.testing import CliRunner

    from fi.cli.assertions import ExitCode
    from fi.cli.main import app
    from fi.evals.local import HybridEvaluator, LocalLLMFactory

    judge = _FailingJudge(fails_by)
    monkeypatch.setattr(LocalLLMFactory, "from_string", classmethod(lambda cls, spec: judge))
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data.json"
    data.write_text(json.dumps([{"input": "q", "output": "a", "context": "c"}]), encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "run", "--mode", "local", "--local-llm", "ollama/test", "-e", "groundedness",
            "-d", str(data), "--no-save", "-q",
        ],
    )

    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == ExitCode.EVALUATION_ERROR, result.output
    # The judge ran, so the exit came from its error, not from routing or a missing LLM.
    assert judge.calls == 1
    assert "1 of 1 evaluation(s) produced no result" in result.stderr

    # The row carries no score (not 0.0) and keeps the error.
    rows = HybridEvaluator(local_llm=judge, offline_mode=True).evaluate(
        "groundedness", [{"input": "q", "output": "a"}]
    ).results.eval_results
    assert judge.calls == 2
    assert [row.output for row in rows] == [None]
    assert rows[0].reason.startswith("Local LLM error: ")
    assert "judge exploded" in rows[0].reason


def test_an_invalid_metric_input_has_no_score_and_keeps_its_reason():
    from fi.evals.metrics.base_metric import BaseMetric
    from fi.evals.types import TextMetricInput

    class Length(BaseMetric[TextMetricInput]):
        @property
        def metric_name(self):
            return "length"

        def compute_one(self, inputs):
            return {"output": float(len(inputs.response)), "reason": "counted"}

    rows = Length().evaluate(
        [{"response": "abc"}, {"expected_response": "abc"}, "not a dict"]
    ).eval_results

    assert (rows[0].output, rows[0].reason) == (3.0, "counted")
    assert [row.output for row in rows[1:]] == [None, None]
    assert all(row.reason.startswith("Input validation failed: ") for row in rows[1:])
    assert "invalid type 'str'" in rows[2].reason


def test_an_evaluation_that_returns_no_rows_exits_non_zero(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from fi.cli.assertions import AssertionEvaluator, ExitCode
    from fi.cli.main import app
    from fi.evals.local import HybridEvaluator

    def evaluate(self, **kwargs):
        return SimpleNamespace(results=SimpleNamespace(eval_results=[]), executed_locally=[])

    monkeypatch.setattr(HybridEvaluator, "evaluate", evaluate)
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data.json"
    data.write_text(json.dumps([{"response": "hello world"}]), encoding="utf-8")

    result = CliRunner().invoke(
        app, ["run", "--mode", "local", "-e", "contains", "-d", str(data), "--no-save", "-q"]
    )

    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == ExitCode.EVALUATION_ERROR, result.output
    assert "1 of 1 evaluation(s) produced no result" in result.stderr
    # The row recorded for it fails the threshold shortcut instead of leaving the template out.
    thresholds = {"thresholds": {"default_pass_rate": 0.5}}
    report = AssertionEvaluator({"eval_results": _no_result_rows(1)}, thresholds).evaluate_all()
    assert (report.total_assertions, report.failed) == (1, 1)


def test_history_and_junit_count_rows_with_no_result_as_failures(tmp_path):
    from fi.cli.commands.export import _export_junit
    from fi.cli.storage import RunHistory
    from fi.evals.types import BatchRunResult, EvalResult

    history = RunHistory(storage_dir=tmp_path / "runs")
    rows = [EvalResult(name="g", output=None, reason="Cloud unavailable") for _ in range(3)]

    record = history.save_run(BatchRunResult(eval_results=rows), templates=["g"])
    output = tmp_path / "r.xml"
    _export_junit(record, history.load_results(record.run_id), output)
    xml = output.read_text(encoding="utf-8")

    assert (record.failed, record.successful) == (3, 0)
    assert xml.count("<error ") == 3
    assert 'errors="3"' in xml
