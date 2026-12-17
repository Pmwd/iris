from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..config import Settings
from ..lifecycle import TERMINAL_TOOL_CALL_STATES
from .abort import AbortSignal, TurnAborted
from .context import (
    CompactionReport,
    ContextLimitError,
    TurnContext,
    deserialize_tool_call,
    serialize_message,
    serialize_tool_call,
)
from .errors import classify_error, is_transient_provider_error
from .events import (
    CONTEXT_COMPACTED,
    MODEL_RETRY,
    TEXT_DELTA,
    TOOL_END,
    TOOL_ERROR,
    TOOL_RETRY,
    TOOL_START,
    TOOL_UPDATE,
    AgentEvent,
)
from .permissions import PermissionPolicy
from .persistence import NullHarnessStore
from .provider import (
    ModelProvider,
    ProviderAborted,
    ProviderError,
    ToolCall,
)
from .retry import compute_backoff, wait_with_abort
from .tools.base import (
    CANCELED,
    DENIED,
    FAILED,
    SUCCEEDED,
    UNCERTAIN,
    Tool,
    ToolContext,
    ToolError,
    ToolInvocation,
    ToolResult,
    error_content,
    validate_tool_arguments,
)

logger = logging.getLogger("iris.harness")

_RETRYABLE_STATUS = {
    SUCCEEDED: "succeeded",
    FAILED: "failed",
    DENIED: "denied",
    CANCELED: "canceled",
    UNCERTAIN: "uncertain",
}


@dataclass
class RuntimeOutcome:
    status: str  # succeeded | failed | canceled
    result_text: str = ""
    error_type: str | None = None
    error_message: str | None = None
    usage: dict[str, Any] | None = None
    iterations: int = 0
    error_class: str | None = None


@dataclass
class _ModelOutcome:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    error: ProviderError | None = None


class RuntimeFailure(Exception):
    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message


class AgentRuntime:
    """Provider-neutral coding agent loop.

    Responsibilities: call the model (with bounded transient retries and trace
    rows), stream normalized events, dispatch tool calls concurrently through
    the permission layer (with idempotency-gated retries), feed results back,
    compact context, checkpoint progress, and honor the turn's AbortSignal.
    Persistence and thread/process management live in ``CodingHarnessRunner``.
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
        store: Any | None = None,
        resume_state: dict[str, Any] | None = None,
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
        self.store = store or NullHarnessStore()
        self.max_iterations = max(
            1, int(getattr(settings, "harness_max_iterations", 12))
        )
        self.tool_output_max_chars = max(
            1, int(getattr(settings, "harness_tool_output_max_chars", 16000))
        )
        self.provider_name = str(getattr(settings, "harness_provider", "") or "")
        self.model_name = str(
            getattr(provider, "model", None)
            or getattr(settings, "harness_model", "")
            or ""
        )
        self.provider_max_attempts = max(
            1, int(getattr(settings, "harness_provider_max_attempts", 2))
        )
        self.provider_retry_backoff = max(
            0.0,
            float(getattr(settings, "harness_provider_retry_backoff_seconds", 0.5)),
        )
        self.tool_max_attempts = max(
            1, int(getattr(settings, "harness_tool_max_attempts", 3))
        )
        self.tool_retry_backoff = max(
            0.0,
            float(getattr(settings, "harness_tool_retry_backoff_seconds", 0.5)),
        )
        self.tool_retry_max_backoff = max(
            self.tool_retry_backoff,
            float(getattr(settings, "harness_tool_retry_max_backoff_seconds", 5.0)),
        )
        self.concurrent_tools = bool(
            getattr(settings, "harness_concurrent_tools", True)
        )
        self.context.compact_threshold_ratio = min(
            1.0,
            max(
                0.1,
                float(getattr(settings, "harness_compact_threshold_ratio", 0.75)),
            ),
        )
        self.context.on_compaction = self._handle_compaction
        self.tool_context = ToolContext(
            workspace=self.workspace,
            turn_id=turn_id,
            session_id=session_id,
            profile=profile,
        )
        self.usage: dict[str, int] = {}
        self.iterations = 0
        self._pending_resume: dict[str, Any] | None = None
        if isinstance(resume_state, dict):
            self.iterations = max(0, int(resume_state.get("iterations") or 0))
            saved_usage = resume_state.get("usage")
            if isinstance(saved_usage, dict):
                self._merge_usage(self.usage, saved_usage)
            saved_versions = resume_state.get("file_versions")
            if isinstance(saved_versions, dict):
                self.tool_context.versions.load_dict(saved_versions)
            pending = resume_state.get("pending")
            if isinstance(pending, dict) and pending.get("tool_calls"):
                self._pending_resume = pending
        self._text_buffer: list[str] = []
        self._last_text_emit = time.monotonic()
        self._active_tool_tasks: set[asyncio.Task] = set()
        try:
            self.abort_signal.add_callback(self._abort_tool_tasks)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Events / text coalescing / compaction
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

    def _handle_compaction(self, report: CompactionReport) -> None:
        self._emit(CONTEXT_COMPACTED, report.to_payload())

    def _abort_tool_tasks(self, _reason: str) -> None:
        for task in list(self._active_tool_tasks):
            if not task.done():
                try:
                    task.cancel()
                except Exception:
                    pass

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
    # Persistence helpers
    # ------------------------------------------------------------------
    def _checkpoint_state(self, pending: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "context": self.context.to_state(),
            "iterations": self.iterations,
            "usage": dict(self.usage),
            "pending": pending,
            "file_versions": self.tool_context.versions.to_dict(),
        }

    def _save_checkpoint(self, pending: dict[str, Any] | None = None) -> None:
        if not getattr(self.store, "enabled", False):
            return
        try:
            self.store.save_checkpoint(self.turn_id, self._checkpoint_state(pending))
        except Exception:
            logger.exception(
                "harness.checkpoint_save_failed turn_id=%s", self.turn_id
            )

    def _register_calls(self, calls: list[ToolCall]) -> None:
        payload = [
            {"id": call.id, "name": call.name, "arguments": call.arguments}
            for call in calls
        ]
        try:
            self.store.register_tool_calls(
                self.turn_id, payload, max_attempts=self.tool_max_attempts
            )
        except Exception:
            logger.exception(
                "harness.tool_call_register_failed turn_id=%s", self.turn_id
            )

    def _get_record(self, call: ToolCall) -> dict[str, Any] | None:
        try:
            return self.store.get_tool_call(self.turn_id, call.id)
        except Exception:
            logger.exception(
                "harness.tool_call_lookup_failed turn_id=%s tool_call_id=%s",
                self.turn_id,
                call.id,
            )
            return None

    def _transition(self, call: ToolCall, to_status: str, **kwargs: Any) -> None:
        try:
            self.store.transition_tool_call(
                self.turn_id, call.id, to_status, **kwargs
            )
        except Exception:
            logger.exception(
                "harness.tool_transition_failed turn_id=%s tool_call_id=%s to=%s",
                self.turn_id,
                call.id,
                to_status,
            )

    def _finish_model_trace(self, call_id: str | None, **kwargs: Any) -> None:
        if call_id is None:
            return
        try:
            self.store.finish_model_call(call_id, **kwargs)
        except Exception:
            logger.exception(
                "harness.model_trace_finish_failed turn_id=%s", self.turn_id
            )

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------
    async def run(self) -> RuntimeOutcome:
        try:
            return await self._run_loop()
        finally:
            self._flush_text(force=True)

    async def _run_loop(self) -> RuntimeOutcome:
        schemas = [tool.schema() for tool in self.tools.values()]
        try:
            if self._pending_resume is not None:
                pending = self._pending_resume
                self._pending_resume = None
                calls = [
                    deserialize_tool_call(item)
                    for item in (pending.get("tool_calls") or [])
                    if isinstance(item, dict)
                ]
                if calls:
                    results = await self._run_tool_batch(calls)
                    if self.abort_signal.aborted or any(
                        result.status == CANCELED for result in results
                    ):
                        self._flush_text(force=True)
                        return self._canceled_outcome()
            while True:
                self._check_abort()
                if self.iterations >= self.max_iterations:
                    raise RuntimeFailure(
                        "max_iterations",
                        f"Agent exceeded the maximum of {self.max_iterations} iterations.",
                    )
                self.iterations += 1
                iteration = self.iterations
                self.context.maybe_compact(reason="before_model")
                self._save_checkpoint(pending=None)
                messages = self.context.messages()
                model = await self._call_model(messages, schemas, iteration)
                if model.error is not None:
                    error = model.error
                    error_type = error.code or "provider_error"
                    return RuntimeOutcome(
                        status="failed",
                        error_type=error_type,
                        error_message=error.message,
                        usage=dict(self.usage) or None,
                        iterations=self.iterations,
                        error_class=classify_error(error_type, error.status_code),
                    )
                assistant_text = model.text
                tool_calls = model.tool_calls
                if not tool_calls:
                    if assistant_text.strip():
                        return RuntimeOutcome(
                            status="succeeded",
                            result_text=assistant_text,
                            usage=dict(self.usage) or None,
                            iterations=self.iterations,
                        )
                    raise RuntimeFailure(
                        "empty_response",
                        "The model returned an empty response with no tool calls.",
                    )

                normalized_calls = self._normalize_calls(tool_calls)
                self.context.append_assistant(assistant_text, normalized_calls)
                self._register_calls(normalized_calls)
                self._save_checkpoint(
                    pending={
                        "assistant_text": assistant_text,
                        "tool_calls": [
                            serialize_tool_call(call) for call in normalized_calls
                        ],
                    }
                )
                results = await self._run_tool_batch(normalized_calls)
                if self.abort_signal.aborted or any(
                    result.status == CANCELED for result in results
                ):
                    self._flush_text(force=True)
                    return self._canceled_outcome()
        except TurnAborted as exc:
            self._flush_text(force=True)
            if exc.reason == "timeout":
                return RuntimeOutcome(
                    status="failed",
                    error_type="timeout",
                    error_message="Turn exceeded the configured time limit.",
                    usage=dict(self.usage) or None,
                    iterations=self.iterations,
                    error_class=classify_error("timeout"),
                )
            return self._canceled_outcome()
        except ContextLimitError as exc:
            self._flush_text(force=True)
            return RuntimeOutcome(
                status="failed",
                error_type="context_limit_exceeded",
                error_message=str(exc),
                usage=dict(self.usage) or None,
                iterations=self.iterations,
                error_class=classify_error("context_limit_exceeded"),
            )
        except RuntimeFailure as exc:
            self._flush_text(force=True)
            return RuntimeOutcome(
                status="failed",
                error_type=exc.error_type,
                error_message=exc.message,
                usage=dict(self.usage) or None,
                iterations=self.iterations,
                error_class=classify_error(exc.error_type),
            )

    def _canceled_outcome(self) -> RuntimeOutcome:
        return RuntimeOutcome(
            status="canceled",
            error_type="canceled",
            error_message="Turn was canceled.",
            usage=dict(self.usage) or None,
            iterations=self.iterations,
            error_class=classify_error("canceled"),
        )

    @staticmethod
    def _merge_usage(total: dict[str, int], usage: dict[str, Any]) -> None:
        for key, value in usage.items():
            if isinstance(value, (int, float)):
                total[key] = total.get(key, 0) + int(value)

    # ------------------------------------------------------------------
    # Model calls (retries + trace)
    # ------------------------------------------------------------------
    async def _call_model(
        self, messages: list[Any], schemas: list[Any], iteration: int
    ) -> _ModelOutcome:
        attempt = 0
        while True:
            attempt += 1
            self._check_abort()
            call_id: str | None = None
            try:
                call_id = self.store.create_model_call(
                    turn_id=self.turn_id,
                    iteration=iteration,
                    attempt=attempt,
                    provider=self.provider_name,
                    model=self.model_name,
                    request={
                        "messages": [serialize_message(m) for m in messages],
                        "tools": [schema.to_dict() for schema in schemas],
                    },
                )
            except Exception:
                logger.exception(
                    "harness.model_trace_create_failed turn_id=%s", self.turn_id
                )
            started = time.monotonic()
            attempt_usage: dict[str, int] = {}
            text_parts: list[str] = []
            tool_calls: list[ToolCall] = []
            emitted_output = False

            def duration_ms() -> int:
                return int((time.monotonic() - started) * 1000)

            try:
                async for event in self.provider.stream(
                    messages, schemas, self.abort_signal
                ):
                    if self.abort_signal.aborted:
                        raise TurnAborted(self.abort_signal.reason or "canceled")
                    if event.kind == "text_delta":
                        if event.text:
                            text_parts.append(event.text)
                            emitted_output = True
                            self._buffer_text(event.text)
                    elif event.kind == "tool_call":
                        if event.tool_call is not None:
                            tool_calls.append(event.tool_call)
                            emitted_output = True
                    elif event.kind == "usage":
                        if event.usage:
                            self._merge_usage(self.usage, event.usage)
                            self._merge_usage(attempt_usage, event.usage)
                    elif event.kind == "done":
                        pass
            except ProviderAborted as exc:
                self._flush_text(force=True)
                self._finish_model_trace(
                    call_id,
                    status="canceled",
                    response_text="".join(text_parts),
                    tool_calls=[serialize_tool_call(c) for c in tool_calls],
                    usage=attempt_usage,
                    error_type="canceled",
                    error_class=classify_error("canceled"),
                    error_message="Model request was aborted.",
                    duration_ms=duration_ms(),
                )
                raise TurnAborted(
                    self.abort_signal.reason or "canceled"
                ) from exc
            except TurnAborted:
                self._flush_text(force=True)
                self._finish_model_trace(
                    call_id,
                    status="canceled",
                    response_text="".join(text_parts),
                    tool_calls=[serialize_tool_call(c) for c in tool_calls],
                    usage=attempt_usage,
                    error_type="canceled",
                    error_class=classify_error("canceled"),
                    error_message="Turn was canceled.",
                    duration_ms=duration_ms(),
                )
                raise
            except asyncio.CancelledError:
                self._flush_text(force=True)
                self._finish_model_trace(
                    call_id,
                    status="canceled",
                    response_text="".join(text_parts),
                    tool_calls=[serialize_tool_call(c) for c in tool_calls],
                    usage=attempt_usage,
                    error_type="canceled",
                    error_class=classify_error("canceled"),
                    error_message="Model request was canceled.",
                    duration_ms=duration_ms(),
                )
                raise
            except ProviderError as exc:
                self._flush_text(force=True)
                error_type = exc.code or "provider_error"
                error_class = classify_error(error_type, exc.status_code)
                self._finish_model_trace(
                    call_id,
                    status="failed",
                    response_text="".join(text_parts),
                    tool_calls=[serialize_tool_call(c) for c in tool_calls],
                    usage=attempt_usage,
                    error_type=error_type,
                    error_class=error_class,
                    error_message=exc.message,
                    duration_ms=duration_ms(),
                )
                if self.abort_signal.aborted:
                    raise TurnAborted(
                        self.abort_signal.reason or "canceled"
                    ) from exc
                if (
                    not emitted_output
                    and not tool_calls
                    and attempt < self.provider_max_attempts
                    and is_transient_provider_error(exc)
                ):
                    delay = compute_backoff(
                        self.provider_retry_backoff,
                        attempt,
                        max(self.provider_retry_backoff, 10.0),
                    )
                    self._emit(
                        MODEL_RETRY,
                        {
                            "attempt": attempt,
                            "next_attempt": attempt + 1,
                            "max_attempts": self.provider_max_attempts,
                            "error_type": error_type,
                            "error_class": error_class,
                            "error_message": exc.message,
                            "status_code": exc.status_code,
                            "backoff_seconds": delay,
                        },
                    )
                    await wait_with_abort(self.abort_signal, delay)
                    continue
                return _ModelOutcome(
                    text="".join(text_parts),
                    tool_calls=tool_calls,
                    error=exc,
                )
            except Exception as exc:
                self._flush_text(force=True)
                error_type = "provider_error"
                self._finish_model_trace(
                    call_id,
                    status="failed",
                    response_text="".join(text_parts),
                    tool_calls=[serialize_tool_call(c) for c in tool_calls],
                    usage=attempt_usage,
                    error_type=error_type,
                    error_class=classify_error(error_type),
                    error_message=str(exc)[:4000],
                    duration_ms=duration_ms(),
                )
                raise

            self._flush_text(force=True)
            assistant_text = "".join(text_parts)
            if self.abort_signal.aborted:
                self._finish_model_trace(
                    call_id,
                    status="canceled",
                    response_text=assistant_text,
                    tool_calls=[serialize_tool_call(c) for c in tool_calls],
                    usage=attempt_usage,
                    error_type="canceled",
                    error_class=classify_error("canceled"),
                    error_message="Turn was canceled.",
                    duration_ms=duration_ms(),
                )
                raise TurnAborted(self.abort_signal.reason or "canceled")
            self._finish_model_trace(
                call_id,
                status="succeeded",
                response_text=assistant_text,
                tool_calls=[serialize_tool_call(c) for c in tool_calls],
                usage=attempt_usage,
                duration_ms=duration_ms(),
            )
            return _ModelOutcome(text=assistant_text, tool_calls=tool_calls)

    # ------------------------------------------------------------------
    # Tool dispatch
    # ------------------------------------------------------------------
    def _normalize_calls(self, calls: list[ToolCall]) -> list[ToolCall]:
        normalized: list[ToolCall] = []
        used_ids: set[str] = set()
        for index, call in enumerate(calls):
            item = self._normalize_call(call, index)
            base_id = item.id
            suffix = 1
            while item.id in used_ids:
                suffix += 1
                item = ToolCall(
                    id=f"{base_id}_{suffix}",
                    name=item.name,
                    arguments=item.arguments,
                    raw_arguments=item.raw_arguments,
                    parse_error=item.parse_error,
                )
            used_ids.add(item.id)
            normalized.append(item)
        return normalized

    async def _run_tool_batch(self, calls: list[ToolCall]) -> list[ToolResult]:
        self._check_abort()
        self._register_calls(calls)
        results: list[ToolResult] = []
        if self.concurrent_tools and len(calls) > 1:
            tasks = [
                asyncio.create_task(self._execute_tool_call(call))
                for call in calls
            ]
            self._active_tool_tasks.update(tasks)
            try:
                gathered = await asyncio.gather(*tasks, return_exceptions=True)
            except asyncio.CancelledError:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            finally:
                self._active_tool_tasks.difference_update(tasks)
            for call, item in zip(calls, gathered):
                if isinstance(item, ToolResult):
                    results.append(item)
                elif isinstance(item, asyncio.CancelledError):
                    results.append(
                        ToolResult.canceled("Tool execution was canceled.")
                    )
                elif isinstance(item, BaseException):
                    logger.error(
                        "harness.tool_task_error turn_id=%s tool_call_id=%s error=%s",
                        self.turn_id,
                        call.id,
                        item,
                    )
                    results.append(
                        ToolResult.failed(
                            "tool_crashed",
                            f"Tool task failed: {item}",
                        )
                    )
                else:
                    results.append(
                        ToolResult.failed(
                            "tool_crashed", "Tool task ended without a result."
                        )
                    )
        else:
            for call in calls:
                if self.abort_signal.aborted:
                    break
                results.append(await self._execute_tool_call(call))

        for call, result in zip(calls, results):
            self.context.append_tool_result(
                tool_call_id=call.id,
                name=call.name,
                content=result.content,
                max_output_chars=self.tool_output_max_chars,
            )
        self._save_checkpoint(pending=None)
        return results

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

    async def _execute_tool_call(self, call: ToolCall) -> ToolResult:
        record = self._get_record(call)
        if record is not None and record.get("status") in TERMINAL_TOOL_CALL_STATES:
            return self._synthesize_terminal(call, record)
        if record is not None and record.get("status") in {"running", "retry_wait"}:
            # An in-flight call must have been reconciled to uncertain on restart;
            # never replay it if one slips through.
            result = ToolResult.uncertain()
            self._transition(
                call,
                "uncertain",
                result_content=result.content,
                error_code=result.error_code,
                error_message=result.error_message,
                set_ended=True,
                reason="unreconciled_inflight",
            )
            self._emit_tool_error(call, result)
            return result

        self._emit(
            TOOL_START,
            {"name": call.name, "arguments": call.arguments},
            tool_call_id=call.id,
        )
        try:
            return await self._execute_tool_call_inner(call, record)
        except asyncio.CancelledError:
            result = ToolResult.canceled("Tool execution was canceled.")
            self._transition(
                call,
                "canceled",
                result_content=result.content,
                error_code=result.error_code,
                error_message=result.error_message,
                set_ended=True,
                reason="canceled",
            )
            self._emit_tool_error(call, result)
            raise

    async def _execute_tool_call_inner(
        self, call: ToolCall, record: dict[str, Any] | None
    ) -> ToolResult:
        if call.parse_error:
            return self._finish_tool_call(
                call,
                ToolResult.failed(
                    "invalid_arguments",
                    f"Tool arguments could not be parsed: {call.parse_error}",
                ),
            )

        tool = self.tools.get(call.name)
        if tool is None:
            available = ", ".join(sorted(self.tools)) or "none"
            return self._finish_tool_call(
                call,
                ToolResult.failed(
                    "unknown_tool",
                    f"Unknown tool '{call.name}'. Available tools: {available}.",
                ),
            )

        try:
            validate_tool_arguments(tool, call.arguments)
        except ToolError as exc:
            return self._finish_tool_call(
                call,
                ToolResult.failed(
                    exc.code,
                    exc.message,
                    content=error_content(exc.code, exc.message, **exc.details),
                    **exc.details,
                ),
            )

        configured = self.policy.configured_decision(call.name)
        if configured == "ask":
            self._transition(
                call,
                "awaiting_approval",
                reason="approval_requested",
            )
        persisted_approval = None
        try:
            persisted_approval = self.store.latest_approval(self.turn_id, call.id)
        except Exception:
            logger.exception(
                "harness.approval_lookup_failed turn_id=%s tool_call_id=%s",
                self.turn_id,
                call.id,
            )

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
                tool_call_id=call.id,
                persisted_approval=persisted_approval,
            )
        except asyncio.CancelledError:
            raise
        approval_id: str | None = None
        if isinstance(outcome.approval, dict):
            raw_id = outcome.approval.get("id")
            approval_id = str(raw_id) if raw_id else None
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
            return self._finish_tool_call(
                call, result, approval_id=approval_id
            )

        if self.abort_signal.aborted:
            return self._finish_tool_call(
                call,
                ToolResult.canceled("Tool execution was canceled."),
                approval_id=approval_id,
            )

        return await self._run_tool_with_retries(call, tool, approval_id, record)

    def _should_retry(
        self, tool: Tool, result: ToolResult, attempt: int
    ) -> bool:
        if result.status != FAILED:
            return False
        if attempt >= self.tool_max_attempts:
            return False
        if self.abort_signal.aborted:
            return False
        code = result.error_code or ""
        # A spawn failure proves the process never started, so even a
        # non-idempotent shell tool can be retried safely.
        if code == "spawn_failed":
            return True
        return bool(
            getattr(tool, "idempotent", False)
            and code in getattr(tool, "retryable_error_codes", frozenset())
        )

    async def _run_tool_with_retries(
        self,
        call: ToolCall,
        tool: Tool,
        approval_id: str | None,
        record: dict[str, Any] | None,
    ) -> ToolResult:
        started = time.monotonic()
        attempt = int(record.get("attempt") or 0) if record else 0
        while True:
            if self.abort_signal.aborted:
                return self._finish_tool_call(
                    call,
                    ToolResult.canceled("Tool execution was canceled."),
                    approval_id=approval_id,
                )
            attempt += 1
            self._transition(
                call,
                "running",
                attempt=attempt,
                approval_id=approval_id,
                set_started=True,
                reason="tool_attempt_started",
            )
            attempt_started = time.monotonic()
            result = await self._invoke_tool(call, tool)
            duration_ms = int((time.monotonic() - attempt_started) * 1000)
            total_ms = int((time.monotonic() - started) * 1000)
            metadata = dict(result.metadata or {})
            metadata.setdefault("attempts", attempt)
            metadata.setdefault("duration_ms", total_ms)
            if result.status == SUCCEEDED:
                result.metadata = metadata
                return self._finish_tool_call(
                    call, result, approval_id=approval_id, metadata=metadata
                )
            if result.status == CANCELED or self.abort_signal.aborted:
                canceled = ToolResult.canceled(
                    result.error_message or "Tool execution was canceled."
                )
                return self._finish_tool_call(
                    call, canceled, approval_id=approval_id
                )
            if self._should_retry(tool, result, attempt):
                delay = compute_backoff(
                    self.tool_retry_backoff,
                    attempt,
                    self.tool_retry_max_backoff,
                )
                self._transition(
                    call,
                    "retry_wait",
                    attempt=attempt,
                    approval_id=approval_id,
                    error_code=result.error_code,
                    error_message=result.error_message,
                    metadata={**metadata, "backoff_seconds": delay},
                    reason="tool_retry_scheduled",
                )
                self._emit(
                    TOOL_RETRY,
                    {
                        "name": call.name,
                        "attempt": attempt,
                        "next_attempt": attempt + 1,
                        "max_attempts": self.tool_max_attempts,
                        "error": result.to_error_payload(),
                        "backoff_seconds": delay,
                        "duration_ms": duration_ms,
                    },
                    tool_call_id=call.id,
                )
                try:
                    await wait_with_abort(self.abort_signal, delay)
                except TurnAborted:
                    return self._finish_tool_call(
                        call,
                        ToolResult.canceled("Tool execution was canceled."),
                        approval_id=approval_id,
                    )
                continue
            result.metadata = metadata
            return self._finish_tool_call(
                call, result, approval_id=approval_id, metadata=metadata
            )

    async def _invoke_tool(self, call: ToolCall, tool: Tool) -> ToolResult:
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
            return await tool.execute(invocation)
        except asyncio.CancelledError:
            raise
        except TurnAborted as exc:
            return ToolResult.canceled(
                f"Tool execution was canceled ({exc.reason})."
            )
        except ToolError as exc:
            return ToolResult.failed(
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
            return ToolResult.failed(
                "tool_crashed",
                f"Tool raised an unexpected error: {exc}",
            )

    def _finish_tool_call(
        self,
        call: ToolCall,
        result: ToolResult,
        *,
        approval_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ToolResult:
        to_status = _RETRYABLE_STATUS.get(result.status, "failed")
        self._transition(
            call,
            to_status,
            approval_id=approval_id,
            result_content=result.content,
            error_code=result.error_code,
            error_message=result.error_message,
            metadata=metadata if metadata is not None else (result.metadata or None),
            set_ended=True,
            reason=result.status,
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

    def _synthesize_terminal(
        self, call: ToolCall, record: dict[str, Any]
    ) -> ToolResult:
        status = record.get("status")
        content = record.get("result_content") or ""
        code = record.get("error_code")
        message = record.get("error_message")
        if status == "succeeded":
            return ToolResult(status=SUCCEEDED, content=content or "{}")
        if status == "denied":
            return ToolResult(
                status=DENIED,
                content=content
                or error_content(
                    code or "permission_denied",
                    message or "Tool execution was denied.",
                ),
                error_code=code or "permission_denied",
                error_message=message or "Tool execution was denied.",
            )
        if status == "canceled":
            return ToolResult(
                status=CANCELED,
                content=content
                or ToolResult.canceled().content,
                error_code=code or "canceled",
                error_message=message or "Tool execution was canceled.",
            )
        if status == "uncertain":
            result = ToolResult(
                status=UNCERTAIN,
                content=content or ToolResult.uncertain().content,
                error_code=code or "tool_outcome_uncertain",
                error_message=message or ToolResult.uncertain().error_message,
            )
            # A crash leaves no terminal tool_error event; emit it on resume so
            # the UI and event log reflect the reconciled callback outcome.
            self._emit_tool_error(call, result)
            return result
        return ToolResult(
            status=FAILED,
            content=content
            or error_content(code or "tool_failed", message or "Tool execution failed."),
            error_code=code or "tool_failed",
            error_message=message or "Tool execution failed.",
        )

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
