"""Read-only workspace file routes for ChatUI."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse, Response

from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services.workspace_files import (
    FileHttpResult,
    WorkspaceFileError,
    WorkspaceFileService,
)

from .auth import require_dashboard_user

router = APIRouter(tags=["Chat"])


def get_service(request: Request) -> WorkspaceFileService:
    """Return the workspace file service bound to the application."""
    return request.app.state.services.workspace_files


def _response(result: FileHttpResult) -> Response:
    """Convert one service result into a Starlette/FastAPI response."""
    if result.status_code == 304:
        return Response(status_code=304, headers=result.headers)
    if isinstance(result.body, bytes):
        return Response(
            content=result.body,
            status_code=result.status_code,
            headers=result.headers,
        )
    if result.body is None:
        return Response(status_code=result.status_code, headers=result.headers)
    return JSONResponse(
        content=result.body,
        status_code=result.status_code,
        headers=result.headers,
    )


def _role(request: Request) -> str | None:
    """Read the authenticated Dashboard account role."""
    account = getattr(request.state, "dashboard_account", None)
    return getattr(account, "role", None)


@router.get("/chat/file-browser")
async def get_chat_file_browser(
    request: Request,
    umo: str | None = None,
    path: str = "",
    worktree: str | None = None,
    scope: str = "workspace",
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Read a directory, text file or symlink from an owned workspace.

    Args:
        request: Authenticated Dashboard request.
        umo: Exact owned ChatUI session origin.
        path: Workspace-relative or workspace-contained absolute path.
        worktree: Optional registered checkout selected by an administrator.
        scope: `host` selects the administrator-only host file mode.
        username: Authenticated resource owner.
        service: Workspace file resolver and reader.

    Returns:
        A file-browser JSON envelope, or 304 for a matching ETag.
    """
    if not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        result = await service.file_browser(
            owner=username,
            role=_role(request),
            umo=umo,
            path=path,
            worktree=worktree,
            scope=scope,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/file-binary")
async def get_chat_file_binary(
    request: Request,
    umo: str | None = None,
    path: str = "",
    worktree: str | None = None,
    scope: str = "workspace",
    ref: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Stream whitelisted file bytes from a workspace, Git ref or host.

    Args:
        request: Authenticated Dashboard request.
        umo: Exact owned ChatUI session origin.
        path: Workspace relative/contained path or absolute host path.
        worktree: Optional registered checkout for administrator previews.
        scope: `host` selects the administrator-only host file mode.
        ref: Optional Git ref for historical binary content.
        username: Authenticated resource owner.
        service: Workspace file resolver and reader.

    Returns:
        Raw bytes with preview headers, a 304, or a JSON error envelope.
    """
    if not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        result = await service.file_binary(
            owner=username,
            role=_role(request),
            umo=umo,
            path=path,
            worktree=worktree,
            scope=scope,
            ref=ref,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/file-search")
async def search_chat_files(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Search file contents inside an owned workspace.

    Args:
        request: Authenticated Dashboard request.
        payload: Search body matching the previous extension field names.
        username: Authenticated resource owner.
        service: Workspace file resolver and searcher.

    Returns:
        The existing search result envelope.
    """
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.search_files(
            owner=username,
            role=_role(request),
            umo=umo,
            worktree=body.get("worktree"),
            body=body,
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc


@router.post("/chat/file-name-search")
async def search_chat_file_names(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Match workspace basenames inside an owned workspace.

    Args:
        request: Authenticated Dashboard request.
        payload: Search body matching the previous extension field names.
        username: Authenticated resource owner.
        service: Workspace file resolver and searcher.

    Returns:
        The existing filename search result envelope.
    """
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.search_file_names(
            owner=username,
            role=_role(request),
            umo=umo,
            worktree=body.get("worktree"),
            body=body,
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
