from __future__ import annotations

import json
from typing import Any, Iterable

from .provider import ChatMessage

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


class ContextLimitError(Exception):
    """The conversation cannot fit inside the configured context budget."""

    def __init__(self, used: int, max_chars: int) -> None:
        super().__init__(
            f"Context limit exceeded: {used} characters used, limit is {max_chars}."
        )
        self.used = used
        self.max_chars = max_chars


def truncate_tool_content(content: str, limit: int) -> str:
    limit = max(1, int(limit))
    if len(content) <= limit:
        return content
    marker = TOOL_OUTPUT_TRUNCATION_MARKER
    if limit <= len(marker):
        return content[:limit]
    return content[: limit - len(marker)] + marker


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


class TurnContext:
    """Owns the provider-neutral message list for one agent turn.

    The system prompt and current user prompt are always preserved. Older
    history units are dropped oldest-first when the budget is tight, and older
    tool results from the current turn are replaced with a compact placeholder
    without breaking assistant-tool call pairing.
    """

    def __init__(
        self,
        *,
        max_chars: int,
        system_prompt: str,
        user_prompt: str,
        history: list[ChatMessage] | None = None,
    ) -> None:
        self.max_chars = max(1, int(max_chars))
        self.system_message = ChatMessage(role="system", content=system_prompt)
        self.user_message = ChatMessage(role="user", content=user_prompt)
        self.history_units: list[list[ChatMessage]] = group_history_units(
            list(history or [])
        )
        self.current: list[ChatMessage] = [self.user_message]
        self._fit_or_raise(allow_trim_current=False)

    @property
    def history(self) -> list[ChatMessage]:
        return [message for unit in self.history_units for message in unit]

    def messages(self) -> list[ChatMessage]:
        return [self.system_message, *self.history, *self.current]

    def used_chars(self) -> int:
        return sum(message.char_size() for message in self.messages())

    def _fit_or_raise(self, *, allow_trim_current: bool = True) -> None:
        while self.history_units and self.used_chars() > self.max_chars:
            self.history_units.pop(0)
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

    def append_assistant(self, content: str, tool_calls: list[Any]) -> None:
        self.current.append(
            ChatMessage(
                role="assistant",
                content=content,
                tool_calls=list(tool_calls),
            )
        )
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
        self._fit_or_raise()
        return truncated
