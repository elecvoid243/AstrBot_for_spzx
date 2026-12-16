from __future__ import annotations

import os
from contextlib import suppress
from pathlib import Path

import psutil
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse

from astrbot.dashboard.async_utils import run_maybe_async
from astrbot.dashboard.responses import error, ok
from astrbot.dashboard.schemas import (
    ChatProjectRequest,
    ChatWorkspaceChange,
    ChatWorktreeActivation,
    ChatWorktreeManagement,
)
from astrbot.dashboard.services.chatui_project_service import (
    ChatUIProjectService,
    ChatUIProjectServiceError,
)

from .auth import AuthContext, ScopeDependency, require_dashboard_user

router = APIRouter(tags=["Chat Projects"])
legacy_router = APIRouter(
    prefix="/api/chatui_project",
    tags=["Dashboard Chat Projects"],
    include_in_schema=False,
)


def get_service(request: Request) -> ChatUIProjectService:
    return request.app.state.services.chat_projects


require_chat_scope = ScopeDependency("chat")


async def _json_or_empty(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _model_dict(payload) -> dict:
    return payload.model_dump(exclude_none=True)


async def _run(operation):
    try:
        result = await run_maybe_async(operation)
        return ok(result)
    except ChatUIProjectServiceError as exc:
        return error(str(exc))


@router.get("/chat/host-directories")
def browse_host_directories(
    request: Request,
    path: str | None = None,
    drives: bool = False,
    _username: str = Depends(require_dashboard_user),
):
    """List immediate directories for the administrator's workspace picker.

    Args:
        request: Authenticated Dashboard request.
        path: Absolute host path. Defaults to the host account's home.
        drives: List mounted roots instead of browsing a path.
        _username: Authenticated Dashboard identity.

    Returns:
        Directory names and absolute paths, or a picker error code.

    Raises:
        HTTPException: If the caller is not a signed-in administrator.
    """
    if request.state.dashboard_account.role != "admin":
        raise HTTPException(403, "Administrator access required")

    try:
        if drives:
            roots = set()
            for part in psutil.disk_partitions():
                # An empty optical drive can raise OSError on Windows.
                with suppress(OSError):
                    if Path(part.mountpoint).is_dir():
                        roots.add(part.mountpoint)
            if os.name != "nt":
                roots.add("/")
            return ok({"drives": sorted(roots)})
        directory = Path.home() if path is None else Path(path)
        if not directory.is_absolute():
            return error("path_not_found")
        directory = directory.resolve(strict=True)
        entries = []
        truncated = False
        for child in directory.iterdir():
            try:
                if child.is_symlink() or not child.is_dir():
                    continue
            except OSError:
                continue
            if len(entries) == 1000:
                truncated = True
                break
            entries.append({"name": child.name, "path": str(child)})
        entries.sort(key=lambda entry: entry["name"].casefold())
        return ok({"path": str(directory), "entries": entries, "truncated": truncated})
    except PermissionError:
        return error("permission_denied")
    except (OSError, RuntimeError, ValueError):
        return error("path_not_found")


@router.get("/chat/workspace")
async def get_chat_workspace(
    umo: str,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    """Read the workspace of an owned chat session.
    \f

    Args:
        umo: Exact WebChat session origin.
        username: Dashboard identity used to verify session ownership.
        service: Project service that checks the session and project.

    Returns:
        Project and current working directory.
    """
    return await _run(lambda: service.chat_workspace(username, umo))


@router.post("/chat/workspace")
async def change_chat_workspace(
    request: Request,
    payload: ChatWorkspaceChange,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    """Load a host directory or leave the current project.
    \f

    Args:
        request: Dashboard request carrying the account role.
        payload: Session origin and directory, or null to leave.
        username: Dashboard identity used to verify session ownership.
        service: Project service that checks the session and project.

    Returns:
        Confirmed workspace after the change.

    Raises:
        HTTPException: A non-admin requested a host directory.
    """
    # Only loading a directory grants access to a new host path.
    if (
        payload.directory is not None
        and request.state.dashboard_account.role != "admin"
    ):
        raise HTTPException(403, "Administrator access required")
    return await _run(
        lambda: service.chat_workspace(username, payload.umo, change=payload)
    )


@router.get("/chat/worktrees")
async def list_chat_worktrees(
    request: Request,
    umo: str,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    """List Git worktrees for an owned project session.
    \f

    Args:
        request: Dashboard request carrying the account role.
        umo: Exact main session origin.
        username: Dashboard identity used to verify session ownership.
        service: Project service that checks the session and project.

    Returns:
        Available Git worktrees.

    Raises:
        HTTPException: The caller lacks administrator privileges.
    """
    # The list exposes paths outside the current workspace.
    if request.state.dashboard_account.role != "admin":
        raise HTTPException(403, "Administrator access required")
    return await _run(lambda: service.chat_worktrees(username, umo))


@router.post("/chat/worktrees/activate")
async def activate_chat_worktree(
    request: Request,
    payload: ChatWorktreeActivation,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    """Select or clear the active worktree for one session.
    \f

    Args:
        request: Dashboard request carrying the account role.
        payload: Main session origin and worktree selection.
        username: Dashboard identity used to verify session ownership.
        service: Project service that checks the session and project.

    Returns:
        Confirmed session workspace.

    Raises:
        HTTPException: The caller lacks administrator privileges.
    """
    # Activation can extend write access to another checkout.
    if request.state.dashboard_account.role != "admin":
        raise HTTPException(403, "Administrator access required")
    return await _run(
        lambda: service.chat_worktrees(username, payload.umo, change=payload)
    )


@router.post("/chat/worktrees/manage")
async def manage_chat_worktree(
    request: Request,
    payload: ChatWorktreeManagement,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    """Manage Git worktrees for an owned project session.
    \f

    Args:
        request: Dashboard request carrying the account role.
        payload: Main session origin and Git operation.
        username: Dashboard identity used to verify session ownership.
        service: Project service that checks the session and project.

    Returns:
        Result of the worktree operation.

    Raises:
        HTTPException: The caller lacks administrator privileges.
    """
    # Git operations can modify checkouts shared by other sessions.
    if request.state.dashboard_account.role != "admin":
        raise HTTPException(403, "Administrator access required")
    return await _run(
        lambda: service.chat_worktrees(username, payload.umo, change=payload)
    )


@router.get("/chat/projects")
async def list_chat_projects(
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(lambda: service.list_projects(auth.username))


@legacy_router.get("/list")
async def list_dashboard_chat_projects(
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(lambda: service.list_projects(username))


@router.post("/chat/projects")
async def create_chat_project(
    payload: ChatProjectRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(
        lambda: service.create_project(auth.username, _model_dict(payload))
    )


@legacy_router.post("/create")
async def create_dashboard_chat_project(
    request: Request,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    body = await _json_or_empty(request)
    return await _run(lambda: service.create_project(username, body))


@router.get("/chat/projects/{project_id}")
async def get_chat_project(
    project_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(lambda: service.get_project(auth.username, project_id))


@legacy_router.get("/get")
async def get_dashboard_chat_project(
    project_id: str | None = Query(default=None),
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(lambda: service.get_project_from_query(username, project_id))


@router.patch("/chat/projects/{project_id}")
async def update_chat_project(
    project_id: str,
    payload: ChatProjectRequest,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(
        lambda: service.update_project(
            auth.username,
            {"project_id": project_id, **_model_dict(payload)},
        )
    )


@legacy_router.post("/update")
async def update_dashboard_chat_project(
    request: Request,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    body = await _json_or_empty(request)
    return await _run(lambda: service.update_project(username, body))


@router.delete("/chat/projects/{project_id}")
async def delete_chat_project(
    project_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(lambda: service.delete_project(auth.username, project_id))


@legacy_router.get("/delete")
async def delete_dashboard_chat_project(
    project_id: str | None = Query(default=None),
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(lambda: service.delete_project_from_query(username, project_id))


@router.get("/chat/projects/{project_id}/sessions")
async def list_chat_project_sessions(
    project_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(lambda: service.get_project_sessions(auth.username, project_id))


@router.get("/chat/projects/{project_id}/workspace/files")
async def list_chat_project_workspace_files(
    project_id: str,
    path: str = Query(default=""),
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(
        lambda: service.list_workspace_files(auth.username, project_id, path)
    )


@router.get("/chat/projects/{project_id}/workspace/file")
async def get_chat_project_workspace_file(
    project_id: str,
    path: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(
        lambda: service.get_workspace_file(auth.username, project_id, path)
    )


@router.get("/chat/projects/{project_id}/workspace/file/download")
async def download_chat_project_workspace_file(
    project_id: str,
    path: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    try:
        workspace_root, file_path = await service.get_workspace_file_location(
            auth.username,
            project_id,
            path,
        )
    except ChatUIProjectServiceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    workspace_root_path = os.path.normcase(os.path.realpath(workspace_root))
    download_path = os.path.normcase(os.path.realpath(file_path))
    workspace_root_prefix = os.path.join(workspace_root_path, "")
    if download_path != workspace_root_path and not download_path.startswith(
        workspace_root_prefix
    ):
        raise HTTPException(status_code=400, detail="Invalid workspace path")
    return FileResponse(download_path, filename=os.path.basename(download_path))


@legacy_router.get("/get_sessions")
async def list_dashboard_chat_project_sessions(
    project_id: str | None = Query(default=None),
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(
        lambda: service.get_project_sessions_from_query(username, project_id)
    )


@router.post("/chat/projects/{project_id}/sessions/{session_id}")
async def add_chat_project_session(
    project_id: str,
    session_id: str,
    position: int | None = Query(default=None),
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(
        lambda: service.add_session_to_project(
            auth.username,
            {
                "project_id": project_id,
                "session_id": session_id,
                "position": position,
            },
        )
    )


@legacy_router.post("/add_session")
async def add_dashboard_chat_project_session(
    request: Request,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    body = await _json_or_empty(request)
    return await _run(lambda: service.add_session_to_project(username, body))


@router.delete("/chat/projects/sessions/{session_id}")
async def remove_chat_project_session(
    session_id: str,
    auth: AuthContext = Depends(require_chat_scope),
    service: ChatUIProjectService = Depends(get_service),
):
    return await _run(
        lambda: service.remove_session_from_project(
            auth.username,
            {"session_id": session_id},
        )
    )


@legacy_router.post("/remove_session")
async def remove_dashboard_chat_project_session(
    request: Request,
    username: str = Depends(require_dashboard_user),
    service: ChatUIProjectService = Depends(get_service),
):
    body = await _json_or_empty(request)
    return await _run(lambda: service.remove_session_from_project(username, body))
