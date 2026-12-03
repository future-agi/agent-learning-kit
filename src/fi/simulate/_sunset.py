"""The old Simulate API's removal date, and the warnings that name it.

The date lives here once so every warning (and any later change to it) agrees.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import warnings

LEGACY_SIMULATE_SUNSET = "1 February 2027"

CLOUD_TEST_RUNNER = (
    "TestRunner cloud mode (run_id / run_test_name) uses the old Simulate API, "
    f"which will be removed no earlier than {LEGACY_SIMULATE_SUNSET}. "
    "Use Environments instead; local text and LiveKit modes are not affected."
)

STUDIO_SCENARIO_GENERATION = (
    "Platform scenario generation in ALK studio uses the old Simulate API, "
    f"which will be removed no earlier than {LEGACY_SIMULATE_SUNSET}. "
    "Use Environments scenarios instead."
)

STUDIO_SCENARIO_PULL = (
    "Pulling platform scenarios in ALK studio uses the old Simulate API, "
    f"which will be removed no earlier than {LEGACY_SIMULATE_SUNSET}. "
    "Use Environments scenarios instead; pulling personas is not affected."
)


_ALREADY_WARNED: ContextVar[bool] = ContextVar("fi_simulate_legacy_warned", default=False)


def warn_legacy_simulate(message: str, *, stacklevel: int = 3) -> None:
    """Warn that a call uses the old Simulate API.

    FutureWarning is shown by default (DeprecationWarning is hidden outside ``__main__``), and
    Python's default filter shows it once per calling line, so a loop does not repeat it.
    ``stacklevel=3`` points at the caller of the function that warns. Inside
    ``legacy_simulate_warned()`` it says nothing, because the outer call already warned.
    """
    if _ALREADY_WARNED.get():
        return
    warnings.warn(message, FutureWarning, stacklevel=stacklevel)


@contextmanager
def legacy_simulate_warned() -> Iterator[None]:
    """Run nested legacy calls without warning again (the outer public call already did)."""
    token = _ALREADY_WARNED.set(True)
    try:
        yield
    finally:
        _ALREADY_WARNED.reset(token)
