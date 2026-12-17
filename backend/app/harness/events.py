from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

TEXT_DELTA = "text_delta"
TOOL_START = "tool_start"
TOOL_UPDATE = "tool_update"
TOOL_END = "tool_end"
TOOL_ERROR = "tool_error"
TOOL_RETRY = "tool_retry"
MODEL_RETRY = "model_retry"
CONTEXT_COMPACTED = "context_compacted"
TURN_END = "turn_end"

AGENT_EVENT_TYPES = (
    TEXT_DELTA,
    TOOL_START,
    TOOL_UPDATE,
    TOOL_END,
    TOOL_ERROR,
    TOOL_RETRY,
    MODEL_RETRY,
    CONTEXT_COMPACTED,
    TURN_END,
)


@dataclass(frozen=True)
class AgentEvent:
    """Unified incremental event emitted by the Coding Harness.

    Every event carries ``turn_id``; tool-scoped events also carry
    ``tool_call_id`` (and the tool name) so the UI and audit log can correlate
    deltas, updates, and results.
    """

    type: str
    turn_id: str
    tool_call_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {"turn_id": self.turn_id}
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        data.update(self.payload)
        return data
