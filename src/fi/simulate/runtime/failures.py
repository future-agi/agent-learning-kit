from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
import contextvars
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
import logging
import math
from typing import Any

from pydantic import BaseModel, Field, JsonValue

logger = logging.getLogger(__name__)

PROVIDER_THROTTLE_STATUS_CODES: frozenset[int] = frozenset({429, 503})
DEFAULT_PROVIDER_RETRY_AFTER_SECONDS = 5
MAX_PROVIDER_RETRY_AFTER_SECONDS = 3600

ProviderThrottleNotifier = Callable[[str, int, int], Awaitable[None]]
PROVIDER_THROTTLE_NOTIFIER: contextvars.ContextVar[
    ProviderThrottleNotifier | None
] = contextvars.ContextVar("fi_provider_throttle_notifier", default=None)

CallMonitorNotifier = Callable[[str, str, str | None], Awaitable[None]]
CALL_MONITOR: contextvars.ContextVar[
    CallMonitorNotifier | None
] = contextvars.ContextVar("livekit_call_monitor", default=None)


def parse_retry_after_seconds(
    headers: Mapping[str, Any] | None,
    *,
    now: datetime | Callable[[], datetime] | None = None,
    default_seconds: int | None = None,
    max_seconds: int = MAX_PROVIDER_RETRY_AFTER_SECONDS,
) -> int | None:
    if not headers:
        return default_seconds
    raw_value: Any = None
    for header_name, header_value in headers.items():
        if str(header_name).lower() == "retry-after":
            raw_value = header_value
            break
    if raw_value is None:
        return default_seconds
    text = str(raw_value).strip()
    if not text:
        return default_seconds
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        if not math.isfinite(numeric) or numeric < 0:
            return default_seconds
        return min(int(math.ceil(numeric)), max_seconds)
    try:
        target_time = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return default_seconds
    if target_time.tzinfo is None:
        target_time = target_time.replace(tzinfo=timezone.utc)
    current_time = now() if callable(now) else (now or datetime.now(timezone.utc))
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    delta_seconds = (target_time - current_time).total_seconds()
    if delta_seconds <= 0:
        return 0
    return min(int(math.ceil(delta_seconds)), max_seconds)


def resolve_provider_retry_after_seconds(
    *,
    status: int | None,
    retry_after_s: Any = None,
    default_seconds: int = DEFAULT_PROVIDER_RETRY_AFTER_SECONDS,
    max_seconds: int = MAX_PROVIDER_RETRY_AFTER_SECONDS,
) -> int | None:
    if retry_after_s is not None and not isinstance(retry_after_s, bool):
        try:
            numeric = float(retry_after_s)
        except (TypeError, ValueError):
            numeric = None
        if numeric is not None and math.isfinite(numeric) and numeric >= 0:
            return min(int(math.ceil(numeric)), max_seconds)
    if status in PROVIDER_THROTTLE_STATUS_CODES:
        return max(0, min(int(default_seconds), max_seconds))
    return None


async def notify_provider_throttle(
    *,
    provider: str,
    status: int | None,
    retry_after_s: int | None = None,
) -> bool:
    """Signal the active throttle callback immediately on 429/503, before cleanup."""
    if isinstance(status, bool) or status not in PROVIDER_THROTTLE_STATUS_CODES:
        return False
    resolved_retry_after = resolve_provider_retry_after_seconds(
        status=status,
        retry_after_s=retry_after_s,
    )
    if resolved_retry_after is None:
        return False
    callback = PROVIDER_THROTTLE_NOTIFIER.get()
    if callback is None:
        return False
    try:
        await callback(provider.strip().lower(), status, resolved_retry_after)
        return True
    except Exception:  # noqa: BLE001 - notification must never mask provider error
        logger.warning("provider throttle notification failed", exc_info=True)
        return False


class FailureStage(str, Enum):
    PLANNING = "planning"
    PREPARING = "preparing"
    READINESS = "readiness"
    RUNNING = "running"
    FINALIZING = "finalizing"
    SUBMITTING = "submitting"
    CLEANUP = "cleanup"


class SimulationFailure(BaseModel):
    stage: FailureStage
    code: str
    message: str
    retryable: bool = False
    provider: str | None = None
    external_ref: str | None = None
    details: dict[str, JsonValue] = Field(default_factory=dict)
