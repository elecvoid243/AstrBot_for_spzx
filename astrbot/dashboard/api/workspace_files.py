"""Workspace file read and manual edit routes for ChatUI."""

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


@router.post("/chat/file-write")
async def write_chat_file(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Save editor text into an owned workspace file.

    Args:
        request: Authenticated Dashboard request.
        payload: File path, text content and optional revision/format hints.
        username: Authenticated resource owner.
        service: Workspace file editor service.

    Returns:
        The existing file-write envelope including conflict revisions.
    """
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.write_file(
            owner=username,
            role=_role(request),
            umo=umo,
            path=body.get("path", ""),
            content=body.get("content", ""),
            worktree=body.get("worktree"),
            base_revision=body.get("base_revision"),
            encoding=body.get("encoding"),
            newline=body.get("newline"),
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc


@router.post("/chat/file-rename")
async def rename_chat_file(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Rename a workspace file in its existing directory.

    Args:
        request: Authenticated Dashboard request.
        payload: Source path and pure destination filename.
        username: Authenticated resource owner.
        service: Workspace file editor service.

    Returns:
        The existing file-rename envelope with the actual destination.
    """
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.rename_file(
            owner=username,
            role=_role(request),
            umo=umo,
            path=body.get("path", ""),
            new_name=body.get("new_name", ""),
            worktree=body.get("worktree"),
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc


@router.post("/chat/file-remove")
async def remove_chat_file(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Move a workspace file to the system recycle bin.

    Args:
        request: Authenticated Dashboard request.
        payload: Workspace file path.
        username: Authenticated resource owner.
        service: Workspace file editor service.

    Returns:
        The existing file-remove envelope; failures preserve the file.
    """
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.remove_file(
            owner=username,
            role=_role(request),
            umo=umo,
            path=body.get("path", ""),
            worktree=body.get("worktree"),
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc


@router.post("/chat/docs")
async def create_chat_doc(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Create or overwrite a Markdown document in an owned workspace.

    Args:
        request: Authenticated Dashboard request.
        payload: Document path, text content and optional revision hints.
        username: Authenticated resource owner.
        service: Workspace file editor service.

    Returns:
        The existing docs create/upsert envelope.
    """
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.write_doc(
            owner=username,
            role=_role(request),
            umo=umo,
            path=body.get("path", ""),
            content=body.get("content", ""),
            worktree=body.get("worktree"),
            base_revision=body.get("base_revision"),
            encoding=body.get("encoding"),
            newline=body.get("newline"),
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc


@router.patch("/chat/docs")
async def rename_chat_doc(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Rename or move a Markdown document in an owned workspace.

    Args:
        request: Authenticated Dashboard request.
        payload: Existing and destination Markdown paths.
        username: Authenticated resource owner.
        service: Workspace file editor service.

    Returns:
        The existing docs rename envelope.
    """
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.rename_doc(
            owner=username,
            role=_role(request),
            umo=umo,
            path=body.get("path", ""),
            new_path=body.get("new_path", ""),
            worktree=body.get("worktree"),
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc


@router.delete("/chat/docs")
async def delete_chat_doc(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Move a Markdown document from an owned workspace to the recycle bin.

    Args:
        request: Authenticated Dashboard request.
        payload: Markdown document path.
        username: Authenticated resource owner.
        service: Workspace file editor service.

    Returns:
        The existing docs delete envelope; failures preserve the file.
    """
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.delete_doc(
            owner=username,
            role=_role(request),
            umo=umo,
            path=body.get("path", ""),
            worktree=body.get("worktree"),
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc


@router.post("/chat/host-file-write")
async def write_host_file(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Replace an administrator-managed host text file by disk revision.

    Args:
        request: Authenticated Dashboard request.
        payload: Owned chat origin, absolute path, content and revision.
        username: Authenticated resource owner.
        service: Workspace file editor service.

    Returns:
        The existing host save envelope including conflict revisions.
    """
    if _role(request) != "admin":
        raise ApiError("Permission denied", status_code=403)
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.host_file_write(
            owner=username,
            role=_role(request),
            umo=umo,
            path=body.get("path"),
            content=body.get("content"),
            base_revision=body.get("base_revision"),
            encoding=body.get("encoding"),
            newline=body.get("newline"),
            worktree=body.get("worktree"),
            ref=body.get("ref"),
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc


@router.post("/chat/host-file-manage")
async def manage_host_file(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceFileService = Depends(get_service),
):
    """Rename or recycle one administrator-managed host file.

    Args:
        request: Authenticated Dashboard request.
        payload: Owned chat origin, absolute path and operation details.
        username: Authenticated resource owner.
        service: Workspace file editor service.

    Returns:
        The existing host management envelope; failures preserve the file.
    """
    if _role(request) != "admin":
        raise ApiError("Permission denied", status_code=403)
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        return await service.host_file_manage(
            owner=username,
            role=_role(request),
            umo=umo,
            body=body,
        )
    except WorkspaceFileError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
