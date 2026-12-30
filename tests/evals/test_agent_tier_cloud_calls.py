"""Agent tier evaluations against a local server that applies the platform's input rules.

``fixtures/cloud_eval_templates.json`` is a snapshot of the hosted templates' input keys.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from fi.evals import (
    CallOpeningHandlingEval,
    CaptionHallucinationEval,
    ClaimIntakeAccuracyEval,
    ContextAdherenceEval,
    ContextRelevanceEval,
    ConversationCoherenceEval,
    GroundednessEval,
    PaymentAgentPolicyEval,
    PromptAdherenceEval,
    QueryHandlingEval,
    SummaryQualityEval,
    TaskCompletionEval,
    VoiceAgentQualityEval,
    evaluator,
    types,
)
from fi.evals.core import cloud_registry
from fi.evals.llm.tiers import AGENT_TIER_EVAL_CLASSES

_TESTS = Path(__file__).resolve().parent
_GUIDE = _TESTS.parents[1] / "docs" / "eval" / "migration-0.8.0.md"
TEMPLATES: dict[str, dict[str, Any]] = json.loads(
    (_TESTS / "fixtures" / "cloud_eval_templates.json").read_text(encoding="utf-8")
)
ANSWERS = {
    "pass_fail": "Passed",
    "percentage": 0.8,
    "deterministic": {"score": 0.5, "choice": "partly_handled"},
}
SCORES = {"pass_fail": 1.0, "percentage": 0.8, "deterministic": 0.5}


class _Platform:
    """The template list, evaluation and result routes, with the platform's refusals."""

    def __init__(self) -> None:
        self.templates = dict(TEMPLATES)
        self.requests: list[dict[str, Any]] = []
        self.list_reads = 0
        self.list_status = 200

    def refusal(self, body: dict[str, Any]) -> str | None:
        template = self.templates.get(body["eval_name"])
        if template is None:
            return "Evaluation template not found."
        inputs = body["inputs"]
        unexpected = sorted(set(inputs) - set(template["required_keys"]))
        if unexpected:
            return f"Unexpected keys provided: {', '.join(unexpected)}."
        compulsory = set(template["required_keys"]) - set(template["optional_keys"])
        missing = sorted(compulsory - set(inputs))
        if missing:
            return f"Missing required keys: {', '.join(missing)}"
        for value in inputs.values():
            if not isinstance(value, str) and not (
                isinstance(value, list) and all(isinstance(item, str) for item in value)
            ):
                return "All input values must be either strings, lists of strings."
        return None

    def answer(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        url = urlsplit(path)
        if url.path == "/sdk/api/v1/get-evals/":
            self.list_reads += 1
            listed = [{"name": name, "config": item} for name, item in self.templates.items()]
            return self.list_status, {"status": True, "result": listed}
        if method == "GET":
            name = parse_qs(url.query)["eval_id"][0]
            row = {
                "eval_id": name,
                "name": name,
                "reason": "graded",
                "runtime": 1,
                # The platform keeps a finished result's value as text.
                "value": str(ANSWERS[self.templates[name]["output"]]),
            }
            return 200, {"status": True, "result": {"eval_status": "completed", "result": row}}
        self.requests.append(body)
        refusal = self.refusal(body)
        if refusal:
            return 400, {"status": False, "message": refusal}
        accepted = {"evaluations": [{"name": body["eval_name"], "eval_id": body["eval_name"]}]}
        return 200, {"status": True, "result": [accepted]}


@pytest.fixture
def platform(monkeypatch):
    fake = _Platform()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, body = fake.answer(self.command, self.path, json.loads(raw or b"{}"))
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = _reply

        def log_message(self, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("FI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("FI_API_KEY", "fake-api-key")
    monkeypatch.setenv("FI_SECRET_KEY", "fake-secret-key")
    monkeypatch.setattr(cloud_registry, "_CACHE", {})
    monkeypatch.setattr(evaluator, "_ASYNC_POLL_FIRST_DELAY", 0.01)
    yield fake
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_documented_call_runs_the_hosted_template(platform, name) -> None:
    cls = AGENT_TIER_EVAL_CLASSES[name]
    inputs = {key: f"text of {key}" for key in cls.required_keys}

    result = cls().evaluate(**inputs)

    assert result.status == "completed", result.error
    assert result.score == SCORES[TEMPLATES[name]["output"]]
    (request,) = platform.requests
    assert request["eval_name"] == name
    assert request["inputs"] == inputs
    assert request["model"] == "turing_flash"


@pytest.mark.parametrize("name", sorted(TEMPLATES))
def test_declared_inputs_are_the_inputs_of_the_hosted_template(name) -> None:
    cls, template = AGENT_TIER_EVAL_CLASSES[name], TEMPLATES[name]
    accepted = set(template["required_keys"])
    declared = [*cls.required_keys, *cls.optional_keys]

    assert accepted - set(template["optional_keys"]) <= set(cls.required_keys)
    assert sorted(declared) == sorted(accepted)
    assert cls.output_type == ("pass_fail" if template["output"] == "pass_fail" else "score")


def test_every_agent_input_type_is_grouped_by_tier_and_names_the_required_inputs() -> None:
    for cls in AGENT_TIER_EVAL_CLASSES.values():
        number = cls.tier.removeprefix("tier").upper()
        group = getattr(types, f"Tier{number}Kwargs")
        kwargs = getattr(group, cls.__name__.removesuffix("Eval").removesuffix("Agent"))
        assert set(kwargs.__annotations__) == {*cls.required_keys, *cls.optional_keys}


@pytest.mark.parametrize("cls", [GroundednessEval, TaskCompletionEval])
def test_name_shared_with_a_local_metric_runs_the_hosted_template(platform, cls) -> None:
    cls().evaluate(**{key: "text" for key in cls.required_keys})
    assert [request["eval_name"] for request in platform.requests] == [cls.name]


def test_optional_input_is_sent_only_when_given(platform) -> None:
    GroundednessEval().evaluate(context="c", output="o")
    GroundednessEval().evaluate(context="c", output="o", input="i")
    assert [request["inputs"] for request in platform.requests] == [
        {"context": "c", "output": "o"},
        {"context": "c", "output": "o", "input": "i"},
    ]


@pytest.mark.parametrize(
    ("cls", "given", "sent"),
    [
        (PromptAdherenceEval, {"prompt": "p", "output": "o"}, {"input": "p", "output": "o"}),
        (SummaryQualityEval, {"document": "d", "output": "o"}, {"input": "d", "output": "o"}),
        (ConversationCoherenceEval, {"messages": "m"}, {"conversation": "m"}),
        (CallOpeningHandlingEval, {"transcript": "t"}, {"conversation": "t"}),
        (
            CaptionHallucinationEval,
            {"image_url": "https://example.test/a.png", "output": "a cat"},
            {"image": "https://example.test/a.png", "caption": "a cat"},
        ),
        (
            PaymentAgentPolicyEval,
            {"messages": "m", "agent_prompt": "a", "transcript": "t"},
            {"conversation": "m", "agent_prompt": "a", "transcript": "t"},
        ),
    ],
)
def test_other_input_names_reach_the_template(platform, cls, given, sent) -> None:
    result = cls().evaluate(**given)
    assert result.status == "completed", result.error
    assert platform.requests[0]["inputs"] == sent


def test_native_values_are_sent_as_one_evaluation(platform) -> None:
    turns = [{"role": "user", "content": "Where is my order?"}]
    ConversationCoherenceEval().evaluate(conversation=turns)
    ContextRelevanceEval().evaluate(context=["first passage", "second passage"], input="q")
    assert [request["inputs"] for request in platform.requests] == [
        {"conversation": json.dumps(turns)},
        {"context": json.dumps(["first passage", "second passage"]), "input": "q"},
    ]


def test_input_the_template_does_not_read_is_left_out_with_a_warning(platform) -> None:
    with pytest.warns(UserWarning, match="does not read expected_fields"):
        result = ClaimIntakeAccuracyEval().evaluate(
            messages="m", agent_prompt="a", expected_fields=["policy number"]
        )
    assert result.status == "completed"
    assert platform.requests[0]["inputs"] == {"conversation": "m", "agent_prompt": "a"}


def test_scored_choice_keeps_its_label(platform) -> None:
    result = QueryHandlingEval().evaluate(conversation="c")
    assert (result.score, result.metadata["choice"]) == (0.5, "partly_handled")


def test_model_and_engine_choice(platform) -> None:
    inputs = {"context": "Paris is in France.", "output": "Paris is in France."}
    GroundednessEval(config={"model": "turing_small"}).evaluate(**inputs)
    GroundednessEval().evaluate(**inputs, engine="turing", model="turing_large")
    assert [request["model"] for request in platform.requests] == ["turing_small", "turing_large"]

    local = GroundednessEval().evaluate(**inputs, input="Where is Paris?", engine="local")
    assert local.score is not None
    assert len(platform.requests) == 2


def test_name_without_a_template_says_so_and_sends_nothing(platform) -> None:
    inputs = {"transcript": "t", "call_metrics": "m"}

    result = VoiceAgentQualityEval().evaluate(**inputs)

    assert (result.status, result.score, result.passed) == ("failed", None, None)
    assert "Evaluation template 'voice_agent_quality' is not available" in result.error
    with pytest.raises(RuntimeError, match="is not available"):
        VoiceAgentQualityEval().evaluate(**inputs, strict=True)
    assert platform.requests == []


def test_template_added_after_the_first_read_is_found(platform) -> None:
    ContextAdherenceEval().evaluate(context="c", output="o")
    platform.templates["voice_agent_quality"] = {
        "required_keys": ["transcript", "call_metrics"],
        "optional_keys": [],
        "output": "pass_fail",
    }
    result = VoiceAgentQualityEval().evaluate(transcript="t", call_metrics="m")
    assert result.score == 1.0


def test_unreadable_template_list_leaves_the_answer_to_the_server(platform) -> None:
    platform.list_status = 500
    assert ContextAdherenceEval().evaluate(context="c", output="o").score == 0.8

    result = VoiceAgentQualityEval().evaluate(transcript="t", call_metrics="m")
    assert result.status == "failed"
    assert "Evaluation template not found." in result.error


def test_guide_examples_run_and_list_the_hosted_templates(platform) -> None:
    guide = _GUIDE.read_text(encoding="utf-8")
    for block in re.findall(r"```python\n(.*?)```", guide, flags=re.DOTALL):
        exec(compile(block, str(_GUIDE), "exec"), {})
    assert [request["eval_name"] for request in platform.requests] == [
        "context_adherence",
        "conversation_coherence",
    ]
    rows = re.findall(r"^\| \d\d \| (.*) \|$", guide, flags=re.MULTILINE)
    assert sorted(re.findall(r"`(\w+)`", " ".join(rows))) == sorted(TEMPLATES)
