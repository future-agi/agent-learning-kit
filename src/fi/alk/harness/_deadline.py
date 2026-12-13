"""A deadline for Python 3.10, which has no ``asyncio.timeout``.

On 3.10 ``asyncio.wait_for`` returns the awaited result when its caller is cancelled in the same
turn of the loop as that result arrives, so a cancelled caller carries on as if it had not been
stopped. Callers use ``asyncio.timeout`` on Python 3.11+ and this helper only on 3.10.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import TypeVar

_T = TypeVar("_T")


async def within_py310(awaitable: Awaitable[_T], timeout: float) -> _T:
    """``awaitable``'s result, or ``asyncio.TimeoutError`` once ``timeout`` seconds have passed.

    ``awaitable`` runs as a child task. A cancel of the caller always propagates, even when the
    child has already finished: the child is cancelled (nothing happens if it is done), its own
    cleanup is waited for, and the caller's ``CancelledError`` is raised again. On the deadline the
    child is cancelled and waited for in the same way, then ``asyncio.TimeoutError`` is raised from
    the child's ``CancelledError``.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # Seen: the caller's cancel is what propagates.
        raise
    if task in done:
        return task.result()
    task.cancel()
    await asyncio.wait({task})
    try:
        task.result()
    except asyncio.CancelledError as exc:
        raise asyncio.TimeoutError() from exc
    raise asyncio.TimeoutError()
