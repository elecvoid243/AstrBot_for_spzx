"""Filesystem tool audit.

Tool exposure from the main agent:
- Local runtime exposes `astrbot_read_file_tool`, `astrbot_file_write_tool`,
  `astrbot_file_edit_tool`, `astrbot_grep_tool`, and `astrbot_file_remove`.
- Sandbox runtime exposes `astrbot_upload_file`, `astrbot_download_file`,
  `astrbot_read_file_tool`, `astrbot_file_write_tool`,
  `astrbot_file_edit_tool`, and `astrbot_grep_tool`.

Behavior when `provider_settings.computer_use_require_admin=True`:
- Admin + local: read/write/edit/grep are not path-restricted by this module;
  access depends on the local runtime implementation and host OS permissions.
  Upload and download tools are defined here, but `LocalBooter` does not
  implement them and the main agent does not expose them in local mode.
- Member + local: read/grep are restricted to `data/skills`,
  plugin-provided `data/plugins/*/skills`,
  built-in plugin `astrbot/builtin_stars/*/skills`,
  the current session or project workspace, and `/tmp/.astrbot`; write/edit are
  restricted to the current workspace and temporary directories. Globally
  installed and plugin-provided Skills are read-only. Upload/download are denied
  by `check_admin_permission` if invoked.
- Admin + sandbox: read/write/edit/grep are not path-restricted by this
  module;
  sandbox filesystem boundaries are enforced by the sandbox runtime. Upload and
  download are allowed.
- Member + sandbox: read/write/edit/grep are also not path-restricted by this
  module. Upload/download are denied by `check_admin_permission` if invoked.

When `computer_use_require_admin=False`, member behavior in this module matches
admin behavior.

File access mode (provider_settings.file_access_default_mode + per-session
override via the dashboard) defaults to no writes in readonly mode and
limits workspace writes to the workspace, temp dirs and configured or dynamic
roots. Eligible local ChatUI calls may request access to a specific operation.
Reads are never restricted by the mode.

Local path resolution rule:
- In local runtime, relative paths are resolved under the primary workspace.
- In sandbox runtime, relative paths are passed through unchanged.
"""

import ast
import asyncio
import base64
import difflib
import json
import locale
import os
import stat
import sys
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path

from mcp.types import TextContent

from astrbot.api import FunctionTool, logger
from astrbot.api.event import MessageChain
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.agent_team_execution import current_team_execution
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.computer.computer_client import get_booter
from astrbot.core.computer.file_read_utils import (
    EmptyRead,
    FileReadError,
    read_file_tool_result,
)
from astrbot.core.directory_instructions import collect_directory_instructions
from astrbot.core.message.components import File, Image
from astrbot.core.ptc.result import current_subcall
from astrbot.core.tools import fs_access
from astrbot.core.utils.astrbot_path import (
    get_astrbot_builtin_plugin_path,
    get_astrbot_plugin_path,
    get_astrbot_skills_path,
    get_astrbot_system_tmp_path,
    get_astrbot_temp_path,
)

from .. import file_approval
from ..registry import builtin_tool
from . import util as computer_util
from .edit_engine import (
    EditResult,
    _read_file_bytes,
    _write_file_bytes,
    bytes_edit_file,
    get_file_lock,
)
from .edit_history import get_history_manager
from .util import (
    check_admin_permission,
    is_local_runtime,
    normalize_umo_for_workspace,
    workspace_root_for_context,
)

_COMPUTER_RUNTIME_TOOL_CONFIG = {
    "provider_settings.computer_use_runtime": ("local", "sandbox"),
}
_SANDBOX_RUNTIME_TOOL_CONFIG = {
    "provider_settings.computer_use_runtime": "sandbox",
}
_IMAGE_FILE_SUFFIXES = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".webp"}


def _remote_basename(path: str) -> str:
    # Sandbox paths may come from POSIX or Windows runtimes; normalize separators
    # without interpreting the path against the host filesystem.
    return path.replace("\\", "/").rstrip("/").split("/")[-1]


def _restricted_env_path_labels(
    umo: str,
    *,
    include_global_skills: bool,
    current_workspace_root: Path | None = None,
) -> list[str]:
    """Labels for the allowed directories in a local(not sandbox) and restricted(not admin) environment"""
    labels = []
    if include_global_skills:
        labels.extend(
            [
                "data/skills",
                "data/plugins/*/skills",
                "astrbot/builtin_stars/*/skills",
            ]
        )
    labels.extend(
        [
            str(current_workspace_root or _workspace_root(umo)),
            get_astrbot_system_tmp_path(),
            get_astrbot_temp_path(),
        ]
    )
    return labels


def get_astrbot_workspaces_path() -> str:
    """Compatibility wrapper for tests and older module-level monkeypatches."""
    return computer_util.get_astrbot_workspaces_path()


def _workspace_root(umo: str) -> Path:
    """Workspace root that follows both util-level and fs-level getter monkeypatches."""
    normalized_umo = normalize_umo_for_workspace(umo)
    return (Path(get_astrbot_workspaces_path()) / normalized_umo).resolve(strict=False)


def _plugin_skill_roots() -> tuple[Path, ...]:
    roots: list[Path] = []
    for plugins_root in (
        Path(get_astrbot_plugin_path()),
        Path(get_astrbot_builtin_plugin_path()),
    ):
        if not plugins_root.is_dir():
            continue
        roots.extend(
            (plugin_dir / "skills").resolve(strict=False)
            for plugin_dir in plugins_root.iterdir()
            if plugin_dir.is_dir() and (plugin_dir / "skills").is_dir()
        )
    return tuple(roots)


def _read_allowed_roots(
    umo: str,
    current_workspace_root: Path | None = None,
) -> tuple[Path, ...]:
    """Non-admin users can only read files within these directories (and their subdirectories)"""
    return (
        Path(get_astrbot_skills_path()).resolve(strict=False),
        *_plugin_skill_roots(),
        current_workspace_root or _workspace_root(umo),
        Path(get_astrbot_system_tmp_path()).resolve(strict=False),
        Path(get_astrbot_temp_path()).resolve(strict=False),
    )


def _write_allowed_roots(
    umo: str,
    current_workspace_root: Path | None = None,
    extra_roots: tuple[Path, ...] = (),
) -> tuple[Path, ...]:
    """Non-admin users can modify only workspace and temporary files."""
    return (
        current_workspace_root or _workspace_root(umo),
        Path(get_astrbot_system_tmp_path()).resolve(strict=False),
        Path(get_astrbot_temp_path()).resolve(strict=False),
        *extra_roots,
    )


def _is_restricted_env(context: ContextWrapper[AstrAgentContext]) -> bool:
    """Check local path restrictions against current invocation authority.

    Args:
        context: Tool-call context with the original sender identity.

    Returns:
        Whether local filesystem access must stay within allowed roots.
    """
    if not is_local_runtime(context):
        return False
    cfg = context.context.context.get_config(umo=fs_access.permission_origin(context))
    provider_settings = cfg.get("provider_settings", {})
    require_admin = provider_settings.get("computer_use_require_admin", True)
    is_admin = context.context.event.role == "admin"
    execution = current_team_execution.get()
    if is_admin and execution is not None and execution.profile_snapshot is not None:
        # A live profile edit can revoke an already assigned event's admin role.
        is_admin = context.context.event.get_sender_id() in cfg.get("admins_id", [])
    return require_admin and not is_admin


_READONLY_WRITE_ERROR = (
    "Error: Write access is disabled — this conversation is in readonly "
    "(plan) file access mode. Ask the user to switch the file access mode "
    "before modifying files."
)


async def _write_guard(
    context: ContextWrapper[AstrAgentContext],
) -> tuple[bool, tuple[Path, ...]]:
    """Return (restricted, extra_write_roots) for a write under the mode.

    Args:
        context: Tool-call context.

    Returns:
        restricted: True when the write must pass the allowed-roots check.
        extra_write_roots: Mode-configured roots to append to the allow list.
    """
    if fs_access.get_mode(context) is fs_access.FileAccessMode.WORKSPACE:
        return True, await fs_access.extra_write_roots(context)
    return _is_restricted_env(context), ()


def _resolve_tool_path(
    path: str,
    *,
    local_env: bool,
    umo: str,
    current_workspace_root: Path | None = None,
) -> str:
    normalized_path = path.strip()
    if not normalized_path:
        return normalized_path
    candidate = Path(normalized_path).expanduser()
    if candidate.is_absolute():
        return str(candidate.resolve(strict=False))
    if local_env:
        return str(
            ((current_workspace_root or _workspace_root(umo)) / candidate).resolve(
                strict=False
            )
        )
    return normalized_path


def _resolve_user_path(
    path: str,
    *,
    local_env: bool,
    umo: str,
    current_workspace_root: Path | None = None,
) -> Path:
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate.resolve(strict=False)
    if local_env:
        return ((current_workspace_root or _workspace_root(umo)) / candidate).resolve(
            strict=False
        )
    return (Path.cwd() / candidate).resolve(strict=False)


def _is_path_within_allowed_roots(
    path: str,
    *,
    umo: str,
    allowed_roots: tuple[Path, ...],
    current_workspace_root: Path | None = None,
) -> bool:
    resolved = _resolve_user_path(
        path,
        local_env=True,
        umo=umo,
        current_workspace_root=current_workspace_root,
    )
    candidate = Path(os.path.normcase(str(resolved)))
    for allowed_root in allowed_roots:
        normalized_root = Path(os.path.normcase(str(allowed_root)))
        if candidate == normalized_root or candidate.is_relative_to(normalized_root):
            return True
    return False


def _reject_multi_link_file(path: str) -> None:
    try:
        path_stat = os.stat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise PermissionError(
            "Access denied: unable to inspect restricted path link count. "
            f"Blocked path: {path}."
        ) from exc

    if stat.S_ISREG(path_stat.st_mode) and path_stat.st_nlink > 1:
        raise PermissionError(
            "Access denied: file has multiple hard links and may alias content "
            "outside allowed directories. "
            f"Link count: {path_stat.st_nlink}. Blocked path: {path}."
        )


def _unresolved_tool_path(
    path: str,
    *,
    local_env: bool,
    umo: str,
    current_workspace_root: Path | None = None,
) -> str:
    """Absolute path for ``path`` that keeps the final component unresolved.

    ``_resolve_tool_path`` follows links, so it cannot tell a link apart from
    its target. Delete-class tools need the path the caller actually named to
    remove a link without touching what it points at.

    Args:
        path: Raw tool argument.
        local_env: Whether relative paths resolve against the session
            workspace instead of being passed through.
        umo: Session id used to derive the default workspace root.
        current_workspace_root: Workspace root override for this call.

    Returns:
        The lexically normalized absolute path (``os.path.abspath`` never
        follows links), or the stripped input for non-local runtimes.
    """
    normalized_path = path.strip()
    if not normalized_path:
        return normalized_path
    candidate = Path(normalized_path).expanduser()
    if candidate.is_absolute():
        return os.path.abspath(candidate)
    if local_env:
        return os.path.abspath(
            (current_workspace_root or _workspace_root(umo)) / candidate
        )
    return normalized_path


def _is_link_path(path: str) -> bool:
    """Report whether the final component of ``path`` is a link.

    Covers POSIX symlinks plus Windows reparse points (symbolic links and
    directory junctions); ``os.path.islink`` alone misses junctions.

    Args:
        path: Path to inspect. The final component is never followed.

    Returns:
        True when the path itself is a link, False when it is missing or a
        regular file / directory.
    """
    try:
        path_stat = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(path_stat.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(path_stat, "st_file_attributes", 0) & reparse_flag)


def _remove_link(path: str) -> None:
    """Remove the link at ``path`` itself, never its target.

    ``send2trash`` resolves links on some platforms (see its ``plat_other``
    ``realpath`` call), so links are unlinked directly instead of recycled.

    Args:
        path: Link path (symlink, Windows symbolic link or junction).

    Raises:
        OSError: The link could not be removed.
    """
    try:
        os.unlink(path)
    except (IsADirectoryError, PermissionError):
        # Windows directory symbolic links and junctions are directories for
        # the OS; rmdir removes the link and still leaves the target alone.
        os.rmdir(path)


def _normalize_rw_path(
    path: str,
    *,
    restricted: bool,
    local_env: bool,
    umo: str,
    write: bool = False,
    current_workspace_root: Path | None = None,
    extra_write_roots: tuple[Path, ...] = (),
) -> str:
    normalized_path = _resolve_tool_path(
        path,
        local_env=local_env,
        umo=umo,
        current_workspace_root=current_workspace_root,
    )
    if not normalized_path:
        raise ValueError("`path` must be a non-empty string.")
    if restricted:
        allowed_roots = (
            _write_allowed_roots(umo, current_workspace_root, tuple(extra_write_roots))
            if write
            else (
                _read_allowed_roots(umo, current_workspace_root)
                + tuple(extra_write_roots)
            )
        )
    if restricted and not _is_path_within_allowed_roots(
        normalized_path,
        umo=umo,
        allowed_roots=allowed_roots,
        current_workspace_root=current_workspace_root,
    ):
        allowed = ", ".join(
            _restricted_env_path_labels(
                umo,
                include_global_skills=not write,
                current_workspace_root=current_workspace_root,
            )
        )
        access = "Write" if write else "Read"
        raise PermissionError(
            f"{access} access is restricted for this user. "
            f"Allowed directories: {allowed}. Blocked path: {normalized_path}."
        )
    if restricted:
        _reject_multi_link_file(normalized_path)
    return normalized_path


async def _preflight_write(
    context, path: str, current_workspace_root: Path | None
) -> tuple[str, bool]:
    """Separate file mode restrictions from non-overridable tool guards.

    Args:
        context: Running tool context.
        path: Original tool argument.
        current_workspace_root: Working directory of the running agent.

    Returns:
        Resolved path and whether a reviewed operation is required.

    Raises:
        PermissionError: The restriction cannot be approved.
    """
    local = is_local_runtime(context)
    mode = fs_access.get_mode(context)
    event = context.context.event
    umo = event.unified_msg_origin
    can_ask = (
        local
        and (not current_subcall.get() or file_approval.approval_handoff.get())
        and file_approval.eligible(event, context.context.context.get_config(umo=umo))
    )
    approval = mode is fs_access.FileAccessMode.READONLY
    if approval and not can_ask:
        raise PermissionError(_READONLY_WRITE_ERROR.removeprefix("Error: "))
    if not local:
        return path.strip(), False
    restricted, roots = await _write_guard(context)
    can_extend = (
        mode is fs_access.FileAccessMode.WORKSPACE
        and can_ask
        and not _is_restricted_env(context)
    )
    target = _normalize_rw_path(
        path,
        restricted=restricted and not can_extend,
        local_env=True,
        umo=umo,
        write=True,
        current_workspace_root=current_workspace_root,
        extra_write_roots=roots,
    )
    if can_extend:
        approval = not _is_path_within_allowed_roots(
            target,
            umo=umo,
            allowed_roots=_write_allowed_roots(
                umo, current_workspace_root, tuple(roots)
            ),
            current_workspace_root=current_workspace_root,
        )
    if can_extend or approval:
        _reject_multi_link_file(target)
    if approval:
        raw = Path(
            _unresolved_tool_path(
                path,
                local_env=True,
                umo=umo,
                current_workspace_root=current_workspace_root,
            )
        )
        if (
            raw.drive.startswith("\\\\")
            or raw.is_reserved()
            or any(":" in part or part.endswith((".", " ")) for part in raw.parts[1:])
            or _is_link_path(str(raw))
            or raw != Path(target)
        ):
            raise PermissionError(f"Unsafe approval target: {raw}")
    return target, approval


def _review_diff(before: bytes, after: bytes, encoding: str = "utf-8") -> str:
    """Describe exact changes without dropping line endings or binary data.

    Args:
        before: Original bytes.
        after: Proposed bytes.
        encoding: Expected text codec.

    Returns:
        Complete unified diff or a hexadecimal comparison.
    """
    try:
        old, new = before.decode(encoding), after.decode(encoding)
        if (
            old.encode(encoding) != before
            or new.encode(encoding) != after
            or "\0" in old + new
        ):
            raise ValueError
    except (ValueError, LookupError):
        return f"- hex {before.hex()}\n+ hex {after.hex()}"
    return "\n".join(
        difflib.unified_diff(
            [json.dumps(line, ensure_ascii=False) for line in old.splitlines(True)],
            [json.dumps(line, ensure_ascii=False) for line in new.splitlines(True)],
            "before",
            "after",
            lineterm="",
        )
    )


async def _approved_write(
    context, tool, path, normalized_path, before, after, encoding, reason, backup_id=""
):
    """Bind a one-file review to its original bytes, identity and exact output.

    Args:
        context: Running tool context.
        tool: Original file tool.
        path: Original path argument.
        normalized_path: Preflight target.
        before: Reviewed bytes or None for an absent target.
        after: Final encoded bytes to write.
        encoding: Encoding for displaying the proposed change.
        reason: Agent-provided explanation.
        backup_id: Source version for rollback.

    Returns:
        Pre-write backup identifier, or an empty string for a new file.

    Raises:
        PermissionError: The request was refused or the file changed.
    """
    target = Path(normalized_path)
    cwd = await workspace_root_for_context(context)
    parent = target.parent.stat()
    original = target.stat() if before is not None else None
    operation = (
        "rollback"
        if backup_id
        else "edit"
        if isinstance(tool, FileEditTool)
        else "overwrite"
        if original
        else "create"
    )
    details = {
        "path": normalized_path,
        "original_path": path,
        "encoding": encoding,
        "reason": reason,
    }
    if operation == "create":
        details["content"] = after.decode(encoding)
    else:
        details["diff"] = _review_diff(before or b"", after, encoding)
    if backup_id:
        details["backup_id"] = backup_id
    reviewed = details.copy()
    history = get_history_manager()

    async def validate():
        """Reject redirection, changed instructions or changed versions."""
        if (
            reviewed != details
            or cwd != await workspace_root_for_context(context)
            or await _preflight_write(context, path, cwd) != (normalized_path, True)
            or not os.path.samestat(parent, target.parent.stat())
            or collect_directory_instructions(
                context, cwd, [target], before_write=True
            )[0]
            or backup_id
            and history.read_backup(normalized_path, backup_id)[1] != after
        ):
            return False
        if original is None:
            return not os.path.lexists(target)
        return (
            os.path.samestat(original, target.stat()) and target.read_bytes() == before
        )

    async with file_approval.registry.request(
        context, tool, operation=operation, details=details, validate=validate
    ):
        if original is None:
            with target.open("xb") as stream:
                stream.write(after)
            return ""
        # Verify the open handle before modifying it. Never truncate on open.
        with target.open("r+b") as stream:
            actual = os.fstat(stream.fileno())
            if (
                not os.path.samestat(original, actual)
                or actual.st_nlink != 1
                or stream.read() != before
            ):
                raise PermissionError("Approved target changed")
            snapshot = history.save_backup(
                normalized_path,
                before,
                runtime="local",
                diff_preview="[pre-rollback snapshot]" if backup_id else "",
            )
            stream.seek(0)
            stream.write(after)
            stream.truncate()
        return snapshot.id


def _decode_escaped_text(value: str) -> str:
    """Decode common escaped control sequences used in tool arguments."""
    return (
        value.replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\\r", "\r")
        .replace("\\t", "\t")
    )


@builtin_tool(config=_COMPUTER_RUNTIME_TOOL_CONFIG)
@dataclass
class FileReadTool(FunctionTool):
    name: str = "astrbot_file_read_tool"
    description: str = "read file content. Supports text, image, and PDF (text extraction), docx and epub files."
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path of the file to read. Relative paths resolve under the session workspace (local) or the sandbox working directory (sandbox).",
                },
                "offset": {
                    "type": "integer",
                    "description": "Optional line offset to start reading from. 0-based index.",
                    "minimum": 0,
                },
                "limit": {
                    "type": "integer",
                    "description": "Optional maximum number of lines to read.",
                    "minimum": 1,
                },
            },
            "required": ["path"],
        }
    )

    def _validate_read_window(
        self,
        offset: int | None,
        limit: int | None,
    ) -> tuple[int | None, int | None]:
        if offset is not None and offset < 0:
            raise ValueError("`offset` must be greater than or equal to 0.")
        if limit is not None and limit < 1:
            raise ValueError("`limit` must be greater than or equal to 1.")
        return offset, limit

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        path: str,
        offset: int | None = None,
        limit: int | None = None,
    ) -> ToolExecResult:
        subcall = current_subcall.get()
        local_env = is_local_runtime(context)
        restricted = _is_restricted_env(context)
        # In workspace mode, restricted reads also cover the extra + dynamic
        # + custom roots so a writable root is always readable (worktree
        # round-trip).
        extra_read_roots: tuple[Path, ...] = ()
        if (
            restricted
            and fs_access.get_mode(context) is fs_access.FileAccessMode.WORKSPACE
        ):
            extra_read_roots = await fs_access.extra_write_roots(context)
        try:
            current_workspace_root = (
                await workspace_root_for_context(context) if local_env else None
            )
            normalized_path = (
                _normalize_rw_path(
                    path,
                    restricted=restricted,
                    local_env=local_env,
                    umo=context.context.event.unified_msg_origin,
                    current_workspace_root=current_workspace_root,
                    extra_write_roots=extra_read_roots,
                )
                if local_env
                else path.strip()
            )
            if not normalized_path:
                raise ValueError("`path` must be a non-empty string.")
            if local_env and os.path.isdir(normalized_path):
                if subcall:
                    subcall.error = "IS_DIRECTORY"
                return (
                    f"Error: '{normalized_path}' is a directory, not a file. "
                    "Use a file path instead, or use 'astrbot_execute_shell' to list directory contents."
                )
            offset, limit = self._validate_read_window(offset, limit)
            sb = await get_booter(
                context.context.context,
                context.context.event.unified_msg_origin,
            )
            result = await read_file_tool_result(
                sb,
                local_mode=local_env,
                path=normalized_path,
                offset=offset,
                limit=limit,
                workspace_dir=(
                    str(
                        current_workspace_root
                        or _workspace_root(context.context.event.unified_msg_origin)
                    )
                    if local_env
                    else None
                ),
            )
            if subcall:
                if isinstance(result, FileReadError):
                    subcall.error = "READ_FAILED"
                elif isinstance(result, str):
                    subcall.value = {
                        "content": "" if isinstance(result, EmptyRead) else result
                    }
                else:
                    subcall.value = {"content": ""}
            if current_workspace_root is not None:
                _, instructions = collect_directory_instructions(
                    context, current_workspace_root, [Path(normalized_path)]
                )
                if instructions:
                    if subcall:
                        subcall.notices.append(instructions)
                    if isinstance(result, str):
                        return instructions + result
                    result.content.append(TextContent(type="text", text=instructions))
            return result
        except PermissionError as exc:
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return f"Error: {exc}"
        except Exception as exc:
            if subcall:
                subcall.error = (
                    "FILE_NOT_FOUND"
                    if isinstance(exc, FileNotFoundError)
                    else "INVALID_ARGUMENT"
                    if isinstance(exc, ValueError)
                    else "READ_FAILED"
                )
            logger.error(f"Error reading file: {exc}")
            return f"Error reading file: {exc}"


@builtin_tool(config=_COMPUTER_RUNTIME_TOOL_CONFIG)
@dataclass
class FileWriteTool(FunctionTool):
    name: str = "astrbot_file_write_tool"
    description: str = (
        "Write text content to a file with a configurable encoding (default UTF-8)."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path of the file to write. Relative paths resolve under the session workspace (local) or the sandbox working directory (sandbox).",
                },
                "reason": {
                    "type": "string",
                    "description": "Why this write is needed, shown for access approval.",
                },
                "content": {
                    "type": "string",
                    "description": "The content to write to the file",
                },
                "encoding": {
                    "type": "string",
                    "description": (
                        "Text encoding used to write the file. Supported values: "
                        "`utf-8` (default), `utf-8 bom` / `utf-8-sig` (UTF-8 with "
                        "BOM), `ansi` (the system ANSI code page, e.g. GBK/cp936 "
                        "on Chinese Windows), or any Python codec name such as "
                        "`gbk`, `big5`, `shift_jis`, `utf-16`."
                    ),
                },
            },
            "required": ["path", "content"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        path: str,
        content: str,
        encoding: str = "utf-8",
        reason: str = "",
    ) -> ToolExecResult:
        subcall = current_subcall.get()
        local_env = is_local_runtime(context)
        try:
            current_workspace_root = (
                await workspace_root_for_context(context) if local_env else None
            )
            normalized_path, approval = await _preflight_write(
                context, path, current_workspace_root
            )
            if not normalized_path:
                raise ValueError("`path` must be a non-empty string.")
            pause, notice = collect_directory_instructions(
                context,
                current_workspace_root,
                [Path(normalized_path)],
                before_write=True,
            )
            if pause:
                return notice
            # Backup-before-write for existing local files so overwrite
            # writes get a net-diff baseline and undo, mirroring the edit
            # tool. New files get no backup; they are recorded as "created".
            backup_id = ""
            existed_before = False
            if local_env:
                existed_before = Path(normalized_path).exists()
                if existed_before and not approval:
                    try:
                        pre_bytes = await asyncio.to_thread(
                            _read_file_bytes, normalized_path
                        )
                        entry = await asyncio.to_thread(
                            get_history_manager().save_backup,
                            normalized_path,
                            pre_bytes,
                            runtime="local",
                        )
                        backup_id = entry.id
                    except Exception as exc:
                        logger.warning(
                            f"Failed to save pre-write backup for "
                            f"{normalized_path}: {exc}"
                        )
            # Accept friendly aliases before handing the name to open().
            encoding_name = (encoding or "utf-8").strip().lower()
            if encoding_name in ("utf-8", "utf8"):
                encoding_name = "utf-8"
            elif encoding_name.replace("-", " ").replace("_", " ") in (
                "utf 8 bom",
                "utf 8 sig",
                "utf8 bom",
                "utf8 sig",
            ):
                encoding_name = "utf-8-sig"
            elif encoding_name == "ansi":
                if sys.platform == "win32":
                    # The ANSI code page (e.g. cp936 on zh-CN Windows), which
                    # locale.getpreferredencoding() cannot report reliably once
                    # Python UTF-8 mode is enabled.
                    import ctypes

                    encoding_name = f"cp{ctypes.windll.kernel32.GetACP()}"
                else:
                    encoding_name = locale.getpreferredencoding(False) or "utf-8"
            if approval:
                backup_id = await _approved_write(
                    context,
                    self,
                    path,
                    normalized_path,
                    Path(normalized_path).read_bytes() if existed_before else None,
                    content.encode(encoding_name),
                    encoding_name,
                    reason,
                )
                result = {"success": True}
            else:
                sb = await get_booter(
                    context.context.context,
                    context.context.event.unified_msg_origin,
                )
                result = await sb.fs.write_file(
                    path=normalized_path,
                    content=content,
                    mode="w",
                    encoding=encoding_name,
                )
            if not result.get("success", False):
                if subcall:
                    subcall.error = "WRITE_FAILED"
                error_detail = str(result.get("error", "") or "").strip()
                return (
                    "Error writing file: "
                    f"{error_detail or 'unknown filesystem write error'}"
                )
            kind = "created" if local_env and not existed_before else "write"
            if subcall:
                subcall.value = {
                    "path": normalized_path,
                    "kind": kind,
                    "encoding": encoding_name,
                    "backup_id": backup_id or None,
                }
            _record_changed_file(
                context,
                normalized_path,
                kind,
                "local" if local_env else "sandbox",
                backup_id,
            )
            return (
                notice
                + f"File written successfully: {normalized_path} (encoding: {encoding_name})"
            )
        except PermissionError as exc:
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return f"Error: {exc}"
        except Exception as exc:
            if subcall:
                subcall.error = (
                    "FILE_NOT_FOUND"
                    if isinstance(exc, FileNotFoundError)
                    else "INVALID_ARGUMENT"
                    if isinstance(exc, ValueError)
                    else "WRITE_FAILED"
                )
            logger.error(f"Error writing file: {exc}")
            return f"Error writing file: {exc}"


async def _sandbox_read_bytes(sb, path: str) -> bytes:
    """Read a file in binary mode inside the sandbox via sb.python.exec.

    Returns the raw bytes so that original line endings (CRLF/LF) are preserved.
    Raises IOError on read failure.
    """
    code = (
        "import base64 as _b64, sys\n"
        f"path = {path!r}\n"
        "try:\n"
        "    with open(path, 'rb') as _f:\n"
        "        _data = _f.read()\n"
        "    print(_b64.b64encode(_data).decode(), end='')\n"
        "except Exception as _e:\n"
        "    print('ERROR:' + str(_e), end='', file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    result = await sb.python.exec(code, timeout=30)
    if not result.get("success", False):
        error = str(result.get("error", "") or "").strip()
        if not error:
            output = result.get("output", "")
            if isinstance(output, dict):
                error = str(output.get("error", "") or "").strip()
        raise OSError(
            f"Failed to read file in sandbox: {error or 'unknown read error'}"
        )
    # Shipyard returns rich output under data, while Neo also exposes stdout.
    data = result.get("data")
    output = data.get("output") if isinstance(data, dict) else None
    if output is None:
        output = result.get("output")
    if isinstance(output, dict):
        output = output.get("text")
    if output is None:
        raise OSError("Failed to read file in sandbox: missing output")
    b64_text = str(output).strip()
    return base64.b64decode(b64_text)


async def _sandbox_write_bytes(
    sb, path: str, data: bytes, *, create_parents: bool = False
) -> None:
    """Write raw bytes to a file inside the sandbox via sb.python.exec.

    Args:
        sb: Sandbox booter.
        path: Remote file path.
        data: Raw bytes to write.
        create_parents: Create missing parent directories before writing.

    Raises:
        OSError: On write failure.
    """
    b64_data = base64.b64encode(data).decode()
    mkdir_block = ""
    if create_parents:
        mkdir_block = (
            "    import os\n"
            "    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)\n"
        )
    code = (
        "import base64 as _b64, sys\n"
        f"path = {path!r}\n"
        f"b64 = {b64_data!r}\n"
        "try:\n"
        f"{mkdir_block}"
        "    _raw = _b64.b64decode(b64)\n"
        "    with open(path, 'wb') as _f:\n"
        "        _f.write(_raw)\n"
        "    print('ok', end='')\n"
        "except Exception as _e:\n"
        "    print('ERROR:' + str(_e), end='', file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    result = await sb.python.exec(code, timeout=30)
    if not result.get("success", False):
        error = str(result.get("error", "") or "").strip()
        if not error:
            output = result.get("output", "")
            if isinstance(output, dict):
                error = str(output.get("error", "") or "").strip()
        raise OSError(
            f"Failed to write file in sandbox: {error or 'unknown write error'}"
        )


def _is_python_file(path: str) -> bool:
    """Return whether a path should receive Python syntax validation.

    Args:
        path: File path being edited.

    Returns:
        True when the path ends with `.py` (case-insensitive).
    """
    return Path(path).suffix.lower() == ".py"


def _validate_python_ast(content: str) -> SyntaxError | None:
    """Validate Python source with `ast.parse`.

    Args:
        content: Python source text to parse.

    Returns:
        The syntax error when parsing fails, otherwise None.
    """
    try:
        ast.parse(content)
    except SyntaxError as exc:
        return exc
    return None


def _record_changed_file(
    context: ContextWrapper[AstrAgentContext],
    path: str,
    kind: str,
    runtime: str,
    backup_id: str,
    recycle_entry: str | None = None,
    removed_sha256: str | None = None,
) -> None:
    """Record one successful file mutation for the turn summary.

    Entries land in ``AstrAgentContext.extra["changed_files"]``; the agent
    runner aggregates them into the end-of-turn ``file_changes`` event.
    Defensive ``getattr`` keeps lightweight test contexts (which lack
    ``extra``) working unchanged.

    Args:
        context: Tool execution context.
        path: Normalized absolute path that was modified.
        kind: One of ``edit`` / ``write`` / ``created`` / ``rollback`` /
            ``remove``.
        runtime: ``local`` or ``sandbox``.
        backup_id: Id of the pre-change backup; empty when none exists.
        recycle_entry: Exact platform trash record for a successful deletion.
        removed_sha256: Digest of the regular file before deletion.
    """
    extra = getattr(context.context, "extra", None)
    if not isinstance(extra, dict):
        return
    extra.setdefault("changed_files", []).append(
        {
            "path": path,
            "kind": kind,
            "runtime": runtime,
            "backup_id": backup_id,
            **(
                {"_recycle_entry": recycle_entry, "_removed_sha256": removed_sha256}
                if recycle_entry
                else {}
            ),
            "ts": time.time(),
        }
    )


def _format_result(
    path: str,
    result: EditResult,
    *,
    replace_all: bool,
) -> str:
    """Build the human-readable / LLM-readable result string with optional diff."""
    if not result.success:
        return f"Error editing file: {result.error}"

    mode_text = "all matches" if replace_all else "first match"

    lines = [
        f"Edited {path}.",
        f"Replaced {result.replacements} occurrence(s) using {mode_text} mode.",
        f"Encoding: {result.encoding} (preserved).",
    ]

    if result.diff:
        diff_preview = result.diff
        if len(diff_preview) > 3000:
            diff_preview = diff_preview[:3000] + "\n... (diff truncated)"
        lines.append("")
        lines.append("Diff:")
        lines.append("```diff")
        lines.append(diff_preview)
        lines.append("```")

    return "\n".join(lines)


@builtin_tool(config=_COMPUTER_RUNTIME_TOOL_CONFIG)
@dataclass
class FileEditTool(FunctionTool):
    """
    Enhanced file editing tool with robust fuzzy matching and edit history rollback.

    Three modes based on which parameters are provided:

    1. **Edit mode** (provide `old` + `new`):
       Replace text using a 9-strategy fuzzy matching chain.

    2. **List history** (provide only `path`, or set `list_history=true`):
       Show all available backup versions without modifying the file.

    3. **Rollback** (provide `backup_id`, without `old`/`new`):
       Restore the file to a specific previous version.

    In local runtime it uses the full robust edit engine (BOM +
    line-ending preservation, file locks); in sandbox runtimes it
    mediates reads and writes through the booter's filesystem
    abstraction while applying the same 9-strategy replacer chain.
    """

    name: str = "astrbot_file_edit_tool"
    description: str = (
        "Edit files with fuzzy matching, view edit history, or rollback to previous versions.\n\n"
        "## Mode 1 — Edit (provide `old` and `new`)\n"
        "Replace text using fuzzy matching that handles whitespace, indentation, and escape sequences. "
        "`old` must be the file's literal text: copy it verbatim from astrbot_file_read_tool output "
        "(that output carries no line numbers); for lines taken from astrbot_grep_tool output, "
        "strip the leading `path:line:` first. "
        "Fails if `old` is not found, or if found multiple times when `replace_all` is false. "
        "Use `replace_all=true` for renaming across the file. "
        "Automatically saves a backup before each edit. The file's encoding is "
        "auto-detected and preserved; pass `encoding` only to override detection.\n\n"
        "## Mode 2 — List history (only `path`, or `list_history=true`)\n"
        "Show all backups with timestamps and IDs for rollback.\n\n"
        "## Mode 3 — Rollback (`path` + `backup_id`, no `old`/`new`)\n"
        "Restore the file to the given backup. `backup_id` is required: pass `path` alone to list history first, then choose an id."
    )

    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Why this change is needed, shown for access approval.",
                },
                "path": {
                    "type": "string",
                    "description": "File path to edit/rollback. Relative paths resolve under the session workspace (local) or the sandbox working directory (sandbox).",
                },
                "old": {
                    "type": "string",
                    "description": "[Edit Mode] Text to replace. Include 3-5 lines of context for unique match.",
                },
                "new": {
                    "type": "string",
                    "description": "[Edit Mode] Replacement text.",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "[Edit Mode] Replace all matches (default: false).",
                },
                "strict_indent": {
                    "type": "boolean",
                    "description": (
                        "[Edit Mode] How to handle indentation differences between "
                        "`new` and the matched block in the file. Default true "
                        "preserves the file's actual indentation and discards any "
                        "relative indent shift in `new`. Set false to trust the "
                        "indentation declared by `old` and let `new` shift the "
                        "whole block's indent level (e.g. dedent) even when `old` "
                        "matched fuzzily. Ignored when `old` matches exactly."
                    ),
                    "default": True,
                },
                "encoding": {
                    "type": "string",
                    "description": (
                        "[Edit Mode] Text encoding. Omit to auto-detect and preserve "
                        "the file's existing encoding (UTF-8 with/without BOM, "
                        "UTF-16/32 with BOM, GBK/GB18030, Big5, Shift-JIS). "
                        "Set explicitly to override detection, e.g. `gbk`."
                    ),
                },
                "backup_id": {
                    "type": "string",
                    "description": "[Rollback Mode] Backup ID to restore.",
                },
                "list_history": {
                    "type": "boolean",
                    "description": "[List Mode] Show backup history.",
                    "default": False,
                },
            },
            "required": ["path"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        path: str,
        old: str | None = None,
        new: str | None = None,
        replace_all: bool = False,
        strict_indent: bool = True,
        backup_id: str | None = None,
        list_history: bool = False,
        encoding: str | None = None,
        reason: str = "",
    ) -> ToolExecResult:
        subcall = current_subcall.get()
        local_env = is_local_runtime(context)
        try:
            current_workspace_root = (
                await workspace_root_for_context(context) if local_env else None
            )
            normalized_path, approval = await _preflight_write(
                context, path, current_workspace_root
            )
            if not normalized_path:
                raise ValueError("`path` must be a non-empty string.")

            # ---- Determine mode ----
            has_old = old is not None and old != ""
            has_new = new is not None
            has_backup_id = backup_id is not None and backup_id != ""

            # Conflict check: edit params + rollback params
            if (has_old or has_new) and (has_backup_id or list_history):
                raise ValueError(
                    "Conflicting parameters: provide `old`+`new` for editing, "
                    "or `backup_id`/`list_history` for rollback. Not both."
                )

            notice = ""
            if has_backup_id or (has_old and has_new):
                pause, notice = collect_directory_instructions(
                    context,
                    current_workspace_root,
                    [Path(normalized_path)],
                    before_write=True,
                )
                if pause:
                    return notice

            # Rollback mode: backup_id provided
            if backup_id is not None and backup_id != "":
                return notice + await self._do_rollback(
                    context,
                    normalized_path,
                    backup_id,
                    local_env,
                    path if approval else None,
                    reason,
                )

            # List mode: list_history=True or only path provided (no edit params)
            if list_history or (not has_old and not has_new):
                return await self._do_list_history(
                    get_history_manager(), normalized_path
                )

            # ---- Edit mode: both old and new must be present ----
            if old is None or old == "" or new is None:
                raise ValueError(
                    "Edit mode requires both `old` and `new`. "
                    "For rollback, provide `backup_id` or set `list_history=true`."
                )

            return notice + await self._do_edit(
                context,
                normalized_path,
                old,
                new,
                replace_all,
                strict_indent,
                local_env,
                get_history_manager(),
                encoding,
                path if approval else None,
                reason,
            )

        except PermissionError as exc:
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return f"Error: {exc}"
        except Exception as exc:
            if subcall:
                subcall.error = (
                    "FILE_NOT_FOUND"
                    if isinstance(exc, FileNotFoundError)
                    else "INVALID_ARGUMENT"
                    if isinstance(exc, ValueError)
                    else "EDIT_FAILED"
                )
            logger.error(f"Error editing file: {exc}")
            return f"Error editing file: {exc}"

    async def _do_list_history(
        self,
        history_mgr,
        normalized_path: str,
    ) -> str:
        backups = await asyncio.to_thread(history_mgr.list_backups, normalized_path)
        if subcall := current_subcall.get():
            subcall.value = {
                "mode": "history",
                "path": normalized_path,
                "backups": [
                    {
                        "id": entry.id,
                        "timestamp": entry.timestamp,
                        "size": entry.size,
                        "diff_preview": entry.diff_preview or "",
                    }
                    for entry in backups
                ],
            }
        if not backups:
            return f"No edit history found for: {normalized_path}"

        lines = [f"Edit history for: {normalized_path}", ""]
        for i, entry in enumerate(backups):
            marker = " ← latest" if i == 0 else ""
            lines.append(
                f"  [{entry.id}]  {entry.timestamp}  ({entry.size} bytes){marker}"
            )
            if entry.diff_preview:
                preview = entry.diff_preview.strip()
                if preview:
                    for pl in preview.split("\n")[:3]:
                        lines.append(f"    {pl}")
        lines.append("")
        lines.append(
            f"Total: {len(backups)} backup(s). "
            "Use backup_id to rollback to a specific version."
        )
        return "\n".join(lines)

    async def _do_rollback(
        self,
        context: ContextWrapper[AstrAgentContext],
        normalized_path: str,
        backup_id: str,
        local_env: bool,
        approval_path: str | None = None,
        reason: str = "",
    ) -> str:
        umo = str(context.context.event.unified_msg_origin)
        history_mgr = get_history_manager()

        entry, backup_bytes = await asyncio.to_thread(
            history_mgr.read_backup, normalized_path, backup_id
        )

        # Set up read/write functions based on runtime
        if local_env:

            async def read_fn():
                return await asyncio.to_thread(_read_file_bytes, normalized_path)

            async def write_fn(data):
                return await asyncio.to_thread(_write_file_bytes, normalized_path, data)
        else:
            sb = await get_booter(context.context.context, umo)

            async def read_fn():
                return await _sandbox_read_bytes(sb, normalized_path)

            async def write_fn(data):
                return await _sandbox_write_bytes(sb, normalized_path, data)

        if approval_path:
            target = Path(normalized_path)
            snapshot_id = await _approved_write(
                context,
                self,
                approval_path,
                normalized_path,
                target.read_bytes() if target.exists() else None,
                backup_bytes,
                "utf-8",
                reason,
                backup_id,
            )
        else:
            lock = get_file_lock(normalized_path)
            async with lock:
                # Save current file state as pre-rollback snapshot (issue #5 fix)
                snapshot_entry = None
                try:
                    current_bytes = await read_fn()
                    snapshot_entry = await asyncio.to_thread(
                        history_mgr.save_backup,
                        normalized_path,
                        current_bytes,
                        runtime="local" if local_env else "sandbox",
                        diff_preview="[pre-rollback snapshot]",
                    )
                except Exception as exc:
                    logger.warning(
                        f"Failed to save pre-rollback snapshot for {normalized_path}: {exc}"
                    )

                # Write the backup content to restore the file
                await write_fn(backup_bytes)

            snapshot_id = snapshot_entry.id if snapshot_entry else ""

        if subcall := current_subcall.get():
            subcall.value = {
                "mode": "rollback",
                "path": normalized_path,
                "backup_id": entry.id,
            }
        _record_changed_file(
            context,
            normalized_path,
            "rollback",
            "local" if local_env else "sandbox",
            snapshot_id,
        )
        return (
            f"Successfully rolled back {normalized_path} to backup "
            f"{entry.id} ({entry.timestamp}, {entry.size} bytes)."
        )

    async def _do_edit(
        self,
        context: ContextWrapper[AstrAgentContext],
        normalized_path: str,
        old: str,
        new: str,
        replace_all: bool,
        strict_indent: bool,
        local_env: bool,
        history_mgr,
        encoding: str | None = None,
        approval_path: str | None = None,
        reason: str = "",
    ) -> str:
        umo = str(context.context.event.unified_msg_origin)

        # Unified read/write strategy for local vs sandbox
        if local_env:

            async def read_fn():
                return await asyncio.to_thread(_read_file_bytes, normalized_path)

            async def write_fn(data):
                return await asyncio.to_thread(_write_file_bytes, normalized_path, data)
        else:
            sb = await get_booter(context.context.context, umo)

            async def read_fn():
                return await _sandbox_read_bytes(sb, normalized_path)

            async def write_fn(data):
                return await _sandbox_write_bytes(sb, normalized_path, data)

        subcall = current_subcall.get()
        lock = nullcontext() if approval_path else get_file_lock(normalized_path)
        async with lock:
            # 1. Read original file content
            try:
                raw_bytes = await read_fn()
            except OSError as exc:
                if subcall:
                    subcall.error = (
                        "FILE_NOT_FOUND"
                        if isinstance(exc, FileNotFoundError)
                        else "PERMISSION_DENIED"
                        if isinstance(exc, PermissionError)
                        else "EDIT_FAILED"
                    )
                return f"Error editing file: {exc}"

            # 2. Validate edit first — no backup if edit would fail
            try:
                write_bytes, result = bytes_edit_file(
                    raw_bytes,
                    old,
                    new,
                    replace_all=replace_all,
                    strict_indent=strict_indent,
                    encoding=encoding,
                )
            except ValueError as exc:
                if subcall:
                    subcall.error = "EDIT_FAILED"
                return f"Error editing file: {exc}"

            # 2.5. Python AST safety net: reject edits that turn a previously
            # valid Python file into an invalid one (e.g. LLM indentation bugs).
            # If the original file is already invalid, the edit is allowed so the
            # tool can still be used to repair broken Python files.
            if _is_python_file(normalized_path):
                old_error = _validate_python_ast(result.old_content)
                new_error = _validate_python_ast(result.new_content)
                if old_error is None and new_error is not None:
                    if subcall:
                        subcall.error = "INVALID_SYNTAX"
                    location = f"line {new_error.lineno}"
                    if new_error.offset is not None:
                        location += f", column {new_error.offset}"
                    diff_section = ""
                    if result.diff:
                        diff_preview = result.diff
                        if len(diff_preview) > 800:
                            diff_preview = diff_preview[:800] + "\n... (diff truncated)"
                        diff_section = (
                            "\n\n"
                            "The diff below is a PREVIEW ONLY. The file was NOT "
                            "modified and remains in its previous state.\n\n"
                            "```diff\n"
                            f"{diff_preview}\n"
                            "```"
                        )
                    return (
                        f"Error editing file: [{normalized_path}]: "
                        "Python syntax validation failed after edit. "
                        "No changes were written. "
                        f"{type(new_error).__name__} at {location}: {new_error.msg}. "
                        "Check the indentation and block structure in `new`."
                        f"{diff_section}"
                    )

            if approval_path:
                snapshot_id = await _approved_write(
                    context,
                    self,
                    approval_path,
                    normalized_path,
                    raw_bytes,
                    write_bytes,
                    result.encoding,
                    reason,
                )
            else:
                # 3. Save backup (only after successful validation, async)
                backup_entry = None
                try:
                    backup_entry = await asyncio.to_thread(
                        history_mgr.save_backup,
                        normalized_path,
                        raw_bytes,
                        runtime="local" if local_env else "sandbox",
                    )
                except Exception as exc:
                    logger.warning(
                        f"Failed to save edit backup for {normalized_path}: {exc}"
                    )

                # 4. Write the edited content
                try:
                    await write_fn(write_bytes)
                except OSError as exc:
                    if subcall:
                        subcall.error = "WRITE_FAILED"
                    return f"Error editing file: {exc}"

                snapshot_id = backup_entry.id if backup_entry else ""

            _record_changed_file(
                context,
                normalized_path,
                "edit",
                "local" if local_env else "sandbox",
                snapshot_id,
            )

        if subcall:
            subcall.value = {
                "mode": "edit",
                "path": normalized_path,
                "replacements": result.replacements,
                "encoding": result.encoding,
                "diff": result.diff,
                "backup_id": snapshot_id or None,
            }
        return _format_result(
            normalized_path,
            result,
            replace_all=replace_all,
        )


@builtin_tool(config=_COMPUTER_RUNTIME_TOOL_CONFIG)
@dataclass
class GrepTool(FunctionTool):
    name: str = "astrbot_grep_tool"
    description: str = (
        "Search file contents with ripgrep (falls back to grep when rg is unavailable); "
        "matches print as `path:line:text`. `pattern` is a REGEX and is case-sensitive. "
        'Hidden files and .gitignore\'d paths are skipped, so a "no matches" result does '
        "not prove the text is absent. Omit `path` to search the session workspace "
        "(local) or the working directory (sandbox)."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "The expression pattern to search for in file contents.",
                },
                "path": {
                    "type": "string",
                    "description": "File or directory to search in (rg PATH). Relative paths resolve under the session workspace (local) or the sandbox working directory (sandbox).",
                },
                "glob": {
                    "type": "string",
                    "description": "Optional glob filter such as `*.py`, `*.{ts,tsx}`.",
                },
                "-A": {
                    "type": "integer",
                    "description": "Number of trailing context lines to include after each match.",
                    "minimum": 0,
                },
                "-B": {
                    "type": "integer",
                    "description": "Number of leading context lines to include before each match.",
                    "minimum": 0,
                },
                "-C": {
                    "type": "integer",
                    "description": "Number of leading and trailing context lines to include around each match.",
                    "minimum": 0,
                },
                "result_limit": {
                    "type": "integer",
                    "description": "Maximum number of result groups returned by the tool. Defaults to 100.",
                    "minimum": 1,
                },
            },
            "required": ["pattern"],
        }
    )

    def _resolve_context_options(
        self,
        after_context: int | None,
        before_context: int | None,
        context: int | None,
    ) -> tuple[int | None, int | None]:
        if context is not None and context < 0:
            raise ValueError("`-C` must be greater than or equal to 0.")
        if after_context is not None and after_context < 0:
            raise ValueError("`-A` must be greater than or equal to 0.")
        if before_context is not None and before_context < 0:
            raise ValueError("`-B` must be greater than or equal to 0.")

        resolved_after = context if after_context is None else after_context
        resolved_before = context if before_context is None else before_context
        return resolved_after, resolved_before

    def _split_output_groups(self, output: str, *, has_context: bool) -> list[str]:
        if not output.strip():
            return []

        if not has_context:
            return [f"{line}\n" for line in output.splitlines() if line.strip()]

        groups: list[str] = []
        current: list[str] = []

        for line in output.splitlines(keepends=True):
            if line.strip() == "--":
                if current:
                    groups.append("".join(current))
                    current = []
                continue
            if not line.strip():
                continue
            current.append(line)

        if current:
            groups.append("".join(current))
        return groups

    def _apply_result_limit(
        self,
        output: str,
        *,
        result_limit: int,
        has_context: bool,
    ) -> str:
        if result_limit < 1:
            raise ValueError("`result_limit` must be greater than or equal to 1.")

        groups = self._split_output_groups(output, has_context=has_context)
        if len(groups) <= result_limit:
            return output if output.strip() else "No matches found."

        limited_output = "".join(groups[:result_limit]).rstrip()
        return f"{limited_output}\n\n[Truncated to first {result_limit} result groups.]"

    def _normalize_search_paths(
        self,
        path: str | None,
        *,
        restricted: bool,
        local_env: bool,
        umo: str,
        current_workspace_root: Path | None = None,
        extra_read_roots: tuple[Path, ...] = (),
    ) -> list[str]:
        normalized = (
            [
                _resolve_tool_path(
                    path,
                    local_env=local_env,
                    umo=umo,
                    current_workspace_root=current_workspace_root,
                )
            ]
            if path
            else []
        )
        if not normalized:
            if local_env:
                return [str(current_workspace_root or _workspace_root(umo))]
            return ["."]

        if restricted:
            disallowed = [
                path
                for path in normalized
                if not _is_path_within_allowed_roots(
                    path,
                    umo=umo,
                    allowed_roots=_read_allowed_roots(umo, current_workspace_root)
                    + tuple(extra_read_roots),
                    current_workspace_root=current_workspace_root,
                )
            ]
            if disallowed:
                allowed = ", ".join(
                    _restricted_env_path_labels(
                        umo,
                        include_global_skills=True,
                        current_workspace_root=current_workspace_root,
                    )
                )
                blocked = ", ".join(disallowed)
                raise PermissionError(
                    "Read access is restricted for this user. "
                    f"Allowed directories: {allowed}. Blocked paths: {blocked}."
                )
            for path in normalized:
                _reject_multi_link_file(path)

        return normalized

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        result_limit: int = 100,
        **kwargs,
    ) -> ToolExecResult:
        subcall = current_subcall.get()
        normalized_pattern = pattern.strip()
        if not normalized_pattern:
            if subcall:
                subcall.error = "INVALID_ARGUMENT"
            return "Error: `pattern` must be a non-empty string."

        local_env = is_local_runtime(context)
        restricted = _is_restricted_env(context)
        # Same workspace-mode read widening as FileReadTool: restricted reads
        # also cover the extra + dynamic + custom roots.
        extra_read_roots: tuple[Path, ...] = ()
        if (
            restricted
            and fs_access.get_mode(context) is fs_access.FileAccessMode.WORKSPACE
        ):
            extra_read_roots = await fs_access.extra_write_roots(context)
        try:
            current_workspace_root = (
                await workspace_root_for_context(context) if local_env else None
            )
            search_paths = (
                self._normalize_search_paths(
                    path,
                    restricted=restricted,
                    local_env=local_env,
                    umo=context.context.event.unified_msg_origin,
                    current_workspace_root=current_workspace_root,
                    extra_read_roots=extra_read_roots,
                )
                if local_env
                else ([path.strip()] if path and path.strip() else ["."])
            )
            after_context, before_context = self._resolve_context_options(
                kwargs.get("-A"),
                kwargs.get("-B"),
                kwargs.get("-C"),
            )
            has_context = (after_context or 0) > 0 or (before_context or 0) > 0
            sb = await get_booter(
                context.context.context,
                context.context.event.unified_msg_origin,
            )
            contents: list[str] = []
            records = []
            for search_path in search_paths:
                result = await sb.fs.search_files(
                    pattern=normalized_pattern,
                    path=search_path,
                    glob=glob,
                    after_context=after_context,
                    before_context=before_context,
                    **({"structured": True} if subcall else {}),
                )
                if not result.get("success", False):
                    if subcall:
                        subcall.error = "SEARCH_FAILED"
                    error_detail = str(result.get("error", "") or "").strip()
                    logger.error("GrepTool search failed: %s", error_detail)
                    return (
                        "Error searching files: "
                        f"{error_detail or 'unknown filesystem search error'}"
                    )
                if subcall:
                    records.extend(result["matches"])
                    continue
                content = str(result.get("content", "") or "")
                if content:
                    contents.append(content)

            if subcall:
                # Context merges adjacent lines into a single result group.
                groups = 0
                previous = None
                for index, row in enumerate(records):
                    if (
                        not has_context
                        or not previous
                        or row["path"] != previous["path"]
                        or row["line"] != previous["line"] + 1
                    ):
                        groups += 1
                    if groups > result_limit:
                        del records[index:]
                        break
                    previous = row
                subcall.value = {"matches": records, "truncated": groups > result_limit}
                return f"{len(records)} search lines"
            return self._apply_result_limit(
                "".join(contents),
                result_limit=result_limit,
                has_context=has_context,
            )
        except PermissionError as exc:
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return f"Error: {exc}"
        except Exception as exc:
            logger.error(f"Error searching files: {exc}")
            return f"Error searching files: {exc}"


# ── recycle-bin removal (astrbot_file_remove) ─────────────────────────────
# Ported from the spcode plugin's ``tools/file_remove.py`` so the main agent
# can delete files/directories safely (recycle bin + confirm) instead of
# shelling out to ``rm``/``del`` or bypassing the guard with Python.

# System directory blacklist (deleting these can break the OS).
# NOTE: /Users is intentionally absent — it is a common developer home dir
# and must remain deletable.
_FORBIDDEN_PREFIXES = [
    # Windows
    "C:/Windows",
    "C:/windows",
    "C:/Program Files",
    "C:/Program Files (x86)",
    "C:/ProgramData",
    "C:/Users/All Users",
    # macOS
    "/System",
    "/Library",
    "/private",
    "/Applications",
    # Linux/Unix
    "/bin",
    "/boot",
    "/dev",
    "/etc",
    "/lib",
    "/proc",
    "/root",
    "/sbin",
    "/sys",
    "/usr",
    "/var",
]


def _is_forbidden_path(p: Path) -> str | None:
    """Return the matched system prefix when ``p`` is protected, else None."""
    raw = str(p).replace("\\", "/")
    for forbidden in _FORBIDDEN_PREFIXES:
        if raw.lower() == forbidden.lower() or raw.lower().startswith(
            forbidden.lower() + "/"
        ):
            return forbidden
    return None


def _is_user_blacklisted(p: Path, custom_blacklist: list[str] | None) -> str | None:
    """Return ``user:<entry>`` when ``p`` hits the user blacklist, else None.

    The ``user:`` prefix distinguishes a config-supplied block from the
    built-in system blacklist in ``evidence.blocked_by``.
    """
    if not custom_blacklist:
        return None
    raw_target = str(p).replace("\\", "/").lower()
    for entry in custom_blacklist:
        if not entry:
            continue
        entry_norm = str(entry).replace("\\", "/").lower().rstrip("/")
        if not entry_norm:
            continue
        if raw_target == entry_norm or raw_target.startswith(entry_norm + "/"):
            return f"user:{entry}"  # keep the raw entry for auditability
    return None


def _human_size(n: int) -> str:
    """Render a byte count as a human-readable size (1500 -> ``1.5KB``)."""
    f = float(n)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if f < 1024:
            return f"{f:.1f}{unit}".replace(".0", "")
        f /= 1024
    return f"{f:.1f}PB"


def _remove_proposal(
    ok: bool,
    proposal: str,
    *,
    error: str = "",
    evidence: dict | None = None,
    options: list | None = None,
) -> dict:
    """Build the shared proposal/next-call response for the remove tool."""
    result: dict = {"ok": ok, "proposal": proposal}
    if error:
        result["error"] = error
    if evidence:
        result["evidence"] = evidence
    if options:
        result["options"] = options
    return result


def _json_result(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False)


def _load_send2trash():
    """Import ``send2trash`` lazily so a missing dep never breaks read/write.

    The dependency is declared in requirements/pyproject, but fs.py also hosts
    non-destructive tools; a broken install must not take them down.
    """
    try:
        import send2trash
    except ImportError as exc:  # pragma: no cover - only when the dep is absent
        raise RuntimeError(
            "send2trash is not installed, so files cannot be moved to the "
            "recycle bin. Install it with `pip install send2trash`."
        ) from exc
    return send2trash


def _remove_path(
    resolved: str, *, confirm: bool, max_items: int, reviewed_target_valid=None
) -> dict:
    """Synchronously delete ``resolved`` (assumed already validated/exists).

    Runs inside a worker thread. Links are unlinked as themselves so their
    target survives; single files go straight to the recycle bin; directories
    need ``confirm`` and are refused with a proposal when they hold more than
    ``max_items`` files.
    """
    from .recycle_restore import (
        get_recycle_entries,
        get_recycle_entry,
        recycle_content_evidence,
    )

    p = Path(resolved)
    if _is_link_path(str(p)):
        if reviewed_target_valid is not None:
            raise PermissionError("Approved target changed to a link")
        # Never recycle a link: send2trash resolves links on some platforms
        # and would move the target into the recycle bin instead.
        try:
            _remove_link(str(p))
        except OSError as exc:
            return {"ok": False, "error": f"无法删除链接: {exc}"}
        return {
            "ok": True,
            "deleted": 1,
            "freed": "0B",
            "link": True,
            "note": "删除的是链接本身，链接目标未被改动。",
        }

    previous_entries = get_recycle_entries(resolved)
    try:
        source_stat = p.lstat()
        source_identity = (source_stat.st_dev, source_stat.st_ino)
        original_sha256 = recycle_content_evidence(p)
    except OSError:
        source_identity = None
        original_sha256 = None

    if p.is_file():
        try:
            size = p.stat().st_size
            if reviewed_target_valid is not None and not reviewed_target_valid():
                return {"ok": False, "error": "Approved deletion target changed"}
            _load_send2trash().send2trash(str(p))
            return {
                "ok": True,
                "deleted": 1,
                "freed": _human_size(size),
                "_recycle_entry": get_recycle_entry(
                    resolved,
                    previous_entries,
                    original_sha256,
                    source_identity=source_identity,
                ),
                "_removed_sha256": original_sha256,
            }
        except FileNotFoundError:
            return {"ok": False, "error": f"路径不存在: {resolved}"}
        except PermissionError:
            return {"ok": False, "error": f"无权限移入回收站: {resolved}"}
        except OSError as exc:
            return {
                "ok": False,
                "error": (
                    f"回收站不可用: {exc}。请确认系统已安装 trash-cli (Linux) "
                    "或回收站服务可用。"
                ),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    if p.is_dir():
        if not confirm:
            return _remove_proposal(
                False,
                f"确认删除目录？目录路径: {resolved}。请设置 confirm=true。",
                error="目录删除需二次确认",
                options=["confirm_delete", "cancel"],
            )

        # Single traversal: count files and total size. Unreadable children
        # (stat/OSError) are skipped so one bad entry cannot abort the batch.
        file_count = 0
        total_size = 0
        try:
            for f in p.rglob("*"):
                try:
                    is_file = f.is_file()
                except OSError:
                    continue
                if not is_file:
                    continue
                file_count += 1
                try:
                    total_size += f.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass

        if file_count > max_items:
            return _remove_proposal(
                False,
                f"目录含 {file_count} 个文件，超过上限 {max_items}。确认删除？",
                error=f"目录含 {file_count} 个文件，超过批量限制 ({max_items})",
                evidence={"file_count": file_count, "directory": str(p)},
                options=["confirm_batch_delete", "cancel"],
            )

        # Single atomic call into the system recycle bin.
        try:
            if reviewed_target_valid is not None and not reviewed_target_valid():
                return {"ok": False, "error": "Approved deletion target changed"}
            _load_send2trash().send2trash(str(p))
            return {
                "ok": True,
                "deleted": file_count,
                "_recycle_entry": get_recycle_entry(
                    resolved,
                    previous_entries,
                    original_sha256,
                    source_identity=source_identity,
                ),
                "_removed_sha256": original_sha256,
                "freed": _human_size(total_size),
            }
        except FileNotFoundError:
            return {"ok": False, "error": f"路径不存在: {resolved}"}
        except PermissionError:
            return {"ok": False, "error": f"无权限移入回收站: {resolved}"}
        except OSError as exc:
            return {
                "ok": False,
                "error": (
                    f"回收站不可用: {exc}。请确认系统已安装 trash-cli (Linux) "
                    "或回收站服务可用。"
                ),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    return {"ok": False, "error": f"不是文件也不是目录: {resolved}"}


@builtin_tool(config={"provider_settings.computer_use_runtime": "local"})
@dataclass
class FileRemoveTool(FunctionTool):
    name: str = "astrbot_file_remove"
    description: str = (
        "Delete an entire file or directory. Prefer this tool for file "
        "deletion — do NOT use shell `rm`/`del` or Python `os.remove`/"
        "`shutil.rmtree` to bypass it. Before deleting, ask the user. "
        "Eligible local calls automatically request one-time file access when needed. Confirmation does not grant access. If only part of a file must go, use the available edit/patch tool "
        "instead. Deleting a DIRECTORY requires parameter "
        "'confirm=true'. If a directory contains more than max_items files, "
        "the call returns a proposal asking for batch confirmation INSTEAD "
        "of deleting — read the proposal/options, then retry with "
        "confirm=true AND a larger max_items (confirm=true alone will keep "
        "looping on the same proposal). Single files are deleted without "
        "confirm. A symbolic link is removed as the link itself and its "
        "target is left untouched. Items are "
        "sent to the system recycle bin (recoverable), not permanently "
        "deleted. Paths inside protected system directories or the "
        "user-configured blacklist are rejected."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "File or directory to remove. Relative paths resolve under the "
                        "session workspace. Must not contain '..' segments and must not "
                        "point inside a protected system directory or the user-configured "
                        "blacklist (see config 'file_remove_blacklist')."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "Why deletion is needed, shown for access approval.",
                },
                "confirm": {
                    "type": "boolean",
                    "description": (
                        "Set to true to confirm a directory deletion. "
                        "Required for directories; ignored for single files."
                    ),
                    "default": False,
                },
                "max_items": {
                    "type": "integer",
                    "description": (
                        "If a directory contains more than this many files, "
                        "return a proposal for batch confirmation instead of "
                        "deleting. To confirm such a directory, retry with "
                        "confirm=true and raise max_items above its file count. "
                        "Defaults to 50."
                    ),
                    "default": 50,
                },
            },
            "required": ["path"],
        }
    )

    def _user_blacklist(self, context: ContextWrapper[AstrAgentContext]) -> list[str]:
        """Read ``provider_settings.file_remove_blacklist`` for this session."""
        cfg = context.context.context.get_config(
            umo=context.context.event.unified_msg_origin
        )
        if not isinstance(cfg, dict):
            return []
        raw = cfg.get("provider_settings", {}).get("file_remove_blacklist") or []
        if not isinstance(raw, list):
            return []
        return [str(item) for item in raw if str(item).strip()]

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        path: str,
        confirm: bool = False,
        max_items: int = 50,
        reason: str = "",
    ) -> ToolExecResult:
        subcall = current_subcall.get()
        # 1. Empty path
        raw = "" if path is None else str(path)
        if not raw.strip():
            if subcall:
                subcall.error = "INVALID_ARGUMENT"
            return _json_result({"ok": False, "error": "路径为空"})

        # 2. Only eligible local calls can request a readonly exception.
        approval = fs_access.get_mode(context) is fs_access.FileAccessMode.READONLY
        event = context.context.event
        if approval and (
            (subcall and not file_approval.approval_handoff.get())
            or not file_approval.eligible(
                event, context.context.context.get_config(umo=event.unified_msg_origin)
            )
        ):
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return _READONLY_WRITE_ERROR

        # 3. Deletion targets the host recycle bin: local runtime only.
        if not is_local_runtime(context):
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return _json_result(
                {"ok": False, "error": "astrbot_file_remove 仅支持 local 运行时"}
            )

        # 4. Path traversal / UNC / extended-length rejection (before touching
        #    the filesystem, so probing never learns anything).
        if ".." in raw.replace("\\", "/").split("/"):
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return _json_result({"ok": False, "error": "路径包含 .. 穿越，已被拒绝"})
        if raw.startswith("\\\\") or raw.startswith("//"):
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return _json_result(
                {"ok": False, "error": "UNC 路径（\\\\server\\share）已被拒绝"}
            )
        if raw.startswith("\\\\?\\") or raw.startswith("//?/"):
            return _json_result(
                {"ok": False, "error": "Windows 扩展长度路径（\\\\?\\...）已被拒绝"}
            )

        umo = context.context.event.unified_msg_origin
        try:
            current_workspace_root = await workspace_root_for_context(context)
            resolved = _resolve_tool_path(
                raw,
                local_env=True,
                umo=umo,
                current_workspace_root=current_workspace_root,
            )
            unresolved = _unresolved_tool_path(
                raw,
                local_env=True,
                umo=umo,
                current_workspace_root=current_workspace_root,
            )
        except Exception as exc:
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return _json_result({"ok": False, "error": f"路径解析失败: {exc}"})

        resolved_path = Path(resolved)
        # A link is removed as itself, so the deletion target is the path the
        # caller named. The guards above and below still run on ``resolved``
        # (the link target), so a link can never bypass the blacklists.
        delete_path = unresolved if _is_link_path(unresolved) else resolved

        # 5. System directory blacklist — before the existence check so a
        #    protected path can never be discovered by trial and error.
        blocked = _is_forbidden_path(resolved_path)
        if blocked:
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return _json_result(
                _remove_proposal(
                    False,
                    "路径位于受保护的系统目录中，删除操作已被拦截。",
                    error=f"禁止操作系统目录: {raw}",
                    evidence={"path": raw, "blocked_by": blocked},
                )
            )

        # 6. User-configured blacklist (same phase as the built-in one).
        user_blocked = _is_user_blacklisted(
            resolved_path, self._user_blacklist(context)
        )
        if user_blocked:
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return _json_result(
                _remove_proposal(
                    False,
                    "路径位于用户自定义黑名单中，删除操作已被拦截。",
                    error=f"禁止删除用户配置保护的路径: {raw}",
                    evidence={"path": raw, "blocked_by": user_blocked},
                )
            )

        # 7. Workspace / restricted-root guard.
        restricted, extra_write_roots = await _write_guard(context)
        allowed_roots: tuple[Path, ...] = ()
        if restricted:
            allowed_roots = _write_allowed_roots(
                umo, current_workspace_root, tuple(extra_write_roots)
            )
            if not _is_path_within_allowed_roots(
                resolved,
                umo=umo,
                allowed_roots=allowed_roots,
                current_workspace_root=current_workspace_root,
            ):
                approval = True
        if approval:
            try:
                if await _preflight_write(context, raw, current_workspace_root) != (
                    resolved,
                    True,
                ):
                    raise PermissionError("Deletion target cannot be approved")
            except PermissionError as exc:
                if subcall:
                    subcall.error = "PERMISSION_DENIED"
                return f"Error: {exc}"

        # 8. Existence (``lexists`` so a dangling link can still be deleted)
        if not os.path.lexists(delete_path):
            if subcall:
                subcall.error = "FILE_NOT_FOUND"
            return _json_result({"ok": False, "error": f"路径不存在: {raw}"})

        target = Path(delete_path)
        if _is_link_path(delete_path):
            target = target.parent.resolve() / target.name
            if restricted and not any(
                target.is_relative_to(root) for root in allowed_roots
            ):
                if subcall:
                    subcall.error = "PERMISSION_DENIED"
                return "Error: Write access is restricted for this link."
        pause, notice = collect_directory_instructions(
            context, current_workspace_root, [target], before_write=True
        )
        if pause:
            return notice

        # 9. Normalize max_items: any non-positive / non-integer value -> 50.
        try:
            max_items_value = int(max_items)
        except (TypeError, ValueError):
            max_items_value = 50
        if max_items_value <= 0:
            max_items_value = 50

        def confirmation(result: dict) -> str:
            """Stop PTC before returning a destructive operation proposal.

            Args:
                result: Directory or batch confirmation proposal.

            Returns:
                Serialized proposal for ordinary tool calls.
            """
            message = _json_result(result)
            if subcall:
                subcall.require_confirmation(
                    f"Deletion not executed: {delete_path}\n{message}"
                )
            return message

        # 10. Keep destructive confirmation independent of file access.
        if approval and target.is_dir() and confirm is not True:
            return confirmation(
                _remove_proposal(
                    False,
                    f"确认删除目录？目录路径: {resolved}。请设置 confirm=true。",
                    error="目录删除需二次确认",
                    options=["confirm_delete", "cancel"],
                )
            )
        review = nullcontext()
        try:
            if approval:
                from .recycle_restore import recycle_content_evidence

                def snapshot():
                    """Bind approval to the exact tree without following links."""
                    blacklist = self._user_blacklist(context)
                    pending = [target]
                    entries = {}
                    count = 0
                    while pending:
                        item = pending.pop()
                        info = item.lstat()
                        if (
                            _is_link_path(str(item))
                            or _is_forbidden_path(item)
                            or _is_user_blacklisted(item, blacklist)
                        ):
                            raise PermissionError(f"Protected deletion target: {item}")
                        digest = None
                        if stat.S_ISDIR(info.st_mode):
                            pending.extend(item.iterdir())
                        else:
                            _reject_multi_link_file(str(item))
                            count += 1
                            digest = recycle_content_evidence(item)
                        entries[str(item)] = (
                            info.st_dev,
                            info.st_ino,
                            info.st_mtime_ns,
                            digest,
                        )
                    return entries, count

                original, count = await asyncio.to_thread(snapshot)
                if count > max_items_value:
                    return confirmation(
                        _remove_proposal(
                            False,
                            f"目录含 {count} 个文件，超过上限 {max_items_value}。确认删除？",
                            error=f"目录含 {count} 个文件，超过批量限制 ({max_items_value})",
                            evidence={"file_count": count, "directory": resolved},
                            options=["confirm_batch_delete", "cancel"],
                        )
                    )

                async def validate():
                    """Repeat live policy, instruction and object checks."""
                    return (
                        current_workspace_root
                        == await workspace_root_for_context(context)
                        and await _preflight_write(context, raw, current_workspace_root)
                        == (resolved, True)
                        and not collect_directory_instructions(
                            context, current_workspace_root, [target], before_write=True
                        )[0]
                        and await asyncio.to_thread(snapshot) == (original, count)
                    )

                review = file_approval.registry.request(
                    context,
                    self,
                    operation="delete",
                    details={
                        "reason": reason,
                        "path": resolved,
                        "original_path": raw,
                        "changes": [
                            {
                                "operation": "delete",
                                "path": resolved,
                                "requires_approval": True,
                                "diff": f"Delete directory recursively ({count} files)"
                                if target.is_dir()
                                else "Delete file",
                            }
                        ],
                        "confirm": confirm is True,
                        "max_items": max_items_value,
                    },
                    validate=validate,
                )
            async with review:
                result = await asyncio.to_thread(
                    _remove_path,
                    delete_path,
                    confirm=confirm is True,
                    max_items=max_items_value,
                    reviewed_target_valid=(lambda: snapshot() == (original, count))
                    if approval
                    else None,
                )
                if approval and not result.get("ok"):
                    raise OSError(result.get("error", "Deletion failed"))
        except OSError as exc:
            if subcall:
                subcall.error = (
                    "PERMISSION_DENIED"
                    if isinstance(exc, PermissionError)
                    else "REMOVE_FAILED"
                )
            return _json_result({"ok": False, "error": str(exc)})
        if result.get("ok"):
            _record_changed_file(
                context,
                delete_path,
                "remove",
                "local",
                "",
                recycle_entry=result.pop("_recycle_entry", None),
                removed_sha256=result.pop("_removed_sha256", None),
            )
        if notice:
            result["warning"] = notice.strip()
        if subcall:
            if result.get("ok"):
                subcall.value = {"path": delete_path, **result}
            elif result.get("options"):
                return confirmation(result)
            else:
                subcall.error = "REMOVE_FAILED"
        return _json_result(result)


@builtin_tool(config=_SANDBOX_RUNTIME_TOOL_CONFIG)
@dataclass
class FileUploadTool(FunctionTool):
    name: str = "astrbot_upload_file"
    description: str = (
        "Transfer a file FROM the host machine INTO the sandbox so that sandbox "
        "code can access it. Use this when the user sends/attaches a file and you "
        "need to process it inside the sandbox. The local_path must point to an "
        "existing file on the host filesystem."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "local_path": {
                    "type": "string",
                    "description": "Absolute path to the file on the host filesystem that will be copied into the sandbox.",
                },
                # "remote_path": {
                #     "type": "string",
                #     "description": "The filename to use in the sandbox. If not provided, file will be saved to the working directory with the same name as the local file.",
                # },
            },
            "required": ["local_path"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        local_path: str,
    ) -> str | None:
        subcall = current_subcall.get()
        if permission_error := check_admin_permission(context, "File upload/download"):
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return permission_error
        sb = await get_booter(
            context.context.context,
            context.context.event.unified_msg_origin,
        )
        try:
            # Check if file exists
            if not os.path.exists(local_path):
                if subcall:
                    subcall.error = "FILE_NOT_FOUND"
                return f"Error: File does not exist: {local_path}"

            if not os.path.isfile(local_path):
                if subcall:
                    subcall.error = "INVALID_ARGUMENT"
                return f"Error: Path is not a file: {local_path}"

            # Use basename if sandbox_filename is not provided
            remote_path = os.path.basename(local_path)

            # Upload file to sandbox
            result = await sb.upload_file(local_path, remote_path)
            logger.debug(f"Upload result: {result}")
            success = result.get("success", False)

            if not success:
                if subcall:
                    subcall.error = "UPLOAD_FAILED"
                return f"Error uploading file: {result.get('message', 'Unknown error')}"

            file_path = result.get("file_path", "")
            logger.info(f"File {local_path} uploaded to sandbox at {file_path}")

            if subcall:
                subcall.value = {"local_path": local_path, "remote_path": file_path}
            return f"File uploaded successfully to {file_path}"
        except Exception as e:
            if subcall:
                subcall.error = "UPLOAD_FAILED"
            logger.error(f"Error uploading file {local_path}: {e}")
            return f"Error uploading file: {str(e)}"


@builtin_tool(config=_SANDBOX_RUNTIME_TOOL_CONFIG)
@dataclass
class FileDownloadTool(FunctionTool):
    name: str = "astrbot_download_file"
    description: str = (
        "Transfer a file FROM the sandbox OUT to the host and optionally send it "
        "to the user. Use this ONLY when the user asks to retrieve/export a file "
        "that was created or modified inside the sandbox."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "remote_path": {
                    "type": "string",
                    "description": "Path of the file inside the sandbox to copy out to the host.",
                },
                "also_send_to_user": {
                    "type": "boolean",
                    "description": "Whether to also send the downloaded file to the user via message. Defaults to true.",
                },
            },
            "required": ["remote_path"],
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        remote_path: str,
        also_send_to_user: bool = True,
    ) -> ToolExecResult:
        subcall = current_subcall.get()
        if permission_error := check_admin_permission(context, "File upload/download"):
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return permission_error
        sb = await get_booter(
            context.context.context,
            context.context.event.unified_msg_origin,
        )
        try:
            name = _remote_basename(remote_path) or os.path.basename(remote_path)

            local_path = os.path.join(
                get_astrbot_temp_path(), f"sandbox_{uuid.uuid4().hex[:4]}_{name}"
            )

            # Download file from sandbox
            await sb.download_file(remote_path, local_path)
            logger.info(f"File {remote_path} downloaded from sandbox to {local_path}")

            sent_as = None
            if also_send_to_user:
                try:
                    name = _remote_basename(remote_path) or os.path.basename(local_path)
                    if Path(local_path).suffix.lower() in _IMAGE_FILE_SUFFIXES:
                        message_component = Image.fromFileSystem(local_path)
                        sent_as = "image"
                    else:
                        message_component = File(name=name, file=local_path)
                        sent_as = "file"
                    await context.context.event.send(
                        MessageChain(chain=[message_component])
                    )
                except Exception as e:
                    if subcall:
                        subcall.error = "SEND_FAILED"
                    logger.error(f"Error sending file message: {e}")
                    return (
                        f"File downloaded successfully to {local_path} "
                        f"but sending to user failed: {e}"
                    )

            if subcall:
                subcall.value = {
                    "local_path": local_path,
                    "remote_path": remote_path,
                    "sent_as": sent_as,
                }
            if sent_as:
                return (
                    f"File downloaded successfully to {local_path} "
                    f"and sent to user as {sent_as}."
                )

            return f"File downloaded successfully to {local_path}"
        except Exception as e:
            if subcall:
                subcall.error = "DOWNLOAD_FAILED"
            logger.error(f"Error downloading file {remote_path}: {e}")
            return f"Error downloading file: {str(e)}"
