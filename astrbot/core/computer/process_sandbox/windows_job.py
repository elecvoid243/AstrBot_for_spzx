"""Windows process management for host commands and nested ACL runners."""

from __future__ import annotations

import asyncio
import ctypes
from typing import Any

import psutil

from ..execution_policy import launch_policy
from . import windows_acl_native as win

_OpenProcess = win._bind(
    win.k32, "OpenProcess", win.HANDLE, win.DWORD, win.BOOL, win.DWORD
)
_TerminateJob = win._bind(
    win.k32, "TerminateJobObject", win.BOOL, win.HANDLE, win.DWORD
)
_QueryJob = win._bind(
    win.k32,
    "QueryInformationJobObject",
    win.BOOL,
    win.HANDLE,
    ctypes.c_int,
    win.LPVOID,
    win.DWORD,
    win.LPVOID,
)


class _Accounting(ctypes.Structure):
    """JOBOBJECT_BASIC_ACCOUNTING_INFORMATION."""

    _fields_ = [
        ("times", ctypes.c_longlong * 4),
        ("faults", win.DWORD),
        ("total", win.DWORD),
        ("active", win.DWORD),
        ("terminated", win.DWORD),
    ]


class WindowsJobProcess:
    """Keep the job alive after the initial process exits, even with no open pipes."""

    managed_tree = True

    def __init__(self, process: asyncio.subprocess.Process, job: int):
        self._process = process
        self._job = job
        self._killed = False
        self.pid = process.pid
        self.stdin = process.stdin
        self.stdout = process.stdout
        self.stderr = process.stderr
        self.returncode: int | None = None

    async def wait(self) -> int:
        """Wait for all descendants, allowing concurrent and repeated waits.

        Returns:
            Original exit code, or a failure code if the tree was terminated.

        Raises:
            OSError: If Windows cannot confirm the tree state.
        """
        code = await self._process.wait()
        info = _Accounting()
        while self._job:
            win._check(
                _QueryJob(self._job, 1, ctypes.byref(info), ctypes.sizeof(info), None),
                "QueryInformationJobObject",
            )
            if not info.active:
                win.CloseHandle(self._job)
                self._job = 0
                self.returncode = 1 if self._killed else code
                break
            await asyncio.sleep(0.05)
        assert self.returncode is not None
        return self.returncode

    def kill(self) -> None:
        if self._job:
            win._check(_TerminateJob(self._job, 1), "TerminateJobObject")
            self._killed = True

    terminate = kill

    def send_signal(self, sig: int) -> None:
        if self._process.returncode is None:
            self._process.send_signal(sig)
        else:
            self.kill()

    def __del__(self):
        if self._job:
            win.CloseHandle(self._job)


async def spawn_managed(*argv: str, **kwargs: Any) -> WindowsJobProcess:
    """Assign the suspended process to a kill-on-close job before running user code.

    Args:
        argv: Executable and arguments.
        **kwargs: Subprocess options, including console and pipe settings.

    Returns:
        Process retaining the job handle until the entire tree exits.

    Raises:
        OSError: If the process cannot be safely contained.
        PermissionError: If policy tightened during startup.
    """
    kwargs["creationflags"] = (
        kwargs.get("creationflags", 0) | 0x00000004
    )  # CREATE_SUSPENDED
    process = await asyncio.create_subprocess_exec(*argv, **kwargs)
    job = 0
    try:
        job = win.Sandbox._create_job(None, None)
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        handle = _OpenProcess(0x0101, False, process.pid)
        win._check(handle, "OpenProcess")
        try:
            win._check(
                win.AssignProcessToJobObject(job, handle), "AssignProcessToJobObject"
            )
        finally:
            win.CloseHandle(handle)
        policy = launch_policy.get()
        # Expired grants block new launches. Workspace changes alone never
        # terminate previously resumed jobs.
        if policy and (
            policy.revoked() or (policy.process_grant and policy.process_grant.revoked)
        ):
            raise PermissionError("File access was tightened during process startup.")
        psutil.Process(process.pid).resume()
        return WindowsJobProcess(process, job)
    except BaseException:
        if job:
            win.CloseHandle(job)
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await process.wait()
        raise
