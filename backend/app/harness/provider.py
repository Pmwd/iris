from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from .abort import AbortSignal


class ProviderError(Exception):
    """A model provider request failed."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str = "provider_error",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class ProviderConfigError(ProviderError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="provider_config_error")


class ProviderAborted(ProviderError):
    def __init__(self) -> None:
        super().__init__("Model request was aborted.", code="canceled")


@dataclass
class ToolSchema:
    """Provider-neutral tool definition (name, description, JSON Schema)."""

    name: str
    description: str
    parameters: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


@dataclass
class ToolCall:
    """A normalized tool call requested by the model."""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""
    parse_error: str | None = None


@dataclass
class ChatMessage:
    """Provider-neutral conversation message."""

    role: str  # system | user | assistant | tool
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None

    def char_size(self) -> int:
        size = len(self.content) + len(self.role) + 24
        if self.name:
            size += len(self.name)
        if self.tool_call_id:
            size += len(self.tool_call_id)
        for call in self.tool_calls:
            size += len(call.id) + len(call.name) + len(call.raw_arguments) + 64
        return size


@dataclass
class ModelStreamEvent:
    """Normalized stream event from a provider."""

    kind: str  # text_delta | tool_call | usage | done
    text: str = ""
    tool_call: ToolCall | None = None
    usage: dict[str, int] | None = None
    finish_reason: str | None = None


class ModelProvider(ABC):
    """Unified model provider interface used by the Coding Harness."""

    @abstractmethod
    def stream(
        self,
        messages: list[ChatMessage],
        tools: list[ToolSchema],
        signal: AbortSignal | None = None,
    ) -> AsyncIterator[ModelStreamEvent]:
        """Stream a model response.

        Implementations must yield ``text_delta`` events as text arrives,
        one ``tool_call`` event per completed call after the stream ends,
        optional ``usage`` and a final ``done`` event. They must not know
        anything about Iris sessions, tools, or persistence.
        """
        raise NotImplementedError
