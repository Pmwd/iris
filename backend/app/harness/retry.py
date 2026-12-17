from __future__ import annotations

import asyncio

from .abort import AbortSignal, TurnAborted


def compute_backoff(base_seconds: float, attempt: int, max_seconds: float) -> float:
    """Exponential backoff for retry ``attempt`` (1-based): base * 2**(attempt-1)."""
    base = max(0.0, float(base_seconds))
    ceiling = max(base, float(max_seconds))
    if base == 0:
        return 0.0
    exponent = max(0, int(attempt) - 1)
    return min(ceiling, base * (2**exponent))


async def wait_with_abort(signal: AbortSignal, seconds: float) -> None:
    """Sleep, but wake immediately and raise ``TurnAborted`` if canceled."""
    signal.raise_if_aborted()
    if seconds <= 0:
        await asyncio.sleep(0)
        signal.raise_if_aborted()
        return
    abort_task = asyncio.create_task(signal.wait())
    sleep_task = asyncio.create_task(asyncio.sleep(seconds))
    try:
        done, pending = await asyncio.wait(
            {abort_task, sleep_task}, return_when=asyncio.FIRST_COMPLETED
        )
        if abort_task in done:
            raise TurnAborted(signal.reason or "canceled")
    finally:
        for task in (abort_task, sleep_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(abort_task, sleep_task, return_exceptions=True)
