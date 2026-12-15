"""Prepare a branch preview or a checkout from the current Git HEAD."""

import subprocess
import uuid
from pathlib import Path

from astrbot.core.git_workspace import GitWorkspace, run_git
from astrbot.core.worktree_copy import copy_worktree_changes
from astrbot.dashboard.schemas import ChatBranchWorkspace


def branch_worktree(cwd: Path, request: ChatBranchWorkspace | None = None) -> dict:
    """Preview a branch or create it in a separate checkout.

    Args:
        cwd: Authorized source working directory at the time of branching.
        request: User selection. Omit for a read-only preview.

    Returns:
        Suggested branch and path for preview, or a verified new checkout.

    Raises:
        ValueError: Source, branch name or checkout destination is invalid.
        OSError: Git or the requested directory is inaccessible.
    """
    source = GitWorkspace.inspect(cwd)
    main = Path(source.worktrees[0]["path"])
    head = next(item for item in source.worktrees if Path(item["path"]) == source.root)
    source_branch = head["branch"] or "detached"
    branch = request.branch if request else None
    for _ in range(8):
        branch = branch or f"astrbot/{source_branch}-{uuid.uuid4().hex[:8]}"
        target = (
            Path(request.path)
            if request and request.path
            else main.with_name(main.name + ".worktrees") / branch.replace("/", "-")
        )
        taken = (
            run_git(
                source.root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"
            ).returncode
            == 0
        )
        if taken or (target.exists() and not (request and request.path)):
            if request and request.branch and not request.automatic:
                raise ValueError("Branch name or checkout path is already in use")
            branch = None
            continue
        if request is None:
            return {
                "git": True,
                "branch": branch,
                "path": str(target),
                "main_root": str(main),
                "source": str(cwd),
                "head": head["head_sha"],
            }
        if request.include_uncommitted and target.resolve().is_relative_to(source.root):
            raise ValueError("Choose a destination outside the source checkout")
        try:
            tree = source.add_worktree(branch, target, base=head["head_sha"])
        except ValueError:
            if (request.automatic or not request.branch) and run_git(
                source.root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"
            ).returncode == 0:
                branch = None
                continue
            raise
        if request.include_uncommitted:
            try:
                copy_worktree_changes(source, tree)
            except (
                ValueError,
                OSError,
                RuntimeError,
                subprocess.TimeoutExpired,
            ) as exc:
                # Never force-remove a checkout that may already contain user changes.
                raise ValueError(
                    f"Failed to copy uncommitted changes. Worktree retained at {tree}"
                ) from exc
        try:
            repository = GitWorkspace.inspect(cwd)
            repository.working_directory(tree)
            pointer = (tree / ".git").lstat()
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            raise ValueError(
                f"Checkout validation failed. Worktree retained at {tree}"
            ) from exc
        return {
            "path": str(tree),
            "common_dir": str(source.common_dir),
            "source_checkout": str(source.root),
            "gitfile_id": f"{pointer.st_dev}:{pointer.st_ino}:{pointer.st_ctime_ns}",
            "branch": branch,
        }
    raise ValueError("Cannot find an unused worktree name")
