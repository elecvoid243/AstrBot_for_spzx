"""Shared Git execution for AstrBot workspace operations."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from astrbot.core.utils.astrbot_path import get_astrbot_path

GIT_DEFAULT_TIMEOUT_SECONDS = 45.0
GIT_PROBE_TIMEOUT_SECONDS = 5.0
GIT_REMOTE_TIMEOUT_SECONDS = 60.0
GIT_STASH_TIMEOUT_SECONDS = 30.0
GIT_WORKTREE_TIMEOUT_SECONDS = 120.0

_NO_WINDOW_KWARGS: dict[str, Any] = (
    {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
)


def configured_git_path(config: Mapping[str, Any] | None = None) -> str:
    """Read the optional global Git executable override.

    Args:
        config: Explicit configuration mapping, or None to use the active
            AstrBot configuration.

    Returns:
        The trimmed configured path, or an empty string when unset.
    """
    if config is None:
        try:
            from astrbot.core import astrbot_config

            config = astrbot_config
        except Exception:
            return ""
    raw = config.get("git_path", "") if hasattr(config, "get") else ""
    return raw.strip() if isinstance(raw, str) else ""


def bundled_git_path() -> Path:
    """Return the expected Git executable path in the release bundle."""
    return (
        Path(get_astrbot_path())
        / "git"
        / ("cmd/git.exe" if os.name == "nt" else "bin/git")
    )


def resolve_git_executable(config: Mapping[str, Any] | None = None) -> str | None:
    """Resolve the Git executable to run.

    The explicit global override wins, followed by the bundled release Git,
    then the first executable named git on PATH.

    Args:
        config: Explicit configuration mapping, or None for the active config.

    Returns:
        An executable path or command name, or None when Git is unavailable.
    """
    override = configured_git_path(config)
    if override:
        return override
    bundled = bundled_git_path()
    if bundled.is_file():
        return str(bundled)
    return shutil.which("git")


def build_git_env() -> dict[str, str]:
    """Build a child environment isolated from inherited Git settings.

    Returns:
        A copy of the process environment without inherited GIT_* keys,
        with non-interactive prompt settings.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith("GIT_")
    }
    env.update(
        {
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_PAGER": "cat",
            "PAGER": "cat",
            "GIT_ASKPASS": "echo",
            "SSH_ASKPASS": "echo",
            "GCM_INTERACTIVE": "never",
            "GIT_SSH_COMMAND": "ssh -o BatchMode=yes",
        }
    )
    return env


def run_git(
    directory: Path | str,
    *args: str,
    timeout: float = GIT_DEFAULT_TIMEOUT_SECONDS,
    config: Mapping[str, Any] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Git synchronously without inheriting another repository.

    Args:
        directory: Working directory approved by the caller.
        *args: Git command and arguments, passed without a shell.
        timeout: Maximum seconds to allow for this operation.
        config: Explicit configuration mapping, or None for the active config.

    Returns:
        Exit code and captured output in a predictable locale.

    Raises:
        FileNotFoundError: No Git executable is available.
        OSError: Git could not be started.
        subprocess.TimeoutExpired: Git did not respond in time.
    """
    executable = resolve_git_executable(config)
    if not executable:
        raise FileNotFoundError("Git executable not found")
    return subprocess.run(
        [executable, "-C", str(directory), *args],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        encoding="utf-8",
        errors="replace",
        env=build_git_env(),
        timeout=timeout,
        **_NO_WINDOW_KWARGS,
    )


def run_git_bytes(
    directory: Path | str,
    *args: str,
    timeout: float = GIT_DEFAULT_TIMEOUT_SECONDS,
    config: Mapping[str, Any] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run Git synchronously and preserve raw stdout bytes.

    Args:
        directory: Working directory approved by the caller.
        *args: Git command and arguments, passed without a shell.
        timeout: Maximum seconds to allow for this operation.
        config: Explicit configuration mapping, or None for the active config.

    Returns:
        Exit code and captured raw byte output.

    Raises:
        FileNotFoundError: No Git executable is available.
        OSError: Git could not be started.
        subprocess.TimeoutExpired: Git did not respond in time.
    """
    executable = resolve_git_executable(config)
    if not executable:
        raise FileNotFoundError("Git executable not found")
    return subprocess.run(
        [executable, "-C", str(directory), *args],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        env=build_git_env(),
        timeout=timeout,
        **_NO_WINDOW_KWARGS,
    )


async def run_git_async(
    directory: Path | str,
    *args: str,
    timeout: float = GIT_DEFAULT_TIMEOUT_SECONDS,
    encoding: str = "utf-8",
    bytes_stdout: bool = False,
    input_text: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Git asynchronously and return an outcome mapping.

    Args:
        directory: Working directory approved by the caller.
        *args: Git command and arguments, passed without a shell.
        timeout: Maximum seconds to allow for this operation.
        encoding: Text encoding for captured stdout and stderr.
        bytes_stdout: Return raw stdout bytes when True.
        input_text: Optional text written to the child's standard input.
        config: Explicit configuration mapping, or None for the active config.

    Returns:
        A mapping with ok, stdout, stderr and code. Spawn or timeout
        failures also carry error and a missing or timed_out flag. Text
        stdout keeps content except trailing line endings, matching the
        existing Git API parsers.
    """
    empty_stdout: str | bytes = b"" if bytes_stdout else ""
    executable = resolve_git_executable(config)
    if not executable:
        return {
            "ok": False,
            "stdout": empty_stdout,
            "stderr": "",
            "code": None,
            "error": "Git executable not found",
            "missing": True,
        }
    try:
        proc = await asyncio.create_subprocess_exec(
            executable,
            "-C",
            str(directory),
            *args,
            stdin=(
                asyncio.subprocess.PIPE
                if input_text is not None
                else asyncio.subprocess.DEVNULL
            ),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=build_git_env(),
            **_NO_WINDOW_KWARGS,
        )
    except FileNotFoundError:
        return {
            "ok": False,
            "stdout": empty_stdout,
            "stderr": "",
            "code": None,
            "error": f"{executable} is not installed or not on PATH",
            "missing": True,
        }
    except OSError as exc:
        return {
            "ok": False,
            "stdout": empty_stdout,
            "stderr": "",
            "code": None,
            "error": str(exc),
        }
    try:
        stdin_bytes = input_text.encode(encoding) if input_text is not None else None
        communicate = (
            proc.communicate()
            if stdin_bytes is None
            else proc.communicate(input=stdin_bytes)
        )
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            communicate, timeout=timeout
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        return {
            "ok": False,
            "stdout": empty_stdout,
            "stderr": "",
            "code": None,
            "error": f"Git timed out after {timeout}s",
            "timed_out": True,
        }
    stdout: str | bytes
    if bytes_stdout:
        stdout = stdout_bytes
    else:
        stdout = stdout_bytes.decode(encoding, errors="replace").rstrip("\r\n")
    return {
        "ok": proc.returncode == 0,
        "stdout": stdout,
        "stderr": stderr_bytes.decode(encoding, errors="replace").rstrip("\r\n"),
        "code": proc.returncode,
    }
