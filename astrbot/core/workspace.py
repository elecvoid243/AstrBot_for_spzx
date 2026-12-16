from __future__ import annotations

import asyncio
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlmodel import col, update

from astrbot.core.db import BaseDatabase
from astrbot.core.db.po import Preference
from astrbot.core.git_workspace import GitWorkspace
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.utils.astrbot_path import get_astrbot_workspaces_path
from astrbot.core.utils.webchat_access import dashboard_account_context

ACTIVE_WORKTREE_KEY = "active_worktree"
PLATFORM_WORKSPACE_KEY = "platform_workspace"
WORKSPACE_TYPE_SESSION = "session"
WORKSPACE_TYPE_PROJECT = "project"
WORKSPACE_TYPE_CUSTOM = "custom"
API_KEY_USERNAME_PREFIX = "api_key:"
WORKSPACE_TYPES = {
    WORKSPACE_TYPE_PROJECT,
    WORKSPACE_TYPE_CUSTOM,
}


def normalize_umo_for_workspace(umo: str) -> str:
    """Normalize a unified message origin into a filesystem-safe name.

    Args:
        umo: Unified message origin.

    Returns:
        Filesystem-safe workspace directory name.
    """
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "_", umo.strip())
    return normalized or "unknown"


def normalize_project_workspace_type(value: Any) -> str:
    """Normalize stored or incoming project workspace type.

    Args:
        value: Raw workspace type value.

    Returns:
        A known workspace type.
    """
    workspace_type = str(value or WORKSPACE_TYPE_PROJECT).strip().lower()
    return (
        workspace_type if workspace_type in WORKSPACE_TYPES else WORKSPACE_TYPE_PROJECT
    )


def normalize_workspace_path(path: Any) -> str | None:
    """Normalize a custom workspace path value for storage.

    Args:
        path: Raw path value from API or database.

    Returns:
        Normalized path string, or None when empty.
    """
    if not isinstance(path, str):
        return None
    value = path.strip()
    return value or None


def default_workspace_root(umo: str) -> Path:
    """Return the legacy per-session workspace root.

    Args:
        umo: Unified message origin.

    Returns:
        The legacy workspace directory path.
    """
    base = Path(get_astrbot_workspaces_path()).resolve()
    root = base / normalize_umo_for_workspace(umo)
    if root.resolve() != root or root == base:
        raise ValueError("Session workspace must stay within AstrBot workspaces")
    return root


def project_workspace_root(project_id: str) -> Path:
    """Return the default shared workspace root for a ChatUI project.

    Args:
        project_id: ChatUI project ID.

    Returns:
        The project workspace directory path.
    """
    safe_project_id = re.sub(r"[^A-Za-z0-9._-]+", "_", project_id.strip())
    root = Path(get_astrbot_workspaces_path()).resolve() / f"project_{safe_project_id}"
    if root.resolve() != root:
        raise ValueError("Project workspace must stay within AstrBot workspaces")
    return root


def workspace_path_to_root(path: str) -> Path:
    """Resolve a custom workspace path.

    Args:
        path: Stored workspace path. Relative values are rooted under AstrBot
            workspaces. Absolute values are allowed and resolved as provided.

    Returns:
        Absolute resolved path.

    Raises:
        ValueError: If a relative path escapes or targets the AstrBot workspaces
            root.
    """
    workspaces_root = Path(get_astrbot_workspaces_path()).resolve(strict=False)
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate.resolve(strict=False)

    resolved = (workspaces_root / candidate).resolve(strict=False)
    if resolved == workspaces_root or not resolved.is_relative_to(workspaces_root):
        raise ValueError(
            "Relative workspace path must stay within a subdirectory of AstrBot workspaces"
        )
    return resolved


def resolve_project_workspace_root(project: Any, *, fallback_umo: str) -> Path:
    """Resolve the workspace root from a project record.

    Args:
        project: Project-like object with workspace fields.
        fallback_umo: Origin for a session that does not belong to a project.

    Returns:
        Workspace root used as cwd.

    Raises:
        ValueError: If an API key project resolves outside AstrBot workspaces.
    """
    workspaces_root = Path(get_astrbot_workspaces_path()).resolve(strict=False)
    if project is None:
        return default_workspace_root(fallback_umo)
    if getattr(project, "workspace_conflict", False) is True:
        raise ValueError("Workspace belongs to another project; relocate this project")
    workspace_type = normalize_project_workspace_type(
        getattr(project, "workspace_type", WORKSPACE_TYPE_SESSION)
    )
    creator = str(getattr(project, "creator", ""))
    if workspace_type == WORKSPACE_TYPE_PROJECT or creator.startswith(
        API_KEY_USERNAME_PREFIX
    ):
        resolved = project_workspace_root(str(project.project_id))
    else:
        workspace_path = normalize_workspace_path(
            getattr(project, "workspace_path", None)
        )
        if not workspace_path:
            raise ValueError("Custom workspace path is missing")
        resolved = workspace_path_to_root(workspace_path)
    key = getattr(project, "workspace_key", None)
    if isinstance(key, str) and Path(key) != resolved:
        raise ValueError("Project workspace target changed; relocate the project")

    if creator.startswith(API_KEY_USERNAME_PREFIX) and (
        resolved == workspaces_root or not resolved.is_relative_to(workspaces_root)
    ):
        raise ValueError(
            "API key project workspace must stay within AstrBot workspaces"
        )
    return resolved


def parse_webchat_umo(umo: str) -> tuple[str, str] | None:
    """Extract creator and session ID from a webchat UMO.

    Args:
        umo: Unified message origin.

    Returns:
        Tuple of creator and ChatUI session ID, or None for non-webchat UMO.
    """
    try:
        message_session = MessageSession.from_str(umo)
    except Exception:
        return None

    if message_session.platform_name != "webchat":
        return None

    parts = message_session.session_id.split("!", 2)
    if len(parts) != 3 or parts[0] != "webchat":
        return None
    return parts[1], parts[2]


class WorkspaceUnavailable(PermissionError):
    """The selected directory cannot be used by this run."""


class WorktreeUnavailable(WorkspaceUnavailable):
    """The session has an active checkout that cannot be verified."""

    def __init__(self, path: str | None):
        super().__init__("Active worktree unavailable")
        self.path = path


class PlatformWorkspaceDenied(WorkspaceUnavailable):
    """The sender cannot access a bound group's local runtime."""


@dataclass(frozen=True)
class RunWorkspace:
    """Directory selection for a run. Access policy is evaluated separately."""

    project_root: Path
    cwd: Path
    project_id: str | None = None
    session_id: str | None = None
    platform_bound: bool = False
    active_worktree: Path | None = None
    permission_umo: str | None = None

    def validate(self) -> None:
        """Reject a missing directory or a redirected binding.

        Raises:
            WorkspaceUnavailable: The selected directory is no longer usable.
        """
        for root in {self.project_root, self.cwd}:
            try:
                if (
                    root.resolve(strict=True) != root
                    or not root.is_dir()
                    or not os.access(root, os.R_OK | os.X_OK)
                ):
                    raise NotADirectoryError(str(root))
            except (OSError, RuntimeError) as exc:
                raise WorkspaceUnavailable("Workspace unavailable") from exc


async def resolve_run_workspace(
    umo: str, db: BaseDatabase | None = None
) -> RunWorkspace:
    """Select the current workspace for a new run, including side chats.

    Args:
        umo: Unified message origin.
        db: Account and project database. Defaults to the global instance.

    Returns:
        An immutable directory selection without any cached permissions.

    Raises:
        ValueError: The account does not own this chat or its project.
        WorkspaceUnavailable: The bound directory is unavailable.
    """
    parsed = parse_webchat_umo(umo)
    principal = dashboard_account_context.get()
    project = None
    session_id = None
    permission_umo = None
    if parsed:
        creator, session_id = parsed
        if db is None:
            from astrbot.core import db_helper

            db = db_helper

        if principal is not None and creator != principal.resource_owner:
            raise ValueError("Permission denied")
        session = await db.get_platform_session_by_id(session_id)
        if session is None:
            thread = await db.get_webchat_thread_by_id(session_id)
            if thread is not None:
                if thread.creator != creator:
                    raise ValueError("Permission denied")
                session_id = thread.parent_session_id
                session = await db.get_platform_session_by_id(session_id)
                if session is None:
                    raise ValueError("Permission denied")
                kind = "GroupMessage" if session.is_group else "FriendMessage"
                permission_umo = f"webchat:{kind}:webchat!{creator}!{session_id}"
                if thread.parent_message_id:
                    message = await db.get_platform_message_history_by_id(
                        thread.parent_message_id
                    )
                    if (
                        message is None
                        or message.user_id != session_id
                        or message.platform_id != "webchat"
                    ):
                        raise ValueError("Permission denied")
        if session is None and principal is not None:
            raise ValueError("Permission denied")
        if session is not None and (
            session.creator != creator or session.platform_id != "webchat"
        ):
            raise ValueError("Permission denied")
        project = await db.get_project_by_session(session_id, creator=None)
        if project is not None and project.creator != creator:
            raise ValueError("Permission denied")

    try:
        root = resolve_project_workspace_root(
            project, fallback_umo=permission_umo or umo
        )
    except (ValueError, OSError, RuntimeError) as exc:
        raise WorkspaceUnavailable("Workspace unavailable") from exc
    if project is None:
        root.mkdir(parents=True, exist_ok=True)
    selected = RunWorkspace(
        root,
        root,
        project.project_id if project else None,
        session_id,
        permission_umo=permission_umo,
    )
    selected.validate()
    if project is not None and session_id and db is not None:
        active = await db.get_preference(
            "chat_workspace", session_id, ACTIVE_WORKTREE_KEY
        )
        if active and active.value.get("project_id") == project.project_id:
            if principal is not None and principal.role != "admin":
                raise WorktreeUnavailable(None)
            if active.value.get("unavailable"):
                raise WorktreeUnavailable(active.value.get("path"))
            try:
                tree = Path(active.value["path"])
                repo = await asyncio.to_thread(GitWorkspace.inspect, root)
                if repo.common_dir != Path(active.value["common_dir"]):
                    raise ValueError("Repository changed")
                cwd = await asyncio.to_thread(repo.working_directory, tree)
            except (
                KeyError,
                TypeError,
                ValueError,
                OSError,
                RuntimeError,
                subprocess.TimeoutExpired,
            ) as exc:
                # Latch this failure until the user explicitly selects again.
                # A slower probe must not invalidate a newer selection.
                async with db.get_db() as transaction, transaction.begin():
                    await transaction.execute(
                        update(Preference)
                        .where(
                            col(Preference.id) == active.id,
                            col(Preference.updated_at) == active.updated_at,
                            col(Preference.value) == active.value,
                        )
                        .values(value={**active.value, "unavailable": True})
                    )
                raise WorktreeUnavailable(active.value.get("path")) from exc
            selected = RunWorkspace(
                root,
                cwd,
                project.project_id,
                session_id,
                active_worktree=tree,
                permission_umo=permission_umo,
            )
    return selected


async def resolve_workspace_root_for_umo(
    umo: str, db: BaseDatabase | None = None
) -> Path:
    """Resolve a working directory outside a running agent.

    Args:
        umo: Unified message origin.
        db: Optional account and project database.

    Returns:
        Working directory for a new run.
    """
    return (await resolve_run_workspace(umo, db)).cwd


def can_use_platform_workspace(event: Any, plugin_context: Any) -> bool:
    """Check the actual platform sender against the current administrator list.

    Args:
        event: Message carrying the sender and source.
        plugin_context: Services supplying the origin's active profile.

    Returns:
        Whether this non-ChatUI invocation can manage or use the binding.
    """
    return (
        plugin_context is not None
        and getattr(event, "role", None) == "admin"
        and not event.unified_msg_origin.startswith("webchat:")
        and str(event.get_sender_id())
        in plugin_context.get_config(umo=event.unified_msg_origin).get("admins_id", [])
        and event.get_platform_name() != "webchat"
        and event.get_extra("_api_key_allow_admin_role") is not False
    )


def history_origin(event: Any) -> str:
    """Return the key for private model history without changing message routing.

    Args:
        event: The event whose workspace has already been selected.

    Returns:
        A non-UMO key for an administrator's bound group turn, otherwise the UMO.
    """
    if getattr(event, "platform_workspace_history", False) is True:
        return f"platform-workspace/{event.unified_msg_origin}"
    return event.unified_msg_origin


async def command_history_origin(event: Any, plugin_context: Any) -> str:
    """Select the same history as a model turn for a conversation command.

    Args:
        event: The command sender and message source.
        plugin_context: Current services and profile.

    Returns:
        The history key, including when a bound directory is offline.
    """
    if can_use_platform_workspace(
        event, plugin_context
    ) and event.unified_msg_origin.partition(":")[2].startswith("GroupMessage:"):
        try:
            await workspace_for_event(
                event, plugin_context.get_db(), plugin_context=plugin_context
            )
        except WorkspaceUnavailable:
            pass
    return history_origin(event)


async def workspace_for_event(
    event: Any, db: BaseDatabase | None = None, *, plugin_context: Any = None
) -> RunWorkspace:
    """Use one directory selection for all prompts and tools on this event.

    Args:
        event: The incoming message for this run.
        db: Optional account and project database.
        plugin_context: Services used to verify the current platform administrator.

    Returns:
        The selection made at the start of the run.

    Raises:
        WorkspaceUnavailable: Resolution failed or the directory disappeared.
    """
    selected = getattr(event, "run_workspace", None)
    if not isinstance(selected, RunWorkspace | WorkspaceUnavailable):
        try:
            umo = event.unified_msg_origin
            event.platform_workspace_history = False
            admin = db is not None and can_use_platform_workspace(event, plugin_context)
            group = not umo.startswith("webchat:") and umo.partition(":")[2].startswith(
                "GroupMessage:"
            )
            binding = (
                await db.get_preference("umo", umo, PLATFORM_WORKSPACE_KEY)
                if db is not None and (admin or group)
                else None
            )
            if binding is None:
                selected = await resolve_run_workspace(umo, db)
            elif not admin:
                # A different default cwd cannot confine absolute paths or shell commands.
                selected = PlatformWorkspaceDenied("Platform workspace access denied")
            else:
                event.platform_workspace_history = group
                root = Path(binding.value["val"])
                selected = RunWorkspace(root, root, platform_bound=True)
                selected.validate()
        except Exception as exc:
            event.run_workspace = WorkspaceUnavailable("Workspace unavailable")
            raise WorkspaceUnavailable("Workspace unavailable") from exc
        event.run_workspace = selected
    if isinstance(selected, PlatformWorkspaceDenied):
        raise PlatformWorkspaceDenied("Platform workspace access denied")
    if isinstance(selected, WorkspaceUnavailable):
        raise WorkspaceUnavailable("Workspace unavailable")
    selected.validate()
    return selected
