from pathlib import Path

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent_team_execution import current_team_execution
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.db import BaseDatabase
from astrbot.core.utils.astrbot_path import get_astrbot_workspaces_path
from astrbot.core.workspace import (
    RunWorkspace,
    WorkspaceUnavailable,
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
    context: ContextWrapper[AstrAgentContext],
) -> Path:
    """Resolve the workspace root for a tool call context.

    Args:
        context: Tool call context.

    Returns:
        Workspace root used as cwd.
    """
    db = getattr(context.context.context, "_db", None)
    event = context.context.event
    selected = getattr(context.context, "run_workspace", None)
    if isinstance(selected, RunWorkspace):
        selected.validate()
        return selected.cwd
    if isinstance(selected, WorkspaceUnavailable):
        raise WorkspaceUnavailable("Workspace unavailable")
    return (
        await workspace_for_event(event, db if isinstance(db, BaseDatabase) else None)
    ).cwd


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
    cfg = context.context.context.get_config(
        umo=context.context.event.unified_msg_origin
    )
    provider_settings = cfg.get("provider_settings", {})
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
