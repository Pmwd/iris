from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
import time
from typing import Any

from ...cli.supervisor import WindowsJob
from .base import Tool, ToolError, ToolInvocation, ToolResult

logger = logging.getLogger("iris.harness.bash")

MAX_TIMEOUT_SECONDS = 600


def _shell_argv(command: str) -> list[str]:
    if os.name == "nt":
        executable = shutil.which("powershell") or shutil.which("pwsh") or "powershell"
        return [
            executable,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            command,
        ]
    return ["/bin/bash", "-lc", command]


class BashTool(Tool):
    name = "bash"
    # Shell commands are not idempotent; only a spawn failure (no process was
    # started, so no side effect is possible) is retried by the runtime.
    idempotent = False
    retryable_error_codes = frozenset({"spawn_failed"})
    description = (
        "Run a shell command inside the workspace. On Windows commands run in "
        "PowerShell; on POSIX systems they run in bash. Output is streamed as "
        "tool updates. The process tree is terminated on timeout or cancel. "
        "Commands may require user approval according to the permission policy."
    )
    parameters = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "minLength": 1,
                "maxLength": 8000,
                "description": "Shell command to execute.",
            },
            "timeout_seconds": {
                "type": "number",
                "minimum": 1,
                "maximum": MAX_TIMEOUT_SECONDS,
                "description": "Optional timeout in seconds for this command.",
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        default_timeout_seconds: float = 120.0,
        max_output_chars: int = 16000,
    ) -> None:
        self.default_timeout_seconds = max(
            1.0, min(float(default_timeout_seconds), float(MAX_TIMEOUT_SECONDS))
        )
        self.max_output_chars = max(1, int(max_output_chars))

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        args = invocation.arguments
        signal = invocation.abort_signal
        if signal.aborted:
            return ToolResult.canceled("Command was not started because the turn was canceled.")

        command = str(args["command"]).strip()
        if not command:
            raise ToolError("invalid_arguments", "command must not be empty.")
        timeout = float(
            args.get("timeout_seconds") or self.default_timeout_seconds
        )
        timeout = min(max(timeout, 1.0), float(MAX_TIMEOUT_SECONDS))

        kwargs: dict[str, Any] = {
            "cwd": str(invocation.context.workspace),
            "stdin": asyncio.subprocess.DEVNULL,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
            "env": os.environ.copy(),
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        else:
            kwargs["start_new_session"] = True
        try:
            process = await asyncio.create_subprocess_exec(
                *_shell_argv(command), **kwargs
            )
        except OSError as exc:
            raise ToolError("spawn_failed", f"Could not start shell: {exc}") from exc

        job: WindowsJob | None = None
        if os.name == "nt":
            job = WindowsJob()
            if job.available:
                job.attach(process.pid)

        # Bound retained output; updates still stream every chunk.
        store_cap = self.max_output_chars * 4
        output_parts: list[str] = []
        stored_chars = 0
        truncated = False
        pending_update: list[str] = []
        last_update = 0.0

        def flush_update(force: bool = False) -> None:
            nonlocal last_update
            if not pending_update:
                return
            now = time.monotonic()
            text = "".join(pending_update)
            if not force and len(text) < 200 and now - last_update < 0.1:
                return
            pending_update.clear()
            last_update = now
            try:
                invocation.on_update({"type": "output", "text": text})
            except Exception:
                logger.debug("bash.update_callback_failed", exc_info=True)

        async def read_output() -> None:
            nonlocal stored_chars, truncated
            assert process.stdout is not None
            while True:
                chunk = await process.stdout.read(1024)
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace")
                if stored_chars < store_cap:
                    remaining = store_cap - stored_chars
                    piece = text[:remaining]
                    output_parts.append(piece)
                    stored_chars += len(piece)
                    if len(piece) < len(text):
                        truncated = True
                else:
                    truncated = True
                if len("".join(output_parts)) > self.max_output_chars:
                    truncated = True
                pending_update.append(text)
                flush_update()

        reader_task = asyncio.create_task(read_output())
        wait_task = asyncio.create_task(process.wait())
        abort_task = asyncio.create_task(signal.wait())
        canceled = False
        timed_out = False

        try:
            done, _ = await asyncio.wait(
                {wait_task, abort_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if abort_task in done:
                canceled = True
            elif wait_task not in done:
                timed_out = True
            else:
                # Give the reader a brief chance to drain buffered output.
                await asyncio.wait({reader_task}, timeout=2.0)
        except asyncio.CancelledError:
            # Turn cancellation: finally terminates the whole process tree.
            raise
        finally:
            if not abort_task.done():
                abort_task.cancel()
            if not wait_task.done():
                _kill_process_tree(process, job)
            elif job is not None:
                job.close()
            flush_update(force=True)
            if not reader_task.done():
                reader_task.cancel()
            try:
                await asyncio.gather(
                    reader_task, wait_task, abort_task, return_exceptions=True
                )
            except asyncio.CancelledError:
                # A second cancellation arrived; the tree is already killed.
                pass

        output = "".join(output_parts)
        if len(output) > self.max_output_chars:
            output = output[: self.max_output_chars]
            truncated = True
        exit_code = process.returncode
        if canceled:
            result = ToolResult.canceled("Command was canceled.")
            result.metadata.update({"output": output, "truncated": truncated})
            return result
        if timed_out:
            return ToolResult.failed(
                "timeout",
                f"Command timed out after {timeout:g}s and was terminated.",
                content=json.dumps(
                    {
                        "ok": False,
                        "exit_code": exit_code,
                        "timed_out": True,
                        "truncated": truncated,
                        "output": output,
                    },
                    ensure_ascii=False,
                ),
                timed_out=True,
                exit_code=exit_code,
                truncated=truncated,
            )
        ok = exit_code == 0
        payload = {
            "ok": ok,
            "exit_code": exit_code,
            "timed_out": False,
            "truncated": truncated,
            "output": output,
        }
        content = json.dumps(payload, ensure_ascii=False)
        if ok:
            return ToolResult.succeeded(
                content, exit_code=0, truncated=truncated
            )
        return ToolResult.failed(
            "exit_code_nonzero",
            f"Command exited with code {exit_code}.",
            content=content,
            exit_code=exit_code,
            truncated=truncated,
        )


def _kill_process_tree(
    process: asyncio.subprocess.Process, job: WindowsJob | None
) -> None:
    """Synchronously terminate a shell and every child process it spawned."""
    if process.returncode is not None:
        if job is not None:
            job.close()
        return
    if os.name == "nt":
        # Closing the kill-on-close job terminates attached descendants.
        if job is not None:
            job.close()
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            logger.debug("bash.taskkill_failed pid=%s", process.pid, exc_info=True)
        try:
            process.kill()
        except (ProcessLookupError, OSError):
            pass
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.kill()
        except (ProcessLookupError, OSError):
            pass
