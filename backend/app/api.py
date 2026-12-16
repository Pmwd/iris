from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request

from .api_approvals import router as approvals_router
from .api_memory import router as memory_router
from .api_metrics import router as metrics_router
from .api_processes import router as processes_router
from .api_sessions import router as sessions_router
from .api_workspaces import router as workspaces_router
from .config import Settings, normalize_execution_backend, resolve_claude_executable
from .maintenance import backup_database, list_backups as list_backup_files
from .repository import Repository
from .roles import list_roles
from .services.health import probe_cli

router = APIRouter(prefix="/api")


def _repo(request: Request) -> Repository:
    return request.app.state.repo


def _settings(request: Request) -> Settings:
    return request.app.state.settings


@router.get("/health")
async def health(request: Request) -> dict[str, Any]:
    settings = _settings(request)
    repo = _repo(request)
    result: dict[str, Any] = {
        "status": "degraded",
        "data_dir": str(settings.data_dir),
        "db_path": str(settings.db_path),
        "host": settings.host,
        "cli": {
            "installed": False,
            "version": None,
            "auth_ok": None,
            "auth_method": None,
            "api_provider": None,
        },
    }

    cli_info = await asyncio.to_thread(probe_cli, settings)
    result["cli"] = cli_info
    try:
        workspace_count = len(repo.list_projects())
    except Exception:
        workspace_count = 0
    result["workspace_count"] = workspace_count
    result["execution_backend"] = getattr(
        request.app.state.session_manager, "execution_backend", "cli"
    )
    backend = normalize_execution_backend(settings.execution_backend)
    result["harness"] = {
        "provider": settings.harness_provider,
        "base_url": settings.harness_base_url,
        "model": settings.harness_model,
        "max_iterations": settings.harness_max_iterations,
        "timeout_seconds": settings.harness_timeout_seconds,
        "tool_permissions": settings.harness_tool_permissions,
    }
    sdk_path = resolve_claude_executable(settings)
    result["sdk_cli_path"] = str(sdk_path) if sdk_path else None
    if backend == "coding_harness":
        harness_ok = bool(
            (settings.harness_provider or "").strip()
            and (settings.harness_base_url or "").strip()
            and (settings.harness_model or "").strip()
        )
        result["status"] = "ok" if harness_ok else "degraded"
    elif cli_info.get("installed"):
        result["status"] = "ok" if cli_info.get("auth_ok") is not False else "degraded"
    return result


@router.post("/maintenance/backup")
def create_backup(request: Request) -> dict[str, Any]:
    settings = _settings(request)
    return backup_database(settings.db_path, settings.data_dir / "backups")


@router.get("/maintenance/backups")
def list_backups(request: Request) -> list[dict[str, Any]]:
    return list_backup_files(_settings(request).data_dir / "backups")


@router.get("/roles")
def roles() -> list[dict[str, Any]]:
    return list_roles()


router.include_router(workspaces_router)
router.include_router(sessions_router)
router.include_router(memory_router)
router.include_router(approvals_router)
router.include_router(processes_router)
router.include_router(metrics_router)
