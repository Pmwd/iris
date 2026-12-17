from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Mapping

from .abort import AbortSignal

PERMISSION_DECISIONS = {"allow", "ask", "deny"}
KNOWN_TOOLS = {"read", "write", "edit", "bash"}

# Defaults: file tools are allowed inside the workspace; shell commands are
# cautious by default and require explicit approval.
DEFAULT_TOOL_PERMISSIONS: dict[str, str] = {
    "read": "allow",
    "write": "allow",
    "edit": "allow",
    "bash": "ask",
}

_DESTRUCTIVE_COMMAND_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"(?i)(?:^|[;&|]\s*|\s)rm\s+(?:-[a-z]*[rf][a-z]*\s+)+"
            r"(?:--no-preserve-root\s+)?"
            r"(?:/|/\*|~|~/\*|\$HOME|\$\{HOME\})(?:\s|$|[;&|])"
        ),
        "recursive delete of the filesystem root or home directory",
    ),
    (
        re.compile(
            r"(?i)(?:^|[;&|]\s*|\s)mkfs(?:\.[a-z0-9]+)?\b|"
            r"(?:^|[;&|]\s*|\s)(?:fdisk|parted|diskpart)\b"
        ),
        "disk formatting or partitioning command",
    ),
    (
        re.compile(
            r"(?i)(?:^|[;&|]\s*|\s)format\s+[a-z]:"
        ),
        "drive formatting command",
    ),
    (
        re.compile(
            r"(?i)(?:^|[;&|]\s*|\s)(?:shutdown|reboot|poweroff|halt)\b"
        ),
        "system power command",
    ),
    (
        re.compile(
            r"(?i)(?:^|[;&|]\s*|\s)(?:del|erase|rd|rmdir)\b[^|;&\n]*"
            r"(?:[a-z]:\\|[a-z]:/)(?:\*|\s|$)"
        ),
        "recursive delete of a drive root",
    ),
    (
        re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
        "fork bomb",
    ),
]

_REMOVE_ITEM_RE = re.compile(r"(?i)\bremove-item\b")
_REMOVE_ITEM_RECURSE_RE = re.compile(r"(?i)(?:^|\s)-(?:recurse|r)(?:\s|$)")
_REMOVE_ITEM_SYSTEM_TARGET_RE = re.compile(
    r"(?i)(?:[a-z]:[\\/](?:\*|\s|$)|[a-z]:[\\/]windows\b|"
    r"\$env:(?:systemroot|windir)\b|%systemroot%|~[\\/]?(?:\s|$))"
)


def destructive_command_reason(command: str) -> str | None:
    """Return a short reason when a bash command is clearly destructive."""
    for pattern, reason in _DESTRUCTIVE_COMMAND_RULES:
        if pattern.search(command):
            return reason
    if (
        _REMOVE_ITEM_RE.search(command)
        and _REMOVE_ITEM_RECURSE_RE.search(command)
        and _REMOVE_ITEM_SYSTEM_TARGET_RE.search(command)
    ):
        return "recursive deletion targeting a system or drive root path"
    return None


@dataclass(frozen=True)
class PermissionDecision:
    allowed: bool
    decision: str
    source: str
    message: str = ""
    error_code: str | None = None


@dataclass
class PermissionOutcome:
    """Result of the permission layer for one tool call."""

    allowed: bool
    decision: str  # allow | deny
    source: str
    message: str = ""
    error_code: str | None = None
    approval: dict[str, Any] | None = None

    def as_denied(self) -> PermissionDecision:
        return PermissionDecision(
            allowed=False,
            decision="deny",
            source=self.source,
            message=self.message,
            error_code=self.error_code,
        )


class PermissionPolicy:
    """Independent allow/ask/deny layer applied before tool execution.

    ``allow`` runs immediately, ``deny`` returns a denied tool result, and
    ``ask`` bridges into Iris's existing ``ApprovalManager`` so the web UI can
    approve or deny the call (and optionally remember a session rule).
    """

    def __init__(self, overrides: Mapping[str, str] | None = None) -> None:
        permissions = dict(DEFAULT_TOOL_PERMISSIONS)
        for raw_name, raw_value in (overrides or {}).items():
            name = str(raw_name).strip().lower()
            value = str(raw_value).strip().lower()
            if name not in KNOWN_TOOLS:
                raise ValueError(f"unknown tool in permissions: {name}")
            if value not in PERMISSION_DECISIONS:
                raise ValueError(
                    f"invalid permission '{raw_value}' for tool '{raw_name}'; "
                    "expected allow, ask, or deny"
                )
            permissions[name] = value
        self._permissions = permissions

    @property
    def permissions(self) -> dict[str, str]:
        return dict(self._permissions)

    def configured_decision(self, tool_name: str) -> str:
        return self._permissions.get(tool_name, "deny")

    async def authorize(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        turn_id: str,
        session_id: str,
        approval_manager: Any | None,
        emit: Callable[[str, Any], None],
        abort_signal: AbortSignal,
        title: str | None = None,
        description: str | None = None,
        tool_call_id: str | None = None,
        persisted_approval: dict[str, Any] | None = None,
    ) -> PermissionOutcome:
        if abort_signal.aborted:
            return PermissionOutcome(
                allowed=False,
                decision="deny",
                source="cancel",
                message="Tool execution was canceled.",
                error_code="canceled",
            )

        configured = self.configured_decision(tool_name)
        if configured == "deny":
            return PermissionOutcome(
                allowed=False,
                decision="deny",
                source="policy",
                message=f"Tool '{tool_name}' is denied by the harness permission policy.",
                error_code="permission_denied",
            )

        if tool_name == "bash":
            command = arguments.get("command")
            if isinstance(command, str):
                reason = destructive_command_reason(command)
                if reason is not None:
                    return PermissionOutcome(
                        allowed=False,
                        decision="deny",
                        source="guard",
                        message=f"Command blocked by the harness safety guard: {reason}.",
                        error_code="command_denied",
                    )

        if configured == "allow":
            return PermissionOutcome(
                allowed=True,
                decision="allow",
                source="policy",
            )

        # configured == "ask"
        # Recovery: a decision persisted before a restart is honored. Pending
        # or expired approvals are not reused; they fall through to a fresh
        # request (with the previous row kept as audit history).
        if persisted_approval:
            persisted_status = persisted_approval.get("status")
            if persisted_status == "allowed":
                return PermissionOutcome(
                    allowed=True,
                    decision="allow",
                    source="approval_recovery",
                    approval=persisted_approval,
                )
            if persisted_status == "denied":
                return PermissionOutcome(
                    allowed=False,
                    decision="deny",
                    source="approval_recovery",
                    message=str(
                        persisted_approval.get("message")
                        or "User denied this action."
                    ),
                    error_code="permission_denied",
                    approval=persisted_approval,
                )
        if approval_manager is None:
            return PermissionOutcome(
                allowed=False,
                decision="deny",
                source="policy",
                message=(
                    f"Tool '{tool_name}' requires approval, but the approval "
                    "system is not available."
                ),
                error_code="approval_unavailable",
            )
        if abort_signal.aborted:
            return PermissionOutcome(
                allowed=False,
                decision="deny",
                source="cancel",
                message="Tool execution was canceled.",
                error_code="canceled",
            )

        context = SimpleNamespace(title=title, description=description)
        try:
            request_kwargs: dict[str, Any] = {
                "turn_id": turn_id,
                "session_id": session_id,
                "tool_name": tool_name,
                "input_data": arguments,
                "context": context,
                "emit": emit,
            }
            if tool_call_id is not None:
                request_kwargs["tool_call_id"] = tool_call_id
            result = await approval_manager.request(**request_kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed on bridge errors
            return PermissionOutcome(
                allowed=False,
                decision="deny",
                source="approval",
                message=f"Approval could not be requested: {exc}",
                error_code="approval_failed",
            )

        behavior = result.get("behavior") if isinstance(result, dict) else None
        if behavior == "allow":
            return PermissionOutcome(
                allowed=True,
                decision="allow",
                source="approval",
                approval=result.get("approval") if isinstance(result, dict) else None,
            )
        message = (
            result.get("message")
            if isinstance(result, dict) and result.get("message")
            else "User denied this action."
        )
        return PermissionOutcome(
            allowed=False,
            decision="deny",
            source="approval",
            message=str(message),
            error_code="permission_denied",
            approval=result.get("approval") if isinstance(result, dict) else None,
        )
