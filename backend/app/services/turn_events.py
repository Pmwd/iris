from __future__ import annotations

import json
import logging
import threading
from typing import Any

from ..repository_sessions import SessionRepository

logger = logging.getLogger("iris.events")


class TurnEventEmitter:
    """Thread-safe event sink shared by runner loops and approval callbacks."""

    def __init__(
        self,
        repo: SessionRepository,
        turn_id: str,
        max_payload_chars: int,
    ) -> None:
        self.repo = repo
        self.turn_id = turn_id
        self.max_payload_chars = max_payload_chars
        self._lock = threading.Lock()
        self._seq = 0
        # A resumed turn (for example after a restart) continues the existing
        # append-only event stream instead of colliding with prior seq numbers.
        try:
            self._seq = int(repo.max_turn_event_seq(turn_id))
        except Exception:
            self._seq = 0

    def emit(self, kind: str, payload: Any, truncated: bool = False) -> None:
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > self.max_payload_chars:
            payload = {"truncated": True, "preview": text[: self.max_payload_chars]}
            truncated = True
        with self._lock:
            self._seq += 1
            seq = self._seq
        try:
            self.repo.add_turn_event(self.turn_id, seq, kind, payload, truncated)
        except Exception:
            logger.exception(
                "event.write_failed turn_id=%s kind=%s", self.turn_id, kind
            )
