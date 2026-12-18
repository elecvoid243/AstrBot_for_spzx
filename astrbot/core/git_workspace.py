"""Native Git operations on authorized project directories."""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from astrbot.core.git_exec import run_git

__all__ = ["GitWorkspace", "git_status", "run_git"]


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

    def add_worktree(
        self,
        branch: str | None,
        path: Path | None = None,
        *,
        base: str = "HEAD",
        existing: bool = False,
        detach: bool = False,
    ) -> Path:
        """Create a checkout without resetting an existing branch.

        Args:
            branch: New or existing local branch name, omitted for detached HEAD.
            path: Absolute destination, defaulting to a sibling of the main checkout.
            base: Commit or ref in this checkout for new branches and detached HEAD.
            existing: Check out an existing local branch without moving its tip.
            detach: Check out a commit without creating a branch.

        Returns:
            Canonical root of the new registered checkout.

        Raises:
            ValueError: A branch, path, start point or Git operation was rejected.
            OSError: The destination or repository is inaccessible.
            subprocess.TimeoutExpired: The Git operation timed out.
        """
        if detach:
            if existing or branch:
                raise ValueError("invalid_param")
        elif (
            not branch
            or branch.startswith("-")
            or run_git(self.root, "check-ref-format", "--branch", branch).stdout.strip()
            != branch
        ):
            raise ValueError("invalid_branch")
        if path is None:
            main = Path(self.worktrees[0]["path"])
            path = main.with_name(main.name + ".worktrees") / (
                branch or "detached"
            ).replace("/", "-")
        if (
            not path.is_absolute()
            or path.resolve() != path
            or path.is_relative_to(self.common_dir)
            or any(part.lower() == ".git" for part in path.parts)
        ):
            raise ValueError("path_unsafe")
        if path.exists() and (
            not path.is_dir() or next(path.iterdir(), None) is not None
        ):
            raise ValueError("path_exists_nonempty")
        if existing:
            if (
                not branch
                or run_git(
                    self.root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"
                ).returncode
            ):
                raise ValueError("cannot_checkout_missing")
            args = ["--", str(path), branch]
        else:
            commit = run_git(
                self.root,
                "rev-parse",
                "--verify",
                "--end-of-options",
                f"{base}^{{commit}}",
            )
            if commit.returncode:
                raise ValueError("cannot_checkout_missing")
            args = ["--detach"] if detach else ["-b", str(branch)]
            args.extend(["--", str(path), commit.stdout.strip()])
        result = run_git(self.root, "worktree", "add", *args, timeout=120)
        if result.returncode:
            raise ValueError("git_error")
        return path

    def manage_worktree(
        self, action: str, tree: Path, *, reason: str | None = None, force: bool = False
    ) -> None:
        """Manage a registered linked checkout, preserving the branch.

        Args:
            action: Lock, unlock or remove.
            tree: Exact absolute path of an additional worktree.
            reason: Optional lock note.
            force: Explicitly discard changes when removing an unlocked checkout.

        Raises:
            ValueError: The checkout is unsafe or Git rejected the operation.
            OSError: The checkout is inaccessible.
            subprocess.TimeoutExpired: Git did not finish in time.
        """
        target = next(
            (item for item in self.worktrees if Path(item["path"]) == tree), None
        )
        if not target or target["prunable"] or not tree.is_absolute():
            raise ValueError("worktree_not_found")
        if target["is_main"] or tree == self.root:
            raise ValueError("cannot_remove_main")
        if tree.resolve(strict=True) != tree:
            raise ValueError("path_unsafe")
        peer = GitWorkspace.inspect(tree)
        if peer.root != tree or peer.common_dir != self.common_dir:
            raise ValueError("worktree_invalid")
        args = []
        if action == "lock":
            if target["locked"]:
                raise ValueError("already_locked")
            if reason:
                args.extend(["--reason", reason])
        elif action == "unlock":
            if not target["locked"]:
                raise ValueError("not_locked")
        elif action == "remove":
            if target["locked"]:
                raise ValueError("worktree_locked")
            if force:
                args.append("--force")
            else:
                status = run_git(
                    tree, "status", "--porcelain", "--untracked-files=normal"
                )
                if status.returncode or status.stdout:
                    raise ValueError("worktree_dirty")
        else:
            raise ValueError("invalid_param")
        if run_git(
            self.root, "worktree", action, *args, "--", str(tree), timeout=120
        ).returncode:
            raise ValueError("git_error")
