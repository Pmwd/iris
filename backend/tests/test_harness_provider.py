from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app.config import Settings, load_settings, normalize_execution_backend
from app.harness.abort import AbortSignal
from app.harness.openai_provider import OpenAICompatibleProvider
from app.harness.provider import (
    ChatMessage,
    ProviderAborted,
    ProviderConfigError,
    ProviderError,
    ToolCall,
    ToolSchema,
)
from app.harness.provider_factory import create_provider


def _sse_response(chunks: list[object]) -> bytes:
    lines: list[str] = []
    for chunk in chunks:
        if isinstance(chunk, str):
            lines.append(f"data: {chunk}")
        else:
            lines.append("data: " + json.dumps(chunk, ensure_ascii=False))
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode("utf-8")


def _collect(provider, messages, tools, signal=None):
    async def run():
        events = []
        async for event in provider.stream(messages, tools, signal):
            events.append(event)
        return events

    return asyncio.run(run())


def _sample_messages() -> list[ChatMessage]:
    return [
        ChatMessage(role="system", content="system prompt"),
        ChatMessage(role="user", content="please read a.txt"),
        ChatMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name="read",
                    arguments={"file_path": "a.txt"},
                    raw_arguments='{"file_path": "a.txt"}',
                )
            ],
        ),
        ChatMessage(
            role="tool",
            tool_call_id="call_1",
            name="read",
            content='{"ok": true, "content": "hi"}',
        ),
    ]


def _read_schema() -> ToolSchema:
    return ToolSchema(
        name="read",
        description="Read a file",
        parameters={
            "type": "object",
            "properties": {"file_path": {"type": "string"}},
            "required": ["file_path"],
            "additionalProperties": False,
        },
    )


def test_openai_provider_streams_text_tool_calls_usage_and_encodes_request():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content.decode("utf-8"))
        body = _sse_response(
            [
                {"choices": [{"delta": {"content": "Hel"}}]},
                {"choices": [{"delta": {"content": "lo"}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "read",
                                            "arguments": '{"file_',
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {
                                            "arguments": 'path": "a.txt"}'
                                        },
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 11,
                        "completion_tokens": 7,
                        "total_tokens": 18,
                    },
                },
            ]
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body,
        )

    provider = OpenAICompatibleProvider(
        base_url="http://mock.local/v1",
        api_key="sk-test",
        model="test-model",
        temperature=0.2,
        max_tokens=128,
        transport=httpx.MockTransport(handler),
    )
    events = _collect(provider, _sample_messages(), [_read_schema()])

    assert captured["url"] == "http://mock.local/v1/chat/completions"
    assert captured["headers"]["authorization"] == "Bearer sk-test"
    body = captured["body"]
    assert body["model"] == "test-model"
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == 128
    assert body["tools"][0]["type"] == "function"
    assert body["tools"][0]["function"]["name"] == "read"
    assert body["tools"][0]["function"]["parameters"]["required"] == ["file_path"]
    assert body["messages"][0] == {"role": "system", "content": "system prompt"}
    assert body["messages"][2]["tool_calls"][0]["id"] == "call_1"
    assert body["messages"][2]["tool_calls"][0]["function"]["arguments"] == (
        '{"file_path": "a.txt"}'
    )
    assert body["messages"][3] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": '{"ok": true, "content": "hi"}',
    }

    kinds = [event.kind for event in events]
    assert [event.text for event in events if event.kind == "text_delta"] == [
        "Hel",
        "lo",
    ]
    tool_events = [event for event in events if event.kind == "tool_call"]
    assert len(tool_events) == 1
    call = tool_events[0].tool_call
    assert call is not None
    assert call.id == "call_1"
    assert call.name == "read"
    assert call.arguments == {"file_path": "a.txt"}
    assert call.parse_error is None
    usage_events = [event for event in events if event.kind == "usage"]
    assert usage_events[0].usage == {
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    }
    assert events[-1].kind == "done"
    assert events[-1].finish_reason == "tool_calls"
    assert kinds[-1] == "done"


def test_openai_provider_supports_non_stream_json_response():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": "answer",
                            "tool_calls": [
                                {
                                    "id": "call_9",
                                    "type": "function",
                                    "function": {
                                        "name": "read",
                                        "arguments": '{"file_path": "a.txt"}',
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 4,
                    "total_tokens": 7,
                },
            },
        )

    provider = OpenAICompatibleProvider(
        base_url="http://mock.local/v1/chat/completions",
        api_key=None,
        model="m",
        include_stream_usage=False,
        transport=httpx.MockTransport(handler),
    )
    assert provider.endpoint == "http://mock.local/v1/chat/completions"
    events = _collect(provider, [ChatMessage(role="user", content="hi")], [])
    assert [e.text for e in events if e.kind == "text_delta"] == ["answer"]
    call = next(e.tool_call for e in events if e.kind == "tool_call")
    assert call.id == "call_9"
    assert call.arguments == {"file_path": "a.txt"}
    assert next(e.usage for e in events if e.kind == "usage")["total_tokens"] == 7
    assert events[-1].kind == "done"
    assert events[-1].finish_reason == "tool_calls"


def test_openai_provider_http_error_and_abort():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text='{"error": "bad key"}')

    provider = OpenAICompatibleProvider(
        base_url="http://mock.local/v1",
        api_key="sk-bad",
        model="m",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(ProviderError) as excinfo:
        _collect(provider, [ChatMessage(role="user", content="hi")], [])
    assert excinfo.value.status_code == 401
    assert "401" in excinfo.value.message

    signal = AbortSignal()
    signal.abort("canceled")
    with pytest.raises(ProviderAborted):
        _collect(
            provider,
            [ChatMessage(role="user", content="hi")],
            [],
            signal=signal,
        )


def test_provider_factory_config_and_backend_aliases(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path,
        db_path=tmp_path / "iris.db",
        claude_command=["claude"],
        harness_provider="openai_compatible",
        harness_base_url="http://mock.local/v1",
        harness_model="m",
    )
    provider = create_provider(settings)
    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.endpoint == "http://mock.local/v1/chat/completions"

    bad = Settings(
        data_dir=tmp_path,
        db_path=tmp_path / "iris.db",
        claude_command=["claude"],
        harness_provider="unknown",
    )
    with pytest.raises(ProviderConfigError):
        create_provider(bad)

    empty = Settings(
        data_dir=tmp_path,
        db_path=tmp_path / "iris.db",
        claude_command=["claude"],
        harness_base_url="",
    )
    with pytest.raises(ProviderConfigError):
        create_provider(empty)

    assert normalize_execution_backend("claude_cli") == "claude_cli"
    assert normalize_execution_backend("sdk") == "claude_cli"
    assert normalize_execution_backend("coding_harness") == "coding_harness"
    assert normalize_execution_backend("harness") == "coding_harness"
    assert normalize_execution_backend("cli") == "cli"
    assert normalize_execution_backend("nonsense") == "cli"


def test_load_settings_harness_env_and_permission_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("IRIS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("IRIS_EXECUTION_BACKEND", "coding_harness")
    monkeypatch.setenv("IRIS_HARNESS_PROVIDER", "openai_compatible")
    monkeypatch.setenv("IRIS_HARNESS_BASE_URL", "http://mock.local/v1")
    monkeypatch.setenv("IRIS_HARNESS_API_KEY", "sk-secret")
    monkeypatch.setenv("IRIS_HARNESS_MODEL", "test-model")
    monkeypatch.setenv("IRIS_HARNESS_MAX_ITERATIONS", "4")
    monkeypatch.setenv("IRIS_HARNESS_TIMEOUT_SECONDS", "42")
    monkeypatch.setenv("IRIS_HARNESS_MAX_CONTEXT_CHARS", "9000")
    monkeypatch.setenv("IRIS_HARNESS_TOOL_OUTPUT_MAX_CHARS", "2000")
    monkeypatch.setenv("IRIS_HARNESS_TOOL_PERMISSIONS", '{"bash": "ask", "read": "allow"}')

    settings = load_settings()
    assert settings.execution_backend == "coding_harness"
    assert settings.harness_base_url == "http://mock.local/v1"
    assert settings.harness_api_key == "sk-secret"
    assert settings.harness_model == "test-model"
    assert settings.harness_max_iterations == 4
    assert settings.harness_timeout_seconds == 42
    assert settings.harness_max_context_chars == 9000
    assert settings.harness_tool_output_max_chars == 2000
    assert settings.harness_tool_permissions == {"bash": "ask", "read": "allow"}

    for raw in (
        '{"bash": "sometimes"}',
        '{"unknown_tool": "allow"}',
        "not-json",
        '["bash"]',
    ):
        monkeypatch.setenv("IRIS_HARNESS_TOOL_PERMISSIONS", raw)
        with pytest.raises(ValueError):
            load_settings()
