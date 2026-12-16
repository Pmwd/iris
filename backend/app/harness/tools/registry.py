from __future__ import annotations

from typing import Any

from ..provider import ToolSchema
from .base import Tool
from .files import EditTool, ReadTool, WriteTool
from .shell import BashTool

# Permission profiles already used by Iris roles:
#   read_only / research -> read only
#   edit                 -> read, write, edit
#   execute              -> read, write, edit, bash
PROFILE_TOOLS: dict[str, tuple[str, ...]] = {
    "read_only": ("read",),
    "research": ("read",),
    "edit": ("read", "write", "edit"),
    "execute": ("read", "write", "edit", "bash"),
}


def build_tools_for_profile(profile: str, settings: Any) -> dict[str, Tool]:
    """Instantiate the tools available for a permission profile.

    Tools are constructed fresh per turn so no mutable state leaks between
    turns. Per-turn file versions live on ``ToolContext``.
    """
    names = PROFILE_TOOLS.get(profile)
    if names is None:
        raise ValueError(
            f"unknown permission profile '{profile}'; expected one of "
            f"{', '.join(sorted(PROFILE_TOOLS))}"
        )
    max_file_bytes = int(getattr(settings, "harness_max_file_bytes", 2_000_000))
    max_output_chars = int(
        getattr(settings, "harness_tool_output_max_chars", 16000)
    )
    bash_timeout = float(getattr(settings, "harness_bash_timeout_seconds", 120))
    available: dict[str, Tool] = {
        "read": ReadTool(
            max_output_chars=max_output_chars,
            max_file_bytes=max_file_bytes,
        ),
        "write": WriteTool(max_file_bytes=max_file_bytes),
        "edit": EditTool(max_file_bytes=max_file_bytes),
        "bash": BashTool(
            default_timeout_seconds=bash_timeout,
            max_output_chars=max_output_chars,
        ),
    }
    return {name: available[name] for name in names}


def tool_schemas(tools: dict[str, Tool]) -> list[ToolSchema]:
    return [tool.schema() for tool in tools.values()]
