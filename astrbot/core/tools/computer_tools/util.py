from pathlib import Path

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent_team_execution import current_team_execution
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.db import BaseDatabase
from astrbot.core.utils.astrbot_path import get_astrbot_workspaces_path
from astrbot.core.workspace import (
    PlatformWorkspaceDenied,
    RunWorkspace,
    WorkspaceUnavailable,
    can_use_platform_workspace,
    normalize_umo_for_workspace,
    workspace_for_event,
)


def workspace_root(umo: str) -> Path:
    """Return the legacy workspace root for compatibility.

    Args:
        umo: Unified message origin.

    Returns:
        Legacy per-session workspace root.
    """
    return (
        Path(get_astrbot_workspaces_path()) / normalize_umo_for_workspace(umo)
    ).resolve(strict=False)


async def workspace_root_for_context(
    context: ContextWrapper[AstrAgentContext], *, workdir: Path | None = None
) -> Path:
    """Resolve the workspace root for a tool call context.

    Args:
        context: Tool call context.
        workdir: Proposed explicit directory at creation or delegation.

    Returns:
        Workspace root used as cwd.

    Raises:
        WorkspaceUnavailable: The pinned directory disappeared or changed.
        PermissionError: The explicit directory is outside current permissions.
    """
    db = getattr(context.context.context, "_db", None)
    event = context.context.event
    selected = getattr(context.context, "run_workspace", None)
    if isinstance(selected, WorkspaceUnavailable):
        raise WorkspaceUnavailable("Workspace unavailable")
    if isinstance(selected, RunWorkspace):
        selected.validate()
    else:
        selected = await workspace_for_event(
            event,
            db if isinstance(db, BaseDatabase) else None,
            plugin_context=context.context.context,
        )
    if selected.platform_bound and not can_use_platform_workspace(
        event, context.context.context
    ):
        raise PermissionError("Platform workspace access denied")
    workdir = workdir or getattr(context.context, "subagent_workdir", None)
    if not isinstance(workdir, Path):
        return selected.cwd

    # Check the original grants before the child cwd can become a tool root.
    from astrbot.core.tools import fs_access

    if not workdir.is_relative_to(selected.cwd):
        if check_admin_permission(context, "Subagent workdir"):
            raise PermissionError("Subagent workdir access denied")
        await fs_access.load_mode_for_umo(fs_access.permission_origin(context))
        if fs_access.get_mode(context) is not fs_access.FileAccessMode.FULL:
            roots = await fs_access.write_roots(
                context, current_workspace_root=selected.cwd
            )
            if not any(workdir.is_relative_to(root) for root in roots):
                raise PermissionError("Subagent workdir access denied")
    RunWorkspace(workdir, workdir).validate()
    return workdir


def is_local_runtime(context: ContextWrapper[AstrAgentContext]) -> bool:
    cfg = context.context.context.get_config(
        umo=context.context.event.unified_msg_origin
    )
    provider_settings = cfg.get("provider_settings", {})
    runtime = str(provider_settings.get("computer_use_runtime", "local"))
    return runtime == "local"


def check_admin_permission(
    context: ContextWrapper[AstrAgentContext], operation_name: str
) -> str | None:
    """Check current computer permission without promoting the sender's role.

    Args:
        context: Tool-call context with the original sender identity.
        operation_name: Human-readable operation for a permission error.

    Returns:
        A permission error, or None when the operation is permitted.
    """
    from astrbot.core.tools import fs_access

    cfg = context.context.context.get_config(umo=fs_access.permission_origin(context))
    provider_settings = cfg.get("provider_settings", {})
    selected = getattr(context.context, "run_workspace", None) or getattr(
        context.context.event, "run_workspace", None
    )
    if isinstance(selected, PlatformWorkspaceDenied) or (
        isinstance(selected, RunWorkspace)
        and selected.platform_bound
        and not can_use_platform_workspace(
            context.context.event, context.context.context
        )
    ):
        return "error: Platform workspace access denied."
    require_admin = provider_settings.get("computer_use_require_admin", True)
    is_admin = context.context.event.role == "admin"
    execution = current_team_execution.get()
    if is_admin and execution is not None and execution.profile_snapshot is not None:
        is_admin = context.context.event.get_sender_id() in cfg.get("admins_id", [])
    if require_admin and not is_admin:
        return (
            f"error: Permission denied. {operation_name} is only allowed for admin users. "
            "Tell user to add their user ID under `AstrBot WebUI -> Config -> "
            "Access Control -> Administrators -> Administrator IDs` in the "
            "profile used by this bot if they need this feature. "
            f"User's ID is: {context.context.event.get_sender_id()}. User's ID can be found by using /sid command."
        )
    return None
