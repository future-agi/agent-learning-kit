"""What the harness itself spent, written where a deleted sandbox cannot take it with it.

Every model call the harness makes arrives at one place, `Stage`'s handling of `StageDone`, so the
ledger is fed from there rather than from each stage's own code: a writer added later is counted
without anybody remembering to count it. Parallel scenario writers and the suite review each open
their own session, which is why per-call-site accounting would have missed most of a large run's
spend.

The file is rewritten after every turn so the newest total is always on disk. A run that dies
mid-turn loses that turn only, and the platform reads the file while the sandbox is alive.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

JOURNAL_ALIAS = "ALK_SPEND_JOURNAL"

logger = logging.getLogger(__name__)

_lock = threading.RLock()
_stages: dict[str, dict[str, Any]] = {}
_path: Path | None = None
_complete: bool | None = None


def journal_to(path: str | os.PathLike[str] | None, *, complete: bool | None = None) -> bool:
    """Where to keep the ledger. Nothing is written until this is set or the alias names a path.

    ``complete`` is written beside the totals only when given: a reading's bill says whether every
    turn's spend is in it, and a build's ledger has no such key. ``True`` when the file was written.
    """
    global _path, _complete
    from fi import agentcc

    with _lock:
        _path = Path(path) if path else None
        _complete = complete
        # A process that keeps an authoring ledger authors: its calls use the scoped
        # authoring key where the platform gave one (agentcc.authoring_api_key).
        agentcc.keep_authoring_ledger(_path is not None)
        return _flush() if _path is not None else False


def _destination() -> Path | None:
    if _path is not None:
        return _path
    named = os.environ.get(JOURNAL_ALIAS, "").strip()
    return Path(named) if named else None


def record(
    stage: str,
    usd: float | None,
    turns: int = 0,
    models: set[str] | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    tokens_cached: int = 0,
    tools: dict[str, int] | None = None,
    refusals: dict[str, int] | None = None,
    calls: int = 0,
    call_limit: int = 0,
) -> None:
    """Add one session's reported spend. A backend that cannot price a call reports None.

    ``tokens_cached`` is the cached part of ``tokens_in``, already priced at the cache rate in ``usd``.
    ``calls`` counts every model call, a session's workers' included, where the backend counts
    them; ``turns`` counts the main loop's replies only. ``call_limit`` is the session's budget of
    model calls when it had one, kept beside ``calls`` so the record says what limit was in force.
    """
    with _lock:
        name = (stage or "stage").strip() or "stage"
        entry = _stages.setdefault(
            name,
            {
                "usd": 0.0,
                "turns": 0,
                "calls": 0,
                "models": [],
                "priced": 0,
                "unpriced": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "tokens_cached": 0,
                "tools": {},
                "refusals": {},
                "model_turns": {},
            },
        )
        if usd is None:
            entry["unpriced"] += 1
        else:
            entry["usd"] = round(entry["usd"] + float(usd), 6)
            entry["priced"] += 1
        entry["turns"] += int(turns or 0)
        entry["calls"] += int(calls or 0)
        if call_limit:
            entry["call_limit"] = int(call_limit)
        entry["tokens_in"] += int(tokens_in or 0)
        entry["tokens_out"] += int(tokens_out or 0)
        entry["tokens_cached"] += int(tokens_cached or 0)
        for field, counted in (("tools", tools), ("refusals", refusals)):
            for name, times in (counted or {}).items():
                entry[field][name] = entry[field].get(name, 0) + int(times or 0)
        for model in sorted(models or set()):
            if model not in entry["models"]:
                entry["models"].append(model)
            # Counted per model, so one turn's spend names only the models that turn called; a
            # report that names a model counts once even when it reports no turns.
            entry["model_turns"][model] = entry["model_turns"].get(model, 0) + max(
                int(turns or 0), 1
            )
        _flush()


def total_usd() -> float:
    with _lock:
        return round(sum(float(entry["usd"]) for entry in _stages.values()), 6)


def unpriced_turns() -> int:
    """Turns whose backend reported no price. Nonzero means the total is a floor, not the answer."""
    with _lock:
        return sum(int(entry["unpriced"]) for entry in _stages.values())


def snapshot() -> dict[str, Any]:
    """The ledger now, copied: a reading taken at a turn's start must not change as the turn
    spends."""
    with _lock:
        return copy.deepcopy(_reading())


def _reading() -> dict[str, Any]:
    return {
        "schema": "futureagi.harness-spend.v1",
        "total_usd": total_usd(),
        "unpriced_turns": unpriced_turns(),
        "stages": [
            {
                "stage": name,
                **{
                    key: entry[key]
                    for key in (
                        "usd",
                        "turns",
                        "calls",
                        "models",
                        "priced",
                        "unpriced",
                        "tokens_in",
                        "tokens_out",
                        "tokens_cached",
                        "tools",
                        "refusals",
                        "model_turns",
                    )
                },
                # Only a stage that ran under a budget of model calls has one.
                **({"call_limit": entry["call_limit"]} if entry.get("call_limit") else {}),
            }
            for name, entry in sorted(_stages.items())
        ],
    }


def _flush() -> bool:
    destination = _destination()
    if destination is None:
        return False
    body = snapshot()
    if _complete is not None:
        # A turn with no price makes the total a floor, and a floor billed as the total is wrong.
        body["complete"] = _complete and body["unpriced_turns"] == 0
    handle = None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Written whole, then moved: a poll that reads mid-write must never see half a total.
        handle = tempfile.NamedTemporaryFile(
            "w", dir=destination.parent, prefix=".spend-", suffix=".json", delete=False
        )
        with handle as writing:
            json.dump(body, writing, indent=2, sort_keys=True)
        os.replace(handle.name, destination)
    except OSError:
        # Accounting must never be the reason a stage fails.
        logger.warning("spend file not written: %s", destination, exc_info=True)
        if handle is not None:
            # Left behind, it would sit in a folder the platform reads as the run's output.
            try:
                Path(handle.name).unlink(missing_ok=True)
            except OSError:
                pass
        return False
    return True
