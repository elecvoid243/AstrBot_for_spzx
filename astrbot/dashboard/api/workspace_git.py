"""Git routes for ChatUI workbenches."""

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


def _write_request_target(
    body: Any, umo: str | None, worktree: str | None
) -> tuple[str, str | None]:
    """Extract the owned origin and worktree for a local Git write request.

    Args:
        body: Parsed JSON body, possibly missing or non-dict.
        umo: Fallback owned ChatUI origin from the query string.
        worktree: Fallback worktree from the query string.

    Returns:
        The effective origin and optional worktree selection.

    Raises:
        ApiError: The request has no owned origin or an invalid worktree.
    """
    body_dict = body if isinstance(body, dict) else {}
    effective_umo = body_dict.get("umo") or umo
    if not isinstance(effective_umo, str) or not effective_umo:
        raise ApiError("Permission denied", status_code=403)
    effective_worktree = body_dict.get("worktree") or worktree or None
    if effective_worktree is not None and not isinstance(effective_worktree, str):
        raise ApiError("Invalid worktree", status_code=403)
    return effective_umo, effective_worktree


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


@router.post("/chat/git-init")
async def post_chat_git_init(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Initialize a Git repository in an owned plain directory."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.init_repo(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-stage")
async def post_chat_git_stage(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Stage selected files or all changes in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.stage(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-unstage")
async def post_chat_git_unstage(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Unstage selected files or all staged changes in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.unstage(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-commit")
async def post_chat_git_commit(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Commit staged changes in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.commit(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-commit-amend")
async def post_chat_git_commit_amend(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Amend the current HEAD commit message in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.commit_amend(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-branch-create")
async def post_chat_git_branch_create(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Create a local branch in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.branch_create(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-branch-switch")
async def post_chat_git_branch_switch(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Switch the current branch in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.branch_switch(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-branch-delete")
async def post_chat_git_branch_delete(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Delete a local branch in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.branch_delete(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/file-restore")
async def post_chat_file_restore(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Restore a workspace file to HEAD or its index entry."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.file_restore(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/file-discard-hunk")
async def post_chat_file_discard_hunk(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Discard one hunk from a workspace file's diff."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.file_discard_hunk(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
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


@router.get("/chat/git-conflict-status")
async def get_chat_git_conflict_status(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Return the current conflict operation and hunk details."""
    try:
        result = await service.conflict_status(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-conflict-resolve")
async def post_chat_git_conflict_resolve(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Resolve conflicted files by hunk, side, content or all."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.conflict_resolve(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-conflict-continue")
async def post_chat_git_conflict_continue(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Complete a merge, cherry-pick, revert or rebase after resolution."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.conflict_continue(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-conflict-abort")
async def post_chat_git_conflict_abort(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Abort an in-progress merge, cherry-pick, revert or rebase."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.conflict_abort(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-merge")
async def post_chat_git_merge(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Merge a reference into the owned workspace HEAD."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.merge(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-cherry-pick")
async def post_chat_git_cherry_pick(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Cherry-pick one commit onto the owned workspace HEAD."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.cherry_pick(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-revert")
async def post_chat_git_revert(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Create a revert commit for a reference in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.revert(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-reset")
async def post_chat_git_reset(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Reset the current branch to an explicit commit."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.reset(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-squash")
async def post_chat_git_squash(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Squash contiguous commits from HEAD into one replacement commit."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.squash(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.get("/chat/git-stash")
async def get_chat_git_stash(
    request: Request,
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """List stash entries with per-file change details."""
    try:
        result = await service.stash_list(
            owner=username,
            role=_role(request),
            umo=_require_umo(umo),
            worktree=worktree,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-stash")
async def post_chat_git_stash(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Stash tracked and untracked changes in an owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.stash_push(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-stash-pop")
async def post_chat_git_stash_pop(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Apply one stash entry back to a clean owned workspace."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.stash_pop(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-stash-drop")
async def post_chat_git_stash_drop(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Delete one stash entry from an owned repository."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.stash_drop(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-tag-create")
async def post_chat_git_tag_create(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Create a lightweight tag pinned to a commit."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.tag_create(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-pull")
async def post_chat_git_pull(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Pull a remote into the owned workspace (administrator only)."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.pull(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-push")
async def post_chat_git_push(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Push the current branch to a remote (administrator only)."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.push(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-remote-set-url")
async def post_chat_git_remote_set_url(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Add or update a remote URL (administrator only)."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.remote_set_url(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)


@router.post("/chat/git-remote-remove")
async def post_chat_git_remote_remove(
    request: Request,
    payload: Any = Body(default=None),
    umo: str | None = None,
    worktree: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceGitService = Depends(get_service),
):
    """Remove a configured remote (administrator only)."""
    effective_umo, effective_worktree = _write_request_target(payload, umo, worktree)
    try:
        result = await service.remote_remove(
            owner=username,
            role=_role(request),
            umo=effective_umo,
            worktree=effective_worktree,
            body=payload,
        )
    except WorkspaceGitError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return _response(result)
