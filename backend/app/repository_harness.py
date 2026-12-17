from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any
from uuid import uuid4

from .db import Database, utcnow
from .lifecycle import (
    InvalidTransition,
    TERMINAL_TOOL_CALL_STATES,
    tool_call_entity_id,
    validate_transition,
)

MAX_TRACE_JSON_CHARS = 400_000


def _json_load(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return default


def _cap_text(text: str | None, limit: int = MAX_TRACE_JSON_CHARS) -> str:
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[trace truncated by Iris]"


def _dump_trace(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= MAX_TRACE_JSON_CHARS:
        return text
    return json.dumps(
        {
            "truncated": True,
            "preview": text[:MAX_TRACE_JSON_CHARS],
        },
        ensure_ascii=False,
    )


def _tool_call(row: Any | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["arguments"] = _json_load(data.pop("arguments_json", None), {})
    data["metadata"] = _json_load(data.pop("metadata_json", None), {})
    return data


def _model_call(row: Any | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["request"] = _json_load(data.pop("request_json", None), {})
    data["tool_calls"] = _json_load(data.pop("tool_calls_json", None), [])
    data["usage"] = _json_load(data.pop("usage_json", None), {})
    return data


class HarnessRepository:
    """Persistence for Coding Harness V2 checkpoints, tool calls and traces."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------
    # State transitions
    # ------------------------------------------------------------------
    @staticmethod
    def insert_transition(
        conn: sqlite3.Connection,
        entity_type: str,
        entity_id: str,
        from_state: str | None,
        to_state: str,
        reason: str = "",
    ) -> None:
        conn.execute(
            """
            INSERT INTO state_transitions
                (entity_type, entity_id, from_state, to_state, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (entity_type, entity_id, from_state, to_state, reason, utcnow()),
        )

    def record_transition(
        self,
        entity_type: str,
        entity_id: str,
        from_state: str | None,
        to_state: str,
        reason: str = "",
    ) -> None:
        validate_transition(entity_type, from_state, to_state)
        with self.db.transaction() as conn:
            self.insert_transition(
                conn, entity_type, entity_id, from_state, to_state, reason
            )

    def list_transitions(
        self, entity_type: str, entity_id: str
    ) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            """
            SELECT * FROM state_transitions
            WHERE entity_type = ? AND entity_id = ?
            ORDER BY id ASC
            """,
            (entity_type, entity_id),
        )
        return [dict(row) for row in rows]

    def list_transitions_for_turn(self, turn_id: str) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            """
            SELECT * FROM state_transitions
            WHERE (entity_type = 'turn' AND entity_id = ?)
               OR (entity_type = 'tool_call' AND entity_id LIKE ?)
               OR (
                    entity_type = 'approval'
                    AND entity_id IN (
                        SELECT id FROM turn_approvals WHERE turn_id = ?
                    )
               )
            ORDER BY id ASC
            """,
            (turn_id, f"{turn_id}:%", turn_id),
        )
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Turn checkpoints
    # ------------------------------------------------------------------
    def save_checkpoint(self, turn_id: str, state: dict[str, Any]) -> None:
        iteration = int(state.get("iterations") or 0)
        usage = state.get("usage") if isinstance(state.get("usage"), dict) else {}
        self.db.execute(
            """
            INSERT INTO turn_checkpoints (turn_id, iteration, state_json, usage_json, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(turn_id) DO UPDATE SET
                iteration = excluded.iteration,
                state_json = excluded.state_json,
                usage_json = excluded.usage_json,
                updated_at = excluded.updated_at
            """,
            (
                turn_id,
                iteration,
                _dump_trace(state),
                json.dumps(usage or {}, ensure_ascii=False),
                utcnow(),
            ),
        )

    def get_checkpoint(self, turn_id: str) -> dict[str, Any] | None:
        row = self.db.query_one(
            "SELECT * FROM turn_checkpoints WHERE turn_id = ?", (turn_id,)
        )
        if row is None:
            return None
        data = dict(row)
        raw_state = _json_load(data.pop("state_json", None), {})
        if isinstance(raw_state, dict) and raw_state.get("truncated"):
            # A checkpoint is required for safe resume; a truncated one is not.
            raw_state = {}
        return {
            "turn_id": data["turn_id"],
            "iteration": int(data.get("iteration") or 0),
            "state": raw_state,
            "usage": _json_load(data.pop("usage_json", None), {}),
            "updated_at": data.get("updated_at"),
        }

    def delete_checkpoint(self, turn_id: str) -> None:
        self.db.execute(
            "DELETE FROM turn_checkpoints WHERE turn_id = ?", (turn_id,)
        )

    # ------------------------------------------------------------------
    # Tool call records
    # ------------------------------------------------------------------
    @staticmethod
    def idempotency_key(
        turn_id: str, tool_call_id: str, name: str, arguments: dict[str, Any]
    ) -> str:
        canonical = json.dumps(
            {
                "turn_id": turn_id,
                "tool_call_id": tool_call_id,
                "name": name,
                "arguments": arguments,
            },
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def register_tool_calls(
        self,
        turn_id: str,
        calls: list[dict[str, Any]],
        *,
        max_attempts: int,
    ) -> None:
        now = utcnow()
        with self.db.transaction() as conn:
            for index, call in enumerate(calls):
                tool_call_id = str(call.get("id") or f"call_{index}")
                arguments = (
                    call.get("arguments")
                    if isinstance(call.get("arguments"), dict)
                    else {}
                )
                key = self.idempotency_key(
                    turn_id,
                    tool_call_id,
                    str(call.get("name") or ""),
                    arguments,
                )
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO turn_tool_calls
                        (turn_id, tool_call_id, seq, name, arguments_json,
                         idempotency_key, status, attempt, max_attempts,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                    """,
                    (
                        turn_id,
                        tool_call_id,
                        index,
                        str(call.get("name") or ""),
                        json.dumps(arguments, ensure_ascii=False, default=str),
                        key,
                        max(1, int(max_attempts)),
                        now,
                        now,
                    ),
                )
                if cursor.rowcount:
                    self.insert_transition(
                        conn,
                        "tool_call",
                        tool_call_entity_id(turn_id, tool_call_id),
                        None,
                        "pending",
                        "tool_call_registered",
                    )

    def get_tool_call(
        self, turn_id: str, tool_call_id: str
    ) -> dict[str, Any] | None:
        return _tool_call(
            self.db.query_one(
                """
                SELECT * FROM turn_tool_calls
                WHERE turn_id = ? AND tool_call_id = ?
                """,
                (turn_id, tool_call_id),
            )
        )

    def list_tool_calls(self, turn_id: str) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            """
            SELECT * FROM turn_tool_calls
            WHERE turn_id = ?
            ORDER BY seq ASC, created_at ASC
            """,
            (turn_id,),
        )
        return [item for item in (_tool_call(row) for row in rows) if item]

    def transition_tool_call(
        self,
        turn_id: str,
        tool_call_id: str,
        to_status: str,
        *,
        attempt: int | None = None,
        approval_id: str | None = None,
        result_content: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        metadata: dict[str, Any] | None = None,
        set_started: bool = False,
        set_ended: bool = False,
        reason: str = "",
    ) -> dict[str, Any] | None:
        now = utcnow()
        entity_id = tool_call_entity_id(turn_id, tool_call_id)
        with self.db.transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM turn_tool_calls
                WHERE turn_id = ? AND tool_call_id = ?
                """,
                (turn_id, tool_call_id),
            ).fetchone()
            if row is None:
                return None
            current = row["status"]
            if current == to_status:
                return _tool_call(row)
            validate_transition("tool_call", current, to_status)
            assignments = [
                "status = ?",
                "error_code = ?",
                "error_message = ?",
                "updated_at = ?",
            ]
            params: list[Any] = [to_status, error_code, error_message, now]
            if attempt is not None:
                assignments.append("attempt = ?")
                params.append(int(attempt))
            if approval_id is not None:
                assignments.append("approval_id = ?")
                params.append(approval_id)
            if result_content is not None:
                assignments.append("result_content = ?")
                params.append(_cap_text(result_content))
            if metadata is not None:
                assignments.append("metadata_json = ?")
                params.append(_dump_trace(metadata))
            if set_started:
                assignments.append("started_at = COALESCE(started_at, ?)")
                params.append(now)
            if set_ended:
                assignments.append("ended_at = ?")
                params.append(now)
            params.extend([turn_id, tool_call_id])
            conn.execute(
                f"""
                UPDATE turn_tool_calls
                SET {', '.join(assignments)}
                WHERE turn_id = ? AND tool_call_id = ?
                """,
                tuple(params),
            )
            self.insert_transition(
                conn, "tool_call", entity_id, current, to_status, reason
            )
            updated = conn.execute(
                """
                SELECT * FROM turn_tool_calls
                WHERE turn_id = ? AND tool_call_id = ?
                """,
                (turn_id, tool_call_id),
            ).fetchone()
            return _tool_call(updated)

    def reconcile_tool_calls_for_turn(
        self, turn_id: str, *, resume: bool
    ) -> dict[str, int]:
        """Settle in-flight calls after a restart.

        ``running`` / ``retry_wait`` calls may have produced side effects: they
        become ``uncertain`` and are never replayed. With ``resume=False`` the
        remaining not-started calls are canceled with the interrupted turn;
        with ``resume=True`` they stay pending so the resumed turn can run them.
        """
        counts = {"uncertain": 0, "canceled": 0}
        for record in self.list_tool_calls(turn_id):
            status = record["status"]
            if status in {"running", "retry_wait"}:
                message = (
                    "Tool call was in flight when Iris stopped; its outcome is "
                    "unknown and it was not replayed."
                )
                content = json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "tool_outcome_uncertain",
                            "message": message,
                        },
                    },
                    ensure_ascii=False,
                )
                existing = record.get("result_content") or ""
                self.transition_tool_call(
                    turn_id,
                    record["tool_call_id"],
                    "uncertain",
                    result_content=existing or content,
                    error_code="tool_outcome_uncertain",
                    error_message=message,
                    set_ended=True,
                    reason="service_restart",
                )
                counts["uncertain"] += 1
            elif not resume and status in {"pending", "awaiting_approval"}:
                message = (
                    "Tool call was canceled because the turn was interrupted."
                )
                content = json.dumps(
                    {
                        "ok": False,
                        "error": {"code": "canceled", "message": message},
                    },
                    ensure_ascii=False,
                )
                self.transition_tool_call(
                    turn_id,
                    record["tool_call_id"],
                    "canceled",
                    result_content=content,
                    error_code="canceled",
                    error_message=message,
                    set_ended=True,
                    reason="service_restart",
                )
                counts["canceled"] += 1
        return counts

    # ------------------------------------------------------------------
    # Model call traces
    # ------------------------------------------------------------------
    def create_model_call(
        self,
        *,
        turn_id: str,
        iteration: int,
        attempt: int,
        provider: str,
        model: str,
        request: dict[str, Any],
    ) -> str:
        call_id = str(uuid4())
        self.db.execute(
            """
            INSERT INTO turn_model_calls
                (id, turn_id, iteration, attempt, provider, model, request_json,
                 status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?)
            """,
            (
                call_id,
                turn_id,
                int(iteration),
                int(attempt),
                provider or "",
                model or "",
                _dump_trace(request),
                utcnow(),
            ),
        )
        return call_id

    def finish_model_call(
        self,
        call_id: str,
        *,
        status: str,
        response_text: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        usage: dict[str, Any] | None = None,
        error_type: str | None = None,
        error_class: str | None = None,
        error_message: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        self.db.execute(
            """
            UPDATE turn_model_calls
            SET status = ?, response_text = ?, tool_calls_json = ?,
                usage_json = ?, error_type = ?, error_class = ?,
                error_message = ?, duration_ms = ?, completed_at = ?
            WHERE id = ?
            """,
            (
                status,
                _cap_text(response_text),
                _dump_trace(tool_calls or []),
                json.dumps(usage or {}, ensure_ascii=False),
                error_type,
                error_class,
                _cap_text(error_message, 4000) if error_message else error_message,
                duration_ms,
                utcnow(),
                call_id,
            ),
        )

    def list_model_calls(self, turn_id: str) -> list[dict[str, Any]]:
        rows = self.db.query_all(
            """
            SELECT * FROM turn_model_calls
            WHERE turn_id = ?
            ORDER BY created_at ASC, rowid ASC
            """,
            (turn_id,),
        )
        return [item for item in (_model_call(row) for row in rows) if item]

    def list_pending_tool_calls(self, turn_id: str) -> list[dict[str, Any]]:
        return [
            item
            for item in self.list_tool_calls(turn_id)
            if item["status"] not in TERMINAL_TOOL_CALL_STATES
        ]


__all__ = ["HarnessRepository", "InvalidTransition"]
