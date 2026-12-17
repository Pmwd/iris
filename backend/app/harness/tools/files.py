from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any
from uuid import uuid4

from .base import (
    Tool,
    ToolError,
    ToolInvocation,
    ToolResult,
)

_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_version(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _display_path(workspace: Path, target: Path) -> str:
    try:
        return target.relative_to(workspace).as_posix()
    except ValueError:
        return str(target)


def resolve_workspace_path(workspace: Path, raw_path: Any) -> Path:
    """Resolve a user/model supplied path and confine it to the workspace."""
    if not isinstance(raw_path, str):
        raise ToolError("invalid_path", "Path must be a string.")
    text = raw_path.strip()
    if not text or "\x00" in text:
        raise ToolError("invalid_path", "Path is empty or contains a NUL byte.")

    root = Path(workspace).expanduser().resolve()
    candidate_raw = Path(text)
    if candidate_raw.drive and not candidate_raw.is_absolute():
        # Windows drive-relative paths (e.g. C:foo) escape the workspace root.
        raise ToolError("invalid_path", "Drive-relative paths are not allowed.")
    candidate = (
        candidate_raw
        if candidate_raw.is_absolute()
        else root / candidate_raw
    )
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ToolError("invalid_path", f"Could not resolve path: {exc}") from exc

    root_key = os.path.normcase(str(root))
    resolved_key = os.path.normcase(str(resolved))
    try:
        within = os.path.commonpath([root_key, resolved_key]) == root_key
    except ValueError:
        within = False
    if not within:
        raise ToolError(
            "path_outside_workspace",
            f"Path is outside the workspace: {text}",
        )

    # On Windows, reject alternate data streams and reserved device names.
    if os.name == "nt":
        relative = os.path.relpath(resolved, root)
        for part in Path(relative).parts:
            if part in {"", "."}:
                continue
            if ":" in part:
                raise ToolError(
                    "invalid_path",
                    "Alternate data streams are not allowed.",
                )
            stem = part.split(".")[0].upper()
            if stem in _WINDOWS_RESERVED:
                raise ToolError(
                    "invalid_path",
                    f"Reserved device name is not allowed: {part}",
                )
    return resolved


def _write_temp_file(target: Path, data: bytes) -> Path:
    temp = target.parent / f".{target.name}.iris-{uuid4().hex}.tmp"
    try:
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if target.exists():
            try:
                os.chmod(temp, stat.S_IMODE(target.stat().st_mode))
            except OSError:
                pass
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return temp


def _atomic_overwrite(
    target: Path, data: bytes, *, expected_version: str
) -> None:
    """Re-check the version immediately before an atomic replace."""
    try:
        if not target.is_file():
            raise ToolError(
                "version_conflict",
                "File changed or was removed before the write completed.",
            )
        current = _file_version(target)
    except OSError as exc:
        raise ToolError("version_conflict", f"Could not re-read file: {exc}") from exc
    if current != expected_version:
        raise ToolError(
            "version_conflict",
            "File was modified after it was read; read it again before writing.",
            expected_version=expected_version,
            current_version=current,
        )
    temp: Path | None = None
    try:
        temp = _write_temp_file(target, data)
        os.replace(temp, target)
        temp = None
    except OSError as exc:
        raise ToolError("write_failed", f"Could not write file: {exc}") from exc
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_create(target: Path, data: bytes) -> None:
    """Create a new file without clobbering a file created concurrently."""
    temp: Path | None = None
    try:
        temp = _write_temp_file(target, data)
        try:
            # Hard-linking is atomic and fails if the target already exists.
            os.link(temp, target)
            return
        except FileExistsError as exc:
            raise ToolError(
                "version_conflict",
                "File was created concurrently; read it before overwriting.",
            ) from exc
        except OSError:
            # Filesystems without hard-link support: exclusive creation fallback.
            pass
        try:
            with open(target, "xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError as exc:
            raise ToolError(
                "version_conflict",
                "File was created concurrently; read it before overwriting.",
            ) from exc
    except OSError as exc:
        raise ToolError("write_failed", f"Could not write file: {exc}") from exc
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


def _ensure_parent(target: Path) -> None:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ToolError("write_failed", f"Could not create directory: {exc}") from exc
    if not target.parent.is_dir():
        raise ToolError("write_failed", "Parent path is not a directory.")


def _check_version_baseline(
    target: Path,
    *,
    exists: bool,
    current_version: str | None,
    tracked: str | None,
    expected_version: str | None,
    operation: str,
) -> str | None:
    """Validate that the caller has a fresh version baseline.

    Returns the expected version for an existing file (or None for a new file).
    """
    if exists:
        if expected_version is not None:
            if expected_version == "absent":
                raise ToolError(
                    "version_conflict",
                    "File exists but expected_version was 'absent'.",
                    current_version=current_version,
                )
            if expected_version != current_version:
                raise ToolError(
                    "version_conflict",
                    f"File version mismatch for {operation}; read it again.",
                    expected_version=expected_version,
                    current_version=current_version,
                )
            return current_version
        if tracked is None:
            raise ToolError(
                "version_required",
                f"File already exists. Read it before {operation}, or pass "
                "expected_version.",
            )
        if tracked != current_version:
            raise ToolError(
                "version_conflict",
                f"File was modified after it was read; read it again before {operation}.",
                expected_version=tracked,
                current_version=current_version,
            )
        return current_version

    if expected_version is not None and expected_version != "absent":
        raise ToolError(
            "version_conflict",
            "File does not exist; expected_version must be 'absent' or omitted.",
            expected_version=expected_version,
        )
    if tracked is not None:
        raise ToolError(
            "version_conflict",
            "File was removed after it was read; refusing to recreate it silently.",
        )
    return None


# ----------------------------------------------------------------------
# read
# ----------------------------------------------------------------------
class ReadTool(Tool):
    name = "read"
    idempotent = True
    retryable_error_codes = frozenset({"read_failed"})
    description = (
        "Read a UTF-8 text file inside the workspace. Returns the content slice "
        "and a version token. Paths are relative to the workspace root. Use "
        "offset/limit (character offsets) to paginate large files. Read a file "
        "before overwriting or editing it so the harness can verify its version."
    )
    parameters = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "minLength": 1,
                "description": "File path relative to the workspace root.",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "default": 0,
                "description": "Zero-based character offset to start reading from.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "description": "Maximum number of characters to return.",
            },
        },
        "required": ["file_path"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        *,
        max_output_chars: int = 16000,
        max_file_bytes: int = 2_000_000,
    ) -> None:
        self.max_output_chars = max(1, int(max_output_chars))
        self.max_file_bytes = max(1, int(max_file_bytes))

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        args = invocation.arguments
        context = invocation.context
        invocation.abort_signal.raise_if_aborted()

        target = resolve_workspace_path(context.workspace, args["file_path"])
        if not target.exists():
            raise ToolError("not_found", f"File not found: {target.name}")
        if target.is_dir():
            raise ToolError("not_a_file", f"Path is a directory: {target.name}")
        if not target.is_file():
            raise ToolError("not_a_file", "Path is not a regular file.")

        offset = int(args.get("offset", 0))
        limit = int(args.get("limit", self.max_output_chars))
        if limit > self.max_output_chars:
            raise ToolError(
                "invalid_arguments",
                f"limit must be <= {self.max_output_chars} characters.",
            )

        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise ToolError("read_failed", f"Could not read file: {exc}") from exc
        if len(raw) > self.max_file_bytes:
            raise ToolError(
                "file_too_large",
                f"File is {len(raw)} bytes; limit is {self.max_file_bytes} bytes.",
            )
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolError(
                "unsupported_encoding", "File is not valid UTF-8 text."
            ) from exc

        total = len(content)
        if offset > total:
            raise ToolError(
                "invalid_arguments",
                f"offset {offset} is beyond end of file ({total} characters).",
            )
        end = min(total, offset + limit)
        slice_text = content[offset:end]
        truncated = end < total
        version = _sha256(raw)
        context.versions.record(target, version)
        invocation.abort_signal.raise_if_aborted()

        payload: dict[str, Any] = {
            "ok": True,
            "file_path": _display_path(context.workspace, target),
            "version": version,
            "offset": offset,
            "end": end,
            "total_chars": total,
            "truncated": truncated,
            "content": slice_text,
        }
        if truncated:
            payload["next_offset"] = end
        return ToolResult.succeeded(
            json.dumps(payload, ensure_ascii=False),
            version=version,
            file_path=payload["file_path"],
            total_chars=total,
            truncated=truncated,
        )


# ----------------------------------------------------------------------
# write
# ----------------------------------------------------------------------
class WriteTool(Tool):
    name = "write"
    idempotent = True
    retryable_error_codes = frozenset({"write_failed"})
    description = (
        "Create a new file or overwrite an existing file inside the workspace. "
        "Paths are relative to the workspace root. Creating a new file needs no "
        "version. Overwriting an existing file requires that it was read in this "
        "turn (or that expected_version matches the version returned by read)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "minLength": 1,
                "description": "File path relative to the workspace root.",
            },
            "content": {
                "type": "string",
                "description": "Full UTF-8 file content to write.",
            },
            "expected_version": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Optional version token from read; use 'absent' when "
                    "asserting that the file must not exist yet."
                ),
            },
        },
        "required": ["file_path", "content"],
        "additionalProperties": False,
    }

    def __init__(self, *, max_file_bytes: int = 2_000_000) -> None:
        self.max_file_bytes = max(1, int(max_file_bytes))

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        args = invocation.arguments
        context = invocation.context
        invocation.abort_signal.raise_if_aborted()

        target = resolve_workspace_path(context.workspace, args["file_path"])
        if target.exists() and target.is_dir():
            raise ToolError("is_directory", "Path is a directory.")
        data = args["content"].encode("utf-8")
        if len(data) > self.max_file_bytes:
            raise ToolError(
                "file_too_large",
                f"Content is {len(data)} bytes; limit is {self.max_file_bytes} bytes.",
            )

        exists = target.is_file()
        current_version: str | None = None
        if exists:
            try:
                current_version = _file_version(target)
            except OSError as exc:
                raise ToolError("read_failed", f"Could not read file: {exc}") from exc
        expected_version_arg = args.get("expected_version")
        baseline = _check_version_baseline(
            target,
            exists=exists,
            current_version=current_version,
            tracked=context.versions.get(target),
            expected_version=expected_version_arg,
            operation="overwriting",
        )

        invocation.abort_signal.raise_if_aborted()
        _ensure_parent(target)
        # Re-validate the resolved target after directory creation so a symlink
        # race cannot redirect the write outside the workspace.
        target = resolve_workspace_path(context.workspace, args["file_path"])
        if exists:
            assert baseline is not None
            _atomic_overwrite(target, data, expected_version=baseline)
        else:
            if target.exists():
                raise ToolError(
                    "version_conflict",
                    "File appeared before it could be created; read it first.",
                )
            _atomic_create(target, data)

        version = _sha256(data)
        context.versions.record(target, version)
        payload = {
            "ok": True,
            "file_path": _display_path(context.workspace, target),
            "created": not exists,
            "bytes": len(data),
            "version": version,
        }
        return ToolResult.succeeded(
            json.dumps(payload, ensure_ascii=False),
            file_path=payload["file_path"],
            created=not exists,
            version=version,
        )


# ----------------------------------------------------------------------
# edit
# ----------------------------------------------------------------------
class EditTool(Tool):
    name = "edit"
    description = (
        "Edit an existing UTF-8 text file by replacing old_string with "
        "new_string. old_string must match exactly once; 0 or multiple matches "
        "are rejected without writing. The file must have been read in this "
        "turn (or expected_version must match). Writes are atomic and re-check "
        "the file version first."
    )
    parameters = {
        "type": "object",
        "properties": {
            "file_path": {
                "type": "string",
                "minLength": 1,
                "description": "File path relative to the workspace root.",
            },
            "old_string": {
                "type": "string",
                "minLength": 1,
                "description": "Exact text to replace; must occur exactly once.",
            },
            "new_string": {
                "type": "string",
                "description": "Replacement text.",
            },
            "expected_version": {
                "type": "string",
                "minLength": 1,
                "description": "Optional version token from read.",
            },
        },
        "required": ["file_path", "old_string", "new_string"],
        "additionalProperties": False,
    }

    def __init__(self, *, max_file_bytes: int = 2_000_000) -> None:
        self.max_file_bytes = max(1, int(max_file_bytes))

    async def execute(self, invocation: ToolInvocation) -> ToolResult:
        args = invocation.arguments
        context = invocation.context
        invocation.abort_signal.raise_if_aborted()

        target = resolve_workspace_path(context.workspace, args["file_path"])
        if not target.exists():
            raise ToolError("not_found", f"File not found: {target.name}")
        if target.is_dir():
            raise ToolError("not_a_file", f"Path is a directory: {target.name}")
        if not target.is_file():
            raise ToolError("not_a_file", "Path is not a regular file.")

        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise ToolError("read_failed", f"Could not read file: {exc}") from exc
        if len(raw) > self.max_file_bytes:
            raise ToolError(
                "file_too_large",
                f"File is {len(raw)} bytes; limit is {self.max_file_bytes} bytes.",
            )
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolError(
                "unsupported_encoding", "File is not valid UTF-8 text."
            ) from exc

        current_version = _sha256(raw)
        baseline = _check_version_baseline(
            target,
            exists=True,
            current_version=current_version,
            tracked=context.versions.get(target),
            expected_version=args.get("expected_version"),
            operation="editing",
        )
        assert baseline is not None

        old_string = args["old_string"]
        new_string = args["new_string"]
        if old_string == new_string:
            raise ToolError(
                "no_change", "old_string and new_string are identical."
            )
        count = content.count(old_string)
        if count == 0:
            raise ToolError(
                "old_string_not_found",
                "old_string was not found in the file; read it again for exact text.",
            )
        if count > 1:
            raise ToolError(
                "old_string_not_unique",
                f"old_string matched {count} times; it must match exactly once.",
                occurrences=count,
            )
        new_content = content.replace(old_string, new_string, 1)
        data = new_content.encode("utf-8")
        if len(data) > self.max_file_bytes:
            raise ToolError(
                "file_too_large",
                f"Resulting file is {len(data)} bytes; limit is {self.max_file_bytes}.",
            )
        invocation.abort_signal.raise_if_aborted()

        _atomic_overwrite(target, data, expected_version=baseline)
        version = _sha256(data)
        context.versions.record(target, version)
        payload = {
            "ok": True,
            "file_path": _display_path(context.workspace, target),
            "replacements": 1,
            "bytes": len(data),
            "version": version,
        }
        return ToolResult.succeeded(
            json.dumps(payload, ensure_ascii=False),
            file_path=payload["file_path"],
            replacements=1,
            version=version,
        )
