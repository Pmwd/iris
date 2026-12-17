from __future__ import annotations

import asyncio
import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable

from ..config import Settings
from ..repository_approvals import ApprovalRepository
from ..repository_harness import HarnessRepository
from ..repository_sessions import SessionRepository
from ..services.approvals import ApprovalManager
from ..services.turn_events import TurnEventEmitter
from .abort import AbortSignal, TurnAborted
from .context import (
    ContextLimitError,
    TurnContext,
    build_system_prompt,
    load_history_messages,
)
from .errors import classify_error
from .events import TURN_END, AgentEvent
from .permissions import PermissionPolicy
from .persistence import SqliteHarnessStore
from .provider import ModelProvider, ProviderError
from .provider_factory import create_provider
from .runtime import AgentRuntime, RuntimeOutcome
from .tools.registry import build_tools_for_profile

logger = logging.getLogger("iris.harness.runner")


class CodingHarnessRunner:
    """Runs a turn with the self-developed Coding Harness runtime.

    Mirrors ``SdkTurnRunner``: one worker thread + asyncio loop per turn, with
    ``start`` / ``cancel`` / ``shutdown`` / ``is_active`` lifecycle hooks. The
    runner owns persistence boundaries (events, turn rows, raw JSONL log,
    memory notification); ``AgentRuntime`` owns the agent loop.
    """

    def __init__(
        self,
        repo_sessions: SessionRepository,
        settings: Settings,
        approval_manager: ApprovalManager | None = None,
        on_success: Callable[[str], None] | None = None,
        provider_factory: Callable[[Settings], ModelProvider] | None = None,
        repo_harness: HarnessRepository | None = None,
        repo_approvals: ApprovalRepository | None = None,
    ) -> None:
        self.repo_sessions = repo_sessions
        self.settings = settings
        self.approval_manager = approval_manager
        self.on_success = on_success
        self.provider_factory = provider_factory or create_provider
        self.repo_harness = repo_harness or HarnessRepository(repo_sessions.db)
        self.repo_approvals = repo_approvals or ApprovalRepository(repo_sessions.db)
        self.store = SqliteHarnessStore(self.repo_harness, self.repo_approvals)
        self._lock = threading.Lock()
        self._handles: dict[str, dict[str, Any]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._shutting_down = False

    # ------------------------------------------------------------------
    # Lifecycle (called from request/manager threads)
    # ------------------------------------------------------------------
    def start(
        self,
        *,
        turn_id: str,
        session_id: str,
        workspace: Path,
        prompt: str,
        profile: str,
        role_instruction: str,
        mode: str,
        cli_session_id: str,
        raw_log_path: Path,
        resume_state: dict[str, Any] | None = None,
    ) -> None:
        handle: dict[str, Any] = {
            "loop": None,
            "task": None,
            "abort": None,
            "cancel_requested": False,
            "cancel_reason": None,
        }
        with self._lock:
            self._handles[turn_id] = handle
        thread = threading.Thread(
            target=self._thread_main,
            args=(
                handle,
                turn_id,
                session_id,
                workspace,
                prompt,
                profile,
                role_instruction,
                mode,
                cli_session_id,
                raw_log_path,
                resume_state,
            ),
            daemon=True,
        )
        self._threads[turn_id] = thread
        thread.start()

    def is_active(self, turn_id: str) -> bool:
        with self._lock:
            return turn_id in self._handles

    def cancel(self, turn_id: str, reason: str = "canceled") -> bool:
        with self._lock:
            handle = self._handles.get(turn_id)
        if not handle:
            return False
        handle["cancel_requested"] = True
        handle["cancel_reason"] = reason
        if self.approval_manager is not None:
            message = (
                "Turn was canceled by the user."
                if reason == "canceled"
                else "Turn was canceled."
            )
            try:
                self.approval_manager.cancel_turn(turn_id, message)
            except Exception:
                logger.exception("harness.approval_cancel_failed turn_id=%s", turn_id)
        loop = handle.get("loop")
        if loop is not None:
            try:
                loop.call_soon_threadsafe(self._cancel_on_loop, handle, reason)
            except RuntimeError:
                # The loop already closed: the turn finished on its own.
                pass
        return True

    def shutdown(self) -> None:
        self._shutting_down = True
        with self._lock:
            handles = list(self._handles.keys())
            threads = list(self._threads.values())
        for turn_id in handles:
            self.cancel(turn_id, reason="shutdown")
        for thread in threads:
            thread.join(timeout=5)

    @staticmethod
    def _cancel_on_loop(handle: dict[str, Any], reason: str) -> None:
        abort = handle.get("abort")
        if abort is not None and not abort.aborted:
            abort.abort(reason)
        task = handle.get("task")
        if task is not None and not task.done():
            task.cancel()

    # ------------------------------------------------------------------
    # Thread / async execution
    # ------------------------------------------------------------------
    def _thread_main(
        self,
        handle: dict[str, Any],
        turn_id: str,
        session_id: str,
        workspace: Path,
        prompt: str,
        profile: str,
        role_instruction: str,
        mode: str,
        cli_session_id: str,
        raw_log_path: Path,
        resume_state: dict[str, Any] | None = None,
    ) -> None:
        try:
            asyncio.run(
                self._run(
                    handle,
                    turn_id=turn_id,
                    session_id=session_id,
                    workspace=workspace,
                    prompt=prompt,
                    profile=profile,
                    role_instruction=role_instruction,
                    mode=mode,
                    cli_session_id=cli_session_id,
                    raw_log_path=raw_log_path,
                    resume_state=resume_state,
                )
            )
        except Exception as exc:  # noqa: BLE001 - thread boundary
            logger.exception("harness.thread_crashed turn_id=%s", turn_id)
            try:
                self._finish_crash(turn_id, session_id, exc)
            except Exception:
                logger.exception(
                    "harness.finish_after_crash_failed turn_id=%s", turn_id
                )
        finally:
            with self._lock:
                self._handles.pop(turn_id, None)
                self._threads.pop(turn_id, None)

    def _finish_crash(
        self, turn_id: str, session_id: str, exc: BaseException
    ) -> None:
        current = self.repo_sessions.get_turn(turn_id)
        if current and current["status"] in {"starting", "running", "canceling"}:
            self.repo_sessions.finish_turn(
                turn_id,
                session_id,
                "failed",
                error_type="harness_runner_crashed",
                error_message=str(exc)[:4000],
                add_result_message=False,
            )
        try:
            self.repo_harness.delete_checkpoint(turn_id)
        except Exception:
            logger.exception("harness.checkpoint_delete_failed turn_id=%s", turn_id)

    async def _run(
        self,
        handle: dict[str, Any],
        *,
        turn_id: str,
        session_id: str,
        workspace: Path,
        prompt: str,
        profile: str,
        role_instruction: str,
        mode: str,
        cli_session_id: str,
        raw_log_path: Path,
        resume_state: dict[str, Any] | None = None,
    ) -> None:
        handle["loop"] = asyncio.get_running_loop()
        abort = AbortSignal()
        handle["abort"] = abort
        emitter = TurnEventEmitter(
            self.repo_sessions, turn_id, self.settings.max_event_payload_chars
        )
        self.repo_sessions.set_turn_running(turn_id, None)

        raw_file = None
        try:
            raw_log_path = Path(raw_log_path)
            raw_log_path.parent.mkdir(parents=True, exist_ok=True)
            raw_file = open(raw_log_path, "a", encoding="utf-8", errors="replace")
        except OSError:
            logger.exception("harness.raw_log_open_failed turn_id=%s", turn_id)
        raw_lock = threading.Lock()

        def emit_raw(kind: str, payload: Any) -> None:
            emitter.emit(kind, payload)

        def emit_event(event: AgentEvent) -> None:
            payload = event.to_payload()
            emitter.emit(event.type, payload)
            if raw_file is None:
                return
            try:
                record = {"type": event.type, **payload}
                text = json.dumps(record, ensure_ascii=False, default=str)
                if len(text) > self.settings.max_event_payload_chars:
                    text = json.dumps(
                        {
                            "type": event.type,
                            "turn_id": turn_id,
                            "truncated": True,
                            "preview": text[: self.settings.max_event_payload_chars],
                        },
                        ensure_ascii=False,
                    )
                with raw_lock:
                    raw_file.write(text + "\n")
                    raw_file.flush()
            except Exception:
                logger.debug(
                    "harness.raw_log_write_failed turn_id=%s",
                    turn_id,
                    exc_info=True,
                )

        outcome: RuntimeOutcome
        try:
            provider = self.provider_factory(self.settings)
            tools = build_tools_for_profile(profile, self.settings)
            policy = PermissionPolicy(self.settings.harness_tool_permissions)
            if resume_state is not None:
                saved_context = (
                    resume_state.get("context")
                    if isinstance(resume_state, dict)
                    else None
                )
                if not isinstance(saved_context, dict):
                    raise ValueError("checkpoint is missing serialized context")
                turn_context = TurnContext.from_state(saved_context)
            else:
                history = (
                    load_history_messages(self.repo_sessions, session_id, turn_id)
                    if mode == "resume"
                    else []
                )
                system_prompt = build_system_prompt(
                    role_instruction,
                    workspace=workspace,
                    profile=profile,
                    tool_names=list(tools.keys()),
                )
                turn_context = TurnContext(
                    max_chars=self.settings.harness_max_context_chars,
                    system_prompt=system_prompt,
                    user_prompt=prompt,
                    history=history,
                    compact_threshold_ratio=self.settings.harness_compact_threshold_ratio,
                )
            runtime = AgentRuntime(
                provider=provider,
                tools=tools,
                policy=policy,
                settings=self.settings,
                context=turn_context,
                emit_event=emit_event,
                emit_raw=emit_raw,
                approval_manager=self.approval_manager,
                turn_id=turn_id,
                session_id=session_id,
                workspace=workspace,
                profile=profile,
                abort_signal=abort,
                store=self.store,
                resume_state=resume_state,
            )
            outcome = await self._run_runtime(handle, runtime, abort)
        except ProviderError as exc:
            outcome = RuntimeOutcome(
                status="failed",
                error_type=exc.code or "provider_error",
                error_message=exc.message,
            )
        except ContextLimitError as exc:
            outcome = RuntimeOutcome(
                status="failed",
                error_type="context_limit_exceeded",
                error_message=str(exc),
            )
        except TurnAborted as exc:
            outcome = self._aborted_outcome(exc.reason)
        except asyncio.CancelledError:
            outcome = self._aborted_outcome(abort.reason or "canceled")
        except ValueError as exc:
            outcome = RuntimeOutcome(
                status="failed",
                error_type="harness_config_error",
                error_message=str(exc),
            )
        except Exception as exc:  # noqa: BLE001 - keep turn state consistent
            logger.exception("harness.turn_failed turn_id=%s", turn_id)
            outcome = RuntimeOutcome(
                status="failed",
                error_type="harness_error",
                error_message=str(exc)[:4000],
            )
        outcome = self._with_error_class(outcome)

        if outcome.status == "canceled":
            if (
                self._shutting_down
                or abort.reason == "shutdown"
                or handle.get("cancel_reason") == "shutdown"
            ):
                outcome = self._aborted_outcome("shutdown")
            elif abort.reason == "timeout":
                outcome = self._aborted_outcome("timeout")
            else:
                outcome.error_type = "canceled"
                outcome.error_message = "Turn was canceled by the user."
        elif outcome.status == "failed" and abort.reason == "timeout":
            if outcome.error_type != "timeout":
                outcome = self._aborted_outcome("timeout")

        turn_end_payload = {
            "status": outcome.status,
            "result": outcome.result_text if outcome.status == "succeeded" else None,
            "error_type": outcome.error_type,
            "error_class": outcome.error_class,
            "error_message": outcome.error_message,
            "usage": outcome.usage,
            "iterations": outcome.iterations,
        }
        emit_event(
            AgentEvent(type=TURN_END, turn_id=turn_id, payload=turn_end_payload)
        )

        try:
            current = self.repo_sessions.get_turn(turn_id)
            if current and current["status"] in {
                "starting",
                "running",
                "canceling",
            }:
                if outcome.status == "succeeded":
                    self.repo_sessions.finish_turn(
                        turn_id,
                        session_id,
                        "succeeded",
                        result_text=outcome.result_text,
                        cli_session_id=cli_session_id,
                        usage=outcome.usage,
                        add_result_message=True,
                    )
                else:
                    self.repo_sessions.finish_turn(
                        turn_id,
                        session_id,
                        outcome.status,
                        usage=outcome.usage,
                        error_type=outcome.error_type or "harness_error",
                        error_message=(
                            outcome.error_message or "Coding harness turn failed."
                        )[:4000],
                        add_result_message=False,
                    )
        finally:
            if self.approval_manager is not None:
                try:
                    self.approval_manager.cancel_turn(turn_id, "Turn ended.")
                except Exception:
                    logger.exception(
                        "harness.approval_cleanup_failed turn_id=%s", turn_id
                    )
            try:
                self.repo_harness.delete_checkpoint(turn_id)
            except Exception:
                logger.exception(
                    "harness.checkpoint_delete_failed turn_id=%s", turn_id
                )
            if raw_file is not None:
                try:
                    raw_file.close()
                except OSError:
                    pass

        if outcome.status == "succeeded" and self.on_success is not None:
            try:
                self.on_success(session_id)
            except Exception:
                logger.exception(
                    "harness.memory_notify_failed session_id=%s", session_id
                )

    async def _run_runtime(
        self,
        handle: dict[str, Any],
        runtime: AgentRuntime,
        abort: AbortSignal,
    ) -> RuntimeOutcome:
        task = asyncio.create_task(runtime.run())
        handle["task"] = task
        if handle.get("cancel_requested"):
            reason = handle.get("cancel_reason") or "canceled"
            if not abort.aborted:
                abort.abort(reason)
            if not task.done():
                task.cancel()
        timeout = max(1.0, float(self.settings.harness_timeout_seconds))
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
        except asyncio.CancelledError:
            if not abort.aborted:
                abort.abort("shutdown" if self._shutting_down else "canceled")
            if not task.done():
                task.cancel()
            await self._drain_task(task)
            raise TurnAborted(abort.reason or "canceled")
        if task not in done:
            if not abort.aborted:
                abort.abort("timeout")
            if not task.done():
                task.cancel()
            await self._drain_task(task)
            return RuntimeOutcome(
                status="failed",
                error_type="timeout",
                error_message="Turn exceeded the configured time limit.",
            )
        try:
            return task.result()
        except asyncio.CancelledError:
            reason = abort.reason or ("shutdown" if self._shutting_down else "canceled")
            raise TurnAborted(reason)

    @staticmethod
    async def _drain_task(task: asyncio.Task) -> None:
        try:
            await asyncio.wait({task}, timeout=10.0)
        except asyncio.CancelledError:
            pass
        if task.done():
            try:
                task.result()
            except BaseException:
                pass

    def _aborted_outcome(self, reason: str) -> RuntimeOutcome:
        if reason == "timeout":
            return RuntimeOutcome(
                status="failed",
                error_type="timeout",
                error_message="Turn exceeded the configured time limit.",
                error_class=classify_error("timeout"),
            )
        if reason == "shutdown" or self._shutting_down:
            return RuntimeOutcome(
                status="interrupted",
                error_type="service_stopped",
                error_message="Iris stopped while the turn was active.",
                error_class=classify_error("service_stopped"),
            )
        return RuntimeOutcome(
            status="canceled",
            error_type="canceled",
            error_message="Turn was canceled by the user.",
            error_class=classify_error("canceled"),
        )

    @staticmethod
    def _with_error_class(outcome: RuntimeOutcome) -> RuntimeOutcome:
        if outcome.status == "succeeded":
            outcome.error_class = None
            return outcome
        if not outcome.error_class:
            outcome.error_class = classify_error(outcome.error_type)
        return outcome
