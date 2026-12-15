"""Native Git operations on authorized project directories."""

import os
import shutil
import subprocess
from dataclasses import dataclass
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


@dataclass(frozen=True)
class GitWorkspace:
    """Project location relative to a Git checkout and its registered peers."""

    root: Path
    common_dir: Path
    relative: Path
    worktrees: list[dict]

    @classmethod
    def inspect(cls, project: Path) -> "GitWorkspace":
        """Identify the checkout containing the project and its worktrees.

        Args:
            project: Authorized canonical project directory.

        Returns:
            Repository identity, project subdirectory and Git's worktree list.

        Raises:
            ValueError: The project does not belong to a registered worktree.
            OSError: The Git executable or repository is unavailable.
        """
        info = run_git(
            project,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-common-dir",
        )
        if info.returncode:
            raise ValueError("Cannot identify Git repository")
        top, common = info.stdout.splitlines()
        root = Path(top).resolve(strict=True)
        relative = project.relative_to(root)
        result = run_git(project, "worktree", "list", "--porcelain", "-z")
        if result.returncode:
            raise ValueError("Cannot list Git worktrees")
        worktrees = []
        for record in result.stdout.split("\0\0"):
            if not record:
                continue
            fields = {}
            for field in record.split("\0"):
                key, _, value = field.partition(" ")
                fields[key] = value
            if not fields.get("worktree") or "bare" in fields:
                raise ValueError("Invalid worktree registration")
            worktrees.append(
                {
                    "path": str(Path(fields["worktree"])),
                    "head_sha": fields.get("HEAD", ""),
                    "branch": fields.get("branch", "").removeprefix("refs/heads/")
                    or None,
                    "locked": (fields["locked"] or "locked")
                    if "locked" in fields
                    else None,
                    "prunable": "prunable" in fields,
                    "is_main": not worktrees,
                }
            )
        if not any(Path(entry["path"]) == root for entry in worktrees):
            raise ValueError("Project checkout is not registered")
        return cls(root, Path(common).resolve(strict=True), relative, worktrees)

    def working_directory(self, tree: Path) -> Path:
        """Verify membership and map a project subtree without widening access.

        Args:
            tree: Exact checkout root chosen from the registered worktrees.

        Returns:
            The corresponding existing project directory.

        Raises:
            ValueError: The selected checkout is unrelated, redirected or unusable.
            OSError: A required directory or executable is unavailable.
        """
        if not tree.is_absolute() or not any(
            Path(entry["path"]) == tree and not entry["prunable"]
            for entry in self.worktrees
        ):
            raise ValueError("Worktree is not registered in the project repository")
        cwd = tree / self.relative
        if (
            cwd.resolve(strict=True) != cwd
            or not cwd.is_dir()
            or not os.access(cwd, os.R_OK | os.W_OK | os.X_OK)
        ):
            raise ValueError("The worktree project directory is unavailable")
        info = run_git(
            cwd,
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-common-dir",
        )
        if info.returncode:
            raise ValueError("Cannot verify Git worktree")
        top, common = info.stdout.splitlines()
        if (
            Path(top).resolve(strict=True) != tree
            or Path(common).resolve(strict=True) != self.common_dir
        ):
            raise ValueError("The worktree belongs to another repository")
        return cwd
