from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import app.harness.runner as harness_runner_module
from app.config import Settings
from app.db import Database
from app.harness.abort import AbortSignal
from app.harness.context import (
    COMPACTED_HISTORY_HEADER,
    TurnContext,
    compact_tool_content,
    serialize_tool_call,
)
from app.harness.errors import (
    classify_error,
    is_transient_provider_error,
)
from app.harness.openai_provider import OpenAICompatibleProvider
from app.harness.permissions import PermissionPolicy
from app.harness.persistence import SqliteHarnessStore
from app.harness.provider import (
    ChatMessage,
    ModelProvider,
    ModelStreamEvent,
    ProviderError,
    ToolCall,
    ToolSchema,
)
from app.harness.runtime import AgentRuntime
from app.harness.tools.base import (
    Tool,
    ToolResult,
)
from app.lifecycle import (
    InvalidTransition,
    is_terminal,
    validate_transition,
)
from app.main import create_app
from app.repository_approvals import ApprovalRepository
from app.repository_harness import HarnessRepository
from app.repository_sessions import SessionRepository
from tests.conftest import (
    HEADERS,
    create_session,
    create_workspace,
    send_and_wait,
    send_message,
    wait_for_turn,
)
from tests.test_harness_sessions import ProviderScript, _text_response


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _make_settings(root: Path, **overrides) -> Settings:
    workspace = root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "README.md").write_text("test workspace\n", encoding="utf-8")
    values = dict(
        data_dir=root / "data",
        db_path=root / "data" / "iris.db",
        claude_command=["claude"],
        execution_backend="coding_harness",
        harness_provider="openai_compatible",
        harness_base_url="http://mock.local/v1",
        harness_api_key="sk-secret",
        harness_model="test-model",
        harness_max_iterations=8,
        harness_timeout_seconds=30,
        harness_max_context_chars=20000,
        harness_tool_output_max_chars=4000,
        harness_tool_permissions={},
        harness_compact_threshold_ratio=0.75,
        harness_provider_max_attempts=2,
        harness_provider_retry_backoff_seconds=0.0,
        harness_tool_max_attempts=3,
        harness_tool_retry_backoff_seconds=0.0,
        harness_tool_retry_max_backoff_seconds=0.0,
        harness_concurrent_tools=True,
        summary_trigger_turns=1000,
        summary_trigger_chars=10_000_000,
        memory_auto_capture="off",
        rollup_worker_enabled=False,
        sse_poll_seconds=0.05,
        approval_timeout_seconds=60,
        scholar_web_enabled=False,
    )
    values.update(overrides)
    return Settings(**values)


class ScriptedProvider(ModelProvider):
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list[ChatMessage]] = []

    async def stream(self, messages, tools, signal=None):
        self.calls.append(list(messages))
        if not self.responses:
            raise AssertionError("provider called more times than scripted")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            produced = item(messages, signal)
            if hasattr(produced, "__aiter__"):
                async for event in produced:
                    yield event
                return
            if inspect.isawaitable(produced):
                produced = await produced
            item = produced
        for event in item:
            yield event


class PartialFailureProvider(ModelProvider):
    def __init__(self):
        self.calls = 0

    async def stream(self, messages, tools, signal=None):
        self.calls += 1
        yield _text("partial")
        raise ProviderError("connection reset", status_code=503)


def _text(text: str) -> ModelStreamEvent:
    return ModelStreamEvent(kind="text_delta", text=text)


def _tool_call(call_id: str, name: str, arguments: dict) -> ModelStreamEvent:
    return ModelStreamEvent(
        kind="tool_call",
        tool_call=ToolCall(
            id=call_id,
            name=name,
            arguments=arguments,
            raw_arguments=json.dumps(arguments, ensure_ascii=False),
        ),
    )


def _done() -> ModelStreamEvent:
    return ModelStreamEvent(kind="done")


class FunctionTool(Tool):
    def __init__(
        self,
        name: str,
        handler,
        *,
        idempotent: bool = False,
        retryable: set[str] | frozenset[str] = frozenset(),
        parameters: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.description = "test tool"
        self.parameters = parameters or {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }
        self.handler = handler
        self.idempotent = idempotent
        self.retryable_error_codes = frozenset(retryable)
        self.calls: list[dict[str, Any]] = []

    async def execute(self, invocation):
        self.calls.append(dict(invocation.arguments))
        result = self.handler(self, invocation)
        if inspect.isawaitable(result):
            result = await result
        return result


def _runtime(
    workspace: Path,
    provider: ModelProvider,
    tools: dict[str, Tool],
    *,
    settings: Settings | None = None,
    context: TurnContext | None = None,
    permissions: dict[str, str] | None = None,
    store: Any | None = None,
    abort: AbortSignal | None = None,
    turn_id: str = "turn-1",
    session_id: str = "session-1",
    approval_manager: Any | None = None,
):
    settings = settings or _make_settings(workspace)
    if context is None:
        context = TurnContext(
            max_chars=settings.harness_max_context_chars,
            system_prompt="system prompt",
            user_prompt="do the task",
            history=[],
            compact_threshold_ratio=settings.harness_compact_threshold_ratio,
        )
    events: list = []
    runtime = AgentRuntime(
        provider=provider,
        tools=tools,
        policy=PermissionPolicy(permissions or {}),
        settings=settings,
        context=context,
        emit_event=events.append,
        emit_raw=lambda _kind, _payload: None,
        approval_manager=approval_manager,
        turn_id=turn_id,
        session_id=session_id,
        workspace=workspace,
        profile="edit",
        abort_signal=abort or AbortSignal(),
        store=store,
    )
    return runtime, events, context


def _make_store(root: Path):
    db = Database(root / "v2.db")
    db.init()
    sessions = SessionRepository(db)
    approvals = ApprovalRepository(db)
    harness = HarnessRepository(db)
    store = SqliteHarnessStore(harness, approvals)

    def add_turn(turn_id: str) -> str:
        session = sessions.create_session("scholar", turn_id, None)
        sessions.create_turn(
            turn_id=turn_id,
            session_id=session["id"],
            role="scholar",
            project_id=None,
            mode="new",
            permission_profile="edit",
            cli_session_id="cli-session",
            context_manifest={},
            raw_log_path=str(root / f"{turn_id}.jsonl"),
            execution_backend="coding_harness",
        )
        sessions.set_turn_running(turn_id, None)
        return session["id"]

    return store, harness, approvals, add_turn


def _install_mock_provider(monkeypatch, script: ProviderScript) -> None:
    def factory(settings: Settings):
        return OpenAICompatibleProvider(
            base_url=settings.harness_base_url,
            api_key=settings.harness_api_key,
            model=settings.harness_model,
            include_stream_usage=settings.harness_stream_usage,
            transport=httpx.MockTransport(script.handler),
        )

    monkeypatch.setattr(harness_runner_module, "create_provider", factory)


@contextmanager
def _running_app(settings: Settings):
    app = create_app(settings)
    client = TestClient(app, base_url="http://127.0.0.1")
    with client:
        yield client, app


def _wait_pending_approval(manager, turn_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    last: list = []
    while time.time() < deadline:
        last = manager.repo.list_pending_for_turn(turn_id)
        for item in last:
            if manager.is_pending(item["id"]):
                return item
        time.sleep(0.02)
    raise AssertionError(f"approval did not become pending: {last}")


def _seed_harness_turn(
    settings: Settings,
    root: Path,
    client: TestClient,
    app,
    *,
    command: str,
    tool_status: str = "pending",
    approval: tuple[str, str] | None = None,
    existing_result: str | None = None,
    call_id: str = "call_1",
) -> dict[str, Any]:
    workspace = root / "workspace"
    project = create_workspace(client, workspace)
    session = create_session(client, project_id=project["id"])
    session_repo = app.state.session_repo
    harness_repo = app.state.harness_repo
    approval_repo = app.state.approval_repo
    turn_id = str(uuid4())
    raw_log_path = (
        settings.data_dir / "session_logs" / session["id"] / f"{turn_id}.jsonl"
    )
    raw_log_path.parent.mkdir(parents=True, exist_ok=True)
    session_repo.create_turn(
        turn_id=turn_id,
        session_id=session["id"],
        role="coding",
        project_id=project["id"],
        mode="new",
        permission_profile="execute",
        cli_session_id=str(uuid4()),
        context_manifest={},
        raw_log_path=str(raw_log_path),
        execution_backend="coding_harness",
    )
    session_repo.add_message(
        session_id=session["id"],
        role="user",
        kind="text",
        content="run the command",
        turn_id=turn_id,
    )
    arguments = {"command": command}
    call = ToolCall(
        id=call_id,
        name="bash",
        arguments=arguments,
        raw_arguments=json.dumps(arguments, ensure_ascii=False),
    )
    context = TurnContext(
        max_chars=settings.harness_max_context_chars,
        system_prompt="system prompt",
        user_prompt="run the command",
        history=[],
        compact_threshold_ratio=settings.harness_compact_threshold_ratio,
    )
    context.append_assistant("Running command.", [call])
    harness_repo.save_checkpoint(
        turn_id,
        {
            "context": context.to_state(),
            "iterations": 1,
            "usage": {"prompt_tokens": 3, "completion_tokens": 1},
            "pending": {
                "assistant_text": "Running command.",
                "tool_calls": [serialize_tool_call(call)],
            },
            "file_versions": {},
        },
    )
    harness_repo.register_tool_calls(
        turn_id,
        [{"id": call_id, "name": "bash", "arguments": arguments}],
        max_attempts=settings.harness_tool_max_attempts,
    )
    if tool_status == "running":
        harness_repo.transition_tool_call(
            turn_id, call_id, "running", attempt=1, set_started=True, reason="seed_inflight"
        )
    elif tool_status == "awaiting_approval":
        harness_repo.transition_tool_call(
            turn_id, call_id, "awaiting_approval", reason="seed_awaiting"
        )
    elif tool_status == "succeeded":
        harness_repo.transition_tool_call(
            turn_id, call_id, "running", attempt=1, set_started=True, reason="seed"
        )
        harness_repo.transition_tool_call(
            turn_id,
            call_id,
            "succeeded",
            attempt=1,
            result_content=existing_result
            or json.dumps({"ok": True, "output": "stored output"}),
            set_ended=True,
            reason="seed",
        )
    approval_id = None
    if approval is not None:
        status, decision = approval
        row = approval_repo.create_approval(
            turn_id=turn_id,
            session_id=session["id"],
            tool_name="bash",
            input_data=arguments,
            status=status,
            decision=decision,
            message="seeded decision",
            decided_by="user" if status != "pending" else None,
            tool_call_id=call_id,
        )
        approval_id = row["id"]
    return {
        "turn_id": turn_id,
        "session_id": session["id"],
        "workspace": workspace,
        "approval_id": approval_id,
        "call_id": call_id,
    }


def _shell_marker(name: str) -> str:
    if os.name == "nt":
        return f'Set-Content -Path "{name}" -Value done; Write-Output done'
    return f'echo done > "{name}"; echo done'


# ----------------------------------------------------------------------
# Lifecycle + context compaction
# ----------------------------------------------------------------------
def test_lifecycle_transition_validation():
    validate_transition("session", None, "active")
    validate_transition("session", "active", "ended")
    validate_transition("turn", None, "starting")
    validate_transition("turn", "starting", "running")
    validate_transition("turn", "starting", "canceling")
    validate_transition("turn", "running", "canceling")
    validate_transition("turn", "canceling", "canceled")
    validate_transition("tool_call", None, "pending")
    validate_transition("tool_call", "pending", "awaiting_approval")
    validate_transition("tool_call", "awaiting_approval", "running")
    validate_transition("tool_call", "running", "retry_wait")
    validate_transition("tool_call", "retry_wait", "running")
    validate_transition("tool_call", "running", "uncertain")
    validate_transition("approval", None, "pending")
    validate_transition("approval", "pending", "allowed")
    validate_transition("approval", "pending", "expired")

    for args in [
        ("session", "active", "active"),
        ("turn", "succeeded", "running"),
        ("turn", "running", "running"),
        ("turn", None, "running"),
        ("tool_call", None, "running"),
        ("tool_call", "succeeded", "running"),
        ("tool_call", "uncertain", "running"),
        ("approval", "allowed", "denied"),
        ("approval", "expired", "pending"),
    ]:
        with pytest.raises(InvalidTransition):
            validate_transition(*args)

    assert is_terminal("turn", "succeeded")
    assert is_terminal("tool_call", "uncertain")
    assert not is_terminal("tool_call", "retry_wait")


def test_context_compaction_preserves_key_information_and_pairing():
    history = [
        ChatMessage(role="user", content="OLD_GOAL_ONE " + "u" * 300),
        ChatMessage(role="assistant", content="OLD_PLAN_ONE " + "a" * 300),
        ChatMessage(role="user", content="OLD_GOAL_TWO " + "v" * 300),
        ChatMessage(role="assistant", content="OLD_ANSWER_TWO " + "b" * 300),
        ChatMessage(role="user", content="OLD_KEEP_GOAL " + "w" * 300),
        ChatMessage(role="assistant", content="OLD_KEEP_ANSWER " + "c" * 300),
    ]
    ctx = TurnContext(
        max_chars=5000,
        system_prompt="SYS",
        user_prompt="current ask",
        history=history,
        compact_threshold_ratio=1.0,
    )
    calls = [
        ToolCall(
            id="c1",
            name="read",
            arguments={"file_path": "src/app.py"},
            raw_arguments='{"file_path":"src/app.py"}',
        ),
        ToolCall(
            id="c2",
            name="bash",
            arguments={"command": "check"},
            raw_arguments='{"command":"check"}',
        ),
    ]
    ctx.append_assistant("", calls)
    ctx.append_tool_result(
        tool_call_id="c1",
        name="read",
        content=json.dumps(
            {
                "ok": True,
                "file_path": "src/app.py",
                "version": "v-123",
                "content": "A" * 1000,
            }
        ),
        max_output_chars=4000,
    )
    ctx.append_tool_result(
        tool_call_id="c2",
        name="bash",
        content=json.dumps(
            {
                "ok": False,
                "exit_code": 2,
                "output": "O" * 1000,
                "error": {
                    "code": "exit_code_nonzero",
                    "message": "command failed",
                },
            }
        ),
        max_output_chars=4000,
    )
    before = ctx.used_chars()
    assert before > 3000

    target = int(ctx.max_chars * 0.55)
    report = ctx.compact(force=True, reason="test", target_ratio=0.55)

    assert report.compacted is True
    assert before > target
    assert report.after_chars < before
    assert report.after_chars <= target
    assert report.compacted_tool_results >= 2
    assert report.summarized_history_units >= 1
    assert ctx.compaction_notes
    assert any("OLD_GOAL_ONE" in note for note in ctx.compaction_notes)
    # Recent history that still fits is kept verbatim rather than summarized.
    assert any(
        "OLD_KEEP_GOAL" in message.content
        for unit in ctx.history_units
        for message in unit
    )

    # Key facts survive in the tool result digests.
    tool_messages = [m for m in ctx.current if m.role == "tool"]
    assert [m.tool_call_id for m in tool_messages] == ["c1", "c2"]
    assistant = next(m for m in ctx.current if m.role == "assistant")
    assert [c.id for c in assistant.tool_calls] == ["c1", "c2"]
    read_digest = json.loads(tool_messages[0].content)
    assert read_digest["compacted"] is True
    assert read_digest["file_path"] == "src/app.py"
    assert read_digest["version"] == "v-123"
    bash_digest = json.loads(tool_messages[1].content)
    assert bash_digest["compacted"] is True
    assert bash_digest["exit_code"] == 2
    assert bash_digest["error"]["code"] == "exit_code_nonzero"

    # The summary message stays in the history prefix before remaining units.
    messages = ctx.messages()
    assert messages[0].role == "system"
    assert messages[1].role == "user"
    assert messages[1].content.startswith(COMPACTED_HISTORY_HEADER)

    state = ctx.to_state()
    restored = TurnContext.from_state(state)
    assert restored.used_chars() == ctx.used_chars()
    assert restored.compaction_notes == ctx.compaction_notes
    assert [m.content for m in restored.messages()] == [
        m.content for m in messages
    ]
    assert [m.tool_call_id for m in restored.current if m.role == "tool"] == [
        "c1",
        "c2",
    ]

    # Small tool payloads are not rewritten.
    small = json.dumps({"ok": True, "content": "short"})
    assert compact_tool_content("read", small) == small


def test_runtime_emits_context_compacted_event(tmp_path: Path):
    big_tool = FunctionTool(
        "read",
        lambda _tool, _inv: ToolResult.succeeded(
            json.dumps(
                {
                    "ok": True,
                    "file_path": "big.py",
                    "version": "v9",
                    "content": "Z" * 480,
                }
            )
        ),
        idempotent=True,
    )
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "read", {}), _done()],
            [_text("done after compaction"), _done()],
        ]
    )
    settings = _make_settings(
        tmp_path,
        harness_max_context_chars=1800,
        harness_compact_threshold_ratio=0.4,
        harness_tool_output_max_chars=2000,
    )
    context = TurnContext(
        max_chars=1800,
        system_prompt="sys",
        user_prompt="goal",
        history=[],
        compact_threshold_ratio=0.4,
    )
    runtime, events, context = _runtime(
        tmp_path,
        provider,
        {"read": big_tool},
        settings=settings,
        context=context,
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded", outcome
    assert outcome.result_text == "done after compaction"
    assert any(event.type == "context_compacted" for event in events)
    assert context.used_chars() <= context.max_chars
    second_messages = provider.calls[1]
    tool_message = next(m for m in second_messages if m.role == "tool")
    payload = json.loads(tool_message.content)
    assert payload["compacted"] is True
    assert payload["file_path"] == "big.py"


# ----------------------------------------------------------------------
# Error classification + model retries
# ----------------------------------------------------------------------
def test_error_classification():
    assert classify_error("provider_config_error") == "config"
    assert classify_error("context_limit_exceeded") == "context_limit"
    assert classify_error("permission_denied") == "permission"
    assert classify_error("tool_crashed") == "tool"
    assert classify_error("max_iterations") == "model_output"
    assert classify_error("service_restart") == "interrupted"
    assert classify_error("canceled") == "canceled"
    assert classify_error("timeout") == "timeout"
    assert classify_error("provider_error", 503) == "transient"
    assert classify_error("provider_error", 400) == "internal"
    assert classify_error("something_unknown") == "internal"
    assert is_transient_provider_error(ProviderError("x", status_code=503))
    assert is_transient_provider_error(
        ProviderError("x", code="rate_limited")
    )
    assert not is_transient_provider_error(
        ProviderError("x", status_code=400)
    )
    assert not is_transient_provider_error(
        ProviderError("x", code="provider_config_error")
    )


def test_provider_retry_success_trace_and_events(client_factory, monkeypatch):
    script = ProviderScript(
        [Exception("temporary upstream failure"), _text_response("after retry")]
    )
    def factory(settings: Settings):
        return OpenAICompatibleProvider(
            base_url=settings.harness_base_url,
            api_key=settings.harness_api_key,
            model=settings.harness_model,
            include_stream_usage=settings.harness_stream_usage,
            transport=httpx.MockTransport(script.handler),
        )

    monkeypatch.setattr(harness_runner_module, "create_provider", factory)
    client, workspace, app = client_factory(
        execution_backend="coding_harness",
        harness_provider="openai_compatible",
        harness_base_url="http://mock.local/v1",
        harness_api_key="sk-secret",
        harness_model="test-model",
        harness_max_iterations=8,
        harness_max_context_chars=20000,
        harness_tool_output_max_chars=4000,
        harness_tool_permissions={},
        harness_provider_retry_backoff_seconds=0.0,
    )
    project = create_workspace(client, workspace)
    session = create_session(client, project_id=project["id"])
    turn = send_and_wait(client, session["id"], "hello", profile="edit")
    assert turn["status"] == "succeeded", turn
    assert turn["result_text"] == "after retry"
    assert turn["execution_backend"] == "coding_harness"

    events = client.get(f"/api/turns/{turn['id']}/events").json()
    kinds = [event["kind"] for event in events]
    assert "model_retry" in kinds
    retry_event = next(e for e in events if e["kind"] == "model_retry")
    assert retry_event["payload"]["attempt"] == 1
    assert retry_event["payload"]["error_class"] == "transient"
    assert events[-1]["kind"] == "turn_end"
    assert events[-1]["payload"]["error_class"] is None

    trace = client.get(f"/api/turns/{turn['id']}/trace").json()
    assert trace["turn"]["id"] == turn["id"]
    assert len(trace["model_calls"]) == 2
    failed_call, ok_call = trace["model_calls"]
    assert failed_call["status"] == "failed"
    assert failed_call["attempt"] == 1
    assert failed_call["error_class"] == "transient"
    assert failed_call["duration_ms"] is not None
    assert failed_call["request"]["messages"][0]["role"] == "system"
    assert ok_call["status"] == "succeeded"
    assert ok_call["attempt"] == 2
    assert ok_call["response_text"] == "after retry"
    assert ok_call["usage"]["total_tokens"] == 15
    assert trace["tool_calls"] == []
    assert trace["approvals"] == []
    turn_transitions = [
        t
        for t in trace["transitions"]
        if t["entity_type"] == "turn" and t["entity_id"] == turn["id"]
    ]
    pairs = [(t["from_state"], t["to_state"]) for t in turn_transitions]
    assert pairs == [
        (None, "starting"),
        ("starting", "running"),
        ("running", "succeeded"),
    ]


def test_provider_config_error_not_retried_and_partial_output_not_retried(
    tmp_path: Path,
):
    provider = ScriptedProvider(
        [ProviderError("bad config", code="provider_config_error")]
    )
    settings = _make_settings(tmp_path, harness_provider_max_attempts=3)
    runtime, events, _context = _runtime(
        tmp_path, provider, {"read": FunctionTool("read", lambda *_: None)},
        settings=settings,
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "failed"
    assert outcome.error_type == "provider_config_error"
    assert outcome.error_class == "config"
    assert len(provider.calls) == 1
    assert not any(e.type == "model_retry" for e in events)

    partial = PartialFailureProvider()
    settings = _make_settings(
        tmp_path, harness_provider_max_attempts=3, harness_provider_retry_backoff_seconds=0.0
    )
    runtime, events, _context = _runtime(
        tmp_path, partial, {"read": FunctionTool("read", lambda *_: None)},
        settings=settings,
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "failed"
    assert outcome.error_type == "provider_error"
    assert outcome.error_class == "transient"
    assert partial.calls == 1
    assert any(
        e.type == "text_delta" and e.payload.get("text") == "partial"
        for e in events
    )
    assert not any(e.type == "model_retry" for e in events)


# ----------------------------------------------------------------------
# Tool retries, idempotency, duplicate execution protection
# ----------------------------------------------------------------------
def test_tool_retry_idempotent_non_idempotent_and_spawn_failed(tmp_path: Path):
    store, harness_repo, _approvals, add_turn = _make_store(tmp_path)
    settings = _make_settings(
        tmp_path,
        harness_tool_max_attempts=3,
        harness_tool_retry_backoff_seconds=0.0,
        harness_tool_retry_max_backoff_seconds=0.0,
    )

    # 1) Idempotent tool retries retryable failures and succeeds on attempt 3.
    flaky_state = {"calls": 0}

    def flaky_handler(_tool, _inv):
        flaky_state["calls"] += 1
        if flaky_state["calls"] < 3:
            return ToolResult.failed("flaky", "temporary failure")
        return ToolResult.succeeded(json.dumps({"ok": True, "value": "done"}))

    flaky_tool = FunctionTool(
        "read", flaky_handler, idempotent=True, retryable={"flaky"}
    )
    add_turn("turn-flaky")
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "read", {}), _done()],
            [_text("finished"), _done()],
        ]
    )
    runtime, events, _ctx = _runtime(
        tmp_path,
        provider,
        {"read": flaky_tool},
        settings=settings,
        store=store,
        turn_id="turn-flaky",
        session_id="sess-flaky",
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded", outcome
    assert flaky_state["calls"] == 3
    retries = [e for e in events if e.type == "tool_retry"]
    assert [e.payload["attempt"] for e in retries] == [1, 2]
    assert [e.payload["next_attempt"] for e in retries] == [2, 3]
    record = harness_repo.get_tool_call("turn-flaky", "c1")
    assert record["status"] == "succeeded"
    assert record["attempt"] == 3
    assert record["ended_at"] is not None
    transitions = harness_repo.list_transitions("tool_call", "turn-flaky:c1")
    pairs = [(t["from_state"], t["to_state"]) for t in transitions]
    assert pairs == [
        (None, "pending"),
        ("pending", "running"),
        ("running", "retry_wait"),
        ("retry_wait", "running"),
        ("running", "retry_wait"),
        ("retry_wait", "running"),
        ("running", "succeeded"),
    ]
    tool_messages = [
        m for m in provider.calls[1] if m.role == "tool"
    ]
    assert json.loads(tool_messages[0].content)["value"] == "done"

    # 2) Non-idempotent tool is not retried even for a retryable error code.
    nonidem_state = {"calls": 0}

    def nonidem_handler(_tool, _inv):
        nonidem_state["calls"] += 1
        return ToolResult.failed("boom", "side-effect uncertain")

    nonidem_tool = FunctionTool(
        "read", nonidem_handler, idempotent=False, retryable={"boom"}
    )
    add_turn("turn-nonidem")
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "read", {}), _done()],
            [_text("gave up"), _done()],
        ]
    )
    runtime, events, _ctx = _runtime(
        tmp_path,
        provider,
        {"read": nonidem_tool},
        settings=settings,
        store=store,
        turn_id="turn-nonidem",
        session_id="sess-nonidem",
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    assert nonidem_state["calls"] == 1
    assert not any(e.type == "tool_retry" for e in events)
    record = harness_repo.get_tool_call("turn-nonidem", "c1")
    assert record["status"] == "failed"
    assert record["attempt"] == 1
    assert record["error_code"] == "boom"

    # 3) spawn_failed is safe to retry even for a non-idempotent tool.
    spawn_state = {"calls": 0}

    def spawn_handler(_tool, _inv):
        spawn_state["calls"] += 1
        if spawn_state["calls"] == 1:
            return ToolResult.failed("spawn_failed", "could not start process")
        return ToolResult.succeeded(json.dumps({"ok": True, "output": "started"}))

    spawn_tool = FunctionTool("read", spawn_handler, idempotent=False)
    add_turn("turn-spawn")
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "read", {}), _done()],
            [_text("started"), _done()],
        ]
    )
    runtime, events, _ctx = _runtime(
        tmp_path,
        provider,
        {"read": spawn_tool},
        settings=settings,
        store=store,
        turn_id="turn-spawn",
        session_id="sess-spawn",
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    assert spawn_state["calls"] == 2
    assert any(e.type == "tool_retry" for e in events)
    record = harness_repo.get_tool_call("turn-spawn", "c1")
    assert record["status"] == "succeeded"
    assert record["attempt"] == 2


def test_duplicate_tool_call_id_is_not_re_executed(tmp_path: Path):
    store, harness_repo, _approvals, add_turn = _make_store(tmp_path)
    add_turn("turn-dup")
    count = {"calls": 0}

    def handler(_tool, _inv):
        count["calls"] += 1
        return ToolResult.succeeded(json.dumps({"ok": True, "n": count["calls"]}))

    tool = FunctionTool("read", handler, idempotent=True)
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "read", {}), _done()],
            [_tool_call("c1", "read", {}), _done()],
            [_text("all done"), _done()],
        ]
    )
    settings = _make_settings(tmp_path)
    runtime, events, _ctx = _runtime(
        tmp_path,
        provider,
        {"read": tool},
        settings=settings,
        store=store,
        turn_id="turn-dup",
        session_id="sess-dup",
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded", outcome
    assert count["calls"] == 1
    assert len(harness_repo.list_tool_calls("turn-dup")) == 1
    transitions = harness_repo.list_transitions("tool_call", "turn-dup:c1")
    pairs = [(t["from_state"], t["to_state"]) for t in transitions]
    assert pairs == [
        (None, "pending"),
        ("pending", "running"),
        ("running", "succeeded"),
    ]
    assert len([e for e in events if e.type == "tool_end"]) == 1
    third_messages = provider.calls[2]
    tool_messages = [m for m in third_messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_messages] == ["c1", "c1"]
    assert all(json.loads(m.content)["n"] == 1 for m in tool_messages)


# ----------------------------------------------------------------------
# Concurrent tool calls and cancellation propagation
# ----------------------------------------------------------------------
def test_concurrent_tool_calls_overlap_and_preserve_result_order(tmp_path: Path):
    started: list[str] = []

    async def barrier_handler(_tool, invocation):
        started.append(invocation.name)
        while len(started) < 2:
            await asyncio.sleep(0.01)
        return ToolResult.succeeded(
            json.dumps({"ok": True, "tool": invocation.name})
        )

    tools = {
        "write": FunctionTool("write", barrier_handler, idempotent=True),
        "read": FunctionTool("read", barrier_handler, idempotent=True),
    }
    provider = ScriptedProvider(
        [
            [
                _tool_call("c_write", "write", {}),
                _tool_call("c_read", "read", {}),
                _done(),
            ],
            [_text("both done"), _done()],
        ]
    )
    settings = _make_settings(tmp_path, harness_concurrent_tools=True)

    async def run():
        runtime, events, _ctx = _runtime(
            tmp_path, provider, tools, settings=settings
        )
        outcome = await asyncio.wait_for(runtime.run(), timeout=5)
        return outcome, events

    outcome, events = asyncio.run(run())
    assert outcome.status == "succeeded", outcome
    assert sorted(started) == ["read", "write"]
    assert len([e for e in events if e.type == "tool_start"]) == 2
    assert len([e for e in events if e.type == "tool_end"]) == 2
    second_messages = provider.calls[1]
    tool_messages = [m for m in second_messages if m.role == "tool"]
    assert [m.tool_call_id for m in tool_messages] == ["c_write", "c_read"]
    assert json.loads(tool_messages[0].content)["tool"] == "write"
    assert json.loads(tool_messages[1].content)["tool"] == "read"


def test_turn_cancel_propagates_to_concurrent_tools(tmp_path: Path):
    store, harness_repo, _approvals, add_turn = _make_store(tmp_path)
    add_turn("turn-cancel")
    started: list[str] = []
    canceled: list[str] = []

    async def blocking_handler(_tool, invocation):
        started.append(invocation.name)
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            canceled.append(invocation.name)
            raise
        return ToolResult.succeeded("{}")

    tools = {
        "read": FunctionTool("read", blocking_handler, idempotent=True),
        "write": FunctionTool("write", blocking_handler, idempotent=True),
    }
    provider = ScriptedProvider(
        [
            [
                _tool_call("c_read", "read", {}),
                _tool_call("c_write", "write", {}),
                _done(),
            ]
        ]
    )
    settings = _make_settings(tmp_path)

    async def run():
        signal = AbortSignal()
        runtime, events, _ctx = _runtime(
            tmp_path,
            provider,
            tools,
            settings=settings,
            store=store,
            abort=signal,
            turn_id="turn-cancel",
            session_id="sess-cancel",
        )
        task = asyncio.create_task(runtime.run())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if len(started) == 2 and len(
                [e for e in events if e.type == "tool_start"]
            ) == 2:
                break
            await asyncio.sleep(0.01)
        assert len(started) == 2
        signal.abort("canceled")
        outcome = await asyncio.wait_for(task, timeout=5)
        return outcome, events

    outcome, events = asyncio.run(run())
    assert outcome.status == "canceled"
    assert outcome.error_type == "canceled"
    assert sorted(canceled) == ["read", "write"]
    assert len(provider.calls) == 1
    errors = [e for e in events if e.type == "tool_error"]
    assert len(errors) == 2
    assert {e.tool_call_id for e in errors} == {"c_read", "c_write"}
    assert all(e.payload["status"] == "canceled" for e in errors)
    records = harness_repo.list_tool_calls("turn-cancel")
    assert {r["tool_call_id"]: r["status"] for r in records} == {
        "c_read": "canceled",
        "c_write": "canceled",
    }
    transitions = harness_repo.list_transitions_for_turn("turn-cancel")
    assert any(
        t["entity_type"] == "tool_call" and t["to_state"] == "canceled"
        for t in transitions
    )


# ----------------------------------------------------------------------
# Restart / approval recovery / uncertain outcomes
# ----------------------------------------------------------------------
def test_restart_expires_pending_approval_and_requests_fresh_one(
    tmp_path: Path, monkeypatch
):
    root = tmp_path / "restart-pending"
    root.mkdir()
    settings = _make_settings(root)
    command = _shell_marker("approved_after_restart.txt")
    with _running_app(settings) as (client, app):
        seeded = _seed_harness_turn(
            settings,
            root,
            client,
            app,
            command=command,
            tool_status="awaiting_approval",
            approval=("pending", None),
        )
        old_approval_id = seeded["approval_id"]
    assert old_approval_id

    script = ProviderScript([_text_response("continued after approval")])
    _install_mock_provider(monkeypatch, script)
    with _running_app(settings) as (client, app):
        manager = app.state.approval_manager
        pending = _wait_pending_approval(manager, seeded["turn_id"])
        assert pending["id"] != old_approval_id
        assert pending["tool_call_id"] == seeded["call_id"]
        decided = client.post(
            f"/api/approvals/{pending['id']}/decide",
            headers=HEADERS,
            json={"decision": "allow"},
        )
        assert decided.status_code == 200, decided.text
        turn = wait_for_turn(client, seeded["turn_id"], timeout=20)
        assert turn["status"] == "succeeded", turn
        assert turn["result_text"] == "continued after approval"
        assert (seeded["workspace"] / "approved_after_restart.txt").exists()

        trace = client.get(f"/api/turns/{seeded['turn_id']}/trace").json()
        approvals = {a["id"]: a for a in trace["approvals"]}
        assert approvals[old_approval_id]["status"] == "expired"
        assert approvals[pending["id"]]["status"] == "allowed"
        tool_call = trace["tool_calls"][0]
        assert tool_call["status"] == "succeeded"
        assert tool_call["approval_id"] == pending["id"]
        assert len(trace["model_calls"]) == 1
        assert trace["model_calls"][0]["status"] == "succeeded"
        approval_transitions = [
            t for t in trace["transitions"] if t["entity_type"] == "approval"
        ]
        assert any(
            t["entity_id"] == old_approval_id
            and t["from_state"] == "pending"
            and t["to_state"] == "expired"
            for t in approval_transitions
        )
        assert any(
            t["entity_id"] == pending["id"]
            and t["to_state"] == "allowed"
            for t in approval_transitions
        )
        events = client.get(f"/api/turns/{seeded['turn_id']}/events").json()
        assert any(e["kind"] == "tool_end" for e in events)
        assert events[-1]["kind"] == "turn_end"


def test_restart_reuses_persisted_allow_and_deny_decisions(
    tmp_path: Path, monkeypatch
):
    # 1) Persisted allow decision is reused without prompting again.
    root_allow = tmp_path / "restart-allow"
    root_allow.mkdir()
    settings_allow = _make_settings(root_allow)
    allow_command = _shell_marker("allowed_once.txt")
    with _running_app(settings_allow) as (client, app):
        seeded = _seed_harness_turn(
            settings_allow,
            root_allow,
            client,
            app,
            command=allow_command,
            tool_status="awaiting_approval",
            approval=("allowed", "allow"),
        )
    script = ProviderScript([_text_response("allowed completed")])
    _install_mock_provider(monkeypatch, script)
    with _running_app(settings_allow) as (client, app):
        turn = wait_for_turn(client, seeded["turn_id"], timeout=20)
        assert turn["status"] == "succeeded", turn
        assert (seeded["workspace"] / "allowed_once.txt").exists()
        assert app.state.approval_repo.list_for_turn(seeded["turn_id"]) == [
            app.state.approval_repo.get_approval(seeded["approval_id"])
        ]
        trace = client.get(f"/api/turns/{seeded['turn_id']}/trace").json()
        tool_call = trace["tool_calls"][0]
        assert tool_call["status"] == "succeeded"
        assert tool_call["approval_id"] == seeded["approval_id"]
        assert len(trace["approvals"]) == 1
        assert trace["approvals"][0]["status"] == "allowed"

    # 2) Persisted deny decision is reused; the tool never runs.
    root_deny = tmp_path / "restart-deny"
    root_deny.mkdir()
    settings_deny = _make_settings(root_deny)
    deny_command = _shell_marker("denied_after_restart.txt")
    with _running_app(settings_deny) as (client, app):
        seeded_deny = _seed_harness_turn(
            settings_deny,
            root_deny,
            client,
            app,
            command=deny_command,
            tool_status="awaiting_approval",
            approval=("denied", "deny"),
        )
    script_deny = ProviderScript([_text_response("denied completed")])
    _install_mock_provider(monkeypatch, script_deny)
    with _running_app(settings_deny) as (client, app):
        turn = wait_for_turn(client, seeded_deny["turn_id"], timeout=20)
        assert turn["status"] == "succeeded", turn
        assert not (seeded_deny["workspace"] / "denied_after_restart.txt").exists()
        trace = client.get(f"/api/turns/{seeded_deny['turn_id']}/trace").json()
        tool_call = trace["tool_calls"][0]
        assert tool_call["status"] == "denied"
        assert tool_call["approval_id"] == seeded_deny["approval_id"]
        assert len(trace["approvals"]) == 1
        assert trace["approvals"][0]["status"] == "denied"
        request_messages = script_deny.requests[0]["messages"]
        tool_messages = [m for m in request_messages if m["role"] == "tool"]
        assert json.loads(tool_messages[0]["content"])["error"]["code"] == (
            "permission_denied"
        )


def test_restart_marks_inflight_tool_uncertain_without_replaying(
    tmp_path: Path, monkeypatch
):
    root = tmp_path / "restart-uncertain"
    root.mkdir()
    settings = _make_settings(root)
    command = _shell_marker("must_not_run.txt")
    with _running_app(settings) as (client, app):
        seeded = _seed_harness_turn(
            settings,
            root,
            client,
            app,
            command=command,
            tool_status="running",
        )

    script = ProviderScript([_text_response("recovered from uncertain")])
    _install_mock_provider(monkeypatch, script)
    with _running_app(settings) as (client, app):
        turn = wait_for_turn(client, seeded["turn_id"], timeout=20)
        assert turn["status"] == "succeeded", turn
        assert turn["result_text"] == "recovered from uncertain"
        assert not (seeded["workspace"] / "must_not_run.txt").exists()
        request_messages = script.requests[0]["messages"]
        tool_messages = [m for m in request_messages if m["role"] == "tool"]
        assert len(tool_messages) == 1
        payload = json.loads(tool_messages[0]["content"])
        assert payload["ok"] is False
        assert payload["error"]["code"] == "tool_outcome_uncertain"

        trace = client.get(f"/api/turns/{seeded['turn_id']}/trace").json()
        tool_call = trace["tool_calls"][0]
        assert tool_call["status"] == "uncertain"
        assert tool_call["error_code"] == "tool_outcome_uncertain"
        transitions = [
            (t["from_state"], t["to_state"])
            for t in trace["transitions"]
            if t["entity_type"] == "tool_call"
        ]
        assert ("running", "uncertain") in transitions
        events = client.get(f"/api/turns/{seeded['turn_id']}/events").json()
        error = next(e for e in events if e["kind"] == "tool_error")
        assert error["payload"]["status"] == "uncertain"
        assert error["payload"]["error"]["code"] == "tool_outcome_uncertain"
        assert any(e["kind"] == "turn_end" for e in events)


def test_restart_reuses_succeeded_tool_result_without_re_executing(
    tmp_path: Path, monkeypatch
):
    root = tmp_path / "restart-succeeded"
    root.mkdir()
    settings = _make_settings(root)
    command = _shell_marker("must_not_run_succeeded.txt")
    stored = json.dumps({"ok": True, "output": "cached output marker"})
    with _running_app(settings) as (client, app):
        seeded = _seed_harness_turn(
            settings,
            root,
            client,
            app,
            command=command,
            tool_status="succeeded",
            existing_result=stored,
        )

    script = ProviderScript([_text_response("used cached result")])
    _install_mock_provider(monkeypatch, script)
    with _running_app(settings) as (client, app):
        turn = wait_for_turn(client, seeded["turn_id"], timeout=20)
        assert turn["status"] == "succeeded", turn
        assert not (seeded["workspace"] / "must_not_run_succeeded.txt").exists()
        request_messages = script.requests[0]["messages"]
        tool_messages = [m for m in request_messages if m["role"] == "tool"]
        assert len(tool_messages) == 1
        assert "cached output marker" in tool_messages[0]["content"]
        trace = client.get(f"/api/turns/{seeded['turn_id']}/trace").json()
        assert len(trace["tool_calls"]) == 1
        assert trace["tool_calls"][0]["status"] == "succeeded"
        assert trace["tool_calls"][0]["attempt"] == 1
        transitions = [
            (t["from_state"], t["to_state"])
            for t in trace["transitions"]
            if t["entity_type"] == "tool_call"
        ]
        assert transitions == [
            (None, "pending"),
            ("pending", "running"),
            ("running", "succeeded"),
        ]
