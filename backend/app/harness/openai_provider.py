from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator
from uuid import uuid4

import httpx

from .abort import AbortSignal
from .provider import (
    ChatMessage,
    ModelProvider,
    ModelStreamEvent,
    ProviderAborted,
    ProviderConfigError,
    ProviderError,
    ToolCall,
    ToolSchema,
)

logger = logging.getLogger("iris.harness.provider")


def _parse_tool_arguments(raw: Any) -> tuple[dict[str, Any], str | None, str]:
    """Parse JSON arguments into an object, preserving the raw text."""
    if isinstance(raw, dict):
        return raw, None, json.dumps(raw, ensure_ascii=False)
    if raw is None:
        return {}, None, ""
    text = raw if isinstance(raw, str) else str(raw)
    if not text.strip():
        return {}, None, text
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, f"invalid JSON arguments: {exc.msg}", text
    if not isinstance(parsed, dict):
        return {}, "tool arguments must be a JSON object", text
    return parsed, None, text


def _normalize_usage(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    usage: dict[str, int] = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = raw.get(key)
        if isinstance(value, (int, float)):
            usage[key] = int(value)
    if not usage:
        return None
    if "total_tokens" not in usage:
        usage["total_tokens"] = usage.get("prompt_tokens", 0) + usage.get(
            "completion_tokens", 0
        )
    return usage


def _parse_complete_tool_calls(raw_calls: Any) -> list[ToolCall]:
    calls: list[ToolCall] = []
    if not isinstance(raw_calls, list):
        return calls
    for index, item in enumerate(raw_calls):
        if not isinstance(item, dict):
            continue
        function = item.get("function") or {}
        arguments, parse_error, raw_text = _parse_tool_arguments(
            function.get("arguments")
        )
        calls.append(
            ToolCall(
                id=str(item.get("id") or f"call_{uuid4().hex[:16]}"),
                name=str(function.get("name") or ""),
                arguments=arguments,
                raw_arguments=raw_text,
                parse_error=parse_error,
            )
        )
    return calls


class OpenAICompatibleProvider(ModelProvider):
    """OpenAI-compatible ``/chat/completions`` streaming provider.

    Configuration is limited to the provider's own concerns: base URL, API key,
    model, and optional sampling settings. Harness, tools, and permissions know
    nothing about HTTP or OpenAI wire formats.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str | None,
        model: str,
        temperature: float | None = None,
        max_tokens: int | None = None,
        include_stream_usage: bool = True,
        timeout_seconds: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        base = (base_url or "").strip().rstrip("/")
        if not base:
            raise ProviderConfigError("IRIS_HARNESS_BASE_URL is required")
        if not (model or "").strip():
            raise ProviderConfigError("IRIS_HARNESS_MODEL is required")
        self.base_url = base
        self.api_key = api_key
        self.model = model.strip()
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.include_stream_usage = include_stream_usage
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._transport = transport

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    # ------------------------------------------------------------------
    # Request encoding
    # ------------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
            "User-Agent": "Iris-Coding-Harness/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    @staticmethod
    def _encode_message(message: ChatMessage) -> dict[str, Any]:
        if message.role == "assistant":
            data: dict[str, Any] = {
                "role": "assistant",
                "content": message.content if message.content else None,
            }
            if message.tool_calls:
                data["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": call.raw_arguments
                            or json.dumps(call.arguments, ensure_ascii=False),
                        },
                    }
                    for call in message.tool_calls
                ]
            return data
        if message.role == "tool":
            return {
                "role": "tool",
                "tool_call_id": message.tool_call_id or "",
                "content": message.content,
            }
        return {"role": message.role, "content": message.content}

    def _payload(
        self, messages: list[ChatMessage], tools: list[ToolSchema]
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [self._encode_message(message) for message in messages],
            "stream": True,
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "function": tool.to_dict()} for tool in tools
            ]
        if self.include_stream_usage:
            payload["stream_options"] = {"include_usage": True}
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        return payload

    def _client(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(self.timeout_seconds)
        return httpx.AsyncClient(timeout=timeout, transport=self._transport)

    # ------------------------------------------------------------------
    # Streaming
    # ------------------------------------------------------------------
    async def stream(
        self,
        messages: list[ChatMessage],
        tools: list[ToolSchema],
        signal: AbortSignal | None = None,
    ) -> AsyncIterator[ModelStreamEvent]:
        if signal is not None and signal.aborted:
            raise ProviderAborted()

        payload = self._payload(messages, tools)
        try:
            async with self._client() as client:
                async with client.stream(
                    "POST",
                    self.endpoint,
                    headers=self._headers(),
                    json=payload,
                ) as response:
                    if response.status_code >= 400:
                        body = (await response.aread()).decode("utf-8", "replace")
                        raise ProviderError(
                            f"provider returned HTTP {response.status_code}: "
                            f"{body[:2000]}",
                            status_code=response.status_code,
                        )
                    content_type = response.headers.get("content-type", "").lower()
                    if "application/json" in content_type and "text/event-stream" not in content_type:
                        raw = await response.aread()
                        async for event in self._from_non_stream(raw, signal):
                            yield event
                        return
                    async for event in self._from_sse(response, signal):
                        yield event
        except httpx.HTTPError as exc:
            if signal is not None and signal.aborted:
                raise ProviderAborted() from exc
            raise ProviderError(f"provider request failed: {exc}") from exc

    async def _from_non_stream(
        self, raw: bytes, signal: AbortSignal | None
    ) -> AsyncIterator[ModelStreamEvent]:
        if signal is not None and signal.aborted:
            raise ProviderAborted()
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except json.JSONDecodeError as exc:
            raise ProviderError("provider returned invalid JSON") from exc
        if isinstance(data, dict) and data.get("error"):
            raise ProviderError(f"provider error: {data['error']}")
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise ProviderError("provider response contained no choices")
        choice = choices[0] or {}
        message = choice.get("message") or {}
        content = message.get("content")
        if isinstance(content, str) and content:
            yield ModelStreamEvent(kind="text_delta", text=content)
        for call in _parse_complete_tool_calls(message.get("tool_calls")):
            yield ModelStreamEvent(kind="tool_call", tool_call=call)
        usage = _normalize_usage(data.get("usage"))
        if usage:
            yield ModelStreamEvent(kind="usage", usage=usage)
        yield ModelStreamEvent(
            kind="done", finish_reason=choice.get("finish_reason")
        )

    async def _from_sse(
        self, response: httpx.Response, signal: AbortSignal | None
    ) -> AsyncIterator[ModelStreamEvent]:
        tool_states: dict[int, dict[str, str]] = {}
        finish_reason: str | None = None
        usage: dict[str, int] | None = None

        async for line in response.aiter_lines():
            if signal is not None and signal.aborted:
                raise ProviderAborted()
            line = line.strip()
            if not line or line.startswith(":"):
                continue
            if line.startswith("data:"):
                data_text = line[len("data:") :].strip()
            elif line.startswith("{"):
                # Some gateways omit the SSE prefix.
                data_text = line
            else:
                continue
            if data_text == "[DONE]":
                break
            if not data_text:
                continue
            try:
                chunk = json.loads(data_text)
            except json.JSONDecodeError as exc:
                raise ProviderError("provider stream contained invalid JSON") from exc
            if isinstance(chunk, dict) and chunk.get("error"):
                raise ProviderError(f"provider stream error: {chunk['error']}")
            chunk_usage = _normalize_usage(chunk.get("usage"))
            if chunk_usage:
                usage = chunk_usage
            choices = chunk.get("choices") or []
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0] or {}
            if choice.get("finish_reason"):
                finish_reason = choice.get("finish_reason")
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                # Non-streaming shape embedded in an SSE frame.
                message = choice.get("message")
                if isinstance(message, dict):
                    content = message.get("content")
                    if isinstance(content, str) and content:
                        yield ModelStreamEvent(kind="text_delta", text=content)
                    for call in _parse_complete_tool_calls(message.get("tool_calls")):
                        yield ModelStreamEvent(kind="tool_call", tool_call=call)
                continue
            content = delta.get("content")
            if isinstance(content, str) and content:
                yield ModelStreamEvent(kind="text_delta", text=content)
            raw_calls = delta.get("tool_calls")
            if isinstance(raw_calls, list):
                for item in raw_calls:
                    if not isinstance(item, dict):
                        continue
                    index = item.get("index")
                    if not isinstance(index, int):
                        index = len(tool_states)
                    state = tool_states.setdefault(
                        index, {"id": "", "name": "", "arguments": ""}
                    )
                    if item.get("id"):
                        state["id"] = str(item["id"])
                    function = item.get("function") or {}
                    if function.get("name"):
                        state["name"] = str(function["name"])
                    arguments = function.get("arguments")
                    if isinstance(arguments, str):
                        state["arguments"] += arguments
                    elif isinstance(arguments, dict):
                        state["arguments"] = json.dumps(
                            arguments, ensure_ascii=False
                        )

        for index in sorted(tool_states):
            state = tool_states[index]
            arguments, parse_error, raw_text = _parse_tool_arguments(
                state["arguments"]
            )
            yield ModelStreamEvent(
                kind="tool_call",
                tool_call=ToolCall(
                    id=state["id"] or f"call_{uuid4().hex[:16]}",
                    name=state["name"],
                    arguments=arguments,
                    raw_arguments=raw_text,
                    parse_error=parse_error,
                ),
            )
        if usage:
            yield ModelStreamEvent(kind="usage", usage=usage)
        yield ModelStreamEvent(kind="done", finish_reason=finish_reason)
