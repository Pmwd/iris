from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..config import Settings
from .abort import AbortSignal, TurnAborted
from .context import ContextLimitError, TurnContext
from .events import (
    TEXT_DELTA,
    TOOL_END,
    TOOL_ERROR,
    TOOL_START,
    TOOL_UPDATE,
    AgentEvent,
)
from .permissions import PermissionPolicy
from .provider import (
    ModelProvider,
    ProviderAborted,
    ProviderError,
    ToolCall,
)
from .tools.base import (
    CANCELED,
    SUCCEEDED,
    Tool,
    ToolContext,
    ToolError,
    ToolInvocation,
    ToolResult,
    error_content,
    validate_tool_arguments,
)

logger = logging.getLogger("iris.harness")


@dataclass
class RuntimeOutcome:
    status: str  # succeeded | failed | canceled
    result_text: str = ""
    error_type: str | None = None
    error_message: str | None = None
    usage: dict[str, Any] | None = None
    iterations: int = 0


class RuntimeFailure(Exception):
    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message


class AgentRuntime:
    """Provider-neutral coding agent loop.

    Responsibilities: call the model, stream normalized events, dispatch tool
    calls through the permission layer, feed results back, enforce iteration
    and context limits, and honor the turn's AbortSignal. Persistence and
    thread/process management live in ``CodingHarnessRunner``.
    """

    def __init__(
        self,
        *,
        provider: ModelProvider,
        tools: dict[str, Tool],
        policy: PermissionPolicy,
        settings: Settings | Any,
        context: TurnContext,
        emit_event: Callable[[AgentEvent], None],
        emit_raw: Callable[[str, Any], None] | None,
        approval_manager: Any | None,
        turn_id: str,
        session_id: str,
        workspace: Path,
        profile: str,
        abort_signal: AbortSignal,
    ) -> None:
        self.provider = provider
        self.tools = tools
        self.policy = policy
        self.context = context
        self.emit_event = emit_event
        self.emit_raw = emit_raw or (lambda _kind, _payload: None)
        self.approval_manager = approval_manager
        self.turn_id = turn_id
        self.session_id = session_id
        self.workspace = Path(workspace)
        self.profile = profile
        self.abort_signal = abort_signal
        self.max_iterations = max(
            1, int(getattr(settings, "harness_max_iterations", 12))
        )
        self.tool_output_max_chars = max(
            1, int(getattr(settings, "harness_tool_output_max_chars", 16000))
        )
        self.tool_context = ToolContext(
            workspace=self.workspace,
            turn_id=turn_id,
            session_id=session_id,
            profile=profile,
        )
        self._text_buffer: list[str] = []
        self._last_text_emit = time.monotonic()

    # ------------------------------------------------------------------
    # Events / text coalescing
    # ------------------------------------------------------------------
    def _emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        tool_call_id: str | None = None,
    ) -> None:
        event = AgentEvent(
            type=event_type,
            turn_id=self.turn_id,
            tool_call_id=tool_call_id,
            payload=payload or {},
        )
        try:
            self.emit_event(event)
        except Exception:
            logger.exception(
                "harness.event_emit_failed turn_id=%s type=%s",
                self.turn_id,
                event_type,
            )

    def _buffer_text(self, text: str) -> None:
        self._text_buffer.append(text)
        pending_len = sum(len(part) for part in self._text_buffer)
        now = time.monotonic()
        if pending_len >= 60 or now - self._last_text_emit >= 0.1:
            self._flush_text(force=True)

    def _flush_text(self, force: bool = False) -> None:
        if not self._text_buffer:
            return
        if not force:
            pending_len = sum(len(part) for part in self._text_buffer)
            now = time.monotonic()
            if pending_len < 60 and now - self._last_text_emit < 0.1:
                return
        text = "".join(self._text_buffer)
        self._text_buffer.clear()
        self._last_text_emit = time.monotonic()
        if text:
            self._emit(TEXT_DELTA, {"text": text})

    def _check_abort(self) -> None:
        if self.abort_signal.aborted:
            raise TurnAborted(self.abort_signal.reason or "canceled")

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------
    async def run(self) -> RuntimeOutcome:
        try:
            return await self._run_loop()
        finally:
            self._flush_text(force=True)

    async def _run_loop(self) -> RuntimeOutcome:
        usage: dict[str, int] = {}
        iterations = 0
        schemas = [tool.schema() for tool in self.tools.values()]
        try:
            while True:
                self._check_abort()
                if iterations >= self.max_iterations:
                    raise RuntimeFailure(
                        "max_iterations",
                        f"Agent exceeded the maximum of {self.max_iterations} iterations.",
                    )
                iterations += 1
                messages = self.context.messages()
                text_parts: list[str] = []
                tool_calls: list[ToolCall] = []
                try:
                    async for event in self.provider.stream(
                        messages, schemas, self.abort_signal
                    ):
                        if self.abort_signal.aborted:
                            raise TurnAborted(
                                self.abort_signal.reason or "canceled"
                            )
                        if event.kind == "text_delta":
                            if event.text:
                                text_parts.append(event.text)
                                self._buffer_text(event.text)
                        elif event.kind == "tool_call":
                            if event.tool_call is not None:
                                tool_calls.append(event.tool_call)
                        elif event.kind == "usage":
                            if event.usage:
                                self._merge_usage(usage, event.usage)
                        elif event.kind == "done":
                            pass
                except ProviderAborted as exc:
                    raise TurnAborted(self.abort_signal.reason or "canceled") from exc
                except ProviderError as exc:
                    self._flush_text(force=True)
                    if self.abort_signal.aborted:
                        raise TurnAborted(
                            self.abort_signal.reason or "canceled"
                        ) from exc
                    return RuntimeOutcome(
                        status="failed",
                        error_type=exc.code or "provider_error",
                        error_message=exc.message,
                        usage=usage or None,
                        iterations=iterations,
                    )
                self._flush_text(force=True)
                self._check_abort()

                assistant_text = "".join(text_parts)
                if not tool_calls:
                    if assistant_text.strip():
                        return RuntimeOutcome(
                            status="succeeded",
                            result_text=assistant_text,
                            usage=usage or None,
                            iterations=iterations,
                        )
                    raise RuntimeFailure(
                        "empty_response",
                        "The model returned an empty response with no tool calls.",
                    )

                normalized_calls = [
                    self._normalize_call(call, index)
                    for index, call in enumerate(tool_calls)
                ]
                self.context.append_assistant(assistant_text, normalized_calls)
                for call in normalized_calls:
                    self._check_abort()
                    result = await self._execute_tool_call(call)
                    self.context.append_tool_result(
                        tool_call_id=call.id,
                        name=call.name,
                        content=result.content,
                        max_output_chars=self.tool_output_max_chars,
                    )
                    if result.status == CANCELED or self.abort_signal.aborted:
                        self._flush_text(force=True)
                        return RuntimeOutcome(
                            status="canceled",
                            error_type="canceled",
                            error_message="Turn was canceled.",
                            usage=usage or None,
                            iterations=iterations,
                        )
        except TurnAborted as exc:
            self._flush_text(force=True)
            if exc.reason == "timeout":
                return RuntimeOutcome(
                    status="failed",
                    error_type="timeout",
                    error_message="Turn exceeded the configured time limit.",
                    usage=usage or None,
                    iterations=iterations,
                )
            return RuntimeOutcome(
                status="canceled",
                error_type="canceled",
                error_message="Turn was canceled.",
                usage=usage or None,
                iterations=iterations,
            )
        except ContextLimitError as exc:
            self._flush_text(force=True)
            return RuntimeOutcome(
                status="failed",
                error_type="context_limit_exceeded",
                error_message=str(exc),
                usage=usage or None,
                iterations=iterations,
            )
        except RuntimeFailure as exc:
            self._flush_text(force=True)
            return RuntimeOutcome(
                status="failed",
                error_type=exc.error_type,
                error_message=exc.message,
                usage=usage or None,
                iterations=iterations,
            )

    @staticmethod
    def _merge_usage(total: dict[str, int], usage: dict[str, Any]) -> None:
        for key, value in usage.items():
            if isinstance(value, (int, float)):
                total[key] = total.get(key, 0) + int(value)

    def _normalize_call(self, call: ToolCall, index: int) -> ToolCall:
        call_id = (call.id or "").strip() or f"call_{self.turn_id[:8]}_{index}"
        arguments = call.arguments if isinstance(call.arguments, dict) else {}
        if call.parse_error:
            raw = json.dumps(arguments, ensure_ascii=False)
        else:
            raw = call.raw_arguments or json.dumps(arguments, ensure_ascii=False)
        return ToolCall(
            id=call_id,
            name=(call.name or "").strip(),
            arguments=arguments,
            raw_arguments=raw,
            parse_error=call.parse_error,
        )

    # ------------------------------------------------------------------
    # Tool dispatch
    # ------------------------------------------------------------------
    async def _execute_tool_call(self, call: ToolCall) -> ToolResult:
        self._emit(
            TOOL_START,
            {"name": call.name, "arguments": call.arguments},
            tool_call_id=call.id,
        )
        if call.parse_error:
            result = ToolResult.failed(
                "invalid_arguments",
                f"Tool arguments could not be parsed: {call.parse_error}",
            )
            self._emit_tool_error(call, result)
            return result

        tool = self.tools.get(call.name)
        if tool is None:
            available = ", ".join(sorted(self.tools)) or "none"
            result = ToolResult.failed(
                "unknown_tool",
                f"Unknown tool '{call.name}'. Available tools: {available}.",
            )
            self._emit_tool_error(call, result)
            return result

        try:
            validate_tool_arguments(tool, call.arguments)
        except ToolError as exc:
            result = ToolResult.failed(
                exc.code,
                exc.message,
                content=error_content(exc.code, exc.message, **exc.details),
                **exc.details,
            )
            self._emit_tool_error(call, result)
            return result

        title, description = self._approval_context(call)
        try:
            outcome = await self.policy.authorize(
                tool_name=call.name,
                arguments=call.arguments,
                turn_id=self.turn_id,
                session_id=self.session_id,
                approval_manager=self.approval_manager,
                emit=self.emit_raw,
                abort_signal=self.abort_signal,
                title=title,
                description=description,
            )
        except asyncio.CancelledError:
            raise
        if not outcome.allowed:
            if outcome.error_code == "canceled" or self.abort_signal.aborted:
                result = ToolResult.canceled(
                    outcome.message or "Tool execution was canceled."
                )
            else:
                result = ToolResult.denied(
                    outcome.error_code or "permission_denied",
                    outcome.message or "Tool execution was denied.",
                )
            self._emit_tool_error(call, result)
            return result

        if self.abort_signal.aborted:
            result = ToolResult.canceled("Tool execution was canceled.")
            self._emit_tool_error(call, result)
            return result

        def on_update(update: dict[str, Any]) -> None:
            payload: dict[str, Any] = {"name": call.name, "update": update}
            if isinstance(update, dict) and isinstance(update.get("text"), str):
                payload["text"] = update["text"]
            self._emit(TOOL_UPDATE, payload, tool_call_id=call.id)

        invocation = ToolInvocation(
            tool_call_id=call.id,
            name=call.name,
            arguments=call.arguments,
            abort_signal=self.abort_signal,
            on_update=on_update,
            context=self.tool_context,
        )
        try:
            result = await tool.execute(invocation)
        except asyncio.CancelledError:
            self._emit_tool_error(
                call, ToolResult.canceled("Tool execution was canceled.")
            )
            raise
        except TurnAborted as exc:
            result = ToolResult.canceled(
                f"Tool execution was canceled ({exc.reason})."
            )
        except ToolError as exc:
            result = ToolResult.failed(
                exc.code,
                exc.message,
                content=error_content(exc.code, exc.message, **exc.details),
                **exc.details,
            )
        except Exception as exc:  # noqa: BLE001 - tools must not crash the loop
            logger.exception(
                "harness.tool_crashed turn_id=%s tool=%s tool_call_id=%s",
                self.turn_id,
                call.name,
                call.id,
            )
            result = ToolResult.failed(
                "tool_crashed",
                f"Tool raised an unexpected error: {exc}",
            )

        if result.status == SUCCEEDED:
            self._emit(
                TOOL_END,
                {
                    "name": call.name,
                    "status": result.status,
                    "result": result.content,
                },
                tool_call_id=call.id,
            )
        else:
            self._emit_tool_error(call, result)
        return result

    def _emit_tool_error(self, call: ToolCall, result: ToolResult) -> None:
        payload: dict[str, Any] = {
            "name": call.name,
            "status": result.status,
            "error": result.to_error_payload(),
        }
        if result.content:
            payload["result"] = result.content
        self._emit(TOOL_ERROR, payload, tool_call_id=call.id)

    @staticmethod
    def _approval_context(call: ToolCall) -> tuple[str, str]:
        arguments = call.arguments
        if call.name == "bash":
            return (
                "Run shell command",
                "The coding harness wants to execute a shell command in the workspace.",
            )
        if call.name in {"write", "edit"}:
            file_path = arguments.get("file_path")
            return (
                "Write file" if call.name == "write" else "Edit file",
                str(file_path) if file_path is not None else "workspace file",
            )
        return (f"Run tool {call.name}", "")
