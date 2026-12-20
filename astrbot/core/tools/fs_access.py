"""Per-conversation file access mode for LLM file tools.

Three modes (docs/superpowers/specs/2026-08-20-file-access-mode-design.md):
- full: status quo — admins are unrestricted.
- readonly: all writes rejected (the spcode "plan" mode merges here).
- workspace: writes restricted to the session workspace, temp dirs,
  configured extra roots, and plugin-registered dynamic roots.

The explicit mode is per-umo and persisted in SharedPreferences. Async
entry points (dashboard reads and side-thread inheritance) hydrate it
lazily; synchronous tool resolution falls back to the config default until
that hydration has happened. The mode is enforced at tool-call time (see
computer_tools/fs.py and shell.py) so it also covers subagent tool calls.

Workspace-mode roots are composed of: the session workspace root, AstrBot
temp dirs, config extra roots, plugin dynamic roots (loaded project dir /
active worktree), and per-umo custom roots edited from the dashboard
(persisted in SharedPreferences, so they survive restarts).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakSet

from astrbot.api import logger
from astrbot.core import sp
from astrbot.core.utils.astrbot_path import (
    get_astrbot_system_tmp_path,
    get_astrbot_temp_path,
)
from astrbot.core.workspace import RunWorkspace

if TYPE_CHECKING:
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext
    from astrbot.core.computer.process_sandbox.base import SandboxSpec

    ToolContext = ContextWrapper[AstrAgentContext]


class FileAccessMode(str, Enum):
    FULL = "full"
    READONLY = "readonly"
    WORKSPACE = "workspace"


_MODE_RESTRICTIVENESS = {
    FileAccessMode.FULL: 2,
    FileAccessMode.WORKSPACE: 1,
    FileAccessMode.READONLY: 0,
}


def is_tightening(previous: FileAccessMode | None, new: FileAccessMode) -> bool:
    """Return whether moving to a new mode removes file access authority.

    Used by callers that must invalidate already-running execution after a
    mode switch. An unknown previous mode counts as tightening for every
    restricted mode, because the effective default may have been wider.

    Args:
        previous: Previously effective mode, or None when unknown.
        new: Mode being applied.

    Returns:
        True when the new mode is strictly more restrictive.
    """
    if previous is None:
        return new is not FileAccessMode.FULL
    return _MODE_RESTRICTIVENESS[new] < _MODE_RESTRICTIVENESS[previous]


@dataclass(eq=False)
class ApprovedHostLaunch:
    """Track tightening even if access is restored before a suspended launch resumes."""

    owner: str
    baseline: FileAccessMode
    revoked: bool = False

    def __post_init__(self):
        _host_launches.add(self)


_host_launches: WeakSet[ApprovedHostLaunch] = WeakSet()
_mode_overrides: dict[str, FileAccessMode] = {}
_mode_hydration_attempted: set[str] = set()
_last_writable: dict[str, FileAccessMode] = {}
_dynamic_roots: dict[str, tuple[Path, ...]] = {}
_custom_roots_cache: dict[str, tuple[Path, ...]] = {}

_CUSTOM_ROOTS_KEY = "fs_access_custom_roots"
_MODE_KEY = "fs_access_mode"
_READONLY_BLOCKED_TOOLS_KEY = "file_access_readonly_blocked_tools"


# LLM-facing guidance for each mode. Injected as a user-content part (not a
# system prompt) so it travels with the conversation and survives history
# truncation. Kept platform-neutral: the same text is used everywhere, and the
# readonly wording only claims a sandbox "where the platform supports it".
#
_WORKSPACE_HEADER = "[File access mode: workspace write access]"

_MODE_GUIDANCE: dict[FileAccessMode, str] = {
    FileAccessMode.FULL: (
        "[File access mode: full permissions]\n"
        "You may read and write files without file-access restrictions."
    ),
    # Marker only: ``mode_guidance`` appends the concrete roots per request so
    # the model always sees the current whitelist.
    FileAccessMode.WORKSPACE: _WORKSPACE_HEADER,
    FileAccessMode.READONLY: (
        "[File access mode: read-only]\n"
        "Every write is blocked. File-writing tools are disabled, and "
        "shell/Python execution runs under a write-restricted sandbox on "
        "platforms that support it. Do not attempt to modify files through any "
        "tool."
    ),
}


def resolve_default(cfg: dict) -> FileAccessMode:
    """Map a config dict to the default file access mode.

    Args:
        cfg: A full config dict (or AstrBotConfig); unknown values fall
            back to FULL for backward compatibility.

    Returns:
        The configured default mode.
    """
    provider_settings = (cfg or {}).get("provider_settings", {})
    try:
        return FileAccessMode(
            str(provider_settings.get("file_access_default_mode", "full"))
        )
    except ValueError:
        return FileAccessMode.FULL


def readonly_blocked_tools(cfg: dict) -> tuple[str, ...]:
    """Return tool names that must be denied while in readonly mode.

    Shell and Python execution are intentionally absent from the default list:
    the Windows ACL sandbox already constrains their writes, and denying them
    would needlessly reduce LLM capability.

    Args:
        cfg: A full config dict (or AstrBotConfig).

    Returns:
        Configured tool names, whitespace-trimmed, in declaration order.
    """
    raw = (cfg or {}).get("provider_settings", {}).get(
        _READONLY_BLOCKED_TOOLS_KEY, []
    ) or []
    return tuple(str(item).strip() for item in raw if str(item).strip())


def mode_guidance(
    mode: FileAccessMode, *, writable_roots: Sequence[Path | str] = ()
) -> str:
    """Return the LLM-facing guidance text for a file access mode.

    Args:
        mode: Effective file access mode for the conversation.
        writable_roots: Workspace-mode writable roots, rendered into the text
            so the model sees the exact whitelist. Ignored for other modes.

    Returns:
        Guidance text whose first line is a stable marker
        (``[File access mode: ...]``) used to avoid duplicate injection.
    """
    if mode is not FileAccessMode.WORKSPACE:
        return _MODE_GUIDANCE[mode]
    lines = [
        _WORKSPACE_HEADER,
        "Write operations are restricted to these paths:",
    ]
    lines.extend(f"- {root}" for root in writable_roots)
    lines.append("Writes outside these paths are rejected.")
    return "\n".join(lines)


def get_mode_for_umo(
    umo: str, *, default: FileAccessMode = FileAccessMode.FULL
) -> FileAccessMode:
    """Return the effective mode: explicit override, else the given default."""
    override = _mode_overrides.get(umo)
    return override if override is not None else default


def invalidate_file_approvals(umo: str) -> None:
    """Invalidate existing approvals before a permission change takes effect.

    Args:
        umo: Origin whose policy is changing.
    """
    from astrbot.core.workspace import parse_webchat_umo

    if parsed := parse_webchat_umo(umo):
        from .file_approval import registry

        registry.invalidate(session_id=parsed[1], reason="file access policy changed")


def set_mode_for_umo(umo: str, mode: FileAccessMode) -> None:
    """Set the explicit per-umo mode, remembering the last writable one."""
    if _mode_overrides.get(umo) != mode:
        invalidate_file_approvals(umo)
        for launch in _host_launches:
            if launch.owner == umo and is_tightening(
                get_mode_for_umo(umo, default=launch.baseline), mode
            ):
                launch.revoked = True
    if mode is not FileAccessMode.READONLY:
        _last_writable[umo] = mode
    _mode_overrides[umo] = mode


async def load_mode_for_umo(umo: str) -> FileAccessMode | None:
    """Hydrate one umo's persisted explicit mode into memory.

    Called by async entry points that have storage access. Synchronous tool
    paths keep using whatever override is already cached, falling back to the
    config default otherwise.

    Args:
        umo: Unified message origin.

    Returns:
        The loaded mode, or None when no valid override is stored.
    """
    cached = _mode_overrides.get(umo)
    if cached is not None:
        return cached
    if umo in _mode_hydration_attempted:
        return None
    _mode_hydration_attempted.add(umo)
    try:
        raw = await sp.session_get(umo, _MODE_KEY, None)
    except Exception as exc:
        logger.warning("Failed to load file access mode for %s: %s", umo, exc)
        return None
    if umo in _mode_overrides:
        return _mode_overrides[umo]
    if not isinstance(raw, str):
        return None
    try:
        mode = FileAccessMode(raw)
    except ValueError:
        return None
    _mode_overrides[umo] = mode
    if mode is not FileAccessMode.READONLY:
        _last_writable[umo] = mode
    return mode


async def set_mode_for_umo_persisted(umo: str, mode: FileAccessMode) -> None:
    """Apply and persist the explicit per-umo mode.

    Args:
        umo: Unified message origin.
        mode: New explicit mode.
    """
    set_mode_for_umo(umo, mode)
    _mode_hydration_attempted.add(umo)
    try:
        await sp.session_put(umo, _MODE_KEY, mode.value)
    except Exception as exc:
        logger.warning("Failed to persist file access mode for %s: %s", umo, exc)


async def clear_mode_persisted_for_umo(umo: str) -> None:
    """Drop the in-memory and persisted explicit mode for one umo.

    Args:
        umo: Unified message origin.
    """
    clear_mode_for_umo(umo)
    _mode_hydration_attempted.discard(umo)
    try:
        await sp.session_remove(umo, _MODE_KEY)
    except Exception as exc:
        logger.warning(
            "Failed to clear persisted file access mode for %s: %s", umo, exc
        )


def restore_writable_for_umo(umo: str, *, default: FileAccessMode) -> FileAccessMode:
    """Leave readonly mode, restoring the last writable mode (never readonly)."""
    mode = _last_writable.get(umo, default)
    if mode is FileAccessMode.READONLY:
        mode = (
            default if default is not FileAccessMode.READONLY else FileAccessMode.FULL
        )
    set_mode_for_umo(umo, mode)
    return mode


def clear_mode_for_umo(umo: str) -> None:
    """Drop the explicit override (falls back to the config default)."""
    if umo in _mode_overrides:
        invalidate_file_approvals(umo)
    _mode_overrides.pop(umo, None)
    _last_writable.pop(umo, None)


def count_readonly_overrides() -> int:
    """Count umos whose explicit override is readonly."""
    return sum(1 for m in _mode_overrides.values() if m is FileAccessMode.READONLY)


def reset() -> None:
    """Clear all state (test fixture / shutdown)."""
    _mode_overrides.clear()
    _mode_hydration_attempted.clear()
    _last_writable.clear()
    _dynamic_roots.clear()
    _custom_roots_cache.clear()


def set_dynamic_roots(umo: str, roots: Sequence[Path | str] | None) -> None:
    """Register per-umo extra writable roots (e.g. the active git worktree).

    Args:
        umo: Unified message origin.
        roots: Absolute roots to allow, or None/empty to clear.
    """
    updated = tuple(Path(r).expanduser().resolve(strict=False) for r in roots or ())
    if updated != get_dynamic_roots(umo):
        invalidate_file_approvals(umo)
    if updated:
        _dynamic_roots[umo] = updated
    else:
        _dynamic_roots.pop(umo, None)


def get_dynamic_roots(umo: str) -> tuple[Path, ...]:
    return _dynamic_roots.get(umo, ())


def _normalize_roots(roots: Sequence[Path | str] | None) -> tuple[Path, ...]:
    """Trim, resolve, and case-insensitively dedupe a root list."""
    normalized: list[Path] = []
    seen: set[str] = set()
    for item in roots or []:
        text = str(item).strip()
        if not text:
            continue
        path = Path(text).expanduser().resolve(strict=False)
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        normalized.append(path)
    return tuple(normalized)


def cached_custom_roots(umo: str) -> tuple[Path, ...]:
    """Return already hydrated roots without yielding during process launch."""
    return _custom_roots_cache.get(umo, ())


async def get_custom_roots(umo: str) -> tuple[Path, ...]:
    """Per-umo user-defined whitelist roots (persisted in SharedPreferences).

    Args:
        umo: Unified message origin.

    Returns:
        Normalized custom roots; empty when none were configured. The
        first read per umo hydrates the in-memory cache from storage.
    """
    cached = _custom_roots_cache.get(umo)
    if cached is None:
        try:
            raw = await sp.session_get(umo, _CUSTOM_ROOTS_KEY, [])
        except Exception:
            # Storage unavailable: fail closed with no custom roots rather
            # than breaking every workspace-mode tool call.
            raw = []
        cached = _normalize_roots(raw if isinstance(raw, list) else [])
        cached = _custom_roots_cache.setdefault(umo, cached)
    return cached


async def set_custom_roots(
    umo: str, roots: Sequence[Path | str] | None
) -> tuple[Path, ...]:
    """Replace the umo's custom roots and persist them.

    Args:
        umo: Unified message origin.
        roots: Raw root strings/paths; empty entries are dropped and the
            list is deduplicated case-insensitively.

    Returns:
        The normalized custom roots now in effect.
    """
    normalized = _normalize_roots(roots)
    if normalized != cached_custom_roots(umo):
        invalidate_file_approvals(umo)
    if set(cached_custom_roots(umo)).difference(normalized):
        for launch in _host_launches:
            if (
                launch.owner == umo
                and get_mode_for_umo(umo, default=launch.baseline)
                is FileAccessMode.WORKSPACE
            ):
                launch.revoked = True
    _custom_roots_cache[umo] = normalized
    await sp.session_put(umo, _CUSTOM_ROOTS_KEY, [str(p) for p in normalized])
    return normalized


def configured_extra_roots(cfg: dict) -> tuple[Path, ...]:
    """Read provider_settings.file_access_extra_roots from a config dict."""
    raw = (cfg or {}).get("provider_settings", {}).get("file_access_extra_roots") or []
    roots: list[Path] = []
    for item in raw:
        text = str(item).strip()
        if text:
            roots.append(Path(text).expanduser().resolve(strict=False))
    return tuple(roots)


def permission_origin(context: ToolContext) -> str:
    """Resolve the authority for this tool without changing its reply origin.

    Args:
        context: Agent context including the verified parent for a side chat.

    Returns:
        Parent origin for side chats, otherwise the current origin.
    """
    selected = getattr(context.context, "run_workspace", None) or getattr(
        context.context.event, "run_workspace", None
    )
    if isinstance(selected, RunWorkspace) and selected.permission_umo:
        return selected.permission_umo
    return context.context.event.unified_msg_origin


def _config_for(context: ToolContext) -> dict:
    cfg = context.context.context.get_config(umo=permission_origin(context))
    return cfg if isinstance(cfg, dict) else {}


def get_mode(context: ToolContext) -> FileAccessMode:
    """Resolve the effective mode for a tool-call context."""
    override = _mode_overrides.get(permission_origin(context))
    if override is not None:
        return override
    return resolve_default(_config_for(context))


async def extra_write_roots(context: ToolContext) -> tuple[Path, ...]:
    """Configured + plugin dynamic + per-umo custom roots for this context."""
    umo = permission_origin(context)
    selected = getattr(context.context, "run_workspace", None) or getattr(
        context.context.event, "run_workspace", None
    )
    project = (
        (selected.project_root,)
        if isinstance(selected, RunWorkspace) and selected.project_root != selected.cwd
        else ()
    )
    if isinstance(selected, RunWorkspace) and isinstance(
        getattr(context.context, "subagent_workdir", None), Path
    ):
        # The child cwd replaces the tool default, not the parent worktree grant.
        project += (selected.cwd,)
    return (
        project
        + configured_extra_roots(_config_for(context))
        + get_dynamic_roots(umo)
        + await get_custom_roots(umo)
    )


async def write_roots(
    context: ToolContext,
    *,
    current_workspace_root: Path | None = None,
) -> tuple[Path, ...]:
    """All roots writable in workspace mode for this context."""
    # Lazy import: computer_tools.__init__ pulls in fs.py, which imports this
    # module — a top-level import would be circular.
    from .computer_tools.util import workspace_root_for_context

    root = current_workspace_root or await workspace_root_for_context(context)
    return compose_workspace_roots(root, extra=await extra_write_roots(context))


def compose_workspace_roots(
    workspace: Path | str | None,
    *,
    extra: Sequence[Path | str] = (),
) -> tuple[Path, ...]:
    """Compose the workspace-mode writable roots from every source.

    Single source of truth for the three consumers that must agree: the
    tool-layer whitelist (:func:`write_roots`), the OS sandbox grants
    (:func:`sandbox_spec_for_context`), and the LLM-facing guidance. Roots that
    do not exist are dropped, so the advertised whitelist never promises a
    directory the sandbox cannot grant. The session workspace is kept
    unconditionally because the caller validates it.

    Args:
        workspace: Session workspace root, or None when unknown.
        extra: Configured, plugin-dynamic, and per-umo custom roots.

    Returns:
        Absolute roots in display order, deduplicated case-insensitively.
    """
    candidates: list[Path | str] = []
    if workspace is not None:
        candidates.append(workspace)
    candidates.extend((get_astrbot_system_tmp_path(), get_astrbot_temp_path()))
    candidates.extend(extra)

    kept: list[Path | str] = []
    for index, item in enumerate(candidates):
        path = Path(item).expanduser()
        # WHY: the native runner refuses to start when a --writable root is
        # missing, so only existing directories may reach the whitelist.
        if (index == 0 and workspace is not None) or path.is_dir():
            kept.append(path)
    return _normalize_roots(kept)


def _is_within(path: Path, roots: tuple[Path, ...]) -> bool:
    """Case-insensitive (Windows) containment check after normalization."""
    candidate = Path(os.path.normcase(str(path)))
    for root in roots:
        normalized = Path(os.path.normcase(str(root)))
        if candidate == normalized or candidate.is_relative_to(normalized):
            return True
    return False


async def sandbox_spec_for_context(
    context: ToolContext,
    *,
    current_workspace_root: Path | None = None,
) -> SandboxSpec | None:
    """Build the process-sandbox policy for a local shell or Python call.

    Windows-only for now: other platforms keep their existing host execution.
    FULL mode stays unsandboxed for backward compatibility, so this returns
    None for FULL and for non-Windows hosts. WORKSPACE grants write access to
    the session workspace plus the configured/plugin/custom extra roots;
    READONLY grants no writable root (the backend still allows a private temp
    directory owned by that single execution).

    Args:
        context: Tool-call context used to resolve the mode and roots.
        current_workspace_root: Pre-resolved workspace root, if known.

    Returns:
        The sandbox policy, or None when the call should keep host execution.
    """
    await load_mode_for_umo(permission_origin(context))
    if sys.platform != "win32":
        return None
    mode = get_mode(context)
    if mode is FileAccessMode.FULL:
        return None

    from astrbot.core.computer.process_sandbox.base import SandboxSpec

    from .computer_tools.util import workspace_root_for_context

    workspace = Path(
        current_workspace_root or await workspace_root_for_context(context)
    ).resolve(strict=False)
    writable_roots: tuple[Path, ...] = ()
    if mode is FileAccessMode.WORKSPACE:
        # WHY: derive from the same composition as write_roots() so the OS
        # grants exactly match the whitelist advertised to the model.
        writable_roots = tuple(
            root
            for root in compose_workspace_roots(
                workspace, extra=await extra_write_roots(context)
            )
            if root != workspace
        )
    return SandboxSpec(
        workspace=workspace,
        workspace_writable=mode is FileAccessMode.WORKSPACE,
        filesystem_scope="host",
        writable_roots=writable_roots,
        readable_roots=(),
        allow_network=False,
    )


async def assert_writable(
    path: str,
    context: ToolContext,
    *,
    current_workspace_root: Path | None = None,
) -> None:
    """Raise PermissionError when `path` may not be written under the mode.

    Args:
        path: Target path (absolute, or relative to the workspace root).
        context: Tool-call context used to resolve mode and roots.
        current_workspace_root: Pre-resolved workspace root, if known.

    Raises:
        PermissionError: In readonly mode, or in workspace mode when the
            path is outside all writable roots.
    """
    await load_mode_for_umo(permission_origin(context))
    mode = get_mode(context)
    if mode is FileAccessMode.FULL:
        return
    resolved = Path(path).expanduser().resolve(strict=False)
    if mode is FileAccessMode.READONLY:
        raise PermissionError(
            "Write access is disabled: this conversation is in readonly "
            f"(plan) file access mode. Blocked path: {resolved}."
        )
    if not resolved.is_absolute() or not Path(path).is_absolute():
        from .computer_tools.util import workspace_root_for_context

        root = current_workspace_root or await workspace_root_for_context(context)
        resolved = (root / resolved).resolve(strict=False)
    roots = await write_roots(context, current_workspace_root=current_workspace_root)
    if not _is_within(resolved, roots):
        allowed = ", ".join(sorted(str(r) for r in roots))
        raise PermissionError(
            "Write access is restricted to the workspace whitelist. "
            f"Allowed directories: {allowed}. Blocked path: {resolved}."
        )
