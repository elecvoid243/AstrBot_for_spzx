"""Windows write/delete sandbox backend.

Runs the model-facing shell/Python commands through windows_acl_native.py, a
trusted runner that creates a WRITE_RESTRICTED, Low-integrity token and a
kill-on-close Job before spawning the wrapped argv inside a DACL allowlist.

Only file writes and deletes are confined. Reads and network are unrestricted
by design (the current product requirement); filesystem_scope, readable_roots
and allow_network are therefore ignored here.

Known boundaries inherited from the native runner: a hard link is the same
file object, so an external hard link can become writable through a granted
tree (the boundary is partial, never "full"); workspace and configured white-list grants
are standing. Temporary grants belong to the host until the job exits.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path

from .base import (
    ProcessSandbox,
    SandboxProcess,
    SandboxRunResult,
    SandboxSpec,
    SandboxTimeoutError,
)

RUNNER_SIGNATURE = "windows-acl-run:"
_RUNNER_PATH = Path(__file__).with_name("windows_acl_native.py")

_ENV_WHITELIST = (
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "USERNAME",
    "USERDOMAIN",
    "LOGONSERVER",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "ProgramW6432",
    "ProgramData",
    "CommonProgramFiles",
    "CommonProgramFiles(x86)",
    "CommonProgramW6432",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "OS",
    "LANG",
    "LC_ALL",
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
)

_BLOCKED_ENV_KEYS = {
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "NODE_OPTIONS",
    "LD_PRELOAD",
    "DYLD_INSERT_LIBRARIES",
}


class SandboxUnavailableError(RuntimeError):
    """Raised when the Windows sandbox runner could not establish confinement."""


class WindowsSandboxProcess:
    """Adapt an asyncio runner process to the SandboxProcess protocol."""

    managed_tree = True

    def __init__(self, process, stack: ExitStack) -> None:
        self._process = process
        self._stack = stack
        self._completion = asyncio.create_task(self._finish())

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        if (
            self._completion.done()
            and not self._completion.cancelled()
            and self._completion.exception() is None
        ):
            return self._completion.result()
        return None

    @property
    def stdin(self):
        return self._process.stdin

    @property
    def stdout(self):
        return self._process.stdout

    async def wait(self) -> int:
        return await asyncio.shield(self._completion)

    async def _finish(self) -> int:
        try:
            return await self._process.wait()
        except BaseException:
            if self._process.returncode is None:
                self._process.kill()
                await self._process.wait()
            raise
        finally:
            if self._process.returncode is not None:
                await asyncio.shield(asyncio.to_thread(self._stack.close))

    def interrupt(self) -> None:
        self._kill_runner()

    def terminate(self) -> None:
        self._kill_runner()

    def kill(self) -> None:
        self._kill_runner()

    def send_signal(self, _signal) -> None:
        self._kill_runner()

    def _kill_runner(self) -> None:
        if self._process.returncode is None:
            try:
                self._process.kill()
            except ProcessLookupError:
                pass


class WindowsAclProcessSandbox(ProcessSandbox):
    """Write/delete-confining process sandbox for native Windows."""

    def __init__(self) -> None:
        self.python_exe = _console_python_exe()
        self.runner_path = str(_RUNNER_PATH)

    @staticmethod
    def _new_temp_dir() -> str:
        path = os.path.join(
            tempfile.gettempdir(), "astrbot-sandbox-" + uuid.uuid4().hex[:12]
        )
        os.mkdir(path)
        return path

    @staticmethod
    def _windows_startupinfo():
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0  # SW_HIDE
        return startupinfo

    @staticmethod
    def _build_env(extra: dict[str, str] | None) -> dict[str, str]:
        env = {key: os.environ[key] for key in _ENV_WHITELIST if key in os.environ}
        for raw_key, raw_value in (extra or {}).items():
            key = str(raw_key)
            value = str(raw_value)
            if not key or "=" in key or "\x00" in key or "\x00" in value:
                raise ValueError(f"Invalid sandbox environment variable name: {key!r}.")
            if key.upper() in _BLOCKED_ENV_KEYS:
                continue
            env[key] = value
        return env

    def _build_command(
        self, argv: list[str], spec: SandboxSpec, temp_dir: str, env: dict[str, str]
    ) -> list[str]:
        del env  # the runner inherits the sanitized environment from Popen
        command = [
            self.python_exe,
            self.runner_path,
            "--workspace",
            str(Path(spec.workspace).resolve()),
            "--mode",
            "workspace" if spec.workspace_writable else "read-only",
            "--temp",
            temp_dir,
            "--max-processes",
            str(spec.limits.processes),
        ]
        if spec.workspace_writable:
            for root in spec.writable_roots:
                command.extend(("--writable", str(Path(root).resolve())))
        if spec.temporary_writable_roots:
            command.extend(("--execution-id", str(Path(temp_dir) / "execution")))
        command.append("--")
        command.extend(argv)
        return command

    @staticmethod
    def _check_runner_failure(returncode: int, stderr: str) -> None:
        if returncode == 127 and RUNNER_SIGNATURE in stderr:
            detail = (
                stderr.strip().splitlines()[-1]
                if stderr.strip()
                else "unknown runner failure"
            )
            raise SandboxUnavailableError(f"Windows sandbox unavailable: {detail}")

    def run(
        self,
        argv: list[str],
        spec: SandboxSpec,
        *,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
        output_limit: int | None = None,
        discard_stdout: bool = False,
    ) -> SandboxRunResult:
        sandbox_argv, workspace, normalized_env = self._prepare_command(
            argv, spec, env=env
        )
        temp_dir = self._new_temp_dir()
        child_env = self._build_env(normalized_env)
        stack = ExitStack()
        stack.callback(shutil.rmtree, temp_dir, ignore_errors=True)
        try:
            command = self._build_command(sandbox_argv, spec, temp_dir, child_env)
            if spec.temporary_writable_roots:
                from .windows_acl_temporary import temporary_access

                stack.enter_context(
                    temporary_access(spec, str(Path(temp_dir) / "execution"))
                )
            try:
                completed = subprocess.run(
                    command,
                    cwd=str(workspace),
                    env=child_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL if discard_stdout else subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=timeout,
                    startupinfo=self._windows_startupinfo(),
                )
            except subprocess.TimeoutExpired as exc:
                raise SandboxTimeoutError(
                    f"Sandbox command timed out after {timeout} seconds."
                ) from exc
            stdout = b"" if discard_stdout else completed.stdout or b""
            stderr = completed.stderr or b""
            self._check_runner_failure(
                completed.returncode, stderr.decode("utf-8", "replace")
            )
            stdout_limited = output_limit is not None and len(stdout) > output_limit
            stderr_limited = output_limit is not None and len(stderr) > output_limit
            if output_limit is not None:
                stdout = stdout[:output_limit]
                stderr = stderr[:output_limit]
            return SandboxRunResult(
                returncode=completed.returncode,
                stdout=stdout,
                stderr=stderr,
                stdout_limited=stdout_limited,
                stderr_limited=stderr_limited,
            )
        finally:
            stack.close()

    async def spawn_argv(
        self,
        argv: list[str],
        spec: SandboxSpec,
        *,
        env: dict[str, str] | None = None,
    ) -> SandboxProcess:
        sandbox_argv, workspace, normalized_env = self._prepare_command(
            argv, spec, env=env
        )
        temp_dir = self._new_temp_dir()
        child_env = self._build_env(normalized_env)
        stack = ExitStack()
        stack.callback(shutil.rmtree, temp_dir, ignore_errors=True)
        try:
            command = self._build_command(sandbox_argv, spec, temp_dir, child_env)
            if spec.temporary_writable_roots:
                from .windows_acl_temporary import temporary_access

                # Cancellation cannot stop a running worker thread. Join it before
                # closing the stack so it cannot install permissions after cleanup.
                setup = asyncio.create_task(
                    asyncio.to_thread(
                        stack.enter_context,
                        temporary_access(spec, str(Path(temp_dir) / "execution")),
                    )
                )
                try:
                    await asyncio.shield(setup)
                except asyncio.CancelledError:
                    while not setup.done():
                        try:
                            await asyncio.shield(setup)
                        except asyncio.CancelledError:
                            continue
                    setup.result()
                    raise
            from .windows_job import spawn_managed

            process = await spawn_managed(
                *command,
                cwd=str(workspace),
                env=child_env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                startupinfo=self._windows_startupinfo(),
            )
        except BaseException:
            await asyncio.shield(asyncio.to_thread(stack.close))
            raise
        managed = WindowsSandboxProcess(process, stack)
        # No suspension between the job resume check and registration.
        if spec.process_grant is not None:
            spec.process_grant.processes.add(managed)
        return managed

    async def spawn_shell(
        self,
        command: str,
        spec: SandboxSpec,
        *,
        env: dict[str, str] | None = None,
    ) -> SandboxProcess:
        comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
        return await self.spawn_argv([comspec, "/d", "/c", command], spec, env=env)


def _console_python_exe(executable: str | None = None) -> str:
    if executable is None:
        executable = sys.executable
    if Path(executable).name.lower() != "pythonw.exe":
        return executable
    sibling = Path(executable).with_name("python.exe")
    return str(sibling) if sibling.exists() else executable
