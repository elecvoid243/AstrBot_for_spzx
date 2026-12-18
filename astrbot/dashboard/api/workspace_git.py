"""Read-only Git routes for ChatUI workbenches."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse, Response

from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services.workspace_git import (
    GitHttpResult,
    WorkspaceGitError,
    WorkspaceGitService,
)

from .auth import require_dashboard_user

router = APIRouter(tags=["Chat"])


def get_service(request: Request) -> WorkspaceGitService:
    """Return the Git workspace service bound to the application."""
    return request.app.state.services.workspace_git


def _response(result: GitHttpResult) -> Response:
    """Convert one service result into a Starlette/FastAPI response."""
    if result.status_code == 304:
        return Response(status_code=304, headers=result.headers)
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


def _require_umo(umo: str | None) -> str:
    """Reject requests without an owned ChatUI origin."""
    if not umo:
        raise ApiError("Permission denied", status_code=403)
    return umo


@router.get("/chat/git-repo-check")
async def get_chat_git_repo_check(
    request: Request,
    umo: str | None = None,
    path: str = "",
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Probe the owned project directory for a Git repository."""
    try:
        result = await service.repo_check(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            path=path,
            worktree=worktree,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-status")
async def get_chat_git_status(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Return the working tree status of an owned project."""
    try:
        result = await service.status(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-diff")
async def get_chat_git_diff(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    scope: str | None = None,
    offset: str | None = None,
    limit: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Return paginated changed-file metadata for an owned project."""
    try:
        result = await service.diff(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            scope=scope,
            offset=offset,
            limit=limit,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-diff/file")
async def get_chat_git_diff_file(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    path: str = "",
    scope: str | None = None,
    offset: str | None = None,
    limit: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Return the on-demand patch for one changed file."""
    try:
        result = await service.diff_file(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            path=path,
            scope=scope,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-diff/full")
async def get_chat_git_diff_full(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    scope: str | None = None,
    offset: str | None = None,
    limit: str | None = None,
    path: str = "",
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Return the complete scoped patch for an owned project."""
    try:
        result = await service.diff_full(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            scope=scope,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-log")
async def get_chat_git_log(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    n: str | None = None,
    ref: str | None = None,
    path: str | None = None,
    author: str | None = None,
    since: str | None = None,
    until: str | None = None,
    grep: str | None = None,
    all_refs: str | None = Query(default=None, alias="all"),
    topo: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Return filtered Git history for an owned project."""
    try:
        result = await service.log(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            n=n,
            ref=ref,
            path=path,
            author=author,
            since=since,
            until=until,
            grep=grep,
            all_refs=all_refs,
            topo=topo,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-show")
async def get_chat_git_show(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    ref: str | None = None,
    max_files: str | None = None,
    path: str | None = None,
    full_patch: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Return commit details and optional single-file or full patches."""
    try:
        result = await service.show(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            ref=ref,
            max_files=max_files,
            path=path,
            full_patch=full_patch,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-branches")
async def get_chat_git_branches(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """List local and remote branches, tags and remote names."""
    try:
        result = await service.branches(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-remotes")
async def get_chat_git_remotes(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """List configured Git remotes with their URLs."""
    try:
        result = await service.remotes(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-stats")
async def get_chat_git_stats(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    max_commits: str | None = None,
    top_files: str | None = None,
    ref: str | None = None,
    since: str | None = None,
    until: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Return per-day and hot-file Git change statistics."""
    try:
        result = await service.stats(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            max_commits=max_commits,
            top_files=top_files,
            ref=ref,
            since=since,
            until=until,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-file")
async def get_chat_git_file(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    ref: str | None = None,
    path: str = "",
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Read a file blob from a Git revision or the index."""
    try:
        result = await service.file(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            ref=ref,
            path=path,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-file-diff")
async def get_chat_git_file_diff(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    from_ref: str = Query(default="", alias="from"),
    to: str = "",
    path: str = "",
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Compare one file between two Git revisions."""
    try:
        result = await service.file_diff(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
            from_ref=from_ref,
            to_ref=to,
            path=path,
            if_none_match=request.headers.get("if-none-match", "") or "",
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-file-export")
async def export_chat_git_file(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Export a historical file blob and expose it as an attachment."""
    body = payload if isinstance(payload, dict) else {}
    effective_umo = body.get("umo") or umo
    effective_worktree = (
        body.get("worktree") if body.get("worktree") is not None else worktree
    )
    if not isinstance(effective_umo, str) or not effective_umo:
        raise ApiError("Permission denied", status_code=403)
    if effective_worktree is not None and not isinstance(effective_worktree, str):
        raise ApiError("Invalid worktree", status_code=403)
    try:
        result = await service.file_export(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=body,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)
