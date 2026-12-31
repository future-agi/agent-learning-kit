"""Single terminal adaptation hook for monotonic build-repair levers."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from . import features
from .install_ladder import InstallLadderAdapter
from .observe import (
    ObserveBuildOutputAdapter,
    ObserveEntrypointAdapter,
    ObserveLauncherAdapter,
    ObserveRequestShapeAdapter,
)
from .privilege import IsolationMode, isolation_mode
from .source_schema.live import LiveSchemaAdapter

if TYPE_CHECKING:
    from .authoring_runtime_validation import RuntimeValidationError
    from .diagnostics import HarnessDiagnostic
    from .job import HarnessJob

logger = logging.getLogger(__name__)

LEDGER = "generic-harness/kit-adapt.json"
_DIGITS = re.compile(r"\d+")


@dataclass(frozen=True)
class AdaptContext:
    job: HarnessJob
    source: Path
    authoring: Path
    exc: RuntimeValidationError
    diagnostics: tuple[HarnessDiagnostic, ...]
    validate: Callable[[HarnessJob, Path, Path], Awaitable[Any]]
    headroom: Callable[[], float | None]


@dataclass(frozen=True)
class Adapted:
    adapter: str
    job: HarnessJob | None = None


class Adapter(Protocol):
    name: str
    feature: str
    requires_isolation: bool

    def applies(self, ctx: AdaptContext) -> bool: ...

    async def __call__(self, ctx: AdaptContext) -> Adapted | None: ...


ADAPTERS: tuple[Adapter, ...] = (
    LiveSchemaAdapter(),
    InstallLadderAdapter(),
    ObserveEntrypointAdapter(),
    ObserveLauncherAdapter(),
    ObserveBuildOutputAdapter(),
    ObserveRequestShapeAdapter(),
)


def signature(adapter: Adapter, ctx: AdaptContext) -> str:
    """Stable digest identifying one (adapter, failure shape) attempt."""
    masked_exc = _DIGITS.sub("#", str(ctx.exc))[:200]
    payload = json.dumps(
        [
            adapter.name,
            ctx.exc.phase,
            sorted({diagnostic.code for diagnostic in ctx.diagnostics}),
            masked_exc,
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _read_ledger(path: Path) -> list[dict[str, Any]] | None:
    """Read existing ledger attempts.

    Fail closed: a corrupt, unreadable, or schema-invalid ledger returns ``None``
    (after logging) so ``adapt`` refuses to run adapters rather than silently
    re-running one that may have crashed previously.
    """
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning(
            "kit-adapt ledger unreadable at %s; skipping adaptations: %s",
            path,
            exc,
        )
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("attempts"), list):
        logger.warning(
            "kit-adapt ledger malformed at %s; skipping adaptations",
            path,
        )
        return None
    attempts: list[dict[str, Any]] = []
    for item in raw["attempts"]:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("signature"), str)
            or not item["signature"]
        ):
            logger.warning(
                "kit-adapt ledger entry malformed at %s; skipping adaptations",
                path,
            )
            return None
        attempts.append(dict(item))
    return attempts


def _write_ledger(path: Path, attempts: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps({"attempts": attempts}, indent=2) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".kit-adapt.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _try_write_ledger(path: Path, attempts: list[dict[str, Any]]) -> bool:
    try:
        _write_ledger(path, attempts)
    except OSError:
        logger.warning(
            "kit-adapt ledger write failed at %s",
            path,
            exc_info=True,
        )
        return False
    return True


def _applies(adapter: Adapter, ctx: AdaptContext) -> bool:
    """Whether ``adapter`` is enabled, allowed by the isolation mode and recognises ``ctx``."""
    # Unknown feature names fail loud via KeyError so misconfigured registries cannot hide.
    if not features.enabled(adapter.feature, ctx.job):
        return False
    if adapter.requires_isolation and isolation_mode() is not IsolationMode.PER_USER:
        return False
    try:
        return bool(adapter.applies(ctx))
    except Exception:
        logger.warning(
            "kit adaptation: %s.applies failed; skipping adapter",
            adapter.name,
            exc_info=True,
        )
        return False


def applicable(ctx: AdaptContext) -> bool:
    """Whether ``adapt`` has an adapter to run for ``ctx``."""
    return any(_applies(adapter, ctx) for adapter in ADAPTERS)


async def adapt(ctx: AdaptContext) -> Adapted | None:
    """Run each enabled, applicable adapter at most once per signature, in ADAPTERS order.

    An adapter with ``requires_isolation`` is skipped unless ``isolation_mode()`` is
    ``IsolationMode.PER_USER``. Writes ``LEDGER`` before calling the adapter so a crash
    never re-runs the same signature. Errors inside an adapter (or ledger I/O failures)
    are logged and fail closed without replacing the caller's structured rejection.
    """
    if not ADAPTERS:
        return None

    ledger_path = ctx.authoring / LEDGER
    attempts: list[dict[str, Any]] | None = None
    seen: set[str] = set()

    for adapter in ADAPTERS:
        if not _applies(adapter, ctx):
            continue

        if attempts is None:
            attempts = _read_ledger(ledger_path)
            if attempts is None:
                return None
            seen = {entry["signature"] for entry in attempts}

        sig = signature(adapter, ctx)
        if sig in seen:
            continue

        remaining = ctx.headroom()
        if remaining is not None and remaining <= 0:
            print(
                "runtime validation: build deadline headroom exhausted; skipping kit adaptation",
                flush=True,
            )
            return None

        entry: dict[str, Any] = {
            "adapter": adapter.name,
            "signature": sig,
            "outcome": "started",
            "seconds": 0.0,
        }
        attempts.append(entry)
        seen.add(sig)
        # Fail closed: never invoke an adapter if its crash-guard ledger entry could not persist.
        if not _try_write_ledger(ledger_path, attempts):
            attempts.pop()
            seen.discard(sig)
            return None

        started = time.monotonic()
        try:
            result = await adapter(ctx)
        except Exception:
            logger.warning(
                "kit adaptation: %s failed; preserving rejection",
                adapter.name,
                exc_info=True,
            )
            entry["outcome"] = "error"
            entry["seconds"] = round(time.monotonic() - started, 3)
            _try_write_ledger(ledger_path, attempts)
            continue
        except BaseException:
            entry["outcome"] = "error"
            entry["seconds"] = round(time.monotonic() - started, 3)
            _try_write_ledger(ledger_path, attempts)
            raise

        entry["seconds"] = round(time.monotonic() - started, 3)
        if result is not None:
            entry["outcome"] = "returned"
            _try_write_ledger(ledger_path, attempts)
            return result

        entry["outcome"] = "none"
        _try_write_ledger(ledger_path, attempts)

    return None


__all__ = [
    "ADAPTERS",
    "LEDGER",
    "AdaptContext",
    "Adapted",
    "Adapter",
    "adapt",
    "applicable",
    "signature",
]
