from __future__ import annotations

import asyncio
from typing import Callable


class TurnAborted(Exception):
    """Raised inside the agent loop when the turn is aborted/canceled."""

    def __init__(self, reason: str = "canceled") -> None:
        super().__init__(reason)
        self.reason = reason


class AbortSignal:
    """A small asyncio-native abort signal passed to providers and tools.

    The signal is loop-affine: create it inside the turn's event loop and
    trigger it from that loop (use ``loop.call_soon_threadsafe(signal.abort)``
    from other threads).
    """

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._reason: str | None = None
        self._callbacks: list[Callable[[str], None]] = []

    @property
    def aborted(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str | None:
        return self._reason

    def abort(self, reason: str = "canceled") -> None:
        if self._event.is_set():
            return
        self._reason = reason
        self._event.set()
        for callback in list(self._callbacks):
            try:
                callback(reason)
            except Exception:
                pass

    def add_callback(self, callback: Callable[[str], None]) -> None:
        if self._event.is_set():
            try:
                callback(self._reason or "canceled")
            except Exception:
                pass
            return
        self._callbacks.append(callback)

    def raise_if_aborted(self) -> None:
        if self._event.is_set():
            raise TurnAborted(self._reason or "canceled")

    async def wait(self) -> str:
        await self._event.wait()
        return self._reason or "canceled"
