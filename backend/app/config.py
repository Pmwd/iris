from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Canonical execution backend names exposed by the API:
#   claude_cli     -> existing Claude Agent SDK / Claude Code runner
#   coding_harness -> Iris's own coding agent runtime
#   cli            -> legacy one-shot CLI runner (kept for fallbacks/tests)
_BACKEND_ALIASES = {
    "claude_cli": "claude_cli",
    "claude-cli": "claude_cli",
    "claudecli": "claude_cli",
    "sdk": "claude_cli",
    "coding_harness": "coding_harness",
    "coding-harness": "coding_harness",
    "harness": "coding_harness",
    "cli": "cli",
}


def normalize_execution_backend(value: str | None) -> str:
    return _BACKEND_ALIASES.get((value or "").strip().lower(), "cli")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_path: Path
    claude_command: list[str]
    host: str = "127.0.0.1"
    port: int = 8000
    max_turns: int = 30
    run_timeout_seconds: int = 1800
    max_context_chars: int = 16000
    max_event_payload_chars: int = 20000
    sse_poll_seconds: float = 0.25
    rollup_worker_enabled: bool = True
    rollup_interval_seconds: int = 300
    scholar_web_enabled: bool = False
    research_max_subtasks: int = 5
    research_concurrency: int = 2
    research_subtask_max_turns: int = 8
    research_subtask_timeout_seconds: int = 600
    research_subtask_max_attempts: int = 3
    research_subtask_backoff_seconds: int = 2
    # Three-layer memory (schema v7).
    summary_trigger_turns: int = 8
    summary_trigger_chars: int = 24000
    summary_input_max_chars: int = 30000
    summary_max_turns: int = 2
    summary_timeout_seconds: int = 180
    extraction_max_sessions: int = 8
    extraction_input_max_chars: int = 40000
    extraction_max_turns: int = 2
    extraction_timeout_seconds: int = 180
    memory_concurrency: int = 1
    fact_context_max_chars: int = 4000
    fact_context_max_items: int = 6
    fact_min_score: float = 0.55
    memory_auto_capture: str = "session_end"
    auto_capture_max_candidates: int = 5
    # Execution backend: "claude_cli" (Claude Agent SDK, interactive approvals),
    # "coding_harness" (Iris's own Agent Runtime), or "cli" (legacy one-shot
    # stream-json runner; used by tests/fake CLI). "sdk" is accepted as an alias
    # for "claude_cli" via normalize_execution_backend().
    execution_backend: str = "claude_cli"
    claude_cli_path: str | None = None
    approval_timeout_seconds: int = 600
    # Coding Harness: independent provider, model, limits, and tool permissions.
    harness_provider: str = "openai_compatible"
    harness_base_url: str = "https://api.openai.com/v1"
    harness_api_key: str | None = None
    harness_model: str = "gpt-4o-mini"
    harness_max_iterations: int = 12
    harness_timeout_seconds: int = 1800
    harness_max_context_chars: int = 60000
    harness_tool_output_max_chars: int = 16000
    harness_max_file_bytes: int = 2_000_000
    harness_bash_timeout_seconds: int = 120
    harness_tool_permissions: dict[str, str] = field(default_factory=dict)
    harness_temperature: float | None = None
    harness_max_tokens: int | None = None
    harness_stream_usage: bool = True
    # Coding Harness V2: context compaction, retries, concurrent tools.
    harness_compact_threshold_ratio: float = 0.75
    harness_provider_max_attempts: int = 2
    harness_provider_retry_backoff_seconds: float = 0.5
    harness_tool_max_attempts: int = 3
    harness_tool_retry_backoff_seconds: float = 0.5
    harness_tool_retry_max_backoff_seconds: float = 5.0
    harness_concurrent_tools: bool = True


def _default_claude_command() -> list[str]:
    executable = shutil.which("claude")
    return [executable] if executable else ["claude"]


def load_settings() -> Settings:
    data_dir = Path(
        os.environ.get("IRIS_DATA_DIR", str(PROJECT_ROOT / "data"))
    ).expanduser().resolve()

    raw_command = os.environ.get("IRIS_CLAUDE_COMMAND_JSON")
    if raw_command:
        try:
            command = json.loads(raw_command)
        except json.JSONDecodeError as exc:
            raise ValueError("IRIS_CLAUDE_COMMAND_JSON must be valid JSON") from exc
        if not isinstance(command, list) or not command or not all(
            isinstance(part, str) and part for part in command
        ):
            raise ValueError("IRIS_CLAUDE_COMMAND_JSON must be a non-empty list of strings")
    else:
        command = _default_claude_command()

    def _int_env(name: str, default: int) -> int:
        value = os.environ.get(name)
        return int(value) if value else default

    def _float_env(name: str, default: float) -> float:
        value = os.environ.get(name)
        return float(value) if value else default

    def _optional_int_env(name: str) -> int | None:
        value = os.environ.get(name)
        return int(value) if value not in (None, "") else None

    def _optional_float_env(name: str) -> float | None:
        value = os.environ.get(name)
        return float(value) if value not in (None, "") else None

    def _permissions_env() -> dict[str, str]:
        raw = os.environ.get("IRIS_HARNESS_TOOL_PERMISSIONS", "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("IRIS_HARNESS_TOOL_PERMISSIONS must be valid JSON") from exc
        if not isinstance(parsed, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in parsed.items()
        ):
            raise ValueError(
                "IRIS_HARNESS_TOOL_PERMISSIONS must be a JSON object mapping "
                "tool names to allow/ask/deny"
            )
        normalized = {
            key.strip().lower(): value.strip().lower()
            for key, value in parsed.items()
        }
        known_tools = {"read", "write", "edit", "bash"}
        valid_decisions = {"allow", "ask", "deny"}
        for key, value in normalized.items():
            if key not in known_tools:
                raise ValueError(
                    f"IRIS_HARNESS_TOOL_PERMISSIONS has unknown tool '{key}'; "
                    f"expected one of {', '.join(sorted(known_tools))}"
                )
            if value not in valid_decisions:
                raise ValueError(
                    f"IRIS_HARNESS_TOOL_PERMISSIONS has invalid permission "
                    f"'{value}' for '{key}'; expected allow, ask, or deny"
                )
        return normalized

    return Settings(
        data_dir=data_dir,
        db_path=data_dir / "iris.db",
        claude_command=command,
        host=os.environ.get("IRIS_HOST", "127.0.0.1"),
        port=_int_env("IRIS_PORT", 8000),
        max_turns=_int_env("IRIS_MAX_TURNS", 30),
        run_timeout_seconds=_int_env("IRIS_RUN_TIMEOUT_SECONDS", 1800),
        max_context_chars=_int_env("IRIS_MAX_CONTEXT_CHARS", 16000),
        max_event_payload_chars=_int_env("IRIS_MAX_EVENT_PAYLOAD_CHARS", 20000),
        rollup_worker_enabled=(
            os.environ.get("IRIS_ROLLUP_WORKER", "1").strip().lower()
            not in {"0", "false", "off", "no"}
        ),
        rollup_interval_seconds=_int_env("IRIS_ROLLUP_INTERVAL_SECONDS", 300),
        scholar_web_enabled=(
            os.environ.get("IRIS_SCHOLAR_WEB", "0").strip().lower()
            in {"1", "true", "on", "yes"}
        ),
        research_max_subtasks=_int_env("IRIS_RESEARCH_MAX_SUBTASKS", 5),
        research_concurrency=_int_env("IRIS_RESEARCH_CONCURRENCY", 2),
        research_subtask_max_turns=_int_env("IRIS_RESEARCH_SUBTASK_MAX_TURNS", 8),
        research_subtask_timeout_seconds=_int_env(
            "IRIS_RESEARCH_SUBTASK_TIMEOUT_SECONDS", 600
        ),
        research_subtask_max_attempts=_int_env(
            "IRIS_RESEARCH_SUBTASK_MAX_ATTEMPTS", 3
        ),
        research_subtask_backoff_seconds=_int_env(
            "IRIS_RESEARCH_SUBTASK_BACKOFF_SECONDS", 2
        ),
        summary_trigger_turns=_int_env("IRIS_SUMMARY_TRIGGER_TURNS", 8),
        summary_trigger_chars=_int_env("IRIS_SUMMARY_TRIGGER_CHARS", 24000),
        summary_input_max_chars=_int_env("IRIS_SUMMARY_INPUT_MAX_CHARS", 30000),
        summary_max_turns=_int_env("IRIS_SUMMARY_MAX_TURNS", 2),
        summary_timeout_seconds=_int_env("IRIS_SUMMARY_TIMEOUT_SECONDS", 180),
        extraction_max_sessions=_int_env("IRIS_EXTRACTION_MAX_SESSIONS", 8),
        extraction_input_max_chars=_int_env("IRIS_EXTRACTION_INPUT_MAX_CHARS", 40000),
        extraction_max_turns=_int_env("IRIS_EXTRACTION_MAX_TURNS", 2),
        extraction_timeout_seconds=_int_env("IRIS_EXTRACTION_TIMEOUT_SECONDS", 180),
        memory_concurrency=_int_env("IRIS_MEMORY_CONCURRENCY", 1),
        fact_context_max_chars=_int_env("IRIS_FACT_CONTEXT_MAX_CHARS", 4000),
        fact_context_max_items=_int_env("IRIS_FACT_CONTEXT_MAX_ITEMS", 6),
        fact_min_score=_float_env("IRIS_FACT_MIN_SCORE", 0.55),
        memory_auto_capture=os.environ.get(
            "IRIS_MEMORY_AUTO_CAPTURE", "session_end"
        ).strip().lower(),
        auto_capture_max_candidates=_int_env(
            "IRIS_AUTO_CAPTURE_MAX_CANDIDATES", 5
        ),
        execution_backend=os.environ.get(
            "IRIS_EXECUTION_BACKEND", "claude_cli"
        ).strip().lower(),
        claude_cli_path=os.environ.get("IRIS_CLAUDE_CLI_PATH") or None,
        approval_timeout_seconds=_int_env("IRIS_APPROVAL_TIMEOUT_SECONDS", 600),
        harness_provider=os.environ.get(
            "IRIS_HARNESS_PROVIDER", "openai_compatible"
        ).strip().lower(),
        harness_base_url=os.environ.get(
            "IRIS_HARNESS_BASE_URL", "https://api.openai.com/v1"
        ).strip(),
        harness_api_key=os.environ.get("IRIS_HARNESS_API_KEY") or None,
        harness_model=os.environ.get(
            "IRIS_HARNESS_MODEL", "gpt-4o-mini"
        ).strip(),
        harness_max_iterations=_int_env("IRIS_HARNESS_MAX_ITERATIONS", 12),
        harness_timeout_seconds=_int_env("IRIS_HARNESS_TIMEOUT_SECONDS", 1800),
        harness_max_context_chars=_int_env("IRIS_HARNESS_MAX_CONTEXT_CHARS", 60000),
        harness_tool_output_max_chars=_int_env(
            "IRIS_HARNESS_TOOL_OUTPUT_MAX_CHARS", 16000
        ),
        harness_max_file_bytes=_int_env("IRIS_HARNESS_MAX_FILE_BYTES", 2_000_000),
        harness_bash_timeout_seconds=_int_env(
            "IRIS_HARNESS_BASH_TIMEOUT_SECONDS", 120
        ),
        harness_tool_permissions=_permissions_env(),
        harness_temperature=_optional_float_env("IRIS_HARNESS_TEMPERATURE"),
        harness_max_tokens=_optional_int_env("IRIS_HARNESS_MAX_TOKENS"),
        harness_stream_usage=(
            os.environ.get("IRIS_HARNESS_STREAM_USAGE", "1").strip().lower()
            not in {"0", "false", "off", "no"}
        ),
        harness_compact_threshold_ratio=_float_env(
            "IRIS_HARNESS_COMPACT_THRESHOLD_RATIO", 0.75
        ),
        harness_provider_max_attempts=_int_env(
            "IRIS_HARNESS_PROVIDER_MAX_ATTEMPTS", 2
        ),
        harness_provider_retry_backoff_seconds=_float_env(
            "IRIS_HARNESS_PROVIDER_RETRY_BACKOFF_SECONDS", 0.5
        ),
        harness_tool_max_attempts=_int_env("IRIS_HARNESS_TOOL_MAX_ATTEMPTS", 3),
        harness_tool_retry_backoff_seconds=_float_env(
            "IRIS_HARNESS_TOOL_RETRY_BACKOFF_SECONDS", 0.5
        ),
        harness_tool_retry_max_backoff_seconds=_float_env(
            "IRIS_HARNESS_TOOL_RETRY_MAX_BACKOFF_SECONDS", 5.0
        ),
        harness_concurrent_tools=(
            os.environ.get("IRIS_HARNESS_CONCURRENT_TOOLS", "1").strip().lower()
            not in {"0", "false", "off", "no"}
        ),
    )


def resolve_claude_executable(settings: Settings) -> Path | None:
    """Resolve the native Claude Code executable the Agent SDK can spawn.

    The Agent SDK on Windows expects ``claude.exe``; npm's ``claude.cmd`` shim
    is not accepted. We derive the packaged .exe from the shim when possible.
    """
    if settings.claude_cli_path:
        path = Path(settings.claude_cli_path).expanduser()
        return path if path.is_file() else None

    candidate = shutil.which("claude.exe")
    if candidate:
        return Path(candidate)

    candidate = shutil.which("claude")
    if candidate:
        path = Path(candidate)
        if path.suffix.lower() in {".cmd", ".bat"}:
            exe = (
                path.parent
                / "node_modules"
                / "@anthropic-ai"
                / "claude-code"
                / "bin"
                / "claude.exe"
            )
            if exe.is_file():
                return exe
        if path.is_file():
            return path

    if settings.claude_command:
        first = Path(settings.claude_command[0])
        if first.name.lower().startswith("claude") and first.is_file():
            return first
    return None
