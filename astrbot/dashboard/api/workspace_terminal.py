"""Persistent terminal routes for ChatUI sessions (administrator only)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import StreamingResponse

from astrbot.dashboard.responses import ApiError, ok
from astrbot.dashboard.services.workspace_terminal import (
    SSE_HEADERS,
    SSE_MEDIA_TYPE,
    WorkspaceTerminalError,
    WorkspaceTerminalService,
)

from .auth import require_dashboard_user

router = APIRouter(tags=["Chat"])


def get_service(request: Request) -> WorkspaceTerminalService:
    """Return the terminal service bound to the application."""
    return request.app.state.services.workspace_terminal


def _role(request: Request) -> str | None:
    """Read the authenticated Dashboard account role."""
    account = getattr(request.state, "dashboard_account", None)
    return getattr(account, "role", None)


@router.post("/chat/terminal/start")
async def start_chat_terminal(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceTerminalService = Depends(get_service),
):
    """Start or replace the owned session's persistent terminal shell."""
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        data = await service.start(
            owner=username,
            role=_role(request),
            umo=umo,
            shell=body.get("shell"),
            cwd=body.get("cwd"),
        )
    except WorkspaceTerminalError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return ok(data)


@router.get("/chat/terminal/stream")
async def stream_chat_terminal(
    request: Request,
    umo: str | None = None,
    session_id: str | None = None,
    cursor: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceTerminalService = Depends(get_service),
):
    """Stream persistent terminal output as server-sent events."""
    if not umo:
        raise ApiError("Permission denied", status_code=403)
    if not session_id:
        raise ApiError("Session is unavailable", status_code=403)
    try:
        parsed_cursor = max(0, int(cursor or "0"))
    except ValueError:
        parsed_cursor = 0
    try:
        await service.authorize_stream(
            owner=username,
            role=_role(request),
            umo=umo,
            session_id=session_id,
        )
    except WorkspaceTerminalError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return StreamingResponse(
        service.stream_events(
            umo=umo,
            session_id=session_id,
            cursor=parsed_cursor,
        ),
        media_type=SSE_MEDIA_TYPE,
        headers=SSE_HEADERS,
    )


@router.post("/chat/terminal/input")
async def input_chat_terminal(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceTerminalService = Depends(get_service),
):
    """Write text input to the owned terminal session."""
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    session_id = body.get("session_id")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    if not isinstance(session_id, str):
        session_id = ""
    chars = body.get("chars")
    if not isinstance(chars, str) or not chars:
        raise ApiError("chars is required", status_code=400)
    try:
        data = await service.input(
            owner=username,
            role=_role(request),
            umo=umo,
            session_id=session_id,
            chars=chars,
        )
    except WorkspaceTerminalError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return ok(data)


@router.post("/chat/terminal/interrupt")
async def interrupt_chat_terminal(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceTerminalService = Depends(get_service),
):
    """Interrupt the currently running command in the owned terminal."""
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    session_id = body.get("session_id")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    if not isinstance(session_id, str):
        session_id = ""
    try:
        data = await service.interrupt(
            owner=username,
            role=_role(request),
            umo=umo,
            session_id=session_id,
        )
    except WorkspaceTerminalError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return ok(data)


@router.post("/chat/terminal/stop")
async def stop_chat_terminal(
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    username: str = Depends(require_dashboard_user),
    service: WorkspaceTerminalService = Depends(get_service),
):
    """Terminate and clean up the owned terminal session."""
    body = payload if isinstance(payload, dict) else {}
    umo = body.get("umo")
    session_id = body.get("session_id")
    if not isinstance(umo, str) or not umo:
        raise ApiError("Permission denied", status_code=403)
    if not isinstance(session_id, str):
        session_id = ""
    try:
        data = await service.stop(
            owner=username,
            role=_role(request),
            umo=umo,
            session_id=session_id,
        )
    except WorkspaceTerminalError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return ok(data)


@router.get("/chat/terminal/status")
async def get_chat_terminal_status(
    request: Request,
    umo: str | None = None,
    session_id: str | None = None,
    username: str = Depends(require_dashboard_user),
    service: WorkspaceTerminalService = Depends(get_service),
):
    """Return the live terminal snapshot and reconnect cursor."""
    if not umo:
        raise ApiError("Permission denied", status_code=403)
    try:
        data = await service.status(
            owner=username,
            role=_role(request),
            umo=umo,
            session_id=session_id,
        )
    except WorkspaceTerminalError as exc:
        raise ApiError(exc.message, status_code=exc.status_code) from exc
    return ok(data)
