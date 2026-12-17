from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from .provider import ChatMessage, ToolCall

TOOL_OUTPUT_TRUNCATION_MARKER = "\n...[tool output truncated by Iris]"
CONTEXT_TRIMMED_TOOL_RESULT = json.dumps(
    {
        "ok": False,
        "error": {
            "code": "context_trimmed",
            "message": "Earlier tool result was omitted to stay within the context limit.",
        },
    },
    ensure_ascii=False,
)
COMPACTED_HISTORY_HEADER = "[Compacted earlier conversation]"


class ContextLimitError(Exception):
    """The conversation cannot fit inside the configured context budget."""

    def __init__(self, used: int, max_chars: int) -> None:
        super().__init__(
            f"Context limit exceeded: {used} characters used, limit is {max_chars}."
        )
        self.used = used
        self.max_chars = max_chars


@dataclass
class CompactionReport:
    compacted: bool = False
    reason: str = ""
    before_chars: int = 0
    after_chars: int = 0
    compacted_tool_results: int = 0
    summarized_history_units: int = 0

    def to_payload(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "before_chars": self.before_chars,
            "after_chars": self.after_chars,
            "compacted_tool_results": self.compacted_tool_results,
            "summarized_history_units": self.summarized_history_units,
        }


def truncate_tool_content(content: str, limit: int) -> str:
    limit = max(1, int(limit))
    if len(content) <= limit:
        return content
    marker = TOOL_OUTPUT_TRUNCATION_MARKER
    if limit <= len(marker):
        return content[:limit]
    return content[: limit - len(marker)] + marker


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _collapse(text: str) -> str:
    return " ".join((text or "").split())


def compact_tool_content(
    name: str, content: str, *, max_chars: int = 500
) -> str:
    """Replace a large tool result with a compact digest that keeps key facts.

    Digests preserve structured fields such as file paths, versions, exit codes,
    error codes, and a short head/tail preview so later model iterations retain
    the important evidence without carrying the full output.
    """
    max_chars = max(80, int(max_chars))
    if len(content) <= max_chars:
        return content
    payload: dict[str, Any] = {
        "compacted": True,
        "tool": name or "tool",
        "original_chars": len(content),
    }
    preview_source = content
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        if isinstance(parsed.get("error"), dict):
            payload["error"] = parsed["error"]
        elif isinstance(parsed.get("error"), str):
            payload["error"] = parsed["error"]
        for key in (
            "ok",
            "file_path",
            "version",
            "created",
            "replacements",
            "bytes",
            "exit_code",
            "timed_out",
            "truncated",
            "offset",
            "end",
            "total_chars",
            "next_offset",
        ):
            if key in parsed:
                payload[key] = parsed[key]
        text = parsed.get("content")
        if not isinstance(text, str):
            text = parsed.get("output")
        if isinstance(text, str):
            preview_source = text
    # Keep a head and tail preview; the tail often contains the actual error.
    preview_chars = max(40, max_chars - 260)
    if len(preview_source) <= preview_chars:
        payload["preview"] = preview_source
    else:
        head = max(20, preview_chars // 2)
        tail = max(20, preview_chars - head)
        payload["preview"] = preview_source[:head]
        payload["preview_tail"] = preview_source[-tail:]
    rendered = json.dumps(payload, ensure_ascii=False)
    if len(rendered) > max_chars:
        # Error bodies can be arbitrarily large; keep the digest bounded.
        rendered = json.dumps(
            {
                "compacted": True,
                "tool": payload.get("tool", "tool"),
                "original_chars": payload.get("original_chars", len(content)),
                "error": payload.get("error"),
                "preview": preview_source[: max(40, max_chars - 180)],
            },
            ensure_ascii=False,
        )
    if len(rendered) > max_chars:
        rendered = _clip(rendered, max_chars)
    return rendered


def _summarize_message(message: ChatMessage, limit: int = 240) -> str:
    content = _collapse(message.content)
    if message.role == "assistant" and message.tool_calls:
        tools = ", ".join(call.name for call in message.tool_calls)
        content = (content + " " if content else "") + f"[tools: {tools}]"
    if not content:
        return ""
    return f"{message.role}: {_clip(content, limit)}"


def summarize_history_unit(unit: list[ChatMessage], limit: int = 260) -> str:
    parts = [
        part
        for part in (_summarize_message(message, limit) for message in unit)
        if part
    ]
    return _clip(" | ".join(parts), limit)


def build_system_prompt(
    role_instruction: str | None,
    *,
    workspace: Any,
    profile: str,
    tool_names: Iterable[str],
) -> str:
    base = (role_instruction or "You are a helpful software engineering assistant.").strip()
    names = list(tool_names)
    lines = [
        base,
        "",
        "## Iris Coding Harness",
        f"Workspace root: {workspace}",
        f"Permission profile: {profile}",
        f"Available tools: {', '.join(names) if names else 'none'}",
        "",
        "Rules:",
        "- All file paths are relative to the workspace root; never access paths outside it.",
        "- Read an existing file before overwriting or editing it. `edit` requires `old_string` to match exactly once.",
        "- Prefer `edit` for targeted changes and `write` for new files or full rewrites.",
        "- Use `bash` only when needed. Commands that require approval may be denied; clearly destructive commands are always blocked.",
        "- Do not invent tool results. When finished, reply with a concise summary of what you did and any remaining issues.",
    ]
    return "\n".join(lines)


def group_history_units(messages: list[ChatMessage]) -> list[list[ChatMessage]]:
    """Group history into atomic units so trimming never separates a pair."""
    units: list[list[ChatMessage]] = []
    current: list[ChatMessage] = []
    for message in messages:
        if message.role == "user":
            if current:
                units.append(current)
            current = [message]
        elif message.role == "assistant" and current and all(
            item.role == "user" for item in current
        ):
            current.append(message)
            units.append(current)
            current = []
        else:
            if current:
                units.append(current)
            units.append([message])
            current = []
    if current:
        units.append(current)
    return units


def load_history_messages(
    repo_sessions: Any,
    session_id: str,
    current_turn_id: str,
    *,
    limit: int = 2000,
) -> list[ChatMessage]:
    """Load prior successful user/assistant messages for resume mode."""
    turns = repo_sessions.list_turns(session_id, limit=limit)
    succeeded = {
        turn["id"] for turn in turns if turn.get("status") == "succeeded"
    }
    messages = repo_sessions.list_messages(session_id, limit=limit)
    history: list[ChatMessage] = []
    for message in messages:
        turn_id = message.get("turn_id")
        if turn_id == current_turn_id:
            continue
        if turn_id and turn_id not in succeeded:
            continue
        role = message.get("role")
        kind = message.get("kind")
        content = message.get("content") or ""
        if not content:
            continue
        if role == "user" and kind == "text":
            history.append(ChatMessage(role="user", content=content))
        elif role == "assistant" and kind == "result":
            history.append(ChatMessage(role="assistant", content=content))
    return history


# ----------------------------------------------------------------------
# Serialization (used by task checkpoints)
# ----------------------------------------------------------------------
def serialize_tool_call(call: Any) -> dict[str, Any]:
    if isinstance(call, dict):
        return {
            "id": str(call.get("id") or ""),
            "name": str(call.get("name") or ""),
            "arguments": (
                call.get("arguments")
                if isinstance(call.get("arguments"), dict)
                else {}
            ),
            "raw_arguments": str(call.get("raw_arguments") or ""),
            "parse_error": call.get("parse_error"),
        }
    arguments = getattr(call, "arguments", None)
    return {
        "id": str(getattr(call, "id", "") or ""),
        "name": str(getattr(call, "name", "") or ""),
        "arguments": arguments if isinstance(arguments, dict) else {},
        "raw_arguments": str(getattr(call, "raw_arguments", "") or ""),
        "parse_error": getattr(call, "parse_error", None),
    }


def deserialize_tool_call(data: Any) -> ToolCall:
    if isinstance(data, ToolCall):
        return data
    item = data if isinstance(data, dict) else {}
    arguments = item.get("arguments")
    return ToolCall(
        id=str(item.get("id") or ""),
        name=str(item.get("name") or ""),
        arguments=arguments if isinstance(arguments, dict) else {},
        raw_arguments=str(item.get("raw_arguments") or ""),
        parse_error=item.get("parse_error"),
    )


def serialize_message(message: ChatMessage) -> dict[str, Any]:
    return {
        "role": message.role,
        "content": message.content,
        "tool_calls": [serialize_tool_call(call) for call in message.tool_calls],
        "tool_call_id": message.tool_call_id,
        "name": message.name,
    }


def deserialize_message(data: Any) -> ChatMessage:
    if isinstance(data, ChatMessage):
        return data
    item = data if isinstance(data, dict) else {}
    calls = item.get("tool_calls") or []
    return ChatMessage(
        role=str(item.get("role") or "user"),
        content=str(item.get("content") or ""),
        tool_calls=[
            deserialize_tool_call(call)
            for call in calls
            if isinstance(call, (dict, ToolCall))
        ],
        tool_call_id=item.get("tool_call_id"),
        name=item.get("name"),
    )


class TurnContext:
    """Owns the provider-neutral message list for one agent turn.

    Context length is managed in tiers:

    1. Proactive compaction (``compact``): older tool outputs are replaced by
       bounded structured digests, and the oldest history units are rolled into
       a persisted summary message that keeps user/assistant key snippets.
    2. Emergency fitting (``_fit_or_raise``): if a hard append crosses the
       budget, oldest history units are dropped and older tool results collapse
       to a compact placeholder; only if system+prompt still cannot fit does it
       raise ``ContextLimitError``.

    Tool-call/result pairing is never broken in either tier.
    """

    def __init__(
        self,
        *,
        max_chars: int,
        system_prompt: str,
        user_prompt: str,
        history: list[ChatMessage] | None = None,
        compact_threshold_ratio: float = 0.75,
    ) -> None:
        self.max_chars = max(1, int(max_chars))
        self.compact_threshold_ratio = min(
            1.0, max(0.1, float(compact_threshold_ratio))
        )
        self.system_message = ChatMessage(role="system", content=system_prompt)
        self.user_message = ChatMessage(role="user", content=user_prompt)
        self.history_units: list[list[ChatMessage]] = group_history_units(
            list(history or [])
        )
        self.current: list[ChatMessage] = [self.user_message]
        self.compaction_notes: list[str] = []
        self.on_compaction: Callable[[CompactionReport], None] | None = None
        self._fit_or_raise(allow_trim_current=False)

    @property
    def history(self) -> list[ChatMessage]:
        messages: list[ChatMessage] = []
        summary = self._history_summary_message()
        if summary is not None:
            messages.append(summary)
        for unit in self.history_units:
            messages.extend(unit)
        return messages

    def _history_summary_message(self) -> ChatMessage | None:
        if not self.compaction_notes:
            return None
        content = COMPACTED_HISTORY_HEADER + "\n" + "\n".join(
            f"- {note}" for note in self.compaction_notes
        )
        return ChatMessage(role="user", content=content)

    def messages(self) -> list[ChatMessage]:
        return [self.system_message, *self.history, *self.current]

    def used_chars(self) -> int:
        return sum(message.char_size() for message in self.messages())

    def _threshold_chars(self) -> int:
        return max(1, int(self.max_chars * self.compact_threshold_ratio))

    def _notify_compaction(self, report: CompactionReport) -> None:
        if not report.compacted:
            return
        if self.on_compaction is not None:
            try:
                self.on_compaction(report)
            except Exception:
                pass

    def _trim_history(self) -> int:
        popped = 0
        while self.history_units and self.used_chars() > self.max_chars:
            self.history_units.pop(0)
            popped += 1
        return popped

    def _fit_or_raise(self, *, allow_trim_current: bool = True) -> None:
        self._trim_history()
        if allow_trim_current:
            for message in self.current:
                if self.used_chars() <= self.max_chars:
                    break
                if (
                    message.role == "tool"
                    and len(message.content) > len(CONTEXT_TRIMMED_TOOL_RESULT)
                ):
                    message.content = CONTEXT_TRIMMED_TOOL_RESULT
        used = self.used_chars()
        if used > self.max_chars:
            raise ContextLimitError(used, self.max_chars)

    # ------------------------------------------------------------------
    # Proactive compaction
    # ------------------------------------------------------------------
    def _cap_summary_notes(self, target_chars: int) -> None:
        cap = max(160, min(1200, target_chars // 3))
        while len(self.compaction_notes) > 1:
            summary = self._history_summary_message()
            if summary is None or summary.char_size() <= cap:
                break
            self.compaction_notes.pop(0)
        # A single oversized note is clipped rather than dropping all context.
        if self.compaction_notes:
            single = len(COMPACTED_HISTORY_HEADER) + 8 + len(self.compaction_notes[-1])
            if single > cap:
                keep = max(40, cap - len(COMPACTED_HISTORY_HEADER) - 8)
                self.compaction_notes[-1] = _clip(self.compaction_notes[-1], keep)

    def compact(
        self,
        *,
        force: bool = False,
        reason: str = "auto",
        target_ratio: float | None = None,
    ) -> CompactionReport:
        ratio = (
            self.compact_threshold_ratio
            if target_ratio is None
            else min(1.0, max(0.1, float(target_ratio)))
        )
        target = max(1, int(self.max_chars * ratio))
        before = self.used_chars()
        report = CompactionReport(
            reason=reason, before_chars=before, after_chars=before
        )
        if not force and before <= target:
            return report

        # 1) Compact older tool outputs in the current turn, oldest first.
        for message in self.current:
            if self.used_chars() <= target:
                break
            if message.role != "tool" or len(message.content) <= 200:
                continue
            digest = compact_tool_content(message.name or "tool", message.content)
            if len(digest) + 20 < len(message.content):
                message.content = digest
                report.compacted_tool_results += 1

        # 2) Roll the oldest history units into a persisted summary message.
        while self.history_units and self.used_chars() > target:
            unit = self.history_units.pop(0)
            note = summarize_history_unit(unit)
            if note:
                self.compaction_notes.append(note)
                self._cap_summary_notes(target)
                report.summarized_history_units += 1

        # 3) Still over target: collapse remaining tool outputs oldest-first.
        if self.used_chars() > target:
            for message in self.current:
                if self.used_chars() <= target:
                    break
                if (
                    message.role == "tool"
                    and len(message.content) > len(CONTEXT_TRIMMED_TOOL_RESULT)
                ):
                    message.content = CONTEXT_TRIMMED_TOOL_RESULT
                    report.compacted_tool_results += 1

        # Hard limit fallback keeps the turn alive when possible.
        if self.used_chars() > self.max_chars:
            self._trim_history()
            if self.used_chars() > self.max_chars:
                self._fit_or_raise()
        report.after_chars = self.used_chars()
        report.compacted = (
            report.after_chars < report.before_chars
            or report.compacted_tool_results > 0
            or report.summarized_history_units > 0
        )
        self._notify_compaction(report)
        return report

    def maybe_compact(self, *, reason: str = "auto") -> CompactionReport:
        before = self.used_chars()
        if before <= self._threshold_chars() or before > self.max_chars:
            return CompactionReport(
                reason=reason, before_chars=before, after_chars=before
            )
        return self.compact(reason=reason)

    # ------------------------------------------------------------------
    # Mutation
    # ------------------------------------------------------------------
    def append_assistant(self, content: str, tool_calls: list[Any]) -> None:
        self.current.append(
            ChatMessage(
                role="assistant",
                content=content,
                tool_calls=list(tool_calls),
            )
        )
        if self.used_chars() <= self.max_chars:
            self.maybe_compact(reason="append")
        self._fit_or_raise()

    def append_tool_result(
        self,
        *,
        tool_call_id: str,
        name: str,
        content: str,
        max_output_chars: int,
    ) -> str:
        truncated = truncate_tool_content(content or "", max_output_chars)
        self.current.append(
            ChatMessage(
                role="tool",
                content=truncated,
                tool_call_id=tool_call_id,
                name=name,
            )
        )
        if self.used_chars() <= self.max_chars:
            self.maybe_compact(reason="append")
        self._fit_or_raise()
        return truncated

    def has_tool_result(self, tool_call_id: str) -> bool:
        return any(
            message.role == "tool" and message.tool_call_id == tool_call_id
            for message in self.current
        )

    # ------------------------------------------------------------------
    # Checkpoint serialization
    # ------------------------------------------------------------------
    def to_state(self) -> dict[str, Any]:
        return {
            "max_chars": self.max_chars,
            "compact_threshold_ratio": self.compact_threshold_ratio,
            "system_prompt": self.system_message.content,
            "user_prompt": self.user_message.content,
            "history_units": [
                [serialize_message(message) for message in unit]
                for unit in self.history_units
            ],
            "current": [serialize_message(message) for message in self.current],
            "compaction_notes": list(self.compaction_notes),
        }

    @classmethod
    def from_state(cls, state: dict[str, Any]) -> "TurnContext":
        ctx = cls.__new__(cls)
        ctx.max_chars = max(1, int(state.get("max_chars") or 60000))
        ctx.compact_threshold_ratio = min(
            1.0,
            max(0.1, float(state.get("compact_threshold_ratio") or 0.75)),
        )
        ctx.system_message = ChatMessage(
            role="system", content=str(state.get("system_prompt") or "")
        )
        ctx.user_message = ChatMessage(
            role="user", content=str(state.get("user_prompt") or "")
        )
        ctx.history_units = [
            [
                deserialize_message(message)
                for message in unit
                if isinstance(message, dict)
            ]
            for unit in (state.get("history_units") or [])
            if isinstance(unit, list)
        ]
        ctx.history_units = [unit for unit in ctx.history_units if unit]
        ctx.current = [
            deserialize_message(message)
            for message in (state.get("current") or [])
            if isinstance(message, dict)
        ] or [ctx.user_message]
        ctx.compaction_notes = [
            str(note) for note in (state.get("compaction_notes") or [])
        ]
        ctx.on_compaction = None
        ctx._fit_or_raise(allow_trim_current=False)
        return ctx
