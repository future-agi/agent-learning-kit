"""The structured record of why a hosted check or build failed, written beside its work.

It records, from the error itself, whose failure the harness believes it was: ``domain`` is
``harness`` (a bug or capacity limit of ours, including untyped ``phase="scenarios"`` failures
with no ``ProcessRuntimeError``), ``world`` (a process the harness adds to the generated world
failed for a reason of ours) or ``agent`` (anything else, including typed ``ProcessRuntimeError``s
on the agent process during runtime or scenario reset). ``message`` is one redacted line of the
harness's own text; the agent's output, which follows it in the error, is never copied. It adds
detail for a reader; the platform still decides whose failure it was from the guest log's phase
line.

The file is diagnostic only. The tested agent runs under the same OS user and can write
``/work``, so nothing may treat ``domain`` as authoritative (for gating a run or deciding who
owns a failure) until the writer is isolated or the record is authenticated.

Each failed validation replaces the record and a passing one removes it, so after the run it
names the failure that ended it: a certify that does not repair re-raises a generic error that
is never recorded.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import TypedDict

from .outbound import redact_outbound_text
from .process_runtime import ProcessRuntimeError

logger = logging.getLogger(__name__)

FAILURE_RECORD = Path(os.environ.get("ALK_FAILURE_RECORD", "/work/failure.json"))
SCHEMA_VERSION = 1
_MESSAGE_CHARS = 300
# The processes the harness adds to a generated world (bundle_author_v2): the managed
# world-db, the generated tool-proxy and mcp-toolbox.
_OWNED_PROCESSES = frozenset({"world-db", "tool-proxy", "mcp-toolbox"})
# Codes raised with an infrastructure domain at every raise site, whatever the process.
_HARNESS_CODES = frozenset(
    {
        "store_statement_failed",
        "resource_capacity_unknown",
        "resource_capacity_unavailable",
        "runtime_isolation_failed",
    }
)
# A seed that failed only for the harness's own fingerprint check.
_OWNED_SEED_DIAGNOSTICS = frozenset({"source_model_fingerprint_mismatch"})
# Where the harness's text ends and the agent's output lines begin (process_runtime).
_AGENT_OUTPUT = "; last output:"
_TYPED = re.compile(
    r"(?:ProcessRuntimeError: )?([a-z_]+)/([a-z_]+)(?: \(([^)]+)\))?: (.*)", re.S
)


class FailureRecord(TypedDict):
    """What `record` writes: whose failure the harness believes it was, and one redacted line of its own text."""

    schema_version: int
    domain: str
    phase: str
    stage: str | None
    code: str | None
    process: str | None
    message: str


def _typed(exc: BaseException) -> tuple[str, str, str | None, str] | None:
    """``(stage, code, process, detail)`` of the process failure behind ``exc``."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ProcessRuntimeError):
            detail = str(current).partition(": ")[2]
            return current.stage, current.code, current.process, detail
        current = current.__cause__ or current.__context__
    found = _TYPED.fullmatch(_own_text(exc))
    return found.groups() if found else None  # type: ignore[return-value]


def _diagnostic_codes(exc: BaseException) -> tuple[str, ...]:
    """The codes of the structured diagnostics the failure carries, nearest first, in order."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        diagnostics = getattr(current, "diagnostics", None) or ()
        if diagnostics:
            return tuple(str(getattr(item, "code", "")) for item in diagnostics)
        current = current.__cause__ or current.__context__
    return ()


def _soft_problem_codes(exc: BaseException) -> tuple[str, ...]:
    """The codes of soft problems carried by ``exc`` or its explicit ``__cause__`` chain.

    Deliberately skips ``__context__`` so an unrelated hard exception raised inside an ``except``
    block never inherits a stale CUA soft-certification code.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        problems = getattr(current, "soft_problems", None) or ()
        if problems:
            return tuple(
                str(getattr(item, "code", "")).strip()
                for item in problems
                if str(getattr(item, "code", "")).strip()
            )
        current = current.__cause__
    return ()


def _own_text(exc: BaseException) -> str:
    return str(exc).split(_AGENT_OUTPUT, 1)[0].strip()


def _domain(
    phase: str,
    typed: tuple[str, str, str | None, str] | None,
    codes: set[str],
    *,
    soft_codes: tuple[str, ...] = (),
) -> str:
    """Whose failure this is, decided here from the error itself: the one rule, which the platform reads as `domain`."""
    if typed is not None and (
        typed[1] == "runtime_isolation_failed"
        or "runtime_spawn_infrastructure_failed" in codes
    ):
        return "harness"
    if typed is None and any(
        code.startswith("cua_certification_failed") for code in (*soft_codes, *codes)
    ):
        return "harness"
    if phase == "scenarios" and typed is None:
        return "harness"
    if phase != "runtime" or typed is None:
        return "agent"
    _stage, code, process, _detail = typed
    if code.startswith("internal_") or code in _HARNESS_CODES:
        return "harness"
    if process not in _OWNED_PROCESSES:
        return "agent"
    if code != "seed_failed":
        return "world"
    return "world" if codes and codes <= _OWNED_SEED_DIAGNOSTICS else "agent"


def record(
    phase: str, exc: BaseException, path: Path | None = None
) -> FailureRecord | None:
    """Write this failure in place of any earlier one. Never raises."""
    target = path or FAILURE_RECORD
    try:
        carried_failure = getattr(exc, "failure", None)
        typed = _typed(exc)
        if carried_failure is not None:
            domain = "agent" if carried_failure.domain.value == "agent" else "harness"
            body: FailureRecord = {
                "schema_version": SCHEMA_VERSION,
                "domain": domain,
                "phase": phase,
                "stage": carried_failure.stage.value,
                "code": carried_failure.code,
                "process": typed[2] if typed else None,
                "message": " ".join(redact_outbound_text(carried_failure.message).split())[
                    :_MESSAGE_CHARS
                ],
            }
        else:
            line = " ".join(redact_outbound_text(_own_text(exc)).split())
            diag_codes = _diagnostic_codes(exc)
            soft_codes = _soft_problem_codes(exc)
            if typed:
                code: str | None = typed[1]
            else:
                first_diag = next(
                    (item.strip() for item in diag_codes if item.strip()), None
                )
                first_soft = next(
                    (item.strip() for item in soft_codes if item.strip()), None
                )
                cause = getattr(exc, "cause", None)
                cause_value = getattr(cause, "value", None)
                code = (
                    first_diag
                    or first_soft
                    or (
                        cause_value
                        if isinstance(cause_value, str) and cause_value
                        else None
                    )
                )
            body = {
                "schema_version": SCHEMA_VERSION,
                "domain": _domain(
                    phase, typed, set(diag_codes), soft_codes=soft_codes
                ),
                "phase": phase,
                "stage": typed[0] if typed else None,
                "code": code,
                "process": typed[2] if typed else None,
                "message": line[:_MESSAGE_CHARS],
            }
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(body, sort_keys=True) + "\n", encoding="utf-8")
        return body
    except Exception as unwritten:  # noqa: BLE001 - the record never changes how the run ends
        logger.info("failure record not written: %s", type(unwritten).__name__)
        logger.debug("the failure in full", exc_info=True)
        return None


def clear(path: Path | None = None) -> None:
    """A validation passed: no earlier failure ended the run. Never raises."""
    try:
        (path or FAILURE_RECORD).unlink(missing_ok=True)
    except OSError:
        pass
