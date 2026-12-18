"""Persistent interactive terminal sessions for the ChatUI terminal page.

Each session is a persistent interactive shell (PowerShell or cmd) owned by
one conversation origin (UMO). Output is appended to a per-session log file
so clients can read it incrementally from a byte cursor or stream it over
SSE. This manager is intentionally independent from the Agent shell session
manager (``LocalShellComponent``).
"""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import locale
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil

from astrbot.core.utils.astrbot_path import get_astrbot_system_tmp_path

logger = logging.getLogger(__name__)

SHELL_KINDS = ("powershell", "cmd")

_DECODE_FALLBACK_CHAIN = ("utf-8", "utf-8-sig", "mbcs", "cp936", "gbk", "gb18030")

# PowerShell 5.1 writes redirected stdout with ``[Console]::OutputEncoding``,
# which on a Chinese Windows defaults to the OEM code page (cp936/gbk). Force
# UTF-8 on both console encodings plus ``$OutputEncoding`` so Chinese output
# and native command pipes stay UTF-8. ``-NoExit`` keeps the shell interactive.
PS_UTF8_INIT = (
    "[Console]::InputEncoding=[System.Text.Encoding]::UTF8;"
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
    "$OutputEncoding=[System.Text.Encoding]::UTF8"
)


def decode_bytes_with_fallback(output: bytes | None) -> str:
    """Decode shell output bytes with a UTF-8-first fallback chain.

    Args:
        output: Raw bytes from a subprocess pipe; None yields an empty string.

    Returns:
        Decoded text; on total failure, UTF-8 with replacement chars.
    """
    if not output:
        return ""
    try:
        preferred = locale.getpreferredencoding(False) or "utf-8"
    except (ValueError, LookupError):
        preferred = "utf-8"
    for encoding in (*_DECODE_FALLBACK_CHAIN, preferred):
        try:
            return output.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return output.decode("utf-8", errors="replace")


@dataclass
class _TerminalSession:
    """Runtime state for one managed terminal shell process."""

    session_id: str
    owner_id: str
    shell_kind: str
    process: asyncio.subprocess.Process
    output_path: Path
    started_at: float
    output_event: asyncio.Event
    reader_task: asyncio.Task[None]
    wait_task: asyncio.Task[int]
    cursor: int = 0
    terminated: bool = False
    gbk_decoder: codecs.IncrementalDecoder | None = None


class TerminalSessionManager:
    """Manage one persistent interactive shell session per conversation origin."""

    def __init__(self) -> None:
        self._sessions: dict[str, _TerminalSession] = {}
        self._lock = asyncio.Lock()

    async def start(
        self,
        *,
        owner_id: str,
        shell: str = "powershell",
        cwd: str,
        exe_override: list[str] | None = None,
    ) -> dict[str, Any]:
        """Start (or replace) the owner's persistent terminal session.

        Args:
            owner_id: Unified message origin owning the session.
            shell: ``"powershell"`` (default) or ``"cmd"``.
            cwd: Absolute working directory for the shell.
            exe_override: Test hook that replaces the argv entirely.

        Returns:
            Session info dict: ``{session_id, pid, shell, cwd, status}``.

        Raises:
            ValueError: Unsupported shell kind or missing working dir.
        """
        if shell not in SHELL_KINDS:
            raise ValueError(f"Unsupported shell: {shell!r}")
        working_dir = Path(cwd).resolve()
        if not working_dir.is_dir():
            raise ValueError(f"Working directory does not exist: {working_dir}")

        existing = await self.owner_session(owner_id)
        if existing is not None:
            await self.terminate(owner_id=owner_id, session_id=existing["session_id"])

        argv = self._resolve_argv(shell, exe_override)
        session_id = f"term_{uuid.uuid4().hex[:12]}"
        owner_digest = hashlib.sha256(owner_id.encode("utf-8")).hexdigest()[:16]
        output_dir = Path(get_astrbot_system_tmp_path()) / "terminal" / owner_digest
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"{session_id}.log"
        output_path.touch()

        run_env = os.environ.copy()
        if shell == "powershell":
            run_env["PYTHONIOENCODING"] = "utf-8"
            run_env["PYTHONUTF8"] = "1"
        else:
            run_env.pop("PYTHONUTF8", None)
            run_env.pop("PYTHONIOENCODING", None)

        process_kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            # Dedicated hidden console: PowerShell 5.1 updates its console
            # title after each command and needs its own console to survive
            # interrupted child commands.
            process_kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            ) | getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0
            process_kwargs["startupinfo"] = startupinfo
        else:
            process_kwargs["start_new_session"] = True

        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(working_dir),
                env=run_env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **process_kwargs,
            )
        except Exception:
            output_path.unlink(missing_ok=True)
            raise

        output_event = asyncio.Event()

        async def _capture_output() -> None:
            if process.stdout is None:
                return
            with output_path.open("ab") as output_file:
                while chunk := await process.stdout.read(8192):
                    output_file.write(chunk)
                    output_file.flush()
                    output_event.set()

        reader_task = asyncio.create_task(
            _capture_output(), name=f"terminal_output_{session_id}"
        )
        wait_task = asyncio.create_task(
            process.wait(), name=f"terminal_wait_{session_id}"
        )
        wait_task.add_done_callback(lambda _: output_event.set())

        session = _TerminalSession(
            session_id=session_id,
            owner_id=owner_id,
            shell_kind=shell,
            process=process,
            output_path=output_path,
            started_at=time.time(),
            output_event=output_event,
            reader_task=reader_task,
            wait_task=wait_task,
        )
        async with self._lock:
            self._sessions[session_id] = session
        # Give the child process a beat to attach stdin on Windows.
        await asyncio.sleep(0.3)
        return {
            "session_id": session_id,
            "pid": process.pid,
            "shell": shell,
            "cwd": str(working_dir),
            "status": "running",
        }

    @staticmethod
    def _resolve_argv(shell: str, exe_override: list[str] | None) -> list[str]:
        """Resolve argv for the requested shell kind (tests may override)."""
        if exe_override:
            return exe_override
        if shell == "cmd":
            return ["cmd.exe", "/Q"]
        exe = shutil.which("pwsh") or shutil.which("powershell")
        if exe is None:
            raise ValueError("PowerShell executable not found on PATH")
        return [exe, "-NoLogo", "-NoProfile", "-NoExit", "-Command", PS_UTF8_INIT]

    async def poll(
        self,
        *,
        owner_id: str,
        session_id: str,
        cursor: int | None = None,
        yield_time_ms: int = 1_000,
        max_output_chars: int = 65_536,
        advance: bool = True,
    ) -> dict[str, Any]:
        """Incrementally read new output and status from a session.

        Args:
            owner_id: Unified message origin owning the session.
            session_id: Terminal session identifier.
            cursor: Byte offset to read from; None uses the session cursor.
            yield_time_ms: Max wait in milliseconds for output or exit.
            max_output_chars: Max bytes returned in one call.
            advance: False peeks without moving the session cursor.

        Returns:
            ``{session_id, pid, status, stdout, exit_code, cursor, has_more}``.

        Raises:
            ValueError: Unknown session, owner mismatch, or bad argument.
        """
        if yield_time_ms < 0 or yield_time_ms > 30_000:
            raise ValueError("`yield_time_ms` must be between 0 and 30000.")
        if max_output_chars < 1:
            raise ValueError("`max_output_chars` must be greater than 0.")

        session = await self._get_owned_session(owner_id, session_id)
        read_cursor = session.cursor if cursor is None else cursor
        if read_cursor < 0:
            raise ValueError("`cursor` must be greater than or equal to 0.")

        def _read() -> tuple[bytes, int, int]:
            try:
                output_size = session.output_path.stat().st_size
            except FileNotFoundError:
                return b"", read_cursor, read_cursor
            normalized = min(read_cursor, output_size)
            with session.output_path.open("rb") as output_file:
                output_file.seek(normalized)
                raw_output = output_file.read(max_output_chars)
            return raw_output, normalized + len(raw_output), output_size

        raw_output, next_cursor, output_size = await asyncio.to_thread(_read)

        if not raw_output and session.process.returncode is None and yield_time_ms > 0:
            session.output_event.clear()
            raw_output, next_cursor, output_size = await asyncio.to_thread(_read)
            if not raw_output and session.process.returncode is None:
                output_waiter = asyncio.create_task(session.output_event.wait())
                done, _ = await asyncio.wait(
                    {output_waiter, session.wait_task},
                    timeout=yield_time_ms / 1000,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if output_waiter not in done:
                    output_waiter.cancel()
                    try:
                        await output_waiter
                    except asyncio.CancelledError:
                        pass
                if session.wait_task.done():
                    await session.reader_task
                raw_output, next_cursor, output_size = await asyncio.to_thread(_read)

        exit_code = session.process.returncode
        if exit_code is not None and not session.reader_task.done():
            await session.reader_task
            raw_output, next_cursor, output_size = await asyncio.to_thread(_read)

        if advance:
            session.cursor = next_cursor
        status = self._status_of(session, exit_code)
        has_more = next_cursor < output_size
        session_closed = exit_code is not None
        if session.shell_kind == "cmd":
            stdout_text = self._decode_cmd_output(session, raw_output, advance)
        else:
            stdout_text = decode_bytes_with_fallback(raw_output)
        result = {
            "session_id": session_id,
            "pid": session.process.pid,
            "status": status,
            "stdout": stdout_text,
            "exit_code": exit_code,
            "cursor": next_cursor,
            "has_more": has_more,
        }
        if session_closed:
            await self._remove_session(session)
        return result

    async def write(
        self,
        *,
        owner_id: str,
        session_id: str,
        chars: str,
    ) -> dict[str, Any]:
        """Write text verbatim to the session's stdin pipe.

        Args:
            owner_id: Unified message origin owning the session.
            session_id: Terminal session identifier.
            chars: Text to write (caller controls newlines).

        Returns:
            ``{session_id, pid, status}``.

        Raises:
            ValueError: Unknown session or process is exiting.
        """
        session = await self._get_owned_session(owner_id, session_id)
        if session.process.returncode is not None or session.process.stdin is None:
            raise ValueError(f"Shell session {session_id} is not accepting input.")
        if session.shell_kind == "cmd":
            data = chars.encode("gbk", errors="replace")
        else:
            data = chars.encode("utf-8")
        session.process.stdin.write(data)
        await session.process.stdin.drain()
        return {
            "session_id": session_id,
            "pid": session.process.pid,
            "status": self._status_of(session, session.process.returncode),
        }

    async def interrupt(
        self,
        *,
        owner_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        """Interrupt the currently running command (Ctrl+C semantics).

        Terminates the shell's direct child process so the shell host keeps
        the session alive; built-in shell commands are not interruptible
        without terminating the host.

        Args:
            owner_id: Unified message origin owning the session.
            session_id: Terminal session identifier.

        Returns:
            ``{session_id, pid, status, interrupted}``.
        """
        session = await self._get_owned_session(owner_id, session_id)
        killed = 0
        if session.process.returncode is None:
            killed = self._kill_child_processes(session.process.pid)
        return {
            "session_id": session_id,
            "pid": session.process.pid,
            "status": self._status_of(session, session.process.returncode),
            "interrupted": killed > 0,
        }

    @staticmethod
    def _kill_child_processes(parent_pid: int) -> int:
        """Terminate direct child processes of a shell (the running command).

        Args:
            parent_pid: Shell process PID.

        Returns:
            Number of child processes terminated.
        """
        try:
            parent = psutil.Process(parent_pid)
            children = parent.children(recursive=False)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return 0
        killed = 0
        for child in children:
            try:
                if child.name().lower() in ("conhost.exe", "conhost"):
                    continue
                child.terminate()
                killed += 1
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return killed

    async def terminate(
        self,
        *,
        owner_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        """Terminate a session's whole process tree and remove it.

        Args:
            owner_id: Unified message origin owning the session.
            session_id: Terminal session identifier.

        Returns:
            Final cleanup poll result.
        """
        session = await self._get_owned_session(owner_id, session_id)
        session.terminated = True
        await self._terminate_process(session)
        return await self.poll(
            owner_id=owner_id,
            session_id=session_id,
            yield_time_ms=0,
        )

    async def owner_session(self, owner_id: str) -> dict[str, Any] | None:
        """Return the live session info for one owner, if any.

        Args:
            owner_id: Unified message origin to look up.

        Returns:
            ``{session_id, pid, status, shell}`` or None.
        """
        async with self._lock:
            for session in self._sessions.values():
                if session.owner_id == owner_id:
                    return {
                        "session_id": session.session_id,
                        "pid": session.process.pid,
                        "status": self._status_of(session, session.process.returncode),
                        "shell": session.shell_kind,
                    }
        return None

    async def shutdown_sessions(self) -> None:
        """Terminate and remove every session."""
        async with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session.terminated = True
        await asyncio.gather(
            *(self._terminate_process(session) for session in sessions),
            return_exceptions=True,
        )
        await asyncio.gather(
            *(session.reader_task for session in sessions),
            return_exceptions=True,
        )
        for session in sessions:
            await self._remove_session(session)

    async def _get_owned_session(
        self, owner_id: str, session_id: str
    ) -> _TerminalSession:
        """Resolve a session while enforcing owner and session-id ownership."""
        async with self._lock:
            session = self._sessions.get(session_id)
        if session is None or session.owner_id != owner_id:
            raise ValueError(f"Shell session {session_id} was not found.")
        return session

    @staticmethod
    def _decode_cmd_output(
        session: _TerminalSession, raw_output: bytes, advance: bool
    ) -> str:
        """Decode cmd session output with a stateful GB18030 decoder.

        cmd.exe on a Chinese Windows emits GBK bytes; a stateful decoder
        avoids corrupting multi-byte sequences split across polls. UTF-8
        child output (node/npm) is decoded with a lossy fallback instead of
        raising.

        Args:
            session: The owned terminal session.
            raw_output: Raw bytes read from the output file.
            advance: False uses a fresh decoder for a peek snapshot.

        Returns:
            Decoded text for the chunk.
        """
        if not raw_output:
            return ""
        if advance:
            if session.gbk_decoder is None:
                session.gbk_decoder = codecs.getincrementaldecoder("gb18030")()
            decoder = session.gbk_decoder
        else:
            decoder = codecs.getincrementaldecoder("gb18030")()
        try:
            return decoder.decode(raw_output)
        except UnicodeDecodeError:
            decoder.reset()
            candidates = (
                raw_output.decode("utf-8", errors="replace"),
                raw_output.decode("gb18030", errors="replace"),
            )
            return min(candidates, key=lambda text: text.count("\ufffd"))

    @staticmethod
    def _status_of(session: _TerminalSession, exit_code: int | None) -> str:
        """Map process state to the public status string."""
        if exit_code is None:
            return "running"
        if session.terminated:
            return "terminated"
        return "completed" if exit_code == 0 else "failed"

    async def _terminate_process(self, session: _TerminalSession) -> None:
        """Gracefully terminate a process group, then force it if needed."""
        if session.process.returncode is not None:
            return
        if os.name == "nt":
            try:
                taskkill_result = await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill", "/F", "/T", "/PID", str(session.process.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except Exception:
                session.process.terminate()
            else:
                if taskkill_result.returncode != 0:
                    session.process.terminate()
        else:
            try:
                os.killpg(session.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

        try:
            await asyncio.wait_for(
                asyncio.shield(session.wait_task),
                timeout=5,
            )
        except asyncio.TimeoutError:
            if os.name == "nt":
                session.process.kill()
            else:
                try:
                    os.killpg(session.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            await session.wait_task

    async def _remove_session(self, session: _TerminalSession) -> None:
        """Remove a finished session and its temporary output file."""
        async with self._lock:
            if self._sessions.get(session.session_id) is session:
                self._sessions.pop(session.session_id, None)
        session.output_path.unlink(missing_ok=True)
        try:
            session.output_path.parent.rmdir()
        except OSError:
            pass
