"""Owned terminal page operations for ChatUI sessions.

The terminal page is administrator-only. Every operation verifies that the
authenticated account owns the exact conversation origin (``umo``), and every
terminal session is bound to that origin plus its terminal identifier. The
persistent shell manager is independent from the Agent shell session manager.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.core.terminal_session import SHELL_KINDS, TerminalSessionManager
from astrbot.core.workspace import (
    WorkspaceUnavailable,
    parse_webchat_umo,
    resolve_run_workspace,
)

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Pragma": "no-cache",
}
SSE_MEDIA_TYPE = "text/event-stream"


@dataclass
class WorkspaceTerminalError(Exception):
    """A terminal request outside the authorized account or workspace."""

    message: str = "Resource is unavailable"
    status_code: int = 403


def _sse_event(event_type: str, data: Any) -> str:
    """Serialize one SSE ``data:`` frame with compact JSON."""
    payload = json.dumps(
        {"type": event_type, "data": data},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return f"data: {payload}\n\n"


class WorkspaceTerminalService:
    """Resolve owned workspaces and manage administrator terminal sessions."""

    def __init__(self, db: Any, config: Any = None) -> None:
        """Create an app-scoped terminal session manager.

        Args:
            db: Production account/session database.
            config: Active AstrBot configuration mapping (unused by terminal).
        """
        self.db = db
        self.config = config
        self.manager = TerminalSessionManager()

    async def shutdown(self) -> None:
        """Terminate all persistent terminal shells held by this service."""
        await self.manager.shutdown_sessions()

    @staticmethod
    def _require_admin(role: str | None) -> None:
        """Reject every non-administrator before any process work."""
        if role != "admin":
            raise WorkspaceTerminalError("Permission denied", 403)

    async def _require_owned_origin(self, owner: str, umo: str) -> None:
        """Verify the exact origin belongs to the authenticated account.

        Args:
            owner: Authenticated account's stable resource owner.
            umo: Exact ChatUI session or side-thread origin.

        Raises:
            WorkspaceTerminalError: The origin is malformed or not owned.
        """
        if not isinstance(umo, str) or not umo:
            raise WorkspaceTerminalError("Permission denied", 403)
        parsed = parse_webchat_umo(umo)
        if parsed is None or parsed[0] != owner:
            raise WorkspaceTerminalError("Permission denied", 403)
        _, resource_id = parsed
        session = await self.db.get_platform_session_by_id(resource_id)
        if session is not None:
            if session.creator != owner or session.platform_id != "webchat":
                raise WorkspaceTerminalError("Permission denied", 403)
            kind = "GroupMessage" if session.is_group else "FriendMessage"
            if umo != f"webchat:{kind}:webchat!{owner}!{resource_id}":
                raise WorkspaceTerminalError("Permission denied", 403)
            return
        thread = await self.db.get_webchat_thread_by_id(resource_id)
        if thread is None or thread.creator != owner:
            raise WorkspaceTerminalError("Permission denied", 403)
        if umo != f"webchat:FriendMessage:webchat!{owner}!{resource_id}":
            raise WorkspaceTerminalError("Permission denied", 403)

    async def _resolve_start_directory(self, umo: str, raw_cwd: str | None) -> Path:
        """Resolve and validate an initial directory inside the owned session.

        Allowed roots are the resolved project workspace and the active
        worktree's corresponding directory for this session.

        Args:
            umo: Owned ChatUI origin.
            raw_cwd: Client-supplied initial directory, or empty for the
                resolved session working directory.

        Returns:
            Canonical existing directory for the shell process.

        Raises:
            WorkspaceTerminalError: The workspace is unavailable or the
                directory lies outside the owned roots.
        """
        try:
            selected = await resolve_run_workspace(umo, self.db)
        except (WorkspaceUnavailable, ValueError, OSError, RuntimeError) as exc:
            raise WorkspaceTerminalError("Workspace is unavailable", 403) from exc
        roots = [selected.cwd.resolve(), selected.project_root.resolve()]
        if raw_cwd is None or (isinstance(raw_cwd, str) and not raw_cwd.strip()):
            return selected.cwd.resolve()
        if not isinstance(raw_cwd, str) or "\x00" in raw_cwd:
            raise WorkspaceTerminalError("Invalid working directory", 403)
        normalized = raw_cwd.replace("\\", "/")
        if ".." in normalized.split("/"):
            raise WorkspaceTerminalError("Path is outside the owned workspace", 403)
        candidate = Path(raw_cwd)
        if not candidate.is_absolute():
            candidate = selected.cwd / candidate
        try:
            target = candidate.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise WorkspaceTerminalError(
                "Working directory is unavailable", 403
            ) from exc
        if not target.is_dir():
            raise WorkspaceTerminalError("Working directory is unavailable", 403)
        if not any(target.is_relative_to(root) for root in roots):
            raise WorkspaceTerminalError("Path is outside the owned workspace", 403)
        return target

    async def _require_owned_session(
        self, owner: str, role: str | None, umo: str, session_id: str
    ) -> dict[str, Any]:
        """Validate administrator role, origin ownership and terminal ownership.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI origin.
            session_id: Terminal session identifier.

        Returns:
            Live owner session info from the terminal manager.

        Raises:
            WorkspaceTerminalError: Any ownership or availability check fails.
        """
        self._require_admin(role)
        await self._require_owned_origin(owner, umo)
        if not isinstance(session_id, str) or not session_id.strip():
            raise WorkspaceTerminalError("Session is unavailable", 403)
        info = await self.manager.owner_session(umo)
        if info is None or info.get("session_id") != session_id:
            raise WorkspaceTerminalError("Session is unavailable", 403)
        return info

    async def start(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        shell: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Start (or replace) the owned session's persistent terminal.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI origin.
            shell: Requested shell kind, defaulting to powershell.
            cwd: Optional initial directory inside the owned roots.

        Returns:
            Terminal session info dictionary.

        Raises:
            WorkspaceTerminalError: Permission, workspace or shell validation
                failed before spawning a process.
        """
        self._require_admin(role)
        await self._require_owned_origin(owner, umo)
        if shell is None or shell == "":
            shell_kind = "powershell"
        elif isinstance(shell, str) and shell in SHELL_KINDS:
            shell_kind = shell
        else:
            raise WorkspaceTerminalError("Unsupported shell", 400)
        working_dir = await self._resolve_start_directory(umo, cwd)
        try:
            return await self.manager.start(
                owner_id=umo,
                shell=shell_kind,
                cwd=str(working_dir),
            )
        except ValueError as exc:
            raise WorkspaceTerminalError(str(exc), 400) from exc

    async def status(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Return a snapshot and cursor for the owner's terminal.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI origin.
            session_id: Optional specific terminal identifier.

        Returns:
            Session snapshot dictionary, or an error envelope dictionary.

        Raises:
            WorkspaceTerminalError: Permission or session ownership failed.
        """
        self._require_admin(role)
        await self._require_owned_origin(owner, umo)
        info = await self.manager.owner_session(umo)
        if session_id:
            if not isinstance(session_id, str) or info is None:
                raise WorkspaceTerminalError("Session is unavailable", 403)
            if info.get("session_id") != session_id:
                raise WorkspaceTerminalError("Session is unavailable", 403)
            target_id = session_id
        else:
            if info is None:
                return {"error": "no_session", "reason": "no session"}
            target_id = str(info["session_id"])
        try:
            return await self.manager.poll(
                owner_id=umo,
                session_id=target_id,
                cursor=0,
                yield_time_ms=0,
                max_output_chars=200_000,
                advance=False,
            )
        except UnicodeDecodeError as exc:
            return {"error": "output_decode_error", "reason": str(exc)}
        except ValueError as exc:
            raise WorkspaceTerminalError(str(exc), 403) from exc

    async def authorize_stream(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        session_id: str,
    ) -> None:
        """Validate a stream request before starting the SSE response."""
        await self._require_owned_session(owner, role, umo, session_id)

    async def stream_events(
        self, *, umo: str, session_id: str, cursor: int
    ) -> AsyncIterator[str]:
        """Yield SSE output, exit and error frames for an owned terminal.

        Args:
            umo: Already authorized owner origin.
            session_id: Already authorized terminal session identifier.
            cursor: Initial byte offset.

        Returns:
            Async iterator of serialized SSE frames.
        """
        current = max(0, cursor)
        while True:
            try:
                result = await self.manager.poll(
                    owner_id=umo,
                    session_id=session_id,
                    cursor=current,
                    yield_time_ms=1_000,
                    max_output_chars=65_536,
                )
            except UnicodeDecodeError as exc:
                yield _sse_event("error", f"output_decode_error: {exc}")
                return
            except ValueError:
                yield _sse_event("error", "session not found")
                return
            current = result["cursor"]
            if result["stdout"]:
                yield _sse_event("output", result["stdout"])
            if result["status"] != "running":
                yield _sse_event(
                    "exit",
                    {"code": result["exit_code"], "status": result["status"]},
                )
                return
            yield ": hb\n\n"

    async def input(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        session_id: str,
        chars: str,
    ) -> dict[str, Any]:
        """Write characters to the owned session's stdin pipe.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI origin.
            session_id: Terminal session identifier.
            chars: Text to write (caller controls newlines).

        Returns:
            Session write result dictionary.

        Raises:
            WorkspaceTerminalError: Ownership or input validation failed.
        """
        await self._require_owned_session(owner, role, umo, session_id)
        if not isinstance(chars, str) or not chars:
            raise WorkspaceTerminalError("chars is required", 400)
        try:
            return await self.manager.write(
                owner_id=umo, session_id=session_id, chars=chars
            )
        except ValueError as exc:
            raise WorkspaceTerminalError(str(exc), 403) from exc

    async def interrupt(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        session_id: str,
    ) -> dict[str, Any]:
        """Interrupt the running command in the owned terminal session."""
        await self._require_owned_session(owner, role, umo, session_id)
        try:
            return await self.manager.interrupt(owner_id=umo, session_id=session_id)
        except ValueError as exc:
            raise WorkspaceTerminalError(str(exc), 403) from exc

    async def stop(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        session_id: str,
    ) -> dict[str, Any]:
        """Terminate the owned terminal's process tree and clean up its files."""
        await self._require_owned_session(owner, role, umo, session_id)
        try:
            return await self.manager.terminate(owner_id=umo, session_id=session_id)
        except ValueError as exc:
            raise WorkspaceTerminalError(str(exc), 403) from exc
