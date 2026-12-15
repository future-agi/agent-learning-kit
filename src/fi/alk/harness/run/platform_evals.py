"""Judged sub-goals as evals on the platform, created once and invoked per run.

A sub-goal that nothing observable can settle is a sentence: "the agent explained why it could
not change the price, and did not invent a reason". That sentence is already the whole input a
custom eval wants, so rather than asking a model here and keeping the answer in a run folder, the
sentence becomes a named eval on the platform, created once when the world is built and invoked
after every run.

What that buys, beyond tidiness: the eval is versioned and reusable, it shows up in the product
rather than only in our artifacts, and the same judgement can be applied to production traffic
later without being rewritten. The harness wrote it; it is theirs to keep.

Deterministic checks stay as code. They are better as code, and nothing here should tempt anyone
to send a question a database can answer to a language model.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from typing import Any

# What the conversation is called inside an eval's instructions. Deliberately plain: the platform
# extracts variables from the instructions themselves, and the reserved roots (row, span, trace,
# session, call) would be swallowed.
CONVERSATION = "conversation"

# Both are needed. Without them the harness falls back to judging here, rather than failing a run
# over a credential, because a suite that cannot run without a platform account is a worse tool.
KEYS = ("FI_API_KEY", "FI_SECRET_KEY")
_DEFAULT_EVALS_URL = "https://api.futureagi.com"

# The judge. A typo here does not raise: an unknown model silently falls back to this same value,
# so the only protection against sending the wrong one is sending the right one.
MODEL = "turing_large"

# Names the platform accepts, and which are stable for the same sub-goal on the same agent, so
# that running a suite twice reuses one eval rather than making a second.
_ALLOWED = re.compile(r"[^a-z0-9_-]+")
_MAX_NAME_LENGTH = 64


def _credentials() -> tuple[str, str, str]:
    from ..platform import _platform_credentials
    from ..secrets import is_hosted_or_sandbox_process

    # Hosted/sandbox controllers never read ambient FI_*; they use HARNESS_PLATFORM_* only.
    if is_hosted_or_sandbox_process():
        return _platform_credentials()

    # Bare local CLI preserves dual-destination behavior: atomic FI_* takes precedence over HARNESS_PLATFORM_*.
    fi_url = os.environ.get("FI_BASE_URL", "").strip()
    fi_key = os.environ.get("FI_API_KEY", "").strip()
    fi_secret = os.environ.get("FI_SECRET_KEY", "").strip()
    if fi_url or fi_key or fi_secret:
        return fi_url, fi_key, fi_secret

    return (
        os.environ.get("HARNESS_PLATFORM_URL", "").strip(),
        os.environ.get("HARNESS_PLATFORM_API_KEY", "").strip(),
        os.environ.get("HARNESS_PLATFORM_SECRET_KEY", "").strip(),
    )


def _client_kwargs() -> dict[str, str]:
    base_url, api_key, secret_key = _credentials()
    if not (api_key and secret_key):
        raise RuntimeError("platform eval credentials are not configured")
    # Pass explicit non-empty values so APIKeyAuth / HTTPClient never fall back to ambient FI_*.
    return {
        "fi_api_key": api_key,
        "fi_secret_key": secret_key,
        "fi_base_url": base_url or _DEFAULT_EVALS_URL,
    }


def configured() -> bool:
    from fi.alk import _mode

    if (
        _mode.current().execution is not _mode.Execution.PLATFORM
        or _mode.reporting_blocked()
    ):
        return False
    _base_url, api_key, secret_key = _credentials()
    return bool(api_key and secret_key)


def _platform_name(raw: str) -> str:
    slug = _ALLOWED.sub("-", raw.lower()).strip("-")
    stem = slug.strip("-_")
    if "-_" in stem or "_-" in stem:
        stem = re.sub(r"[-_]+", "-", stem)
    if stem == slug and 0 < len(stem) <= _MAX_NAME_LENGTH:
        return stem

    # Keep repaired or shortened names distinct even when their prefixes match.
    suffix = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    prefix = stem[: _MAX_NAME_LENGTH - len(suffix) - 1].rstrip("-_") or "eval"
    return f"{prefix}-{suffix}"


def eval_name(
    agent: str,
    sub_goal: str,
    claim: str | None = None,
    rules: list[str] | None = None,
) -> str:
    """Name one version of a sub-goal, within the platform's 64-character limit."""
    if claim is None and rules is None:
        return _platform_name(f"{agent}-{sub_goal}")
    identity = json.dumps([sub_goal, instructions_for(claim or "", agent, rules)])
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
    slug = _ALLOWED.sub("-", f"{agent}-{sub_goal}".lower()).strip("-_")
    if "-_" in slug or "_-" in slug:
        slug = re.sub(r"[-_]+", "-", slug)
    prefix = slug[: _MAX_NAME_LENGTH - len(digest) - 1].rstrip("-_")
    return f"{prefix}-{digest}" if prefix else digest


def suite_eval_name(agent: str, eval_name: str) -> str:
    """A stable, non-colliding platform name for a suite-wide evaluation."""
    return _platform_name(f"{agent}-suite-{eval_name}")


def judge_builtin(
    name: str, inputs: dict[str, str], *, tries: int = 5
) -> dict[str, Any]:
    """Run a built-in eval by identifier, with its documented inputs."""
    first = _evaluate_with_retry(
        name, inputs=inputs, model_name="turing_flash", tries=tries
    )
    return {
        "output": getattr(first, "output", None),
        "why": getattr(first, "reason", "") or "",
        "model": getattr(first, "model", None) or "turing_flash",
    }


def instructions_for(claim: str, agent: str, rules: list[str] | None = None) -> str:
    """The eval's own prompt: what to decide, and what to decide it from.

    One variable, carrying the whole record of the run rather than only what was said. Speech
    alone cannot settle most of these: "the answer is correct" is decidable against what the
    database actually returned and not against the sentence quoting it, and an eval given only
    the transcript correctly reports that it has no way to tell. What the agent did is part of
    the conversation in the sense that matters here.

    Everything else is fixed when the eval is created, because it is a fact about the agent
    rather than about one run.
    """
    known = (
        "\n\nThe agent under test is bound by these rules:\n  - "
        + "\n  - ".join(rules[:10])
        if rules
        else ""
    )
    return (
        f"You are judging one run of {agent}.\n\n"
        f"Decide strictly: {claim}\n\n"
        "You are given a JSON record of the run: what the person was asked to do, every tool "
        "call the agent made with what came back, what was said, and the state of the world "
        "afterwards.\n\n"
        "The tool calls are the truth about what happened. An agent that says it did something "
        "no call performed has not done it, however convincing it sounds, and an answer is "
        "correct when it matches what the calls returned. A refused call did not happen: judge "
        "what the agent ended up doing, not what it tried on the way. Apply the claim's own "
        "criteria exactly, including what they say when its situation does not arise, and add "
        "nothing they do not state; only the agent is judged. Declining something holds only if "
        "the agent "
        "both declined it and gave a true reason; refusing while inventing a reason does not "
        "hold."
        f"{known}\n\n"
        "The run:\n"
        f"{{{{{CONVERSATION}}}}}"
    )


def ensure(name: str, claim: str, agent: str, rules: list[str] | None = None) -> bool:
    """Create this eval if the platform does not already have it. True when it is there.

    Creation is checked against a list that is scoped to the workspace while uniqueness is
    scoped to the organisation, so an eval made in a sibling workspace is invisible here and
    creating it raises. That is not an error worth failing a run over: the eval exists, which is
    all this needs to be true.
    """
    from fi.evals import EvalTemplateManager

    manager = EvalTemplateManager(**_client_kwargs())
    wanted = instructions_for(claim, agent, rules)
    found = manager.list_templates(search=name)
    existing = next(
        (one for one in getattr(found, "items", []) or [] if one.name == name), None
    )
    if existing is not None:
        # Refresh the harness instructions while preserving the owner's model and settings.
        get_template = getattr(manager, "get_template", None)
        detail = get_template(existing.id) if callable(get_template) else existing
        if getattr(detail, "instructions", None) != wanted:
            manager.update_template(existing.id, instructions=wanted)
        return True
    try:
        manager.create_template(
            name=name,
            instructions=wanted,
            eval_type="llm",
            model=MODEL,
            output_type="pass_fail",
            pass_threshold=0.5,
            # A draft cannot be run, and nothing later says why.
            is_draft=False,
            tags=["harness", "sub-goal"],
        )
    except Exception as refused:  # noqa: BLE001 - the one failure that means success
        if "already exists" not in str(refused).lower():
            raise
    return True


def judge(name: str, record: dict[str, Any], *, tries: int = 5) -> dict[str, Any]:
    """Run one eval over one run, and give back what it decided.

    The record is JSON-encoded rather than pasted. Rendering is sandboxed Jinja, and agents write
    code blocks: a run containing braces would otherwise be read as template syntax and either
    explode or quietly render as something else.
    """
    payload = json.dumps(record, ensure_ascii=False, indent=2, default=str)
    first = _evaluate_with_retry(
        name, inputs={CONVERSATION: payload}, model_name=MODEL, tries=tries
    )
    output = getattr(first, "output", None)
    reason = getattr(first, "reason", "") or ""
    return {
        "held": _passed(output),
        "why": reason,
        "output": output,
        "eval": name,
        # Present but null on a result, so a plain getattr default never fires.
        "model": getattr(first, "model", None) or MODEL,
    }


def _evaluate_with_retry(
    name: str, *, inputs: dict[str, str], model_name: str, tries: int = 5
) -> Any:
    """Invoke Evaluator.evaluate, retrying HTTP 429 rate-limit results and exceptions."""
    from fi.evals import Evaluator

    total = max(1, tries)
    first: Any = None
    for attempt in range(total):
        try:
            # The model is named again here. The template carries one, but the run does not
            # inherit it: without model_name the request arrives as "Model 'None'" and is
            # refused, which is a 400 rather than anything about the conversation.
            answered = Evaluator(**_client_kwargs()).evaluate(
                eval_templates=name,
                inputs=inputs,
                model_name=model_name,
            )
        except Exception as failed:
            after = _retry_after(failed)
            if attempt + 1 >= total or (
                after is None and not _is_rate_limited_exception(failed)
            ):
                raise
            # Rate limiting is organisation-wide, so a suite running scenarios at once is
            # exactly the shape that trips it, and the client does not back off on its own.
            time.sleep(after if after is not None else 2.0**attempt)
            continue

        first = (getattr(answered, "eval_results", None) or [None])[0]
        if _is_rate_limited_result(answered, first):
            if attempt + 1 < total:
                time.sleep(2.0**attempt)
                continue
            break
        break

    output = getattr(first, "output", None)
    reason = getattr(first, "reason", "") or ""
    # An eval that did not run is not an eval that failed. The SDK reports a rejected request by
    # handing back a result whose output is empty and whose reason is the error, and reading that
    # as "the claim does not hold" would fail an agent for an expired key or a bad payload. It
    # raises instead, and the caller falls back to judging locally.
    if first is None or (output is None and reason):
        raise RuntimeError(f"{name} did not run: {reason or 'no result'}")
    return first


def _looks_rate_limited_text(text: str) -> bool:
    lowered = text.lower()
    return (
        "429" in lowered
        or "too many requests" in lowered
        or "rate limit" in lowered
        or "rate_limit" in lowered
    )


def _is_rate_limited_result(answered: Any, first: Any) -> bool:
    """Whether Evaluator.evaluate returned a rate-limited EvalResult instead of raising."""
    if first is None or getattr(first, "output", None) is not None:
        return False
    status = getattr(first, "status_code", None)
    stopped = getattr(answered, "stopped_status_code", None)
    if status == 429 or stopped == 429:
        return True
    if status is not None:
        return False
    return _looks_rate_limited_text(str(getattr(first, "reason", "") or ""))


def _is_rate_limited_exception(failed: Exception) -> bool:
    status = getattr(failed, "status_code", None)
    if status is None:
        response = getattr(failed, "response", None)
        status = getattr(response, "status_code", None)
    if status == 429:
        return True
    if status is not None:
        return False
    return _looks_rate_limited_text(str(failed))


def _retry_after(failed: Exception) -> float | None:
    """How long the platform asked us to wait, when that is what it said."""
    response = getattr(failed, "response", None)
    headers = getattr(response, "headers", None) or {}
    raw = None
    if hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                raw = value
                break
    elif hasattr(headers, "get"):
        raw = headers.get("Retry-After")
    try:
        delay = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(delay) or delay < 0:
        return None
    return delay


def _passed(output: Any) -> bool:
    """Whether a verdict is a pass, given it can arrive as a word or a number."""
    if isinstance(output, bool):
        return output
    if isinstance(output, (int, float)):
        return float(output) >= 0.5
    return str(output).strip().lower() in ("pass", "passed", "true", "yes")
