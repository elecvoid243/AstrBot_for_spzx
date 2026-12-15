"""Native Git operations on authorized project directories."""

import os
import shutil
import subprocess
from pathlib import Path

from astrbot.core.utils.astrbot_path import get_astrbot_path


def run_git(directory: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the bundled or system Git without inheriting another repository.

    Args:
        directory: Working directory approved by the caller.
        *args: Git command and arguments, passed without a shell.

    Returns:
        Exit code and captured output in a predictable locale.

    Raises:
        FileNotFoundError: No Git executable is available.
        OSError: Git could not be started.
        subprocess.TimeoutExpired: Git did not respond in time.
    """
    bundled = (
        Path(get_astrbot_path())
        / "git"
        / ("cmd/git.exe" if os.name == "nt" else "bin/git")
    )
    executable = str(bundled) if bundled.is_file() else shutil.which("git")
    if not executable:
        raise FileNotFoundError("Git executable not found")
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    return subprocess.run(
        [executable, "-C", str(directory), *args],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )


def git_status(directory: Path) -> str:
    """Distinguish ordinary folders from repositories and a missing executable.

    Args:
        directory: Authorized project directory.

    Returns:
        Repository readiness without exposing host paths or diagnostic output.
    """
    try:
        probe = run_git(directory, "rev-parse", "--is-inside-work-tree")
    except FileNotFoundError:
        return "missing"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    if probe.returncode == 0:
        return "repository" if probe.stdout.strip() == "true" else "unavailable"
    if "not a git repository" in probe.stderr:
        return "not_repository"
    return "unavailable"
