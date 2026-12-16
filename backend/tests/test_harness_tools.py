from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from app.harness.abort import AbortSignal
from app.harness.tools import (
    BashTool,
    EditTool,
    FileVersionTracker,
    ReadTool,
    ToolContext,
    ToolError,
    ToolInvocation,
    ToolResult,
    WriteTool,
    validate_tool_arguments,
)


def _context(tmp_path: Path, profile: str = "execute") -> ToolContext:
    return ToolContext(
        workspace=tmp_path,
        turn_id="turn-1",
        session_id="session-1",
        profile=profile,
    )


def _run_tool(
    tool,
    arguments: dict,
    context: ToolContext | None = None,
    *,
    signal: AbortSignal | None = None,
    updates: list | None = None,
):
    ctx = context or _context(Path.cwd())
    collected = updates if updates is not None else []

    async def run():
        invocation = ToolInvocation(
            tool_call_id="call-1",
            name=tool.name,
            arguments=arguments,
            abort_signal=signal or AbortSignal(),
            on_update=collected.append,
            context=ctx,
        )
        return await tool.execute(invocation)

    return asyncio.run(run())


def _payload(result: ToolResult) -> dict:
    return json.loads(result.content)


def test_tool_schema_validation_rejects_bad_arguments():
    read = ReadTool()
    validate_tool_arguments(read, {"file_path": "a.txt"})
    with pytest.raises(ToolError) as excinfo:
        validate_tool_arguments(read, {})
    assert excinfo.value.code == "invalid_arguments"
    with pytest.raises(ToolError) as excinfo:
        validate_tool_arguments(read, {"file_path": "a.txt", "limit": 0})
    assert excinfo.value.code == "invalid_arguments"
    with pytest.raises(ToolError) as excinfo:
        validate_tool_arguments(read, {"file_path": "a.txt", "extra": True})
    assert excinfo.value.code == "invalid_arguments"
    with pytest.raises(ToolError) as excinfo:
        validate_tool_arguments(WriteTool(), {"file_path": "a.txt"})
    assert excinfo.value.code == "invalid_arguments"
    with pytest.raises(ToolError):
        validate_tool_arguments(BashTool(), {"command": ""})


def test_read_write_edit_version_safety_and_atomic_writes(tmp_path: Path):
    ctx = _context(tmp_path, "edit")
    write = WriteTool()
    read = ReadTool()
    edit = EditTool()

    created = _run_tool(
        write,
        {"file_path": "src/hello.txt", "content": "hello world\n"},
        ctx,
    )
    assert created.status == "succeeded"
    payload = _payload(created)
    assert payload["created"] is True
    version1 = payload["version"]
    assert (tmp_path / "src" / "hello.txt").read_text(encoding="utf-8") == (
        "hello world\n"
    )
    assert sorted(p.name for p in (tmp_path / "src").iterdir()) == ["hello.txt"]

    # Editing an existing file without reading it first is rejected.
    external = tmp_path / "external.txt"
    external.write_text("alpha beta\n", encoding="utf-8", newline="")
    with pytest.raises(ToolError) as excinfo:
        _run_tool(
            edit,
            {
                "file_path": "external.txt",
                "old_string": "beta",
                "new_string": "gamma",
            },
            ctx,
        )
    assert excinfo.value.code == "version_required"
    assert external.read_text(encoding="utf-8") == "alpha beta\n"

    # Read records the version; edit succeeds without an explicit version.
    read_result = _run_tool(read, {"file_path": "external.txt"}, ctx)
    read_payload = _payload(read_result)
    assert read_payload["content"] == "alpha beta\n"
    assert read_payload["version"] == read_payload["version"]
    assert read_payload["truncated"] is False
    edited = _run_tool(
        edit,
        {
            "file_path": "external.txt",
            "old_string": "beta",
            "new_string": "gamma",
        },
        ctx,
    )
    assert edited.status == "succeeded"
    assert _payload(edited)["replacements"] == 1
    assert external.read_text(encoding="utf-8") == "alpha gamma\n"

    # External modification after read makes tracked version stale.
    external.write_text("changed by someone else\n", encoding="utf-8", newline="")
    with pytest.raises(ToolError) as excinfo:
        _run_tool(
            edit,
            {
                "file_path": "external.txt",
                "old_string": "changed",
                "new_string": "updated",
            },
            ctx,
        )
    assert excinfo.value.code == "version_conflict"

    # Re-reading refreshes the version; explicit stale version still conflicts.
    fresh = _payload(_run_tool(read, {"file_path": "external.txt"}, ctx))
    stale = fresh["version"]
    external.write_text("raced\n", encoding="utf-8", newline="")
    with pytest.raises(ToolError) as excinfo:
        _run_tool(
            write,
            {
                "file_path": "external.txt",
                "content": "forced\n",
                "expected_version": stale,
            },
            ctx,
        )
    assert excinfo.value.code == "version_conflict"
    assert external.read_text(encoding="utf-8") == "raced\n"

    refreshed = _payload(_run_tool(read, {"file_path": "external.txt"}, ctx))
    overwritten = _run_tool(
        write,
        {
            "file_path": "external.txt",
            "content": "final\n",
            "expected_version": refreshed["version"],
        },
        ctx,
    )
    assert overwritten.status == "succeeded"
    assert _payload(overwritten)["created"] is False
    assert external.read_text(encoding="utf-8") == "final\n"

    # Overwriting an existing file without reading or version is rejected.
    other = tmp_path / "other.txt"
    other.write_text("keep\n", encoding="utf-8", newline="")
    with pytest.raises(ToolError) as excinfo:
        _run_tool(write, {"file_path": "other.txt", "content": "nope\n"}, ctx)
    assert excinfo.value.code == "version_required"
    assert other.read_text(encoding="utf-8") == "keep\n"

    # No temp files are left behind.
    leftovers = [
        p.name
        for p in tmp_path.rglob("*")
        if p.is_file() and p.name.endswith(".tmp")
    ]
    assert leftovers == []
    assert version1


def test_edit_requires_exact_unique_match(tmp_path: Path):
    ctx = _context(tmp_path, "edit")
    target = tmp_path / "dup.txt"
    target.write_text("x x\n", encoding="utf-8", newline="")
    read = ReadTool()
    edit = EditTool()
    _run_tool(read, {"file_path": "dup.txt"}, ctx)

    with pytest.raises(ToolError) as excinfo:
        _run_tool(
            edit,
            {"file_path": "dup.txt", "old_string": "x", "new_string": "y"},
            ctx,
        )
    assert excinfo.value.code == "old_string_not_unique"
    assert excinfo.value.details["occurrences"] == 2

    with pytest.raises(ToolError) as excinfo:
        _run_tool(
            edit,
            {"file_path": "dup.txt", "old_string": "zzz", "new_string": "y"},
            ctx,
        )
    assert excinfo.value.code == "old_string_not_found"

    with pytest.raises(ToolError) as excinfo:
        _run_tool(
            edit,
            {"file_path": "dup.txt", "old_string": "x", "new_string": "x"},
            ctx,
        )
    assert excinfo.value.code == "no_change"
    assert target.read_text(encoding="utf-8") == "x x\n"

    ok = _run_tool(
        edit,
        {"file_path": "dup.txt", "old_string": "x x", "new_string": "y y"},
        ctx,
    )
    assert ok.status == "succeeded"
    assert target.read_text(encoding="utf-8") == "y y\n"

    # Missing files are rejected.
    with pytest.raises(ToolError) as excinfo:
        _run_tool(
            edit,
            {"file_path": "missing.txt", "old_string": "a", "new_string": "b"},
            ctx,
        )
    assert excinfo.value.code == "not_found"


def test_read_limits_encoding_and_pagination(tmp_path: Path):
    ctx = _context(tmp_path, "read_only")
    (tmp_path / "text.txt").write_text("0123456789", encoding="utf-8", newline="")
    read = ReadTool(max_output_chars=4, max_file_bytes=64)
    first = _payload(_run_tool(read, {"file_path": "text.txt"}, ctx))
    assert first["content"] == "0123"
    assert first["truncated"] is True
    assert first["next_offset"] == 4
    assert first["total_chars"] == 10
    second = _payload(
        _run_tool(read, {"file_path": "text.txt", "offset": 4, "limit": 2}, ctx)
    )
    assert second["content"] == "45"
    assert second["truncated"] is True
    with pytest.raises(ToolError) as excinfo:
        _run_tool(read, {"file_path": "text.txt", "limit": 5}, ctx)
    assert excinfo.value.code == "invalid_arguments"
    with pytest.raises(ToolError) as excinfo:
        _run_tool(read, {"file_path": "text.txt", "offset": 99}, ctx)
    assert excinfo.value.code == "invalid_arguments"

    (tmp_path / "binary.bin").write_bytes(b"\xff\xfe\x00\x01")
    with pytest.raises(ToolError) as excinfo:
        _run_tool(read, {"file_path": "binary.bin"}, ctx)
    assert excinfo.value.code == "unsupported_encoding"

    (tmp_path / "big.txt").write_text("a" * 100, encoding="utf-8", newline="")
    with pytest.raises(ToolError) as excinfo:
        _run_tool(read, {"file_path": "big.txt"}, ctx)
    assert excinfo.value.code == "file_too_large"

    with pytest.raises(ToolError) as excinfo:
        _run_tool(read, {"file_path": "nope.txt"}, ctx)
    assert excinfo.value.code == "not_found"
    with pytest.raises(ToolError) as excinfo:
        _run_tool(read, {"file_path": "."}, ctx)
    assert excinfo.value.code == "not_a_file"


def test_path_traversal_and_workspace_confinement(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8", newline="")
    ctx = _context(workspace, "edit")
    read = ReadTool()
    write = WriteTool()

    for bad_path in (
        "../outside.txt",
        str(outside),
        "sub/../../outside.txt",
        "",
        "a\x00b",
    ):
        with pytest.raises(ToolError) as excinfo:
            _run_tool(read, {"file_path": bad_path}, ctx)
        assert excinfo.value.code in {
            "path_outside_workspace",
            "invalid_path",
        }
        with pytest.raises(ToolError) as excinfo:
            _run_tool(
                write,
                {"file_path": bad_path, "content": "overwritten"},
                ctx,
            )
        assert excinfo.value.code in {
            "path_outside_workspace",
            "invalid_path",
        }
    assert outside.read_text(encoding="utf-8") == "secret"

    if os.name == "nt":
        for bad_path in ("C:relative.txt", "C:\\Windows\\win.ini", "CON", "a.txt:ads"):
            with pytest.raises(ToolError) as excinfo:
                _run_tool(read, {"file_path": bad_path}, ctx)
            assert excinfo.value.code in {
                "path_outside_workspace",
                "invalid_path",
            }

    link = workspace / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        link = None
    if link is not None:
        with pytest.raises(ToolError) as excinfo:
            _run_tool(read, {"file_path": "link.txt"}, ctx)
        assert excinfo.value.code == "path_outside_workspace"


def _ok_command() -> str:
    if os.name == "nt":
        return 'Write-Output "harness-ok"'
    return 'echo "harness-ok"'


def _fail_command() -> str:
    if os.name == "nt":
        return 'Write-Output "bad-output"; exit 3'
    return 'echo "bad-output"; exit 3'


def _sleep_command(seconds: int) -> str:
    if os.name == "nt":
        return f"Start-Sleep -Seconds {seconds}"
    return f"sleep {seconds}"


def test_bash_success_failure_updates_and_timeout(tmp_path: Path):
    ctx = _context(tmp_path)
    bash = BashTool(default_timeout_seconds=10, max_output_chars=2000)
    updates: list = []
    ok = _run_tool(bash, {"command": _ok_command()}, ctx, updates=updates)
    assert ok.status == "succeeded"
    payload = _payload(ok)
    assert payload["exit_code"] == 0
    assert "harness-ok" in payload["output"]
    assert payload["timed_out"] is False
    assert any("harness-ok" in str(item.get("text", "")) for item in updates)

    failed = _run_tool(bash, {"command": _fail_command()}, ctx)
    assert failed.status == "failed"
    assert failed.error_code == "exit_code_nonzero"
    payload = _payload(failed)
    assert payload["exit_code"] == 3
    assert "bad-output" in payload["output"]

    started = time.monotonic()
    timed_out = _run_tool(
        bash,
        {"command": _sleep_command(10), "timeout_seconds": 1},
        ctx,
    )
    elapsed = time.monotonic() - started
    assert timed_out.status == "failed"
    assert timed_out.error_code == "timeout"
    assert elapsed < 8

    pre_aborted = AbortSignal()
    pre_aborted.abort("canceled")
    canceled = _run_tool(
        bash,
        {"command": _ok_command()},
        ctx,
        signal=pre_aborted,
    )
    assert canceled.status == "canceled"


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        try:
            output = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return True
        return str(pid) in output
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_bash_cancel_kills_process_tree(tmp_path: Path):
    if os.name != "nt" and shutil.which("bash") is None:
        pytest.skip("bash is not available")
    if os.name == "nt":
        command = (
            "$p = Start-Process -FilePath powershell -ArgumentList "
            "'-NoProfile','-Command','Start-Sleep -Seconds 60' -PassThru "
            "-WindowStyle Hidden; Set-Content -Path child.pid -Value $p.Id; "
            "Write-Output 'started'; Start-Sleep -Seconds 60"
        )
    else:
        command = (
            "sleep 60 & echo $! > child.pid; echo started; wait"
        )

    async def run():
        signal = AbortSignal()
        ctx = _context(tmp_path)
        updates: list = []

        async def on_update(item):
            updates.append(item)

        invocation = ToolInvocation(
            tool_call_id="call-cancel",
            name="bash",
            arguments={"command": command, "timeout_seconds": 60},
            abort_signal=signal,
            on_update=updates.append,
            context=ctx,
        )
        tool = BashTool(default_timeout_seconds=60, max_output_chars=4000)
        task = asyncio.create_task(tool.execute(invocation))
        pid_file = tmp_path / "child.pid"
        pid: int | None = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if task.done():
                break
            if pid_file.exists():
                raw = pid_file.read_text(encoding="utf-8", errors="replace").strip()
                if raw.isdigit():
                    pid = int(raw)
                    break
            await asyncio.sleep(0.05)
        assert pid is not None, "child process did not start"
        assert _pid_alive(pid), "child process should be alive before cancel"
        started = time.monotonic()
        signal.abort("canceled")
        result = await asyncio.wait_for(task, timeout=15)
        elapsed = time.monotonic() - started
        assert result.status == "canceled"
        assert elapsed < 10
        for _ in range(40):
            if not _pid_alive(pid):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid), "child process survived cancellation"
        return result

    result = asyncio.run(run())
    assert result.status == "canceled"


def test_file_version_tracker_and_result_helpers():
    tracker = FileVersionTracker()
    path = Path("some/file.txt")
    assert tracker.get(path) is None
    tracker.record(path, "v1")
    assert tracker.get(path) == "v1"
    tracker.clear(path)
    assert tracker.get(path) is None

    denied = ToolResult.denied("permission_denied", "no")
    assert denied.status == "denied"
    assert denied.error_code == "permission_denied"
    canceled = ToolResult.canceled()
    assert canceled.status == "canceled"
    assert json.loads(canceled.content)["error"]["code"] == "canceled"
