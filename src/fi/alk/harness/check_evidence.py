"""Classify a hosted check's access to incomplete tool evidence."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from .world.handler_child import TRUNCATED_EVIDENCE, guarded_calls
from .world.runtime import Call
from .world_door import EvidenceUnavailable


@contextmanager
def check_calls(calls: Sequence[Call]) -> Iterator[Sequence[Call]]:
    if not any(getattr(call, "truncated", False) for call in calls):
        yield calls
        return
    reads: set[str] = set()
    try:
        yield tuple(guarded_calls(calls, reads))
    except Exception:
        if not reads:
            raise
    # A check may catch Exception and return False. It still read missing evidence.
    if reads:
        raise EvidenceUnavailable(TRUNCATED_EVIDENCE)
