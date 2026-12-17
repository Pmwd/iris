from __future__ import annotations

import asyncio
import inspect
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.harness.abort import AbortSignal
from app.harness.context import (
    CONTEXT_TRIMMED_TOOL_RESULT,
    TOOL_OUTPUT_TRUNCATION_MARKER,
    ContextLimitError,
    TurnContext,
    build_system_prompt,
)
from app.harness.permissions import (
    PermissionPolicy,
    destructive_command_reason,
)
from app.harness.provider import (
    ChatMessage,
    ModelProvider,
    ModelStreamEvent,
    ProviderAborted,
    ProviderError,
    ToolCall,
    ToolSchema,
)
from app.harness.runtime import AgentRuntime
from app.harness.tools.base import (
    CANCELED,
    SUCCEEDED,
    Tool,
    ToolError,
    ToolResult,
)
from app.harness.tools.registry import build_tools_for_profile


class ScriptedProvider(ModelProvider):
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list[ChatMessage]] = []
        self.schemas: list[list[ToolSchema]] = []
        self.signals = []

    async def stream(self, messages, tools, signal=None):
        self.calls.append(list(messages))
        self.schemas.append(list(tools))
        self.signals.append(signal)
        if not self.responses:
            raise AssertionError("provider called more times than scripted")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            produced = response(messages, signal)
            if hasattr(produced, "__aiter__"):
                async for event in produced:
                    yield event
                return
            if inspect.isawaitable(produced):
                produced = await produced
            response = produced
        for event in response:
            yield event


def _settings(tmp_path: Path, **overrides) -> Settings:
    values = dict(
        data_dir=tmp_path / "data",
        db_path=tmp_path / "data" / "iris.db",
        claude_command=["claude"],
        harness_max_iterations=6,
        harness_timeout_seconds=30,
        harness_max_context_chars=20000,
        harness_tool_output_max_chars=16000,
        harness_max_file_bytes=1_000_000,
        harness_bash_timeout_seconds=10,
        harness_tool_permissions={},
    )
    values.update(overrides)
    return Settings(**values)


def _tool_call(call_id: str, name: str, arguments: dict, **kwargs) -> ModelStreamEvent:
    raw = kwargs.pop("raw_arguments", json.dumps(arguments, ensure_ascii=False))
    return ModelStreamEvent(
        kind="tool_call",
        tool_call=ToolCall(
            id=call_id,
            name=name,
            arguments=arguments,
            raw_arguments=raw,
            parse_error=kwargs.pop("parse_error", None),
        ),
    )


def _done(finish_reason: str | None = None) -> ModelStreamEvent:
    return ModelStreamEvent(kind="done", finish_reason=finish_reason)


def _text(text: str) -> ModelStreamEvent:
    return ModelStreamEvent(kind="text_delta", text=text)


def _usage(prompt: int, completion: int) -> ModelStreamEvent:
    return ModelStreamEvent(
        kind="usage",
        usage={
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    )


def _make_runtime(
    tmp_path: Path,
    provider: ModelProvider,
    *,
    profile: str = "edit",
    permissions: dict[str, str] | None = None,
    settings: Settings | None = None,
    user_prompt: str = "do the task",
    tools_override: dict[str, Tool] | None = None,
    approval_manager=None,
    signal: AbortSignal | None = None,
    max_chars: int | None = None,
):
    settings = settings or _settings(tmp_path)
    tools = (
        tools_override
        if tools_override is not None
        else build_tools_for_profile(profile, settings)
    )
    system_prompt = build_system_prompt(
        "Role instruction",
        workspace=tmp_path,
        profile=profile,
        tool_names=list(tools),
    )
    context = TurnContext(
        max_chars=max_chars or settings.harness_max_context_chars,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        history=[],
    )
    events = []
    raw_events = []
    abort = signal or AbortSignal()
    runtime = AgentRuntime(
        provider=provider,
        tools=tools,
        policy=PermissionPolicy(permissions or {}),
        settings=settings,
        context=context,
        emit_event=events.append,
        emit_raw=lambda kind, payload: raw_events.append((kind, payload)),
        approval_manager=approval_manager,
        turn_id="turn-1",
        session_id="session-1",
        workspace=tmp_path,
        profile=profile,
        abort_signal=abort,
    )
    return runtime, events, raw_events, abort, context


def test_agent_loop_calls_tools_feeds_results_and_emits_events(tmp_path: Path):
    provider = ScriptedProvider(
        [
            [
                _text("Writing. "),
                _tool_call(
                    "c1",
                    "write",
                    {"file_path": "out.txt", "content": "first\n"},
                ),
                _usage(10, 2),
                _done("tool_calls"),
            ],
            [
                _tool_call(
                    "c2",
                    "edit",
                    {
                        "file_path": "out.txt",
                        "old_string": "first",
                        "new_string": "second",
                    },
                ),
                _done("tool_calls"),
            ],
            [_text("All"), _text(" done"), _usage(5, 1), _done("stop")],
        ]
    )
    runtime, events, _raw, _abort, _context = _make_runtime(
        tmp_path, provider, profile="edit"
    )
    outcome = asyncio.run(runtime.run())

    assert outcome.status == "succeeded"
    assert outcome.result_text == "All done"
    assert outcome.iterations == 3
    assert outcome.usage == {
        "prompt_tokens": 15,
        "completion_tokens": 3,
        "total_tokens": 18,
    }
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "second\n"

    types = [event.type for event in events]
    assert "text_delta" in types
    assert types.count("tool_start") == 2
    assert types.count("tool_end") == 2
    assert types.count("tool_error") == 0
    assert all(event.turn_id == "turn-1" for event in events)
    assert all(
        event.tool_call_id in {"c1", "c2"}
        for event in events
        if event.type.startswith("tool_")
    )
    starts = [event for event in events if event.type == "tool_start"]
    assert starts[0].tool_call_id == "c1"
    assert starts[0].payload["name"] == "write"
    assert starts[0].payload["arguments"]["file_path"] == "out.txt"
    ends = [event for event in events if event.type == "tool_end"]
    assert ends[0].tool_call_id == "c1"
    assert ends[0].payload["status"] == "succeeded"
    assert json.loads(ends[0].payload["result"])["created"] is True
    assert ends[1].tool_call_id == "c2"
    assert json.loads(ends[1].payload["result"])["replacements"] == 1
    text = "".join(
        event.payload["text"] for event in events if event.type == "text_delta"
    )
    assert "Writing." in text and text.endswith("All done")

    assert [schema.name for schema in provider.schemas[0]] == [
        "read",
        "write",
        "edit",
    ]
    second_call_messages = provider.calls[1]
    assistant = next(
        message for message in second_call_messages if message.role == "assistant"
    )
    assert assistant.tool_calls[0].id == "c1"
    tool_result = next(
        message for message in second_call_messages if message.role == "tool"
    )
    assert tool_result.tool_call_id == "c1"
    assert json.loads(tool_result.content)["created"] is True
    third_call_messages = provider.calls[2]
    tool_messages = [
        message for message in third_call_messages if message.role == "tool"
    ]
    assert [m.tool_call_id for m in tool_messages] == ["c1", "c2"]
    assert json.loads(tool_messages[1].content)["replacements"] == 1


def test_unknown_tool_invalid_arguments_parse_errors_and_tool_errors_feed_back(
    tmp_path: Path,
):
    provider = ScriptedProvider(
        [
            [
                _tool_call("c1", "nope", {}),
                _tool_call(
                    "c2",
                    "read",
                    {},
                    raw_arguments="{bad json",
                    parse_error="invalid JSON arguments: Expecting property name",
                ),
                _tool_call("c3", "read", {}),
                _tool_call("c4", "read", {"file_path": "missing.txt"}),
                _done("tool_calls"),
            ],
            [_text("recovered"), _done("stop")],
        ]
    )
    runtime, events, _raw, _abort, _context = _make_runtime(
        tmp_path, provider, profile="read_only"
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    assert outcome.result_text == "recovered"

    errors = [event for event in events if event.type == "tool_error"]
    assert [event.tool_call_id for event in errors] == ["c1", "c2", "c3", "c4"]
    assert all(event.payload["status"] == "failed" for event in errors)
    assert [event.payload["error"]["code"] for event in errors] == [
        "unknown_tool",
        "invalid_arguments",
        "invalid_arguments",
        "not_found",
    ]
    assert errors[0].payload["error"]["message"].find("Available tools") >= 0

    messages = provider.calls[1]
    tool_messages = [message for message in messages if message.role == "tool"]
    assert [message.tool_call_id for message in tool_messages] == [
        "c1",
        "c2",
        "c3",
        "c4",
    ]
    for message in tool_messages:
        payload = json.loads(message.content)
        assert payload["ok"] is False
        assert "error" in payload
    assert json.loads(tool_messages[2].content)["error"]["code"] == "invalid_arguments"


def test_permission_deny_ask_allow_and_destructive_guard(tmp_path: Path):
    def marker_command(name: str) -> str:
        if os.name == "nt":
            return f'Set-Content -Path "{name}" -Value x'
        return f'echo x > "{name}"'

    # 1) policy deny: no approval prompt, tool denied, model still gets a result.
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "bash", {"command": marker_command("denied.txt")}), _done()],
            [_text("understood"), _done()],
        ]
    )
    runtime, events, raw, _abort, _ctx = _make_runtime(
        tmp_path,
        provider,
        profile="execute",
        permissions={"bash": "deny"},
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    assert not (tmp_path / "denied.txt").exists()
    error = next(event for event in events if event.type == "tool_error")
    assert error.payload["status"] == "denied"
    assert error.payload["error"]["code"] == "permission_denied"
    assert raw == []

    # 2) destructive bash guard blocks even when configured allow.
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "bash", {"command": "rm -rf /"}), _done()],
            [_text("blocked"), _done()],
        ]
    )
    runtime, events, _raw, _abort, _ctx = _make_runtime(
        tmp_path,
        provider,
        profile="execute",
        permissions={"bash": "allow"},
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    error = next(event for event in events if event.type == "tool_error")
    assert error.payload["status"] == "denied"
    assert error.payload["error"]["code"] == "command_denied"

    # 3) ask without an approval manager fails closed.
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "bash", {"command": marker_command("nope.txt")}), _done()],
            [_text("no approval"), _done()],
        ]
    )
    runtime, events, _raw, _abort, _ctx = _make_runtime(
        tmp_path,
        provider,
        profile="execute",
        permissions={},
        approval_manager=None,
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    assert not (tmp_path / "nope.txt").exists()
    error = next(event for event in events if event.type == "tool_error")
    assert error.payload["error"]["code"] == "approval_unavailable"

    # 4) ask -> approval bridge deny.
    class FakeApprovalManager:
        def __init__(self, behavior):
            self.behavior = behavior
            self.requests = []
            self.canceled = []

        async def request(self, **kwargs):
            self.requests.append(kwargs)
            kwargs["emit"](
                "approval.requested",
                {
                    "approval_id": "a1",
                    "turn_id": kwargs["turn_id"],
                    "session_id": kwargs["session_id"],
                    "tool_name": kwargs["tool_name"],
                    "input": kwargs["input_data"],
                    "status": "pending",
                },
            )
            return self.behavior

        def cancel_turn(self, turn_id, message=""):
            self.canceled.append((turn_id, message))

    deny_manager = FakeApprovalManager(
        {"behavior": "deny", "message": "User denied this action."}
    )
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "bash", {"command": marker_command("ask-deny.txt")}), _done()],
            [_text("denied"), _done()],
        ]
    )
    runtime, events, raw, _abort, _ctx = _make_runtime(
        tmp_path,
        provider,
        profile="execute",
        permissions={},
        approval_manager=deny_manager,
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    assert not (tmp_path / "ask-deny.txt").exists()
    assert len(deny_manager.requests) == 1
    request = deny_manager.requests[0]
    assert request["tool_name"] == "bash"
    assert request["input_data"] == {"command": marker_command("ask-deny.txt")}
    assert request["turn_id"] == "turn-1"
    assert request["session_id"] == "session-1"
    assert raw and raw[0][0] == "approval.requested"
    error = next(event for event in events if event.type == "tool_error")
    assert error.payload["status"] == "denied"
    assert error.payload["error"]["code"] == "permission_denied"

    # 5) ask -> approval bridge allow; bash output streams via tool_update.
    if os.name == "nt":
        echo_command = 'Write-Output "approved-output"'
    else:
        echo_command = 'echo "approved-output"'
    allow_manager = FakeApprovalManager({"behavior": "allow", "message": ""})
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "bash", {"command": echo_command}), _done()],
            [_text("done"), _done()],
        ]
    )
    runtime, events, raw, _abort, _ctx = _make_runtime(
        tmp_path,
        provider,
        profile="execute",
        permissions={},
        approval_manager=allow_manager,
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    assert len(allow_manager.requests) == 1
    assert raw and raw[0][0] == "approval.requested"
    end = next(event for event in events if event.type == "tool_end")
    assert end.payload["status"] == "succeeded"
    assert "approved-output" in json.loads(end.payload["result"])["output"]
    updates = [event for event in events if event.type == "tool_update"]
    assert updates
    assert all(event.tool_call_id == "c1" for event in updates)
    assert any(
        "approved-output" in str(event.payload.get("text", ""))
        for event in updates
    )

    assert destructive_command_reason("rm -rf /") is not None
    assert destructive_command_reason("Remove-Item -Recurse -Force C:\\") is not None
    assert destructive_command_reason("echo hi") is None


def test_iteration_limit_empty_response_and_provider_errors(tmp_path: Path):
    # max_iterations reached.
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "read", {"file_path": "missing.txt"}), _done()],
            [_tool_call("c2", "read", {"file_path": "missing.txt"}), _done()],
            AssertionError("provider should not be called again"),
        ]
    )
    runtime, events, _raw, _abort, _ctx = _make_runtime(
        tmp_path,
        provider,
        profile="read_only",
        settings=_settings(tmp_path, harness_max_iterations=2),
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "failed"
    assert outcome.error_type == "max_iterations"
    assert outcome.iterations == 2
    assert len(provider.calls) == 2
    assert len([e for e in events if e.type == "tool_error"]) == 2

    # Empty response.
    provider = ScriptedProvider([[_done("stop")]])
    runtime, _events, _raw, _abort, _ctx = _make_runtime(
        tmp_path, provider, profile="read_only"
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "failed"
    assert outcome.error_type == "empty_response"

    # Provider error: a transient error is retried once, then surfaced.
    provider = ScriptedProvider(
        [
            ProviderError("server exploded", status_code=500),
            ProviderError("server exploded", status_code=500),
        ]
    )
    runtime, _events, _raw, _abort, _ctx = _make_runtime(
        tmp_path,
        provider,
        profile="read_only",
        settings=_settings(tmp_path, harness_provider_retry_backoff_seconds=0.0),
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "failed"
    assert outcome.error_type == "provider_error"
    assert outcome.error_message == "server exploded"

    # Provider config error code is preserved.
    provider = ScriptedProvider(
        [ProviderError("bad config", code="provider_config_error")]
    )
    runtime, _events, _raw, _abort, _ctx = _make_runtime(
        tmp_path, provider, profile="read_only"
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "failed"
    assert outcome.error_type == "provider_config_error"


def test_tool_crash_and_context_limits(tmp_path: Path):
    class CrashingTool(Tool):
        name = "read"
        description = "always crashes"
        parameters = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }

        async def execute(self, invocation):
            raise RuntimeError("boom")

    provider = ScriptedProvider(
        [
            [_tool_call("c1", "read", {}), _done()],
            [_text("survived"), _done()],
        ]
    )
    settings = _settings(tmp_path)
    runtime, events, _raw, _abort, _ctx = _make_runtime(
        tmp_path,
        provider,
        settings=settings,
        tools_override={"read": CrashingTool()},
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    error = next(event for event in events if event.type == "tool_error")
    assert error.payload["status"] == "failed"
    assert error.payload["error"]["code"] == "tool_crashed"

    # Tool result content is truncated before being sent back to the model.
    (tmp_path / "big.txt").write_text("z" * 500, encoding="utf-8", newline="")
    provider = ScriptedProvider(
        [
            [_tool_call("c1", "read", {"file_path": "big.txt"}), _done()],
            [_text("read it"), _done()],
        ]
    )
    settings = _settings(tmp_path, harness_tool_output_max_chars=120)
    runtime, _events, _raw, _abort, _ctx = _make_runtime(
        tmp_path, provider, profile="read_only", settings=settings
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    tool_message = next(
        message for message in provider.calls[1] if message.role == "tool"
    )
    assert len(tool_message.content) == 120
    assert tool_message.content.endswith(TOOL_OUTPUT_TRUNCATION_MARKER)


def test_turn_context_trims_history_tool_results_and_limits():
    system = build_system_prompt(
        "role", workspace=Path("."), profile="edit", tool_names=["read"]
    )
    user = "current question"
    old_user = ChatMessage(role="user", content="old question " * 5)
    old_assistant = ChatMessage(role="assistant", content="old answer " * 5)
    new_user = ChatMessage(role="user", content="new question")
    new_assistant = ChatMessage(role="assistant", content="new answer")
    overhead = (
        ChatMessage(role="system", content=system).char_size()
        + ChatMessage(role="user", content=user).char_size()
    )
    newest = new_user.char_size() + new_assistant.char_size()
    ctx = TurnContext(
        max_chars=overhead + newest + 5,
        system_prompt=system,
        user_prompt=user,
        history=[old_user, old_assistant, new_user, new_assistant],
    )
    assert [m.content for m in ctx.history] == ["new question", "new answer"]
    assert ctx.used_chars() <= ctx.max_chars

    big = TurnContext(
        max_chars=10000,
        system_prompt=system,
        user_prompt=user,
        history=[],
    )
    big.append_assistant(
        "",
        [ToolCall(id="call_1", name="bash", arguments={}, raw_arguments="{}")],
    )
    truncated = big.append_tool_result(
        tool_call_id="call_1",
        name="bash",
        content="y" * 500,
        max_output_chars=400,
    )
    assert len(truncated) == 400
    assert truncated.endswith(TOOL_OUTPUT_TRUNCATION_MARKER)
    before = big.used_chars()
    big.max_chars = before - 100
    big.append_assistant("", [])
    tool_message = next(m for m in big.current if m.role == "tool")
    assert tool_message.content == CONTEXT_TRIMMED_TOOL_RESULT
    assert big.used_chars() <= big.max_chars

    with pytest.raises(ContextLimitError):
        TurnContext(
            max_chars=10,
            system_prompt="a long system prompt",
            user_prompt="a long user prompt",
            history=[],
        )


def test_text_delta_coalescing_and_cancel_during_stream(tmp_path: Path):
    provider = ScriptedProvider(
        [
            [_text("a") for _ in range(100)] + [_done("stop")],
        ]
    )
    runtime, events, _raw, _abort, _ctx = _make_runtime(
        tmp_path, provider, profile="read_only"
    )
    outcome = asyncio.run(runtime.run())
    assert outcome.status == "succeeded"
    assert outcome.result_text == "a" * 100
    text_events = [event for event in events if event.type == "text_delta"]
    assert "".join(event.payload["text"] for event in text_events) == "a" * 100
    assert len(text_events) <= 3

    class SlowProvider(ModelProvider):
        async def stream(self, messages, tools, signal=None):
            yield _text("partial")
            for _ in range(200):
                if signal is not None and signal.aborted:
                    raise ProviderAborted()
                await asyncio.sleep(0.01)
            yield _text("never")
            yield _done()

    async def cancel_run():
        signal = AbortSignal()
        runtime, events, _raw, _abort, _ctx = _make_runtime(
            tmp_path, SlowProvider(), profile="read_only", signal=signal
        )
        task = asyncio.create_task(runtime.run())
        await asyncio.sleep(0.05)
        signal.abort("canceled")
        outcome = await asyncio.wait_for(task, timeout=5)
        return outcome, events

    outcome, events = asyncio.run(cancel_run())
    assert outcome.status == "canceled"
    assert outcome.error_type == "canceled"
    text = "".join(
        event.payload["text"] for event in events if event.type == "text_delta"
    )
    assert text == "partial"


def test_cancel_during_tool_emits_canceled_error_and_reraises(tmp_path: Path):
    class SlowTool(Tool):
        name = "read"
        description = "sleeps"
        parameters = {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        }

        async def execute(self, invocation):
            await asyncio.sleep(30)
            return ToolResult.succeeded("{}")

    provider = ScriptedProvider(
        [[_tool_call("c1", "read", {}), _done()]]
    )

    async def run():
        runtime, events, _raw, _abort, _ctx = _make_runtime(
            tmp_path,
            provider,
            settings=_settings(tmp_path),
            tools_override={"read": SlowTool()},
        )
        task = asyncio.create_task(runtime.run())
        for _ in range(100):
            if any(event.type == "tool_start" for event in events):
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return events

    events = asyncio.run(run())
    assert any(event.type == "tool_start" for event in events)
    error = next(event for event in events if event.type == "tool_error")
    assert error.payload["status"] == "canceled"
    assert error.payload["error"]["code"] == "canceled"
