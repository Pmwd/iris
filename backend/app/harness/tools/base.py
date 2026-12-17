from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from jsonschema import Draft202012Validator

from ..abort import AbortSignal
from ..provider import ToolSchema

# Tool result statuses stay intentionally small and explicit.
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELED = "canceled"
DENIED = "denied"
UNCERTAIN = "uncertain"


class ToolError(Exception):
    """A tool-level validation or execution error with a stable code."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def error_content(
    code: str, message: str, **extra: Any
) -> str:
    payload: dict[str, Any] = {
        "ok": False,
        "error": {"code": code, "message": message},
    }
    if extra:
        payload["error"].update(extra)
    return json.dumps(payload, ensure_ascii=False)


@dataclass
class ToolResult:
    """Unified success/failure/canceled/denied result for every tool."""

    status: str
    content: str = ""
    error_code: str | None = None
    error_message: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == SUCCEEDED

    @classmethod
    def succeeded(cls, content: str, **metadata: Any) -> "ToolResult":
        return cls(status=SUCCEEDED, content=content, metadata=metadata)

    @classmethod
    def failed(
        cls,
        code: str,
        message: str,
        *,
        content: str | None = None,
        **metadata: Any,
    ) -> "ToolResult":
        return cls(
            status=FAILED,
            content=content if content is not None else error_content(code, message),
            error_code=code,
            error_message=message,
            metadata=metadata,
        )

    @classmethod
    def denied(
        cls,
        code: str,
        message: str,
        *,
        content: str | None = None,
        **metadata: Any,
    ) -> "ToolResult":
        return cls(
            status=DENIED,
            content=content if content is not None else error_content(code, message),
            error_code=code,
            error_message=message,
            metadata=metadata,
        )

    @classmethod
    def canceled(cls, message: str = "Tool execution was canceled.") -> "ToolResult":
        return cls(
            status=CANCELED,
            content=error_content("canceled", message),
            error_code="canceled",
            error_message=message,
        )

    @classmethod
    def uncertain(
        cls,
        message: str = (
            "Tool execution was interrupted; its outcome is unknown and it was "
            "not replayed."
        ),
    ) -> "ToolResult":
        return cls(
            status=UNCERTAIN,
            content=error_content("tool_outcome_uncertain", message),
            error_code="tool_outcome_uncertain",
            error_message=message,
        )

    def to_error_payload(self) -> dict[str, Any]:
        return {
            "code": self.error_code or "tool_error",
            "message": self.error_message or "Tool execution failed.",
        }


class FileVersionTracker:
    """Per-turn record of file versions observed or written by tools.

    ``read`` records the version it returned. ``write``/``edit`` require a
    known version (either tracked here or passed explicitly as
    ``expected_version``) and compare it with the file on disk before writing.
    """

    def __init__(self) -> None:
        self._versions: dict[str, str] = {}

    @staticmethod
    def _key(path: Path) -> str:
        return os.path.normcase(str(path))

    def get(self, path: Path) -> str | None:
        return self._versions.get(self._key(path))

    def record(self, path: Path, version: str) -> None:
        self._versions[self._key(path)] = version

    def clear(self, path: Path) -> None:
        self._versions.pop(self._key(path), None)

    def to_dict(self) -> dict[str, str]:
        return dict(self._versions)

    def load_dict(self, values: Any) -> None:
        if not isinstance(values, dict):
            return
        for key, value in values.items():
            if isinstance(key, str) and isinstance(value, str):
                self._versions[key] = value


@dataclass
class ToolContext:
    workspace: Path
    turn_id: str
    session_id: str
    profile: str
    versions: FileVersionTracker = field(default_factory=FileVersionTracker)

    def __post_init__(self) -> None:
        self.workspace = Path(self.workspace).expanduser().resolve()


@dataclass
class ToolInvocation:
    tool_call_id: str
    name: str
    arguments: dict[str, Any]
    abort_signal: AbortSignal
    on_update: Callable[[dict[str, Any]], None]
    context: ToolContext


class Tool(ABC):
    """Unified tool interface.

    Every tool exposes a JSON Schema, validates arguments before execution, and
    returns a unified ``ToolResult``. The invocation carries the tool call id,
    name, arguments, AbortSignal, and incremental update callback.

    ``idempotent`` and ``retryable_error_codes`` declare whether the runtime may
    safely retry a failed invocation. Non-idempotent tools (for example shell
    commands) are never retried automatically unless the error proves that no
    side effect could have happened (``spawn_failed``).
    """

    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {}
    idempotent: bool = False
    retryable_error_codes: frozenset[str] = frozenset()

    def schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.parameters,
        )

    @abstractmethod
    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        raise NotImplementedError


def validate_tool_arguments(tool: Tool, arguments: Any) -> None:
    """Validate arguments against the tool's JSON Schema."""
    if not isinstance(arguments, dict):
        raise ToolError("invalid_arguments", "Tool arguments must be a JSON object.")
    validator = Draft202012Validator(tool.parameters)
    errors = sorted(
        validator.iter_errors(arguments),
        key=lambda error: (list(error.absolute_path), error.message),
    )
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.absolute_path) or "(root)"
        raise ToolError(
            "invalid_arguments",
            f"Invalid arguments at {location}: {first.message}",
            errors=[
                {
                    "path": ".".join(str(part) for part in error.absolute_path)
                    or "(root)",
                    "message": error.message,
                }
                for error in errors[:10]
            ],
        )
