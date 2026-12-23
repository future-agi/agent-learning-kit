"""What a Claude stage records: each turn's own tokens, priced here, never the CLI's estimate.

The Claude Code CLI reports running totals within one connection, so a stage that sends a second
message would count its first turn again if results were added as reported. The simulated
customer's tokens are billed from these figures, so they must be each query's own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import ResultMessage

from fi.alk.harness import spend
from fi.alk.harness.backends import ConversationSession, SessionSpec, StageDone
from fi.alk.harness.backends import claude as claude_backend
from fi.alk.harness.backends import vertex_gemini
from fi.alk.harness.backends.claude import ClaudeBackend, ClaudeSession
from fi.alk.harness.backends.vertex_gemini import priced
from fi.alk.harness.session import Stage, Turn

M = "gemini-3.7-flash"
W = "gemini-3.6-flash"


@pytest.fixture(autouse=True)
def _a_priced_day(monkeypatch):
    """Prices are a dated schedule; these tests are about counting, so the day is fixed."""

    monkeypatch.setattr(vertex_gemini, "_today", lambda: date(2026, 12, 1))
    # A journal the machine names must not receive these tests' turns.
    monkeypatch.delenv(spend.JOURNAL_ALIAS, raising=False)
    spend._stages.clear()
    spend.journal_to(None)
    claude_backend._kept.clear()
    yield
    spend._stages.clear()
    spend.journal_to(None)


def _usage(tokens_in, tokens_out=0, cached=0):
    return {
        "inputTokens": tokens_in,
        "outputTokens": tokens_out,
        "cacheReadInputTokens": cached,
    }


def _result(model_usage, *, usage=None, cli_cost=9.99):
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s",
        total_cost_usd=cli_cost,
        usage=usage,
        model_usage=model_usage,
    )


def _session(*, resume=None, reported=None):
    return ClaudeSession(SimpleNamespace(resume=resume), reported_model=reported)


def _done(session, message):
    [done] = session._translate(message)
    return done


class _NoProcess:
    """The SDK client, minus the CLI: only the session's own bookkeeping is under test."""

    def __init__(self, options):
        pass

    async def connect(self):
        pass

    async def disconnect(self):
        pass


def test_two_results_on_one_connection_record_their_own_turns():
    session = _session()
    first = _done(session, _result({M: _usage(100_000, 1_000)}))
    second = _done(session, _result({M: _usage(200_000, 2_000)}))

    assert (first.tokens_in, first.tokens_out) == (100_000, 1_000)
    assert (second.tokens_in, second.tokens_out) == (100_000, 1_000)
    assert first.cost_usd is not None
    assert second.cost_usd == pytest.approx(priced(M, 100_000, 1_000))


def test_a_new_connection_takes_its_first_result_whole(monkeypatch):
    """Larger than the old baseline on purpose: a kept baseline would give 50k, not fail."""
    monkeypatch.setattr("fi.alk.harness.backends.claude.ClaudeSDKClient", _NoProcess)
    session = _session()

    async def reconnect():
        await session.start()
        _done(session, _result({M: _usage(100_000, 1_000)}))
        await session.stop()
        await session.start()
        return _done(session, _result({M: _usage(150_000, 1_500)}))

    again = asyncio.run(reconnect())

    assert (again.tokens_in, again.tokens_out) == (150_000, 1_500)


def test_cache_reads_are_priced_at_the_cache_rate():
    """Cached input costs a tenth of fresh input on Vertex; pricing it as fresh overstates the turn."""
    done = _done(_session(), _result({M: _usage(100_000, 0, cached=900_000)}))

    assert (done.tokens_in, done.tokens_cached) == (1_000_000, 900_000)
    assert done.cost_usd == pytest.approx(priced(M, 1_000_000, 0, 900_000))
    assert done.cost_usd == pytest.approx(0.1425)


def test_a_turn_with_input_and_no_output_is_still_a_report():
    """Only a result with no counts at all is "no report"; input alone was still spent."""
    done = _done(_session(), _result({M: _usage(1_000, 0)}))

    assert (done.tokens_in, done.tokens_out) == (1_000, 0)
    assert done.cost_usd == pytest.approx(priced(M, 1_000, 0))
    assert done.cost_usd > 0


def test_a_difference_below_the_querys_own_usage_takes_the_totals_whole():
    """Totals that restarted and came back above the baseline, or a CLI that reports each query on
    its own, would otherwise record less than the query's own usage."""
    session = _session()
    _done(
        session,
        _result(
            {M: _usage(100_000, 1_000)},
            usage={"input_tokens": 100_000, "output_tokens": 1_000},
        ),
    )
    second = _done(
        session,
        _result(
            {M: _usage(120_000, 1_200)},
            usage={"input_tokens": 120_000, "output_tokens": 1_200},
        ),
    )

    assert (second.tokens_in, second.tokens_out) == (120_000, 1_200)


def test_the_totals_taken_whole_include_a_workers_tokens():
    """`usage` leaves out a worker model's tokens; the totals taken whole don't, so a fallback to
    the query's own usage would drop them."""
    worker = "gemini-3.6-flash"
    session = _session()
    _done(session, _result({M: _usage(100_000, 1_000)}))
    second = _done(
        session,
        _result(
            {M: _usage(120_000, 1_200), worker: _usage(30_000, 300)},
            usage={"input_tokens": 120_000, "output_tokens": 1_200},
        ),
    )

    assert (second.tokens_in, second.tokens_out) == (150_000, 1_500)


def test_cache_reads_below_the_querys_own_usage_take_the_totals_whole():
    """Tokens in and out can both clear the query's own usage while the cache reads fall short; the
    counts are then compared one by one, not on the output alone."""
    session = _session()
    _done(session, _result({M: _usage(100_000, 1_000, cached=50_000)}))
    second = _done(
        session,
        _result(
            {M: _usage(130_000, 1_200, cached=60_000)},
            usage={
                "input_tokens": 5_000,
                "output_tokens": 100,
                "cache_read_input_tokens": 20_000,
            },
        ),
    )

    assert (second.tokens_in, second.tokens_out, second.tokens_cached) == (
        190_000,
        1_200,
        60_000,
    )


def test_a_lower_count_takes_all_three_counts_whole():
    """Totals that went down restarted where the kit couldn't see; none of them is a difference."""
    session = _session()
    _done(session, _result({M: _usage(100_000, 1_000, cached=50_000)}))
    after = _done(session, _result({M: _usage(120_000, 500, cached=60_000)}))
    following = _done(session, _result({M: _usage(130_000, 600, cached=70_000)}))

    assert (after.tokens_in, after.tokens_out, after.tokens_cached) == (
        180_000,
        500,
        60_000,
    )
    # The restarted totals are the new baseline, so the next result is only its own turn.
    assert (following.tokens_in, following.tokens_out, following.tokens_cached) == (
        20_000,
        100,
        10_000,
    )


def test_fewer_fresh_input_tokens_take_all_three_counts_whole():
    """Fresh input never falls within one connection, so a fall is an unseen restart. A difference
    there would record more cached than input tokens, which the platform's authoring bill refuses."""
    session = _session()
    _done(session, _result({M: _usage(100_000, 1_000, cached=10_000)}))
    after = _done(session, _result({M: _usage(5_000, 1_100, cached=200_000)}))

    assert (after.tokens_in, after.tokens_out, after.tokens_cached) == (
        205_000,
        1_100,
        200_000,
    )
    assert after.tokens_cached <= after.tokens_in


def test_a_resumed_result_with_no_usage_and_no_baseline_is_unpriced(caplog):
    """Its carried totals can't be told apart from the old process's, so the turn is unpriced,
    never a silent 0."""
    caplog.set_level(logging.WARNING, logger="fi.alk.harness.backends.claude")
    done = _done(
        _session(resume="earlier"), _result({M: _usage(500_000, 5_000)}, usage=None)
    )

    assert (done.tokens_in, done.tokens_out, done.tokens_cached) == (0, 0, 0)
    assert done.cost_usd is None
    assert "reported no usage" in caplog.text
    Stage(SessionSpec(system_prompt="x"), name="builder")._events(done, Turn())
    assert spend.snapshot()["unpriced_turns"] == 1


def _with_writer(session, model_usage, usage):
    """A result whose totals carry a worker's tokens that `usage` (main thread only) leaves out."""
    return _done(
        session,
        ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="builder-session",
            total_cost_usd=0.0,
            usage=usage,
            model_usage=model_usage,
        ),
    )


@pytest.mark.parametrize("first_usage", [{"input_tokens": 30_000, "output_tokens": 300}, None])
def test_a_resumed_turn_bills_the_writer_workers_tokens(tmp_path, first_usage):
    """a builder turn on a resumed connection bills its scenario writer's tokens too.

    The old process left totals of 500k/5k. On the resumed connection the first result's totals
    are those plus the main thread's M (30k/300) and the writer's W (200k/2k); `usage` is M alone.
    The second result's totals grow by N (20k/100). The ledger must hold M + W + N."""
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path / "config")}
    old = ClaudeSession(SimpleNamespace(resume=None, env=env))
    _with_writer(old, {M: _usage(500_000, 5_000)}, {"input_tokens": 1, "output_tokens": 1})

    resumed = ClaudeSession(SimpleNamespace(resume="builder-session", env=env))
    first = _with_writer(resumed, {M: _usage(730_000, 7_300)}, first_usage)
    second = _with_writer(resumed, {M: _usage(750_000, 7_400)}, None)

    assert (first.tokens_in + second.tokens_in, first.tokens_out + second.tokens_out) == (
        30_000 + 200_000 + 20_000,
        300 + 2_000 + 100,
    )
    assert first.cost_usd is not None and first.cost_usd > 0


def test_an_unpriced_model_is_unpriced_even_with_the_cli_estimate():
    """The CLI's estimate for a non-Claude model is a guess, about 7x Gemini's rate."""
    session = _session()
    done = _done(
        session, _result({"a-model-nobody-priced": _usage(1_000, 10)}, cli_cost=0.5)
    )

    assert done.cost_usd is None
    Stage(SessionSpec(system_prompt="x"), name="customer")._events(done, Turn())
    ledger = spend.snapshot()
    assert ledger["unpriced_turns"] == 1
    assert ledger["total_usd"] == 0.0


def test_an_alias_on_the_wire_is_priced_by_the_reported_model():
    session = _session(reported=M)
    done = _done(session, _result({"alias-on-the-wire": _usage(1_000_000, 10)}))

    assert done.cost_usd == pytest.approx(priced(M, 1_000_000, 10))
    assert done.models == {M}


@pytest.mark.parametrize(
    "nothing", [{}, None, {M: _usage(0)}], ids=["empty", "missing", "all-zero"]
)
def test_a_result_with_no_usage_costs_nothing_and_keeps_the_baseline(nothing):
    """A first-call error arrives with no usage. It cost nothing, and None would mark a reading
    incomplete; resetting the baseline would count every earlier turn again."""
    session = _session()
    _done(session, _result({M: _usage(100_000, 1_000)}))
    empty = _done(session, _result(nothing, cli_cost=0.0))
    after = _done(session, _result({M: _usage(130_000, 1_300)}))

    assert (empty.tokens_in, empty.tokens_out, empty.tokens_cached) == (0, 0, 0)
    assert empty.cost_usd == 0.0
    assert (after.tokens_in, after.tokens_out) == (30_000, 300)


def test_a_resumed_first_result_takes_usage_not_the_carried_totals():
    """SDK 0.2.176 on carries the old process's totals over a resume; `usage` is this query's."""
    session = _session(resume="earlier")
    first = _done(
        session,
        _result(
            {M: _usage(500_000, 5_000)},
            usage={
                "input_tokens": 30_000,
                "cache_read_input_tokens": 10_000,
                "output_tokens": 70,
            },
        ),
    )
    second = _done(session, _result({M: _usage(520_000, 5_007)}))

    assert (first.tokens_in, first.tokens_out, first.tokens_cached) == (
        40_000,
        70,
        10_000,
    )
    assert (second.tokens_in, second.tokens_out) == (20_000, 7)


def test_two_priced_models_with_no_alias_give_the_higher_price():
    session = _session()
    done = _done(
        session,
        _result(
            {M: _usage(600_000, 6_000), "gemini-3.5-flash": _usage(400_000, 4_000)}
        ),
    )

    cheaper, dearer = (
        priced(M, 1_000_000, 10_000),
        priced("gemini-3.5-flash", 1_000_000, 10_000),
    )
    assert dearer > cheaper
    assert done.cost_usd == pytest.approx(dearer)


# -- the bundled CLI against a local stub, through ClaudeBackend, ClaudeSession and Stage ---------


class _MessagesStub(BaseHTTPRequestHandler):
    """The Messages API on 127.0.0.1. Every request gets its own usage, and is logged as the truth
    the ledger must equal."""

    served = 0
    log: list[tuple[int, int]] = []

    def log_message(self, *args) -> None:
        pass

    def _json(self, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _event(self, name: str, data: dict) -> None:
        self.wfile.write(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def do_HEAD(self) -> None:
        self.send_response(200)
        self.end_headers()

    def do_GET(self) -> None:
        self._json({"data": [], "has_more": False})

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            request = json.loads(raw)
        except ValueError:
            request = {}
        if "count_tokens" in self.path:
            self._json({"input_tokens": 10})
            return
        model = request.get("model") or M
        _MessagesStub.served += 1
        n = _MessagesStub.served
        fresh, cached, written = 1_000 * n, 100 * n, 10 * n
        _MessagesStub.log.append((fresh + cached, written))
        usage = {
            "input_tokens": fresh,
            "output_tokens": written,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": cached,
        }
        if not request.get("stream"):
            self._json(
                {
                    "id": f"msg_{n}",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": usage,
                }
            )
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        self._event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_{n}",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {**usage, "output_tokens": 1},
                },
            },
        )
        self._event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        )
        self._event(
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Sure, go on."},
            },
        )
        self._event("content_block_stop", {"type": "content_block_stop", "index": 0})
        self._event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": written},
            },
        )
        self._event("message_stop", {"type": "message_stop"})


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """The real CLI, aimed at the stub. The key is a placeholder, and every other route it could
    take points at a closed local port."""
    _MessagesStub.served = 0
    _MessagesStub.log = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MessagesStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    nowhere = "http://127.0.0.1:9"
    for name, value in {
        "ALK_CLAUDE_GATEWAY_URL": f"http://127.0.0.1:{server.server_address[1]}",
        "ALK_CLAUDE_GATEWAY_API_KEY": "placeholder-not-a-key",
        "ANTHROPIC_VERTEX_BASE_URL": nowhere,
        "ANTHROPIC_BEDROCK_BASE_URL": nowhere,
        "ANTHROPIC_FOUNDRY_BASE_URL": nowhere,
        "OTEL_EXPORTER_OTLP_ENDPOINT": nowhere,
        "CLAUDE_CODE_ENABLE_TELEMETRY": "0",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
    }.items():
        monkeypatch.setenv(name, value)
    for name in (
        "AGENTCC_BASE_URL",
        "AGENTCC_API_KEY",
        "AGENTCC_CLAUDE_MODEL_ALIAS",
        "ALK_HARNESS",
        "ALK_HARNESS_MODEL",
        spend.JOURNAL_ALIAS,
    ):
        monkeypatch.delenv(name, raising=False)
    # No alias on the wire, so the ledger's model is the one the table prices.
    monkeypatch.setattr("fi.agentcc.gateway", lambda: None, raising=False)
    work = tmp_path / "work"
    work.mkdir()
    # The customer's stage names no folder, so the CLI runs where the test does.
    monkeypatch.chdir(work)
    try:
        yield work
    finally:
        server.shutdown()
        server.server_close()


def _truth() -> tuple[int, int]:
    return (
        sum(tokens_in for tokens_in, _ in _MessagesStub.log),
        sum(tokens_out for _, tokens_out in _MessagesStub.log),
    )


def _spec(work, conversation=None) -> SessionSpec:
    return SessionSpec(
        system_prompt="Be brief.",
        max_turns=3,
        model=M,
        gated=False,
        cwd=str(work),
        conversation=conversation,
    )


def _ledger(stage: str) -> dict:
    [entry] = [one for one in spend.snapshot()["stages"] if one["stage"] == stage]
    return entry


def test_the_cli_two_messages_on_one_connection_record_each_turn(cli):
    async def talk():
        async with Stage(_spec(cli), name="author", backend=ClaudeBackend()) as stage:
            await stage.say("one")
            await stage.say("two")

    asyncio.run(asyncio.wait_for(talk(), 150))

    entry = _ledger("author")
    assert len(_MessagesStub.log) >= 2
    assert (entry["tokens_in"], entry["tokens_out"]) == _truth()
    assert entry["unpriced"] == 0


def test_the_cli_a_resume_then_one_more_message_is_the_true_sum(cli):
    """Newer SDKs carry the totals over a resume, older ones restart them; either way the ledger
    is what the queries used."""

    def conversation(resume=None):
        return ConversationSession(
            app_name="alk",
            user_id="u",
            session_id="conversation",
            resume_session_id=resume,
        )

    async def talk():
        async with Stage(
            _spec(cli, conversation()), name="chat", backend=ClaudeBackend()
        ) as stage:
            await stage.say("one")
            await stage.say("two")
        assert stage.session_id
        async with Stage(
            _spec(cli, conversation(stage.session_id)),
            name="chat",
            backend=ClaudeBackend(),
        ) as again:
            await again.say("three")

    asyncio.run(asyncio.wait_for(talk(), 150))

    entry = _ledger("chat")
    assert len(_MessagesStub.log) >= 3
    assert (entry["tokens_in"], entry["tokens_out"]) == _truth()


def test_the_cli_customer_lines_bill_their_true_tokens(cli):
    """The simulated customer is billed from `simulator_input_tokens`, one query per line."""
    from fi.alk.harness.contract import AgentContract
    from fi.alk.harness.run import conversation
    from fi.alk.harness.scenario import Scenario

    async def agent_replies(text):
        return "Your order ships tomorrow."

    async def nothing(*_args):
        return None

    target = SimpleNamespace(
        open=nothing, say=agent_replies, close=nothing, spent_usd=0.0
    )
    # The opening and two answers: three customer lines on one connection.
    scenario = Scenario(
        name="order", instruction="Ask where your order is.", max_turns=2
    )

    transcript = asyncio.run(
        asyncio.wait_for(
            conversation.converse(target, scenario, AgentContract(), model=M), 150
        )
    )

    assert [one.speaker for one in transcript.exchanges].count("customer") == 3
    assert len(_MessagesStub.log) >= 3
    assert (
        transcript.simulator_input_tokens,
        transcript.simulator_output_tokens,
    ) == _truth()


# -- #225's tripwire ------------------------------------------------------------------------------


def _read_with(tmp_path, monkeypatch, live):
    """Run the build's reading over a Claude backend whose session is `live`: the opening and the
    reminder to submit, two turns. Returns the cost record the reading writes."""
    from fi.alk.harness import agent_reading, reading_entry, session

    class _LoudExit:
        """A reading's hard limit ending this process is a failure, not a silent exit."""

        def __getattr__(self, name):
            return getattr(os, name)

        @staticmethod
        def _exit(_code):
            os.write(2, b"a reading's hard limit ended the test process\n")
            os._exit(97)

    class _Claude:
        name = "claude"
        default_model = vertex_gemini.DEFAULT_MODEL

        def create(self, spec):
            return live

        def can_drive(self, model):
            return True

    monkeypatch.setattr(reading_entry, "os", _LoudExit())
    monkeypatch.setattr(reading_entry, "_SECRET_FILES", (tmp_path / "no-secrets.json",))
    monkeypatch.setenv("ALK_HARNESS_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("ALK_READING_MAX_DURATION_SECONDS", "20")
    monkeypatch.setattr(session, "resolve", lambda *a, **k: _Claude())
    source = tmp_path / "source" / "agents" / "support"
    source.mkdir(parents=True)
    (source / "agent.py").write_text("x = 1\n", encoding="utf-8")
    job = tmp_path / "job.json"
    job.write_text(
        json.dumps(
            {
                "job_id": "job",
                "run_id": "run",
                "execution": "hosted",
                "source": {
                    "kind": "github",
                    "visibility": "public",
                    "repository": "acme/agent",
                    "commit_sha": "a" * 40,
                },
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {"connector": "auto"},
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "reading"

    reading_entry.run_reading_mode(
        agent_reading._read_agent(interrupt_wait=1.0),
        job_path=job,
        source=tmp_path / "source",
        output=output,
    )

    return json.loads((output / "cost.json").read_text(encoding="utf-8"))


class _PerTurn:
    async def start(self):
        pass

    async def stop(self):
        pass

    async def send(self, message):
        pass

    async def interrupt(self):
        return True

    async def replies(self):
        # What this backend now reports: each turn's own cost, not the running total.
        yield StageDone(outcome="success", turns=1, cost_usd=0.07875, tokens_in=100_000)


def test_a_claude_reading_adds_per_turn_figures_as_they_come(tmp_path, monkeypatch):
    """The Claude backend reports each turn's own figures, so the reading adds them once and never
    takes a difference of its own: two equal turns record twice one turn, not one."""
    cost = _read_with(tmp_path, monkeypatch, _PerTurn())

    assert cost["total_usd"] == pytest.approx(0.1575)


class _CliTotals:
    """What the Claude CLI sends over one connection: each result carries the running totals, which
    the real `ClaudeSession` turns into each turn's own figures."""

    def __init__(self, turns):
        self._real = _session()
        self._results = []
        running = [0] * 5
        for turn in turns:
            running = [total + own for total, own in zip(running, turn)]
            fresh, out, cached, worker_fresh, worker_out = running
            usage = {M: _usage(fresh, out, cached)}
            if worker_fresh:
                usage[W] = _usage(worker_fresh, worker_out)
            self._results.append(_result(usage, usage=_usage(*turn[:3])))
        self._next = 0

    async def start(self):
        pass

    async def stop(self):
        pass

    async def send(self, message):
        pass

    async def interrupt(self):
        return True

    async def replies(self):
        message = self._results[self._next]
        self._next += 1
        for done in self._real._translate(message):
            yield done


def test_a_claude_reading_records_each_turn_the_cli_reports_in_running_totals(
    tmp_path, monkeypatch
):
    """The real backend and the reading together, with cache reads and a worker model: the cost
    file holds each turn's own tokens at the table's price, however the CLI accumulates them."""
    # (main fresh, main out, main cached, worker fresh, worker out) per turn.
    turns = [(60_000, 1_000, 40_000, 30_000, 300), (20_000, 500, 50_000, 0, 0)]

    cost = _read_with(tmp_path, monkeypatch, _CliTotals(turns))

    expected = sum(
        priced(M, fresh + cached, out, cached) + priced(M, worker_fresh, worker_out)
        for fresh, out, cached, worker_fresh, worker_out in turns
    )
    assert cost["total_usd"] == pytest.approx(round(expected, 6))
    assert cost["stages"][0]["tokens_in"] == sum(
        fresh + cached + worker_fresh for fresh, _, cached, worker_fresh, _ in turns
    )


def test_ci_runs_these_tests():
    """Every PR runs these tests, so the price table's shape and the cost rules are checked on each.
    The check-by date itself goes red from the weekly price-check-by workflow, not here."""
    workflow = (
        Path(__file__).resolve().parents[2] / ".github" / "workflows" / "sdk-smoke.yml"
    )
    # A whole line of the pytest list, so a commented-out or renamed entry doesn't count.
    listed = {
        line.strip() for line in workflow.read_text(encoding="utf-8").splitlines()
    }
    assert "tests/harness/test_spend.py" in listed
    assert "tests/harness/test_claude_cost.py" in listed


def test_ci_reruns_these_tests_on_the_locked_sdk():
    """The hosted image installs from uv.lock, while the main pytest step (its own job, kit-tests)
    may get another SDK. A clean-install step must read the locked version, install exactly that,
    and then run these tests."""
    import yaml

    path = (
        Path(__file__).resolve().parents[2] / ".github" / "workflows" / "sdk-smoke.yml"
    )
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
    main_jobs = [
        name
        for name, job in jobs.items()
        for step in job["steps"]
        if "pytest" in step.get("run", "") and "tests/harness/test_spend.py" in step["run"]
    ]
    assert main_jobs == ["kit-tests"]
    job = jobs["clean-install"]
    reruns = [
        step
        for step in job["steps"]
        if "uv.lock" in step.get("run", "")
        and "claude-agent-sdk==" in step["run"]
        and "tests/harness/test_claude_cost.py" in step["run"]
    ]
    assert len(reruns) == 1
    # A failed install or test must fail the job: nothing makes the step non-blocking, conditional
    # or run without bash's -e, which would let a failed install fall through to the newest SDK.
    assert not {"continue-on-error", "if", "shell"} & set(reruns[0])
    assert not {"continue-on-error", "if"} & set(job)
    run = reruns[0]["run"]
    read = run.index("uv.lock")
    install = run.index("pip install")
    assert run.index("claude-agent-sdk==") > install
    test = run.index("pytest")
    assert read < install < test
    assert "tests/harness/test_claude_cost.py" in run[test:]


# -- the reading's call budget, on the real CLI ------------------------------------------------


class _DelegatingStub(_MessagesStub):
    """A model that never finishes: the reading sends a reader out every time, and the reader
    searches every time. Each request is logged by who made it."""

    served_by: list[str] = []
    # Readers asked for in each of the reading's replies, and how long a reader's reply takes, so
    # readers sent out together are seen running together.
    fan_out = 1
    hold = 0.0
    # The model call (streamed requests, counted from 1) whose reply is the reading's save
    # instead of another reader; 0 for none.
    save_at = 0
    # What the main loop does on each of its calls, by how many replies of its own came before
    # ("agent", "glob" or "answer"; the last one repeats); empty for a reader every time.
    main_plan: tuple[str, ...] = ()
    # The reader answers in text once it has made this many calls; 0 for never.
    reader_answers_after = 0
    # What the reader's answer says; "" for an empty answer.
    reader_says = "The reader is done."
    running = 0
    most_running = 0
    # For each streamed request: who made it, how many replies of its own came before it, and
    # how many readers' requests were already open when it arrived.
    seen: list[tuple[str, int, int]] = []
    lock = threading.Lock()

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            request = json.loads(raw)
        except ValueError:
            request = {}
        if "count_tokens" in self.path:
            self._json({"input_tokens": 10})
            return
        who = "reader" if "You trace an agent's tools" in json.dumps(request.get("system")) else "main"
        offered = {tool.get("name") for tool in request.get("tools") or []}
        if not request.get("stream") or not offered:
            _DelegatingStub.served_by.append("other")
            self._json(
                {
                    "id": f"msg_other_{len(_DelegatingStub.served_by)}",
                    "type": "message",
                    "role": "assistant",
                    "model": request.get("model") or M,
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                }
            )
            return
        with _DelegatingStub.lock:
            _DelegatingStub.served_by.append(who)
            n = len(_DelegatingStub.served_by)
            call = sum(1 for each in _DelegatingStub.served_by if each != "other")
            messages = request.get("messages") or []
            earlier = sum(
                1 for message in messages if message.get("role") == "assistant"
            )
            _DelegatingStub.seen.append((who, earlier, _DelegatingStub.running))
            if who == "reader":
                _DelegatingStub.running += 1
                _DelegatingStub.most_running = max(
                    _DelegatingStub.most_running, _DelegatingStub.running
                )
        try:
            self._reply(request, who, offered, n, call)
        finally:
            if who == "reader":
                with _DelegatingStub.lock:
                    _DelegatingStub.running -= 1

    def _reply(self, request: dict, who: str, offered: set, n: int, call: int) -> None:
        earlier = sum(
            1 for message in request.get("messages") or [] if message.get("role") == "assistant"
        )
        plan = _DelegatingStub.main_plan
        step = plan[min(earlier, len(plan) - 1)] if plan and who == "main" else ""
        answers = _DelegatingStub.reader_answers_after
        if step == "answer" or (who == "reader" and answers and earlier >= answers):
            self._answer(request, n, who)
            return
        if who == "reader":
            time.sleep(_DelegatingStub.hold)
            calls = [("Glob", {"pattern": "*.py"})]
        elif step == "glob":
            calls = [("Glob", {"pattern": "*.py"})]
        elif call == _DelegatingStub.save_at:
            save = next(name for name in offered if name.endswith("submit_contract"))
            calls = [(save, {"summary": "Adds two numbers."})]
        else:
            name = "Agent" if "Agent" in offered else "Task"
            calls = [
                (
                    name,
                    {
                        "subagent_type": "agent_reader",
                        "description": f"Trace tool {index}",
                        "prompt": f"Trace tool {index}.",
                    },
                )
                for index in range(_DelegatingStub.fan_out)
            ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        usage = {"input_tokens": 1000, "output_tokens": 1, "cache_read_input_tokens": 0}
        self._event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": f"msg_{n}",
                    "type": "message",
                    "role": "assistant",
                    "model": request.get("model") or M,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
        )
        for index, (name, arguments) in enumerate(calls):
            self._event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": index,
                    "content_block": {
                        "type": "tool_use",
                        "id": f"toolu_{n}_{index}",
                        "name": name,
                        "input": {},
                    },
                },
            )
            self._event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": index,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(arguments)},
                },
            )
            self._event("content_block_stop", {"type": "content_block_stop", "index": index})
        self._event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                "usage": {"output_tokens": 10},
            },
        )
        self._event("message_stop", {"type": "message_stop"})

    def _answer(self, request: dict, n: int, who: str) -> None:
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        usage = {"input_tokens": 1000, "output_tokens": 1, "cache_read_input_tokens": 0}
        message = {
            "id": f"msg_{n}",
            "type": "message",
            "role": "assistant",
            "model": request.get("model") or M,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }
        self._event("message_start", {"type": "message_start", "message": message})
        said = _DelegatingStub.reader_says if who == "reader" else f"The {who} is done."
        self._event(
            "content_block_start",
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        )
        if said:
            self._event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": said},
                },
            )
        self._event("content_block_stop", {"type": "content_block_stop", "index": 0})
        self._event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 4},
            },
        )
        self._event("message_stop", {"type": "message_stop"})


def _read_against_the_stub(
    tmp_path,
    monkeypatch,
    *,
    budget,
    fan_out=1,
    hold=0.0,
    save_at=0,
    main_plan=(),
    reader_answers_after=0,
    reader_says="The reader is done.",
):
    """Run a hosted reading on the real CLI against ``_DelegatingStub``; its exit code and
    output folder."""
    from fi.alk.harness import agent_reading, session as harness_session
    from fi.alk.harness.reading_entry import run_reading_mode

    _DelegatingStub.served_by = []
    _DelegatingStub.seen = []
    _DelegatingStub.fan_out, _DelegatingStub.hold = fan_out, hold
    _DelegatingStub.save_at = save_at
    _DelegatingStub.main_plan = tuple(main_plan)
    _DelegatingStub.reader_answers_after = reader_answers_after
    _DelegatingStub.reader_says = reader_says
    _DelegatingStub.running = _DelegatingStub.most_running = 0
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _DelegatingStub)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", f"http://127.0.0.1:{stub.server_address[1]}")
    monkeypatch.setenv(agent_reading.CALL_LIMIT_ENV, str(budget))
    monkeypatch.setenv("ALK_READING_MAX_DURATION_SECONDS", "90")
    monkeypatch.setattr(harness_session, "resolve", lambda *a, **k: ClaudeBackend())
    source = tmp_path / "source"
    source.mkdir()
    (source / "agent.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    job = tmp_path / "job.json"
    job.write_text(
        json.dumps(
            {
                "job_id": "job",
                "run_id": "run",
                "execution": "hosted",
                "source": {
                    "kind": "github",
                    "visibility": "public",
                    "repository": "acme/agent",
                    "commit_sha": "a" * 40,
                },
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {"connector": "auto"},
            }
        ),
        encoding="utf-8",
    )
    output = tmp_path / "reading"
    try:
        code = run_reading_mode(
            agent_reading._read_agent(interrupt_wait=10.0),
            job_path=job,
            source=source,
            output=output,
        )
    finally:
        stub.shutdown()
        stub.server_close()

    return code, output


@pytest.mark.parametrize(("fan_out", "hold"), [(1, 0.0), (6, 0.3)], ids=["one-reader", "six-at-once"])
def test_the_cli_reading_stops_at_its_call_budget_counting_the_readers(
    cli, tmp_path, monkeypatch, fan_out, hold
):
    from fi.alk.harness import agent_reading

    code, output = _read_against_the_stub(
        tmp_path, monkeypatch, budget=6, fan_out=fan_out, hold=hold
    )

    served = [who for who in _DelegatingStub.served_by if who != "other"]
    # Whatever was still running when the reading ended asks for nothing more.
    time.sleep(1.5)
    after = [who for who in _DelegatingStub.served_by if who != "other"]
    failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
    cost = json.loads((output / "cost.json").read_text(encoding="utf-8"))
    print("served:", _DelegatingStub.served_by, "seen:", _DelegatingStub.seen,
          "most at once:", _DelegatingStub.most_running, "failure:", failure)
    assert code == 78
    assert failure["code"] == "agent_reading_call_limit"
    # The readers' calls reach the stream, so the budget counts them with the main loop's.
    assert "reader" in served and "main" in served
    assert failure["details"]["limit"] == 6
    # Stopped on the first call past the budget, which a reader made in the middle of its run:
    # it had replies of its own before that call.
    who, earlier, _ = _DelegatingStub.seen[6]
    assert (who, earlier >= 1) == ("reader", True)
    assert 7 <= failure["details"]["calls"] <= len(served)
    # At most that call and one more for each reader running at once, and none after the stop.
    assert _DelegatingStub.most_running <= agent_reading.READERS_AT_ONCE
    assert len(served) <= 6 + 1 + agent_reading.READERS_AT_ONCE
    assert after == served
    # The limit in force is kept beside the calls in the spend record.
    assert [stage.get("call_limit") for stage in cost["stages"]] == [6]


def test_the_cli_call_that_reaches_the_budget_may_still_save(cli, tmp_path, monkeypatch):
    # As on the Gemini backend, the budget-th call is inside the budget, so the save it asks
    # for runs; the reading stops on the call after it.
    from fi.alk.harness import tools

    saves = []
    quote = tools.prompt_quote

    def seen(payload):
        saves.append(payload)
        return quote(payload)

    monkeypatch.setattr(tools, "prompt_quote", seen)

    code, output = _read_against_the_stub(tmp_path, monkeypatch, budget=1, save_at=1)

    failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
    print("served:", _DelegatingStub.served_by, "saves:", saves, "failure:", failure)
    # The save ran; this one is not a valid contract, so the reading went on, and the call
    # after it ended the reading.
    assert saves
    assert code == 78
    assert failure["code"] == "agent_reading_call_limit"
    assert failure["details"] == {"calls": 2, "limit": 1}


def _streamed() -> list[str]:
    return [who for who in _DelegatingStub.served_by if who != "other"]


def _counted(output) -> int:
    cost = json.loads((output / "cost.json").read_text(encoding="utf-8"))
    return sum(stage["calls"] for stage in cost["stages"])


@pytest.fixture
def closing(monkeypatch):
    """What the backend made of each sub-agent result: (is_error, calls counted)."""
    from fi.alk.harness.backends import claude as backend

    seen = []
    original = backend._closing_reply

    def logged(is_error, calls, limit):
        counted = original(is_error, calls, limit)
        seen.append((is_error, counted))
        return counted

    monkeypatch.setattr(backend, "_closing_reply", logged)
    return seen


def _cli_in_use() -> str:
    """The CLI the SDK runs, and its version: its bundled one, else ``claude`` on the path."""
    import shutil
    import subprocess

    import claude_agent_sdk
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    path = SubprocessCLITransport._find_bundled_cli(None) or shutil.which("claude") or "none"
    version = subprocess.run(
        [path, "--version"], capture_output=True, text=True, timeout=30, check=False
    ).stdout.strip() if path != "none" else ""
    return f"claude-agent-sdk {claude_agent_sdk.__version__}, CLI {path} {version}"


def test_the_cli_counts_a_readers_closing_reply_that_never_reaches_the_stream(
    cli, tmp_path, monkeypatch, closing
):
    # The reader searches twice and then answers; the CLI hands that answer back as the delegate
    # tool's result and never streams its call (DevOps's rows 12 and 13, one short per reader).
    code, output = _read_against_the_stub(
        tmp_path, monkeypatch, budget=60, main_plan=("agent", "answer"), reader_answers_after=2
    )

    print(_cli_in_use(), "served:", _DelegatingStub.served_by, "closing:", closing)
    assert _streamed().count("reader") == 3
    assert closing == [(False, 1)]
    assert _counted(output) == len(_streamed())


def test_the_cli_counts_nothing_more_for_a_reader_that_ran_out_of_turns(
    cli, tmp_path, monkeypatch, closing
):
    # The reader never answers: its 12 turns end on a call that was in the stream. The stub's
    # count equal to the kit's is the guard for the one way the count could run low: a CLI that
    # makes a call after the turn limit.
    code, output = _read_against_the_stub(
        tmp_path, monkeypatch, budget=60, main_plan=("agent", "answer")
    )

    print(_cli_in_use(), "served:", _DelegatingStub.served_by, "closing:", closing)
    assert _streamed().count("reader") == 12
    assert closing == [(False, 0)]
    assert _counted(output) == len(_streamed())


def _retried() -> int:
    """Requests that repeat the one before them by the same caller: the CLI's own retries, which no
    reply in the stream or result shows."""
    readers = [earlier for who, earlier, _ in _DelegatingStub.seen if who == "reader"]
    return sum(1 for before, now in zip(readers, readers[1:]) if now == before)


def test_the_cli_counts_a_readers_empty_answer(cli, tmp_path, monkeypatch, closing):
    # An answer with no text is still a call the reader made, so its result counts one. The CLI
    # may ask again after an empty reply (2.1.233 does, once); that retry is the CLI's own and is
    # not counted, as HOW-IT-WORKS says.
    code, output = _read_against_the_stub(
        tmp_path,
        monkeypatch,
        budget=60,
        main_plan=("agent", "answer"),
        reader_answers_after=2,
        reader_says="",
    )

    print(_cli_in_use(), "served:", _DelegatingStub.served_by, "seen:", _DelegatingStub.seen,
          "retried:", _retried(), "closing:", closing)
    # More than one repeat would leave more than one call per reader uncounted: that must fail here.
    assert _retried() <= 1
    assert _streamed().count("reader") - _retried() == 3
    assert closing == [(False, 1)]
    assert _counted(output) == len(_streamed()) - _retried()


def test_the_cli_counts_a_closing_reply_the_stream_shows_once(cli, tmp_path, monkeypatch, closing):
    # A CLI that does put the reader's closing reply in the stream, before its result: the kit
    # counts it there and not again from the result.
    from claude_agent_sdk import AssistantMessage, ClaudeSDKClient, TextBlock, ToolResultBlock
    from claude_agent_sdk import ToolUseBlock, UserMessage

    receive = ClaudeSDKClient.receive_messages

    async def streaming_the_closing_reply(self):
        sent = set()
        async for message in receive(self):
            if isinstance(message, AssistantMessage) and message.parent_tool_use_id is None:
                sent.update(
                    block.id
                    for block in message.content
                    if isinstance(block, ToolUseBlock) and block.name in ("Agent", "Task")
                )
            if isinstance(message, UserMessage) and isinstance(message.content, list):
                for block in message.content:
                    if isinstance(block, ToolResultBlock) and block.tool_use_id in sent:
                        yield AssistantMessage(
                            content=[TextBlock(text="The reader is done.")],
                            model=M,
                            parent_tool_use_id=block.tool_use_id,
                            message_id=f"msg_closing_{block.tool_use_id}",
                        )
            yield message

    monkeypatch.setattr(ClaudeSDKClient, "receive_messages", streaming_the_closing_reply)

    code, output = _read_against_the_stub(
        tmp_path, monkeypatch, budget=60, main_plan=("agent", "answer"), reader_answers_after=2
    )

    print(_cli_in_use(), "served:", _DelegatingStub.served_by, "closing:", closing)
    assert _streamed().count("reader") == 3
    assert closing == [(False, 0)]
    assert _counted(output) == len(_streamed())


def test_the_cli_counts_nothing_for_a_delegate_call_the_gate_refused(
    cli, tmp_path, monkeypatch, closing
):
    # The call past the budget asks for a reader; the gate refuses it, so no reader runs.
    code, output = _read_against_the_stub(
        tmp_path, monkeypatch, budget=1, main_plan=("glob", "agent", "answer")
    )

    failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
    print(_cli_in_use(), "served:", _DelegatingStub.served_by, "closing:", closing, "failure:", failure)
    assert "reader" not in _streamed()
    assert closing == [(True, 0)]
    assert failure["details"] == {"calls": 2, "limit": 1}


def test_the_cli_counts_a_reader_whose_turn_limit_it_does_not_know_and_says_so(
    cli, tmp_path, monkeypatch, closing, caplog
):
    # Without the reader's turn limit, a result after a tool request is counted as one call:
    # the count can run high, never quietly low.
    import dataclasses

    from fi.alk.harness.backends import claude as backend

    definition = backend._definition
    monkeypatch.setattr(
        backend,
        "_definition",
        lambda worker, parent: dataclasses.replace(definition(worker, parent), maxTurns=None),
    )
    caplog.set_level(logging.WARNING, logger="fi.alk.harness.backends.claude")

    code, output = _read_against_the_stub(
        tmp_path, monkeypatch, budget=60, main_plan=("agent", "answer"), reader_answers_after=2
    )

    print(_cli_in_use(), "served:", _DelegatingStub.served_by, "closing:", closing)
    assert closing == [(False, 1)]
    assert _counted(output) == len(_streamed())
    assert "turn limit is not known" in caplog.text


@pytest.mark.parametrize("subtype", ["success", "error_max_turns"])
def test_failed_result_preserves_provider_detail_when_errors_are_empty(subtype):
    from fi.alk.harness.session import _why_it_failed

    result = _result({})
    result.subtype = subtype
    result.is_error = subtype == "success"
    result.result = "Provider rejected request: quota exceeded"
    done = _done(_session(), result)
    assert done.is_error
    assert "quota exceeded" in _why_it_failed(done)


def test_successful_result_text_is_not_a_provider_error():
    result = _result({})
    result.result = "The mapping is ready."
    done = _done(_session(), result)
    assert not done.is_error and not done.errors


def test_provider_error_redacts_credentials_before_truncation():
    from fi.alk.harness.session import _why_it_failed

    result = _result({})
    result.is_error = True
    result.result = "Quota exceeded at https://user:private-password@example.test/api?api_key=private-key"
    said = _why_it_failed(_done(_session(), result))
    assert "Quota exceeded" in said
    assert "private-password" not in said and "private-key" not in said


def test_claude_session_stop_bounds_hanging_disconnect(monkeypatch, caplog):
    class _HangingDisconnect(_NoProcess):
        async def disconnect(self):
            await asyncio.Future()

    monkeypatch.setattr(claude_backend, "ClaudeSDKClient", _HangingDisconnect)
    monkeypatch.setattr(claude_backend, "_DISCONNECT_TIMEOUT_SECONDS", 0.05)
    caplog.set_level(logging.WARNING, logger="fi.alk.harness.backends.claude")
    session = _session()

    async def run():
        await session.start()
        started = time.monotonic()
        await session.stop()
        return time.monotonic() - started

    elapsed = asyncio.run(run())

    assert elapsed < 1.0
    assert session._client is None
    assert "disconnect timed out" in caplog.text


# -- the reading's direct gateway route, on the real CLI -----------------------------------------

_ROUTE_GATEWAY_KEY = "direct-gateway-placeholder-alpha"
_ROUTE_BACKEND_TOKEN = "backend-route-placeholder-beta"
_BACKEND_PREFIX = "/simulate/api/agent-reading-model"


class _RoutedReadingStub(_DelegatingStub):
    """Serves both the gateway root and the backend prefix on one stub server."""

    protocol_version = "HTTP/1.1"
    gateway_calls: list[dict] = []
    backend_calls: list[dict] = []
    gw_streamed_ok = 0
    refuse_gateway_after_streamed: int | None = None
    refuse_readers_barrier: threading.Barrier | None = None
    refuse_backend_401 = False
    cut_gateway_replies = 0
    gw_streamed_cut = 0

    def _json(
        self,
        body: dict,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.send_header("content-length", str(len(encoded)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(encoded)
        self.wfile.flush()
        self.close_connection = True

    def do_POST(self) -> None:
        self.close_connection = True
        side = "backend" if self.path.startswith(_BACKEND_PREFIX) else "gateway"
        expected_secret = (
            _ROUTE_BACKEND_TOKEN if side == "backend" else _ROUTE_GATEWAY_KEY
        )
        auth = self.headers.get("authorization") or ""
        raw = self.rfile.read(int(self.headers.get("content-length") or 0))
        try:
            request = json.loads(raw)
        except ValueError:
            request = {}

        def record(who: str, streamed: bool, status: int) -> None:
            entry = {
                "path": self.path,
                "auth": auth,
                "who": who,
                "streamed": streamed,
                "status": status,
            }
            with _DelegatingStub.lock:
                if side == "gateway":
                    _RoutedReadingStub.gateway_calls.append(entry)
                else:
                    _RoutedReadingStub.backend_calls.append(entry)

        if auth != f"Bearer {expected_secret}":
            record("unauth", False, 401)
            self._json(
                {
                    "error": {
                        "type": "authentication_error",
                        "code": "invalid_api_key",
                        "message": "unexpected credential",
                    }
                },
                status=401,
            )
            return

        if "count_tokens" in self.path:
            record("count_tokens", False, 200)
            self._json({"input_tokens": 10})
            return

        who = (
            "reader"
            if "You trace an agent's tools" in json.dumps(request.get("system"))
            else "main"
        )
        offered = {tool.get("name") for tool in request.get("tools") or []}
        streamed = bool(request.get("stream") and offered)

        if not streamed:
            record("other", False, 200)
            _DelegatingStub.served_by.append("other")
            self._json(
                {
                    "id": f"msg_other_{len(_DelegatingStub.served_by)}",
                    "type": "message",
                    "role": "assistant",
                    "model": request.get("model") or M,
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                }
            )
            return

        if side == "gateway" and _RoutedReadingStub.cut_gateway_replies > 0:
            with _DelegatingStub.lock:
                _RoutedReadingStub.gw_streamed_cut += 1
                attempt = _RoutedReadingStub.gw_streamed_cut
            if attempt <= _RoutedReadingStub.cut_gateway_replies:
                record(who, True, 200)
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("transfer-encoding", "chunked")
                self.send_header("connection", "close")
                self.end_headers()
                start_event = (
                    "event: message_start\n"
                    "data: "
                    + json.dumps(
                        {
                            "type": "message_start",
                            "message": {
                                "id": "msg_cut",
                                "type": "message",
                                "role": "assistant",
                                "model": request.get("model") or M,
                                "content": [],
                                "stop_reason": None,
                                "stop_sequence": None,
                                "usage": {
                                    "input_tokens": 100,
                                    "output_tokens": 1,
                                    "cache_read_input_tokens": 0,
                                },
                            },
                        }
                    )
                    + "\n\n"
                ).encode("utf-8")
                self.wfile.write(
                    f"{len(start_event):x}\r\n".encode("ascii") + start_event + b"\r\n"
                )
                self.wfile.flush()
                self.close_connection = True
                return
            record(who, True, 500)
            self._json(
                {
                    "error": {
                        "type": "api_error",
                        "code": "internal_error",
                        "message": "gateway stream aborted",
                    }
                },
                status=500,
                headers={"x-should-retry": "false"},
            )
            return

        if side == "gateway":
            refuse = False
            barrier = _RoutedReadingStub.refuse_readers_barrier
            if who == "reader" and barrier is not None:
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                refuse = True
            elif _RoutedReadingStub.refuse_gateway_after_streamed is not None:
                with _DelegatingStub.lock:
                    if (
                        _RoutedReadingStub.gw_streamed_ok
                        >= _RoutedReadingStub.refuse_gateway_after_streamed
                    ):
                        refuse = True
            if refuse:
                record(who, True, 401)
                self._json(
                    {
                        "error": {
                            "type": "authentication_error",
                            "code": "invalid_api_key",
                            "message": "api key revoked",
                        }
                    },
                    status=401,
                )
                return

        if side == "backend" and _RoutedReadingStub.refuse_backend_401:
            record(who, True, 401)
            self._json(
                {
                    "error": {
                        "type": "authentication_error",
                        "code": "invalid_api_key",
                        "message": "run token invalid",
                    }
                },
                status=401,
            )
            return

        with _DelegatingStub.lock:
            if side == "gateway":
                _RoutedReadingStub.gw_streamed_ok += 1
            _DelegatingStub.served_by.append(who)
            n = len(_DelegatingStub.served_by)
            call = sum(1 for each in _DelegatingStub.served_by if each != "other")
            messages = request.get("messages") or []
            earlier = sum(
                1 for message in messages if message.get("role") == "assistant"
            )
            _DelegatingStub.seen.append((who, earlier, _DelegatingStub.running))
            if who == "reader":
                _DelegatingStub.running += 1
                _DelegatingStub.most_running = max(
                    _DelegatingStub.most_running, _DelegatingStub.running
                )
        record(who, True, 200)
        try:
            self._reply(request, who, offered, n, call)
        finally:
            if who == "reader":
                with _DelegatingStub.lock:
                    _DelegatingStub.running -= 1


def _reset_routed_stub(
    *,
    fan_out: int = 1,
    hold: float = 0.0,
    save_at: int = 0,
    main_plan: tuple[str, ...] = (),
    reader_answers_after: int = 0,
    reader_says: str = "The reader is done.",
    refuse_gateway_after_streamed: int | None = None,
    refuse_readers_barrier: threading.Barrier | None = None,
    refuse_backend_401: bool = False,
    cut_gateway_replies: int = 0,
) -> None:
    _DelegatingStub.served_by = []
    _DelegatingStub.seen = []
    _DelegatingStub.fan_out = fan_out
    _DelegatingStub.hold = hold
    _DelegatingStub.save_at = save_at
    _DelegatingStub.main_plan = tuple(main_plan)
    _DelegatingStub.reader_answers_after = reader_answers_after
    _DelegatingStub.reader_says = reader_says
    _DelegatingStub.running = 0
    _DelegatingStub.most_running = 0
    _RoutedReadingStub.gateway_calls = []
    _RoutedReadingStub.backend_calls = []
    _RoutedReadingStub.gw_streamed_ok = 0
    _RoutedReadingStub.gw_streamed_cut = 0
    _RoutedReadingStub.refuse_gateway_after_streamed = refuse_gateway_after_streamed
    _RoutedReadingStub.refuse_readers_barrier = refuse_readers_barrier
    _RoutedReadingStub.refuse_backend_401 = refuse_backend_401
    _RoutedReadingStub.cut_gateway_replies = cut_gateway_replies


def _make_reading_fixture(root: Path) -> tuple[Path, Path, Path]:
    source = root / "source"
    source.mkdir(parents=True, exist_ok=True)
    (source / "agent.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    job = root / "job.json"
    job.write_text(
        json.dumps(
            {
                "job_id": "job",
                "run_id": "run",
                "execution": "hosted",
                "source": {
                    "kind": "github",
                    "visibility": "public",
                    "repository": "acme/agent",
                    "commit_sha": "a" * 40,
                },
                "runtime": {"isolation": "dedicated_vm"},
                "agent": {"connector": "auto"},
            }
        ),
        encoding="utf-8",
    )
    output = root / "reading"
    return job, source, output


def _read_through_model_route(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    budget: int = 20,
    fan_out: int = 1,
    hold: float = 0.0,
    main_plan: tuple[str, ...] = ("glob", "glob", "answer"),
    reader_answers_after: int = 0,
    refuse_gateway_after_streamed: int | None = None,
    refuse_readers_barrier: threading.Barrier | None = None,
    refuse_backend_401: bool = False,
    cut_gateway_replies: int = 0,
    max_duration_seconds: int = 90,
):
    from fi.alk.harness import agent_reading, session as harness_session
    from fi.alk.harness.model_route import ModelRoute
    from fi.alk.harness.reading_entry import run_reading_mode

    spend._stages.clear()
    spend.journal_to(None)
    claude_backend._kept.clear()
    _reset_routed_stub(
        fan_out=fan_out,
        hold=hold,
        main_plan=main_plan,
        reader_answers_after=reader_answers_after,
        refuse_gateway_after_streamed=refuse_gateway_after_streamed,
        refuse_readers_barrier=refuse_readers_barrier,
        refuse_backend_401=refuse_backend_401,
        cut_gateway_replies=cut_gateway_replies,
    )
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _RoutedReadingStub)
    stub.daemon_threads = True
    threading.Thread(
        target=stub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    stub_root = f"http://127.0.0.1:{stub.server_address[1]}"
    route = ModelRoute(
        gateway_base_url=stub_root,
        gateway_api_key=_ROUTE_GATEWAY_KEY,
        backend_base_url=f"{stub_root}{_BACKEND_PREFIX}",
        backend_api_key=_ROUTE_BACKEND_TOKEN,
    )
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_URL", route.base_url)
    monkeypatch.setenv("ALK_CLAUDE_GATEWAY_API_KEY", route.local_token)
    monkeypatch.setenv(agent_reading.CALL_LIMIT_ENV, str(budget))
    monkeypatch.setenv("ALK_READING_MAX_DURATION_SECONDS", str(max_duration_seconds))
    monkeypatch.setattr(harness_session, "resolve", lambda *a, **k: ClaudeBackend())
    job, source, output = _make_reading_fixture(root)
    try:
        code = run_reading_mode(
            agent_reading._read_agent(interrupt_wait=10.0),
            job_path=job,
            source=source,
            output=output,
        )
    finally:
        route.close()
        stub.shutdown()
        stub.server_close()

    return (
        code,
        output,
        list(_RoutedReadingStub.gateway_calls),
        list(_RoutedReadingStub.backend_calls),
    )


def test_the_cli_reading_moves_to_backend_when_gateway_key_is_refused_partway(
    cli, tmp_path, monkeypatch
):
    clean_code, clean_out, clean_gw, clean_be = _read_through_model_route(
        tmp_path / "clean",
        monkeypatch,
        main_plan=("glob", "glob", "answer"),
        refuse_gateway_after_streamed=None,
    )
    refused_code, refused_out, refused_gw, refused_be = _read_through_model_route(
        tmp_path / "refused",
        monkeypatch,
        main_plan=("glob", "glob", "answer"),
        refuse_gateway_after_streamed=1,
    )

    assert clean_be == []
    assert clean_gw
    assert refused_code == clean_code
    clean_files = sorted(p.name for p in clean_out.iterdir())
    refused_files = sorted(p.name for p in refused_out.iterdir())
    assert refused_files == clean_files

    clean_failure = json.loads((clean_out / "failure.json").read_text(encoding="utf-8"))
    refused_failure = json.loads(
        (refused_out / "failure.json").read_text(encoding="utf-8")
    )
    assert refused_failure == clean_failure

    clean_cost = json.loads((clean_out / "cost.json").read_text(encoding="utf-8"))
    refused_cost = json.loads((refused_out / "cost.json").read_text(encoding="utf-8"))
    assert refused_cost["total_usd"] == pytest.approx(clean_cost["total_usd"])
    assert refused_cost["complete"] == clean_cost["complete"]
    assert refused_cost["stages"][0]["calls"] == clean_cost["stages"][0]["calls"]

    gw_streamed = [c for c in refused_gw if c["streamed"]]
    be_streamed = [c for c in refused_be if c["streamed"]]
    # Call 1 succeeded on gateway, call 2 was refused on gateway, and no later call hit gateway.
    assert [c["status"] for c in gw_streamed] == [200, 401]
    assert all(c["auth"] == f"Bearer {_ROUTE_GATEWAY_KEY}" for c in refused_gw)
    assert len(be_streamed) >= 2
    assert all(c["status"] == 200 for c in be_streamed)
    assert all(c["auth"] == f"Bearer {_ROUTE_BACKEND_TOKEN}" for c in refused_be)
    assert all(c["path"].startswith(_BACKEND_PREFIX) for c in refused_be)
    # Total successful streamed replies match the unrefused run.
    assert 1 + len(be_streamed) == len([c for c in clean_gw if c["streamed"]])


def test_the_cli_reading_from_hosted_entrypoint_main_uses_direct_key_without_exposing_secrets(
    cli, tmp_path, monkeypatch
):
    import socket
    from urllib.parse import urlsplit

    from fi.alk.harness import (
        agent_reading,
        hosted_authoring_entrypoint as entrypoint,
        reading_entry,
        session as harness_session,
    )
    from fi.alk.harness.model_route import (
        DIRECT_GATEWAY_API_KEY_ENV,
        DIRECT_GATEWAY_URL_ENV,
    )

    saved_env = dict(os.environ)
    _reset_routed_stub(main_plan=("glob", "answer"))
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _RoutedReadingStub)
    stub.daemon_threads = True
    threading.Thread(
        target=stub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    stub_root = f"http://127.0.0.1:{stub.server_address[1]}"
    backend_url = f"{stub_root}{_BACKEND_PREFIX}"

    secrets_file = tmp_path / "secrets.json"
    sim_secrets_file = tmp_path / "simulator-secrets.json"
    secrets_file.write_text("{}", encoding="utf-8")
    sim_secrets_file.write_text(
        json.dumps(
            {
                DIRECT_GATEWAY_URL_ENV: stub_root,
                DIRECT_GATEWAY_API_KEY_ENV: _ROUTE_GATEWAY_KEY,
                "ALK_CLAUDE_GATEWAY_URL": backend_url,
                "ALK_CLAUDE_GATEWAY_API_KEY": _ROUTE_BACKEND_TOKEN,
                "AGENTCC_BASE_URL": backend_url,
                "AGENTCC_API_KEY": _ROUTE_BACKEND_TOKEN,
            }
        ),
        encoding="utf-8",
    )

    captured_envs: list[tuple[dict[str, str], dict[str, str]]] = []
    orig_options = ClaudeBackend._options

    def spy_options(self, spec):
        options = orig_options(self, spec)
        captured_envs.append((dict(os.environ), dict(options.env or {})))
        return options

    monkeypatch.setattr(ClaudeBackend, "_options", spy_options)
    monkeypatch.setattr(entrypoint, "_SECRETS_PATH", secrets_file)
    monkeypatch.setattr(entrypoint, "_SIMULATOR_SECRETS_PATH", sim_secrets_file)
    monkeypatch.setattr(entrypoint, "_ADC_PATH", tmp_path / "adc.json")
    monkeypatch.setattr(
        entrypoint, "_FAILURE_CAUSE_PATH", tmp_path / "failure-cause.json"
    )
    monkeypatch.setattr(
        reading_entry, "_SECRET_FILES", (secrets_file, sim_secrets_file)
    )
    monkeypatch.setattr(harness_session, "resolve", lambda *a, **k: ClaudeBackend())
    monkeypatch.setenv(agent_reading.CALL_LIMIT_ENV, "20")
    monkeypatch.setenv("ALK_READING_MAX_DURATION_SECONDS", "90")
    for name in (
        "ALK_CLAUDE_GATEWAY_URL",
        "ALK_CLAUDE_GATEWAY_API_KEY",
        "AGENTCC_BASE_URL",
        "AGENTCC_API_KEY",
        DIRECT_GATEWAY_URL_ENV,
        DIRECT_GATEWAY_API_KEY_ENV,
    ):
        os.environ.pop(name, None)

    job, source, output = _make_reading_fixture(tmp_path / "entry")
    try:
        entrypoint.main(
            [
                str(job),
                "--source",
                str(source),
                "--output",
                str(output),
                "--read-agent-only",
            ]
        )
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        stub.shutdown()
        stub.server_close()

    assert captured_envs
    proc_env, cli_env = captured_envs[0]
    merged_client_env = {**proc_env, **cli_env}
    assert DIRECT_GATEWAY_URL_ENV not in merged_client_env
    assert DIRECT_GATEWAY_API_KEY_ENV not in merged_client_env
    assert all(_ROUTE_GATEWAY_KEY not in str(v) for v in merged_client_env.values())
    assert all(_ROUTE_BACKEND_TOKEN not in str(v) for v in merged_client_env.values())

    gw_streamed = [c for c in _RoutedReadingStub.gateway_calls if c["streamed"]]
    assert len(gw_streamed) >= 2
    assert all(c["auth"] == f"Bearer {_ROUTE_GATEWAY_KEY}" for c in gw_streamed)
    assert _RoutedReadingStub.backend_calls == []

    # Forwarder socket was closed when entrypoint.main returned.
    forwarder_port = int(urlsplit(cli_env["ANTHROPIC_BASE_URL"]).port or 0)
    assert forwarder_port > 0
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", forwarder_port), timeout=1.0):
            pass


def test_the_cli_several_readers_refused_at_once_none_is_lost(
    cli, tmp_path, monkeypatch
):
    barrier = threading.Barrier(3, timeout=15.0)
    _code, output, gw_calls, be_calls = _read_through_model_route(
        tmp_path / "concurrent",
        monkeypatch,
        budget=40,
        fan_out=3,
        hold=0.1,
        main_plan=("agent", "answer"),
        reader_answers_after=1,
        refuse_readers_barrier=barrier,
    )

    gw_streamed = [c for c in gw_calls if c["streamed"]]
    be_streamed = [c for c in be_calls if c["streamed"]]
    # Main call 1 succeeded on gateway; 3 concurrent readers were refused at once; none hit gateway after.
    assert [c["who"] for c in gw_streamed if c["status"] == 200] == ["main"]
    assert (
        len([c for c in gw_streamed if c["who"] == "reader" and c["status"] == 401])
        == 3
    )
    # Every one of the 3 readers ran both its tool turn and its answer turn on backend (6 reader calls).
    be_reader_ok = [
        c for c in be_streamed if c["who"] == "reader" and c["status"] == 200
    ]
    assert len(be_reader_ok) == 6
    assert _counted(output) == len(_streamed())


def test_the_cli_both_routes_refused_401_fails_as_non_retryable_model_error(
    cli, tmp_path, monkeypatch
):
    code, output, gw_calls, be_calls = _read_through_model_route(
        tmp_path / "both401",
        monkeypatch,
        budget=20,
        main_plan=("glob", "answer"),
        refuse_gateway_after_streamed=0,
        refuse_backend_401=True,
    )

    failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
    assert code == 78
    assert failure["code"] == "agent_reading_model_error"
    assert failure["details"]["status"] == 401
    assert failure["retryable"] is False
    gw_streamed = [c for c in gw_calls if c["streamed"]]
    be_streamed = [c for c in be_calls if c["streamed"]]
    assert [c["status"] for c in gw_streamed] == [401]
    assert [c["status"] for c in be_streamed] == [401]


def test_the_cli_reply_cut_partway_fails_without_calling_backend(
    cli, tmp_path, monkeypatch
):
    code, output, gw_calls, be_calls = _read_through_model_route(
        tmp_path / "cut",
        monkeypatch,
        budget=20,
        main_plan=("glob", "answer"),
        cut_gateway_replies=2,
    )

    assert code != 0
    failure = json.loads((output / "failure.json").read_text(encoding="utf-8"))
    assert failure["code"] == "agent_reading_model_error"
    assert not (output / "agent.json").exists()
    # The CLI treated both cut streams as failures, retried only the gateway, then stopped on the
    # non-retryable 500 without ever calling the backend.
    gw_streamed = [c for c in gw_calls if c["streamed"]]
    assert [c["status"] for c in gw_streamed] == [200, 200, 500]
    assert be_calls == []
