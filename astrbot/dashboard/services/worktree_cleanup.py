"""Guard the explicit removal of a branch session's dedicated checkout."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from sqlmodel import col, select, text

from astrbot.core.db import BaseDatabase
from astrbot.core.db.po import (
    ChatUIProject,
    PlatformSession,
    Preference,
    SessionProjectRelation,
)
from astrbot.core.git_workspace import GitWorkspace, run_git
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.workspace import ACTIVE_WORKTREE_KEY, PLATFORM_WORKSPACE_KEY


def _remove_owned_checkout(record: dict) -> None:
    """Check repository, checkout identity and all files before safe removal.

    Args:
        record: Ownership established only by successful branch creation.

    Raises:
        ValueError: Ownership changed, files are present or the tree is locked.
        OSError: Checkout or Git is unavailable.
    """
    tree = Path(record["path"])
    if not tree.is_absolute() or tree.resolve(strict=True) != tree:
        raise ValueError("worktree_invalid")
    pointer = (tree / ".git").lstat()
    if (
        record["gitfile_id"]
        != f"{pointer.st_dev}:{pointer.st_ino}:{pointer.st_ctime_ns}"
    ):
        raise ValueError("worktree_invalid")
    linked = GitWorkspace.inspect(tree)
    if linked.root != tree or linked.common_dir != Path(record["common_dir"]):
        raise ValueError("worktree_invalid")
    repo = GitWorkspace.inspect(Path(linked.worktrees[0]["path"]))
    entry = next((item for item in repo.worktrees if Path(item["path"]) == tree), None)
    if (
        not entry
        or entry["is_main"]
        or entry["branch"] != record["branch"]
        or entry["prunable"]
        or entry["locked"]
    ):
        raise ValueError("worktree_unavailable")
    status = run_git(
        tree,
        "status",
        "--porcelain",
        "-z",
        "--ignored",
        "--untracked-files=all",
        "--ignore-submodules=none",
    )
    if status.returncode or status.stdout:
        raise ValueError("worktree_dirty")
    if active_event_registry.uses_worktree(tree):
        raise ValueError("worktree_in_use")
    repo.manage_worktree("remove", tree)


async def remove_branch_checkout(
    db: BaseDatabase, session_id: str, record: dict
) -> None:
    """Refuse cleanup while another session or platform uses the checkout.

    Args:
        db: Dashboard session and preference database.
        session_id: Session confirmed for deletion.
        record: Creation record belonging to this session.

    Raises:
        ValueError: Another selection or workspace is still using the checkout.
        OSError: Checkout or Git is unavailable.
    """
    tree = Path(record["path"])
    async with guard_worktree_removal(db, tree, deleting_session_id=session_id):
        await asyncio.to_thread(_remove_owned_checkout, record)


@asynccontextmanager
async def guard_worktree_removal(
    db: BaseDatabase, tree: Path, *, deleting_session_id: str | None = None
) -> AsyncIterator[None]:
    """Keep a checkout's usage check and removal in one transaction.

    Args:
        db: Project, session and platform bindings.
        tree: Checkout root requested for removal.
        deleting_session_id: Ignore only the session being deleted with its tree.

    Yields:
        Control while the checkout is unused and binding changes are blocked.

    Raises:
        ValueError: A session, a running task or a platform still needs the checkout.
    """
    async with db.get_db() as connection, connection.begin():
        # Serialize removal with persisted project and activation changes.
        await connection.execute(text("BEGIN IMMEDIATE"))
        selections = (
            await connection.execute(
                select(Preference).where(
                    (
                        (col(Preference.scope) == "chat_workspace")
                        & (col(Preference.key) == ACTIVE_WORKTREE_KEY)
                        & (col(Preference.scope_id) != deleting_session_id)
                    )
                    | (
                        (col(Preference.scope) == "umo")
                        & (col(Preference.key) == PLATFORM_WORKSPACE_KEY)
                    )
                )
            )
        ).scalars()
        for selection in selections:
            path = selection.value.get(
                "path" if selection.scope == "chat_workspace" else "val"
            )
            if path and Path(path).is_relative_to(tree):
                raise ValueError("worktree_in_use")
        roots = (
            await connection.execute(
                select(ChatUIProject.workspace_key)
                .join(
                    SessionProjectRelation,
                    col(ChatUIProject.project_id)
                    == col(SessionProjectRelation.project_id),
                )
                .join(
                    PlatformSession,
                    col(PlatformSession.session_id)
                    == col(SessionProjectRelation.session_id),
                )
                .where(col(PlatformSession.session_id) != deleting_session_id)
            )
        ).scalars()
        if any(
            path and Path(path).is_relative_to(tree) for path in roots
        ) or active_event_registry.uses_worktree(tree):
            raise ValueError("worktree_in_use")
        yield
