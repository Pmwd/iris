from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger("iris.harness.persistence")


class NullHarnessStore:
    """No-op store used by direct runtime tests and unsaved turns."""

    enabled = False

    def latest_approval(
        self, turn_id: str, tool_call_id: str
    ) -> dict[str, Any] | None:
        return None

    def register_tool_calls(
        self, turn_id: str, calls: list[dict[str, Any]], *, max_attempts: int
    ) -> None:
        return None

    def get_tool_call(
        self, turn_id: str, tool_call_id: str
    ) -> dict[str, Any] | None:
        return None

    def transition_tool_call(
        self, turn_id: str, tool_call_id: str, to_status: str, **kwargs: Any
    ) -> dict[str, Any] | None:
        return None

    def create_model_call(self, **kwargs: Any) -> str | None:
        return None

    def finish_model_call(self, call_id: str | None, **kwargs: Any) -> None:
        return None

    def save_checkpoint(self, turn_id: str, state: dict[str, Any]) -> None:
        return None

    def get_checkpoint(self, turn_id: str) -> dict[str, Any] | None:
        return None

    def delete_checkpoint(self, turn_id: str) -> None:
        return None


class SqliteHarnessStore:
    """Thin persistence adapter over HarnessRepository + ApprovalRepository."""

    enabled = True

    def __init__(self, repo_harness: Any, repo_approvals: Any | None = None) -> None:
        self.repo_harness = repo_harness
        self.repo_approvals = repo_approvals

    def latest_approval(
        self, turn_id: str, tool_call_id: str
    ) -> dict[str, Any] | None:
        if self.repo_approvals is None:
            return None
        try:
            return self.repo_approvals.latest_for_tool(turn_id, tool_call_id)
        except Exception:
            logger.exception(
                "harness.approval_lookup_failed turn_id=%s tool_call_id=%s",
                turn_id,
                tool_call_id,
            )
            return None

    def register_tool_calls(
        self, turn_id: str, calls: list[dict[str, Any]], *, max_attempts: int
    ) -> None:
        self.repo_harness.register_tool_calls(
            turn_id, calls, max_attempts=max_attempts
        )

    def get_tool_call(
        self, turn_id: str, tool_call_id: str
    ) -> dict[str, Any] | None:
        return self.repo_harness.get_tool_call(turn_id, tool_call_id)

    def transition_tool_call(
        self, turn_id: str, tool_call_id: str, to_status: str, **kwargs: Any
    ) -> dict[str, Any] | None:
        return self.repo_harness.transition_tool_call(
            turn_id, tool_call_id, to_status, **kwargs
        )

    def create_model_call(self, **kwargs: Any) -> str | None:
        return self.repo_harness.create_model_call(**kwargs)

    def finish_model_call(self, call_id: str | None, **kwargs: Any) -> None:
        if call_id is None:
            return
        self.repo_harness.finish_model_call(call_id, **kwargs)

    def save_checkpoint(self, turn_id: str, state: dict[str, Any]) -> None:
        self.repo_harness.save_checkpoint(turn_id, state)

    def get_checkpoint(self, turn_id: str) -> dict[str, Any] | None:
        return self.repo_harness.get_checkpoint(turn_id)

    def delete_checkpoint(self, turn_id: str) -> None:
        self.repo_harness.delete_checkpoint(turn_id)


__all__ = ["NullHarnessStore", "SqliteHarnessStore"]
