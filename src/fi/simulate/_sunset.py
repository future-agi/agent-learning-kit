"""The old Simulate API's removal date, and the warnings that name it.

The date lives here once so every warning (and any later change to it) agrees.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
import sys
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


_KIT_MODULES = ("fi.simulate", "fi.alk", "asyncio")


def _outside_the_kit(module: str) -> bool:
    return not any(module == name or module.startswith(name + ".") for name in _KIT_MODULES)


def _user_stacklevel() -> int:
    """The stacklevel of the first frame outside the kit and asyncio, seen from warn_legacy_simulate.

    A cloud run is a coroutine: its caller frames are the kit's runner and asyncio's event loop, so a
    fixed stacklevel would name those instead of the user's line.
    """
    frame = sys._getframe(1)  # warn_legacy_simulate
    level = 1
    while frame is not None:
        if _outside_the_kit(str(frame.f_globals.get("__name__", ""))):
            return level
        frame = frame.f_back
        level += 1
    return 2


def warn_legacy_simulate(message: str) -> None:
    """Warn that a call uses the old Simulate API, naming the user's line that led to it.

    FutureWarning is shown by default (DeprecationWarning is hidden outside ``__main__``), and
    Python's default filter shows it once per calling line, so a loop does not repeat it. Inside
    ``legacy_simulate_warned()`` it says nothing, because the outer call already warned.
    """
    if _ALREADY_WARNED.get():
        return
    warnings.warn(message, FutureWarning, stacklevel=_user_stacklevel())


@contextmanager
def legacy_simulate_warned() -> Iterator[None]:
    """Run nested legacy calls without warning again (the outer public call already did)."""
    token = _ALREADY_WARNED.set(True)
    try:
        yield
    finally:
        _ALREADY_WARNED.reset(token)
