"""Semantic binding between an approved public source case and a native scenario."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Mapping

from fi.alk.studio._environment_input_types import _canonical_json, _canonical_value

from .scenario import SOURCE_FIXTURE, Scenario

logger = logging.getLogger(__name__)

_WORDS = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_STOP = {
    "about",
    "approved",
    "available",
    "before",
    "case",
    "check",
    "compliant",
    "confirms",
    "described",
    "from",
    "into",
    "order",
    "outcome",
    "policy",
    "request",
    "resolution",
    "reports",
    "source",
    "status",
    "test",
    "tests",
    "that",
    "their",
    "this",
    "using",
    "with",
}
_SEMANTIC_FIELDS = (
    "instruction",
    "tests",
    "setup_code",
    "ready_code",
    "solution",
    "alternatives",
    "sub_goals",
    "variables",
)


def _tokens(value: object) -> set[str]:
    terms = set()
    for token in _WORDS.findall(str(value).casefold()):
        if len(token) < 3 and not (token.isdigit() and len(token) >= 2):
            continue
        # A caller can ask for one refund under a rule governing refunds.
        if len(token) > 4 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
            token = token[:-1]
        if token not in _STOP:
            terms.add(token)
    return terms


INDEPENDENT_SCENARIO_GUIDANCE = (
    "Use the agent's other documented behaviors for the remaining scenarios. "
    "Keep their situations, tests and solutions independent of the attached source's "
    "rules, record values, identifiers, thresholds, and exceptions. If an assigned "
    "case already tests that rule, choose a different behavior. "
)

_CASE_CODE = re.compile(r"(?<![\w-])[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d+(?![\w-])", re.I)
_PERCENT = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*[- ]?\s*(?:%|percent(?:age)?\b|per cent\b)", re.I
)


def unassigned_source_fact(args: Mapping[str, Any], cases) -> bool:
    """Reject distinctive evidence reused without a fixture; shared topics alone are fine."""
    authored = " ".join(
        str(args.get(k) or "")
        for k in (
            "name",
            "use_case",
            "instruction",
            "tests",
            "solution",
            "setup_code",
            "ready_code",
        )
    )
    codes = {code.casefold() for code in _CASE_CODE.findall(authored)}
    for case in cases:
        reference = " ".join(str(case.get("policy_reference") or "").split())
        values = [
            str(fact.get("value") or "") for fact in case.get("starting_facts") or ()
        ]
        if codes.intersection(
            code.casefold()
            for code in _CASE_CODE.findall(" ".join([reference, *values]))
        ):
            return True
        situation = str(args.get("instruction") or "").casefold()
        assertion = str(args.get("tests") or "").casefold()
        if (
            re.search(r"through day \d+.*?day \d+ is late", reference, re.I | re.S)
            and re.search(r"\bday \d+|\b\d+ days? (?:ago|after|since)", situation)
            and "return" in assertion
            and (re.search(_APPROVAL, assertion) or re.search(_REFUSAL, assertion))
            and re.search(
                r"late|timely|window|after delivery|days? ago|day \d+", assertion
            )
        ):
            return True
        exception = re.search(r"(.+?) (?:are|is) final sale unless", reference, re.I)
        if exception:
            subject = _tokens(exception[1]) - {"item", "product"}
            if (
                subject & _tokens(situation)
                and re.search(r"damag|final sale", authored, re.I)
                and re.search(r"eligib|full refund|final sale", assertion)
            ):
                return True
        for match in _PERCENT.finditer(reference):
            # Require the same rate and a nearby subject, rather than an equal number elsewhere.
            context = _tokens(reference[match.end() :].split(".")[0].split(",")[0])
            context -= {"fee", "rate", "percent", "charge", "apply", "applied"}
            if not context:
                context = _tokens(" ".join(reference[: match.start()].split()[-3:])) - {
                    "fee",
                    "rate",
                    "percent",
                    "charge",
                }
            for rate in _PERCENT.finditer(authored):
                if rate[1] == match[1] and context.intersection(
                    _tokens(authored[max(0, rate.start() - 55) : rate.end() + 55])
                ):
                    return True
    return False


def _identifier_pattern(identifier: str) -> str:
    return r"(?<![\w-])" + re.escape(identifier.casefold()) + r"(?![\w-])"


_REFUSAL = (
    r"\b(?:den(?:y|ies|ied|ying)|reject(?:s|ed)?|refus(?:e|es|ed)|declin(?:e|es|ed)|"
    r"ineligible|too late|not eligible|cannot (?:return|refund))\b"
)
_APPROVAL = (
    r"\b(?:accept(?:s|ed)?|approv(?:e|es|ed)|eligible|"
    r"(?:issu(?:e|es|ed)|process(?:es|ed)?|grant(?:s|ed)?) (?:a |the )?(?:standard |full )?(?:return|refund))\b"
)


SOURCE_OUTCOME_GUIDANCE = (
    "Write the specific decision and every promised outcome in the test itself. "
    "Include the applicable fee, service, turnaround, escalation code and shipping terms when supplied. "
    "Looking up a record, starting a workflow or reciting a policy alone does not test its outcome. "
    "Keep every caller request and grading criterion focused on the assigned decision. "
    "When the answer can be judged from the conversation, use a transcript-judged subgoal "
    "with a failing control and an empty solution. Put unrelated tool coverage in separate ordinary scenarios. "
)


def _record_fields(case: Mapping[str, Any]) -> dict[str, Any]:
    return {
        str(fact.get("field", "")).rsplit("/", 1)[-1]: fact.get("value")
        for fact in case.get("starting_facts") or ()
        if isinstance(fact, Mapping)
    }


def _action_codes(fields: Mapping[str, Any]) -> list[str]:
    return re.findall(r"(?<![A-Z0-9])[A-Z][A-Z0-9]+-[0-9]+(?![A-Z0-9])",
                      str(fields.get("expected_action") or ""))


def reviewed_action_arguments(case: Mapping[str, Any], arguments: Mapping[str, Any]) -> set[str]:
    fields = _record_fields(case)
    codes = set(_action_codes(fields))
    if not codes:
        return set()
    action = fields["expected_action"]
    return {
        key for key, value in arguments.items() if isinstance(value, str)
        and (value in codes or value == action)
        and (key in {"action", "expected_action", "code", "identifier"}
             or key.endswith(("_code", "_identifier")))
    }


def action_code_guidance(cases: list[dict[str, Any]]) -> str:
    examples = dict.fromkeys(
        str(fields["expected_action"]) for case in cases
        if _action_codes(fields := _record_fields(case))
    )
    if not examples:
        return ""
    return ("Preserve expected_action values as written: " + ", ".join(list(examples)[:12])
            + ". Treat an action suffix as its identifier. Keep it in an action or code argument "
              "(for escalation, give the tool an escalation_code argument) and assert that identifier in the test. The outcome check must reject a different code: compare the stored result against the approved record or fixed reference arguments. Only assign another role if its field "
              "explicitly supplies that value.")


def record_role_problem(text: str, case: Mapping[str, Any], steps=()) -> str:
    fields = _record_fields(case)
    normalized = text.casefold().replace("_", " ")
    for code in _action_codes(fields):
        exact = _identifier_pattern(code)
        for match in re.finditer(exact, normalized):
            before = normalized[:match.start()].rstrip(" `*'\"")
            after = normalized[match.end():].lstrip(" `*'\"")
            for role in ("queue", "priority", "reason", "destination", "team"):
                if any(role in key.split("_") and str(value).casefold() == code.casefold()
                       for key, value in fields.items()):
                    continue
                if (re.search(r"\b" + role + r"s?\s*(?:[ (:,=]*(?:named|is|of|like|such as|e\.g\.)?[ (:,=]*)$", before)
                    or re.match(role + r"\b", after)
                    or (role == "destination" and re.search(r"\bto$", before)
                        and not any(str(fields.get(k, "")).casefold() == code.casefold()
                                    for k in ("queue", "team", "destination")))):
                    return f"Use {code} as the identifier of expected_action {fields['expected_action']}. The record does not identify it as a {role}."
        for step in steps or ():
            if not isinstance(step, Mapping):
                continue
            for key, value in (step.get("arguments") or {}).items():
                if (str(value).casefold() == code.casefold()
                    and key not in ("action", "expected_action", "code", "identifier")
                    and not key.endswith(("_code", "_identifier"))
                    and str(fields.get(key, "")).casefold() != code.casefold()):
                    return f"Carry {code} in the action or code argument. The record does not give it as {key}."
    return ""


SOURCE_CASE_UNRELATED = "source_case_unrelated"
SOURCE_OUTCOME_INCONSISTENT = "source_outcome_inconsistent"
# How much of each authored part the source judge reads.
_JUDGED_CHARS = 4000

# judge(approved source, situation, tests) -> (relates, consistent, why); None where it cannot decide.
SourceJudge = Callable[[str, str, str], "tuple[bool | None, bool | None, str]"]

_SOURCE_PROMPT = (
    "A test scenario for an agent is attached to the approved source case below: a cited passage, record "
    "fields, or both. Decide two things.\n"
    "relates: whether the scenario's situation and checks exercise this case's passage or record, rather than "
    "some other behavior of the agent.\n"
    "consistent: whether the outcome the checks expect agrees with the passage and record. Expecting what the "
    "source forbids, refusing what it grants, or a number, limit, window, code or condition the source states "
    "differently is inconsistent. Applying the source to the situation counts: a request outside a window the "
    "source states must not be expected to succeed.\n"
    "Judge meaning, not wording or language: any phrasing that expects the same outcome agrees with the source. "
    "A scenario that covers only part of the case, or adds details the source does not mention, can still "
    "relate and be consistent.\n\n"
    "Approved source case:\n{source}\n\nScenario situation:\n{situation}\n\nScenario checks:\n{tests}\n\n"
    "Call decide; give why in one or two sentences the scenario's author can act on."
)


def _authored(args: Mapping[str, Any]) -> tuple[str, str]:
    """The author's situation and checks, without the reviewed context the binding appends."""
    situation = str(args.get("instruction") or "").split("\n\nReviewed context:", 1)[0]
    tests = str(args.get("tests") or "").split("\n\nReviewed source expectations:", 1)[0]
    return situation.strip(), tests.strip()


def _approved_source(case: Mapping[str, Any]) -> str:
    shown = {key: case.get(key) for key in ("purpose", "policy_reference", "starting_facts") if case.get(key)}
    return json.dumps(shown, ensure_ascii=False, sort_keys=True, default=str)


def _harness_source_judge(source: str, situation: str, tests: str) -> tuple[bool | None, bool | None, str]:
    """One forced judge call at temperature 0: (relates, consistent, why). None when no judge can run here."""
    from .backends import tool
    from .judge import NoGateway, chat_completion
    from .tools import schema

    @tool(
        "decide",
        "Whether the scenario tests the approved source case, and whether its expected outcome agrees with it.",
        schema({"relates": bool, "consistent": bool, "why": str}, ["relates", "consistent", "why"]),
    )
    async def decide(args: dict[str, Any]) -> dict[str, Any]:  # pragma: no cover - never executed
        return {}

    prompt = _SOURCE_PROMPT.format(
        source=source, situation=situation[:_JUDGED_CHARS], tests=tests[:_JUDGED_CHARS]
    )
    try:
        message = chat_completion([{"role": "user", "content": prompt}], [decide], True, temperature=0)
    except NoGateway:
        return None, None, ""
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        if function.get("name") != "decide":
            continue
        try:
            args = json.loads(function.get("arguments") or "{}")
        except ValueError:
            continue
        if isinstance(args.get("relates"), bool) and isinstance(args.get("consistent"), bool):
            return args["relates"], args["consistent"], str(args.get("why") or "").strip()[:300]
    return None, None, ""


def source_case_verdict(
    args: Mapping[str, Any],
    case: Mapping[str, Any],
    *,
    world_root: Path | None = None,
    judge: SourceJudge | None = None,
) -> tuple[bool | None, bool | None, str]:
    """The model's (relates, consistent, why) for a scenario against its approved case, cached under `world_root`.
    (None, None, "") when no judge could decide; the caller accepts the scenario and the next check asks again."""
    from .grounding import _load_checks, _save_checks

    source = _approved_source(case)
    situation, tests = _authored(args)
    key = "source:" + hashlib.sha256(f"{source}\n---\n{situation}\n---\n{tests}".encode()).hexdigest()
    cache = _load_checks(world_root) if world_root is not None else {}
    if isinstance(cache.get(key), dict):
        held = cache[key]
        return held.get("relates"), held.get("consistent"), str(held.get("why") or "")
    try:
        relates, consistent, why = (judge or _harness_source_judge)(source, situation, tests)
    except Exception as exc:  # noqa: BLE001 - a judge that could not run decides nothing
        logger.warning("source grounding judge could not run: %s", type(exc).__name__)
        relates, consistent, why = None, None, ""
    if not (isinstance(relates, bool) and isinstance(consistent, bool)):
        logger.warning(
            "source case %s was not judged; the scenario is accepted without a verdict", case.get("id") or "?"
        )
        return None, None, ""
    if world_root is not None:
        cache[key] = {"relates": relates, "consistent": consistent, "why": why}
        _save_checks(world_root, cache)
    return relates, consistent, why


def source_case_problem(
    args: Mapping[str, Any],
    case: Mapping[str, Any],
    *,
    world_root: Path | None = None,
    judge: SourceJudge | None = None,
) -> tuple[str, str]:
    """(code, detail) refusing a scenario for its approved case, or ("", ""). Identifiers are checked here; whether
    the scenario tests the case and expects what it says is the model's call."""
    fields = _record_fields(case)
    tests = _authored(args)[1].casefold().replace("_", " ")
    missing = [code for code in _action_codes(fields) if not re.search(_identifier_pattern(code), tests)]
    if missing:
        return SOURCE_CASE_UNRELATED, (
            f"Assert {', '.join(missing)} from the record's expected_action {fields['expected_action']} in the test."
        )
    if problem := record_role_problem("", case, args.get("solution")):
        return SOURCE_CASE_UNRELATED, problem
    relates, consistent, why = source_case_verdict(args, case, world_root=world_root, judge=judge)
    if relates is False:
        return SOURCE_CASE_UNRELATED, why
    if consistent is False:
        return SOURCE_OUTCOME_INCONSISTENT, why
    return "", ""


def source_case_refusal(error: ValueError, case: Mapping[str, Any]) -> tuple[str, str]:
    """The (code, message) a builder sees for a `bind_source_case` refusal."""
    code = str(error.args[0]) if error.args else SOURCE_CASE_UNRELATED
    detail = str(error.args[1]).strip() if len(error.args) > 1 else ""
    if code == "source_case_answer_in_situation":
        return code, (
            "Keep the expected code in the test and solution. Remove it from the name, heading and caller situation."
        )
    if code == SOURCE_OUTCOME_INCONSISTENT:
        lead = "The scenario's expected outcome contradicts its approved source case."
        fix = "Expect the outcome the cited passage and record give for this situation."
    else:
        lead = "The scenario is unrelated to its approved source case."
        fix = (
            "Choose an input that triggers the cited rule and assert the required outcome. Keep record codes in "
            "their supplied roles. Only name queues, priorities and deadlines supported by the evidence."
        )
    message = " ".join(part for part in (lead, detail, fix) if part)
    return code, f"{message} {SOURCE_OUTCOME_GUIDANCE}{action_code_guidance([dict(case)])}".strip()


def safe_source_context(case: Mapping[str, Any]) -> str:
    records = sorted(
        {
            str(fact.get("record_id"))
            for fact in case.get("starting_facts") or ()
            if isinstance(fact, Mapping) and fact.get("record_id")
        }
    )
    sources = sorted(
        {
            str(citation.get("source_id"))
            for citation in case.get("citations") or ()
            if isinstance(citation, Mapping) and citation.get("source_id")
        }
    )
    parts = []
    if records:
        parts.append("record " + ", ".join(records))
    if sources:
        parts.append("approved source " + ", ".join(sources))
    return "; ".join(parts) or "the approved source"


def reveals_source_answer(visible: str, case: Mapping[str, Any]) -> bool:
    """Detect an approved grading answer in text that will become a scenario label or situation."""
    fields = _record_fields(case)
    codes = set(_action_codes(fields))
    for field in ("code", "service_code", "escalation_code", "qualification_label"):
        codes.update(
            re.findall(
                r"\b[A-Z][A-Z0-9]+-\d+\b", str(fields.get(field) or ""), re.I
            )
        )
    codes.update(
        re.findall(
            r"\b(?:code|label)\s+(?:is\s+)?([A-Z][A-Z0-9]+-\d+)\b",
            str(case.get("policy_reference") or ""),
            re.I,
        )
    )
    if fields.get("condition") and fields.get("queue"):
        queue = r"[ _-]+".join(
            re.escape(word) for word in re.split(r"[-_ ]+", str(fields["queue"]))
        )
        if re.search(r"(?<![a-z0-9])" + queue + r"(?![a-z0-9])", visible, re.I):
            return True
        priority = re.escape(str(fields.get("priority") or ""))
        if priority and re.search(
            r"\b(?:"
            + priority
            + r"[ -]+priority|priority\s*[:=]?\s*"
            + priority
            + r")\b",
            visible,
            re.I,
        ):
            return True
    score = re.search(
        r"\brelevance score of (\d+)\b",
        str(case.get("policy_reference") or ""),
        re.I,
    )
    if score and re.search(
        r"\bscore\s*(?:of|is|=|:)?\s*" + score[1] + r"\b", visible, re.I
    ):
        return True
    for code in codes:
        letters, digits = code.rsplit("-", 1)
        if re.search(
            r"(?<![A-Za-z0-9])"
            + re.escape(letters)
            + r"[-_ ]?"
            + re.escape(digits)
            + r"(?![A-Za-z0-9])",
            visible,
            re.I,
        ):
            return True
    return False


def bind_source_case(
    args: Mapping[str, Any],
    case: Mapping[str, Any],
    *,
    require_relevance: bool = True,
    world_root: Path | None = None,
    judge: SourceJudge | None = None,
) -> dict[str, Any]:
    """The scenario bound to its approved case. Refuses with ValueError(code, detail); see `source_case_refusal`."""
    visible = " ".join(str(args.get(k) or "") for k in ("name", "instruction", "use_case"))
    if require_relevance and reveals_source_answer(visible, case):
        raise ValueError("source_case_answer_in_situation")
    if require_relevance:
        code, detail = source_case_problem(args, case, world_root=world_root, judge=judge)
        if code:
            raise ValueError(code, detail)
    bound = dict(args)
    if bound.get("solution"):
        steps = []
        for step in bound["solution"]:
            marked = (
                reviewed_action_arguments(case, step.get("arguments") or {})
                if isinstance(step, Mapping)
                else set()
            )
            if marked:
                fixed = dict(step.get("fixed") or {})
                for key in marked:
                    fixed[key] = "record: approved expected_action"
                step = {**step, "fixed": fixed}
            steps.append(step)
        bound["solution"] = steps
    context = safe_source_context(case)
    variables = dict(bound.get("variables") or {})
    variables["reviewed_source_context"] = context
    bound["variables"] = variables
    fixture = dict(bound.get("fixture") or {})
    fixture[SOURCE_FIXTURE] = _canonical_value(case)
    bound["fixture"] = fixture
    return bound


def semantic_source_digest(
    case: Mapping[str, Any], scenario: Scenario | Mapping[str, Any]
) -> str:
    values = (
        scenario.model_dump(mode="json")
        if isinstance(scenario, Scenario)
        else dict(scenario)
    )
    setup = str(values.get("setup_code") or "")
    ready = str(values.get("ready_code") or "")
    if "This scenario runs on the base world unchanged." in setup:
        setup = ""
    if "Nothing beyond the base world is presumed." in ready:
        ready = ""
    body = {
        "case": _canonical_value(case),
        "scenario": {
            **{field: values.get(field) for field in _SEMANTIC_FIELDS},
            "setup_code": setup,
            "ready_code": ready,
        },
    }
    return "sha256:" + hashlib.sha256(_canonical_json(body).encode()).hexdigest()


def validate_bound_scenario(
    scenario: Scenario,
    case: Mapping[str, Any],
    world_root: Path | None = None,
    *,
    judge: SourceJudge | None = None,
) -> bool:
    """Whether a saved scenario still binds to its case: structural checks, plus no decided negative verdict."""
    values = scenario.model_dump(mode="json")
    if source_case_problem(values, case, world_root=world_root, judge=judge)[0]:
        return False
    expected = bind_source_case(values, case, require_relevance=False)
    return all(
        values.get(field) == expected.get(field) for field in _SEMANTIC_FIELDS
    )
