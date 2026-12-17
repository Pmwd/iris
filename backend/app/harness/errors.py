from __future__ import annotations

from typing import Any

# Error classes are stable trace labels; they are intentionally coarser than
# error_type/code so recovery policy and dashboards can reason about failures.
CANCELED = "canceled"
TIMEOUT = "timeout"
TRANSIENT = "transient"
CONFIG = "config"
CONTEXT_LIMIT = "context_limit"
PERMISSION = "permission"
TOOL = "tool"
MODEL_OUTPUT = "model_output"
INTERRUPTED = "interrupted"
INTERNAL = "internal"

TRANSIENT_STATUS_CODES = frozenset({408, 409, 425, 429, 500, 502, 503, 504})
_TRANSIENT_CODES = frozenset(
    {"provider_error", "timeout", "connection_error", "rate_limited", "server_error"}
)

_TYPE_CLASSES = {
    "canceled": CANCELED,
    "timeout": TIMEOUT,
    "provider_config_error": CONFIG,
    "harness_config_error": CONFIG,
    "context_limit_exceeded": CONTEXT_LIMIT,
    "permission_denied": PERMISSION,
    "approval_failed": PERMISSION,
    "approval_unavailable": PERMISSION,
    "command_denied": PERMISSION,
    "max_iterations": MODEL_OUTPUT,
    "empty_response": MODEL_OUTPUT,
    "tool_crashed": TOOL,
    "tool_outcome_uncertain": TOOL,
    "invalid_arguments": TOOL,
    "unknown_tool": TOOL,
    "exit_code_nonzero": TOOL,
    "service_restart": INTERRUPTED,
    "service_stopped": INTERRUPTED,
    "harness_runner_crashed": INTERNAL,
    "harness_error": INTERNAL,
}


def classify_error(
    error_type: str | None, status_code: int | None = None
) -> str:
    """Map an error type/code (and optional HTTP status) to a recovery class."""
    if not error_type:
        return INTERNAL
    key = str(error_type).strip().lower()
    if key in _TYPE_CLASSES:
        return _TYPE_CLASSES[key]
    if key == "provider_error":
        if status_code in TRANSIENT_STATUS_CODES:
            return TRANSIENT
        return INTERNAL
    if key in _TRANSIENT_CODES:
        return TRANSIENT
    if key.startswith(("provider_", "cli_api", "cli_")):
        return INTERNAL
    return INTERNAL


def is_transient_provider_error(exc: Any) -> bool:
    """Return True when retrying a model request that produced no output is safe."""
    status = getattr(exc, "status_code", None)
    code = str(getattr(exc, "code", "") or "").strip().lower()
    if code in {"provider_config_error", "canceled"}:
        return False
    if status is not None:
        return int(status) in TRANSIENT_STATUS_CODES
    return code in _TRANSIENT_CODES
