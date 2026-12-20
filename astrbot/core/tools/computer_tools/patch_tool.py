"""Builtin apply_patch tool: atomic multi-file patch application."""

from __future__ import annotations

import asyncio
import codecs
import locale
import logging
import sys
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.computer.computer_client import get_booter
from astrbot.core.directory_instructions import collect_directory_instructions
from astrbot.core.ptc.result import current_subcall
from astrbot.core.tools import file_approval
from astrbot.core.tools.computer_tools.edit_engine import get_file_lock
from astrbot.core.tools.computer_tools.edit_history import get_history_manager
from astrbot.core.tools.computer_tools.fs import (
    _is_forbidden_path,
    _is_link_path,
    _is_user_blacklisted,
    _normalize_rw_path,
    _preflight_write,
    _read_file_bytes,
    _record_changed_file,
    _remove_link,
    _review_diff,
    _sandbox_read_bytes,
    _sandbox_write_bytes,
    _unresolved_tool_path,
    _write_allowed_roots,
    _write_guard,
)
from astrbot.core.tools.computer_tools.patch_engine import (
    PatchParseError,
    parse_patch,
    plan_patch,
)
from astrbot.core.tools.computer_tools.util import (
    is_local_runtime,
    workspace_root_for_context,
)
from astrbot.core.tools.registry import builtin_tool

logger = logging.getLogger(__name__)


def normalize_encoding(name: str) -> tuple[str, bool]:
    """Return (codec, bom_for_new_files).

    Args:
        name: User-provided encoding alias.

    Returns:
        A codec name plus whether new files should start with a UTF-8 BOM.

    Raises:
        LookupError: If the name is not a known Python codec.
    """
    raw = (name or "utf-8").strip().lower().replace("_", "-")
    if raw in ("utf-8", "utf8"):
        return "utf-8", False
    compact = raw.replace(" ", "-")
    if compact in ("utf-8-bom", "utf-8-sig", "utf8-bom", "utf8-sig"):
        return "utf-8", True
    if raw == "ansi":
        if sys.platform == "win32":
            import ctypes

            return f"cp{ctypes.windll.kernel32.GetACP()}", False
        return locale.getpreferredencoding(False) or "utf-8", False
    codecs.lookup(raw)
    return raw, False


def _write_file_bytes(path: str, data: bytes) -> None:
    """Write bytes, creating missing parent directories."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)


def _remove_file(path: str) -> None:
    """Remove a file."""
    Path(path).unlink()


async def _sandbox_remove_file(sb, path: str) -> None:
    """Remove a file inside the sandbox via sb.python.exec.

    Args:
        sb: Sandbox booter.
        path: Remote file path.

    Raises:
        OSError: On removal failure.
    """
    code = (
        "import os, sys\n"
        f"path = {path!r}\n"
        "try:\n"
        "    os.remove(path)\n"
        "except Exception as e:\n"
        "    print('ERROR:' + str(e), end='', file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    result = await sb.python.exec(code, timeout=30)
    if not result.get("success", False):
        raise OSError(f"Failed to remove sandbox file: {path}")


@builtin_tool(config={"provider_settings.computer_use_runtime": ("local", "sandbox")})
@dataclass
class ApplyPatchTool(FunctionTool):
    """Apply a Codex-style patch atomically."""

    name: str = "astrbot_apply_patch"
    description: str = (
        "Apply file changes. Three mutually exclusive modes:\n\n"
        "1) Patch (`patch`): multi-file edits with add / update / delete / move. "
        "Context lines must be copied from the file; hunks apply top-to-bottom. "
        "Destructive changes (delete, overwrite) need `confirm=true`.\n"
        "*** Begin Patch\n"
        "*** Update File: path\n"
        "-old line\n"
        "+new line\n"
        "*** Add File: path\n"
        "+content\n"
        "*** Delete File: path\n"
        "*** End Patch\n\n"
        "2) Replace all (a `*** Replace All:` section): replace every occurrence "
        "in one file.\n"
        "*** Replace All: path\n"
        "-old block\n"
        "+new block\n\n"
        "3) History: `path` + `list_history=true` lists backups; "
        "`path` + `backup_id` rolls the file back to that version.\n\n"
        "Options: `encoding` (default utf-8; utf-8-sig, gbk, ansi), "
        "`strict_indent` (default true keeps the file's indentation on fuzzy "
        "matches), `dry_run=true` previews without writing."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Why these file changes are needed, shown for access approval.",
                },
                "patch": {"type": "string", "description": "Patch text."},
                "path": {
                    "type": "string",
                    "description": "File path for history or rollback.",
                },
                "list_history": {
                    "type": "boolean",
                    "description": "List backups for `path`.",
                    "default": False,
                },
                "backup_id": {
                    "type": "string",
                    "description": "Rollback `path` to this backup id.",
                    "default": "",
                },
                "dry_run": {
                    "type": "boolean",
                    "description": "Preview only; never write.",
                    "default": False,
                },
                "confirm": {
                    "type": "boolean",
                    "description": "Required for destructive changes.",
                    "default": False,
                },
                "encoding": {
                    "type": "string",
                    "description": "Text encoding for patched files.",
                    "default": "utf-8",
                },
                "strict_indent": {
                    "type": "boolean",
                    "description": "Keep the file's indentation on fuzzy matches.",
                    "default": True,
                },
            },
        }
    )

    async def call(
        self,
        context: ContextWrapper,
        patch: str = "",
        path: str = "",
        list_history: bool = False,
        backup_id: str = "",
        dry_run: bool = False,
        confirm: bool = False,
        encoding: str = "utf-8",
        strict_indent: bool = True,
        reason: str = "",
    ) -> ToolExecResult:
        subcall = current_subcall.get()
        patch = (patch or "").strip()
        has_patch = bool(patch)
        has_history = bool(list_history)
        has_rollback = bool(backup_id)
        if sum([has_patch, has_history, has_rollback]) != 1:
            return (
                "Error: provide exactly one mode: `patch`, "
                "`path` + `list_history=true`, or `path` + `backup_id`."
            )
        if (has_history or has_rollback) and not path:
            return "Error: `path` is required for history and rollback modes."
        if has_patch and (path or list_history or backup_id):
            return "Error: `patch` cannot be combined with history/rollback parameters."

        local_env = is_local_runtime(context)
        umo = str(context.context.event.unified_msg_origin)
        restricted, extra_roots = await _write_guard(context)
        try:
            workspace_root = (
                await workspace_root_for_context(context) if local_env else None
            )
        except PermissionError as exc:
            if subcall:
                subcall.error = "PERMISSION_DENIED"
            return f"Error: {exc}"

        if has_history:
            try:
                real_path = _normalize_rw_path(
                    path,
                    restricted=restricted,
                    local_env=local_env,
                    umo=umo,
                    write=False,
                    current_workspace_root=workspace_root,
                    extra_write_roots=extra_roots,
                )
            except (ValueError, PermissionError) as exc:
                if subcall:
                    subcall.error = (
                        "PERMISSION_DENIED"
                        if isinstance(exc, PermissionError)
                        else "INVALID_ARGUMENT"
                    )
                return f"Error: {exc}"
            return await self._list_history(real_path)

        if has_rollback:
            if dry_run:
                return "Error: dry_run is only supported for patches."
            try:
                real_path, approval = await _preflight_write(
                    context, path, workspace_root
                )
                pause, notice = collect_directory_instructions(
                    context, workspace_root, [Path(real_path)], before_write=True
                )
                if pause:
                    return notice
                return notice + await self._rollback_to_backup(
                    real_path,
                    backup_id,
                    context=context,
                    local_env=local_env,
                    approval=approval,
                    path=path,
                    workspace_root=workspace_root,
                    reason=reason,
                )
            except (ValueError, OSError) as exc:
                if subcall and isinstance(exc, PermissionError):
                    subcall.error = "PERMISSION_DENIED"
                return f"Error: {exc}"

        try:
            codec, bom_for_new = normalize_encoding(encoding)
        except LookupError:
            return f"Error: unknown encoding: {encoding}"

        try:
            entries = parse_patch(patch)
        except PatchParseError as exc:
            return f"Error: invalid patch: {exc}"

        resolved: dict[str, str] = {}
        required = set()
        try:
            for entry in entries:
                for name in (entry.path, entry.move_to):
                    if name is None:
                        continue
                    real, approval = await _preflight_write(
                        context, name, workspace_root
                    )
                    if approval:
                        if dry_run:
                            return "Error: Preview requires existing file access."
                        required.add(name)
                    resolved[name] = real
        except (ValueError, PermissionError) as exc:
            if subcall:
                subcall.error = (
                    "PERMISSION_DENIED"
                    if isinstance(exc, PermissionError)
                    else "INVALID_ARGUMENT"
                )
            return f"Error: {exc}"

        # _normalize_rw_path resolves links away, so remember the path each
        # entry actually named to delete a link as itself.
        link_paths: dict[str, str] = {}
        if local_env:
            for name in resolved:
                unresolved = _unresolved_tool_path(
                    name,
                    local_env=True,
                    umo=umo,
                    current_workspace_root=workspace_root,
                )
                if _is_link_path(unresolved):
                    link_paths[name] = unresolved
            for entry in entries:
                if entry.move_to is not None and entry.path in link_paths:
                    return (
                        f"Error: {entry.path} is a symbolic link and cannot be "
                        "moved. Delete the link explicitly or patch its target."
                    )

        if required:
            # Aliases can turn a reviewed creation into an overwrite in this patch.
            names = [
                name
                for entry in entries
                for name in (entry.path, entry.move_to)
                if name is not None
            ]
            if len({Path(resolved[name]) for name in names}) != len(names):
                return "Error: approval requires distinct patch targets."

        cache: dict[str, bytes | None] = {}
        sb = None
        if local_env:
            for real in set(resolved.values()):
                try:
                    cache[real] = await asyncio.to_thread(_read_file_bytes, real)
                except OSError:
                    # A directory (e.g. the target of a directory link) or an
                    # unreadable path simply has no content to plan against.
                    cache[real] = None
        else:
            sb = await get_booter(context.context.context, umo)
            for real in set(resolved.values()):
                try:
                    cache[real] = await _sandbox_read_bytes(sb, real)
                except OSError:
                    cache[real] = None

        link_deletes = {
            entry.path
            for entry in entries
            if entry.kind == "delete" and entry.path in link_paths
        }

        def read(path: str) -> bytes | None:
            # Deleting a link never touches content, so a dangling link must
            # not fail planning with "file does not exist".
            if path in link_deletes:
                return b""
            return cache.get(resolved.get(path, path))

        try:
            plan = plan_patch(
                entries,
                read,
                encoding=codec,
                bom_for_new=bom_for_new,
                strict_indent=strict_indent,
            )
        except (PatchParseError, ValueError) as exc:
            return f"Error: patch cannot be applied: {exc}"

        blacklist = (
            context.context.context.get_config(umo=umo)
            .get("provider_settings", {})
            .get("file_remove_blacklist")
            or []
        )
        for entry in entries:
            if entry.kind != "delete" and entry.move_to is None:
                continue
            source = Path(resolved[entry.path])
            if _is_forbidden_path(source) or _is_user_blacklisted(source, blacklist):
                if subcall:
                    subcall.error = "PERMISSION_DENIED"
                return f"Error: deleting or moving {entry.path} is not allowed."

        needs_confirmation = plan.destructive and not dry_run and not confirm
        if needs_confirmation and not subcall:
            return self._confirmation(plan)
        notice = ""
        targets = []
        link_targets = {}
        if not dry_run and workspace_root is not None:
            for name, real in resolved.items():
                if name in link_deletes:
                    link = Path(link_paths[name])
                    target = link.parent.resolve() / link.name
                    if restricted and not any(
                        target.is_relative_to(root)
                        for root in _write_allowed_roots(
                            umo, workspace_root, extra_roots
                        )
                    ):
                        if subcall:
                            subcall.error = "PERMISSION_DENIED"
                        return "Error: Write access is restricted for this link."
                    link_targets[name] = target
                    targets.append(target)
                else:
                    targets.append(Path(real))
            pause, notice = collect_directory_instructions(
                context, workspace_root, targets, before_write=True
            )
            if pause:
                return notice
        if subcall and needs_confirmation:
            confirmation = self._confirmation(plan)
            subcall.require_confirmation(confirmation)
            return notice + confirmation
        if dry_run:
            display = self._preview(plan)
        else:
            review = nullcontext()
            validate_patch = None
            if required:
                changes = []
                for item in plan.files:
                    name = item.path
                    original = item.original or b""
                    updated = item.new_bytes or b""
                    if item.move_to is not None:
                        changes.append(
                            {
                                "operation": "move_source",
                                "path": resolved[name],
                                "diff": _review_diff(original, b"", codec),
                                "requires_approval": name in required,
                            }
                        )
                        name = item.move_to
                        original = item.target_original or b""
                        operation = (
                            "move_overwrite"
                            if item.target_original is not None
                            else "move_destination"
                        )
                    elif item.kind == "delete":
                        operation = "delete"
                    elif item.kind == "add":
                        operation = (
                            "overwrite" if item.original is not None else "create"
                        )
                    else:
                        operation = "edit"
                    changes.append(
                        {
                            "operation": operation,
                            "path": str(link_targets.get(name, resolved[name])),
                            "diff": _review_diff(original, updated, codec),
                            "requires_approval": name in required,
                        }
                    )

                details = {"reason": reason, "changes": changes}
                reviewed = deepcopy(details)

                async def validate_patch():
                    """Recheck the entire reviewed patch before any file changes."""
                    if details != reviewed:
                        return False
                    for name, real in resolved.items():
                        if await _preflight_write(context, name, workspace_root) != (
                            real,
                            name in required,
                        ):
                            return False
                        unresolved = _unresolved_tool_path(
                            name,
                            local_env=True,
                            umo=umo,
                            current_workspace_root=workspace_root,
                        )
                        if _is_link_path(unresolved) != (name in link_paths):
                            return False
                        if name in link_deletes:
                            link = Path(unresolved)
                            if link.parent.resolve() / link.name != link_targets[name]:
                                return False
                        if (
                            name not in link_deletes
                            and await asyncio.to_thread(self._read_optional, real)
                            != cache[real]
                        ):
                            return False
                    manager = getattr(
                        context.context.context, "astrbot_config_mgr", None
                    )
                    cfg = (
                        manager.get_conf(umo, live=True)
                        if manager
                        else context.context.context.get_config(umo=umo)
                    )
                    blocked = (
                        cfg.get("provider_settings", {}).get("file_remove_blacklist")
                        or []
                    )
                    for change in changes:
                        if change["operation"] in (
                            "delete",
                            "move_source",
                            "move_destination",
                            "move_overwrite",
                            "overwrite",
                        ):
                            target = Path(change["path"])
                            if _is_forbidden_path(target) or _is_user_blacklisted(
                                target, blocked
                            ):
                                return False
                    return not collect_directory_instructions(
                        context, workspace_root, targets, before_write=True
                    )[0]

                review = file_approval.registry.request(
                    context,
                    self,
                    operation="patch",
                    details=details,
                    validate=validate_patch,
                )
            try:
                async with review:
                    display = await self._commit(
                        plan,
                        resolved,
                        link_paths,
                        context=context,
                        local_env=local_env,
                        sb=sb,
                        validate=validate_patch,
                    )
                    if display.startswith("Error:"):
                        raise OSError(display)
            except PermissionError as exc:
                if subcall:
                    subcall.error = "PERMISSION_DENIED"
                return notice + f"Error: {exc}"
            except OSError as exc:
                if subcall:
                    subcall.error = "PATCH_FAILED"
                return notice + str(exc)
        if subcall and not subcall.error:
            subcall.value = {
                "mode": "preview" if dry_run else "applied",
                "added": plan.added,
                "removed": plan.removed,
                "files": [
                    {
                        "path": item.path,
                        "kind": item.kind,
                        "move_to": item.move_to,
                        "destructive_reason": item.destructive_reason,
                        "diff": item.diff,
                        "added": item.added,
                        "removed": item.removed,
                    }
                    for item in plan.files
                ],
            }
        return notice + display

    @staticmethod
    async def _list_history(real_path: str) -> str:
        history = get_history_manager()
        backups = await asyncio.to_thread(history.list_backups, real_path)
        if subcall := current_subcall.get():
            subcall.value = {
                "mode": "history",
                "path": real_path,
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
            return f"No edit history found for: {real_path}"

        lines = [f"Edit history for: {real_path}", ""]
        for i, entry in enumerate(backups):
            marker = " ← latest" if i == 0 else ""
            lines.append(
                f"  [{entry.id}]  {entry.timestamp}  ({entry.size} bytes){marker}"
            )
            if entry.diff_preview:
                preview = entry.diff_preview.strip()
                if preview:
                    for preview_line in preview.split("\n")[:3]:
                        lines.append(f"    {preview_line}")
        lines.append("")
        lines.append(
            f"Total: {len(backups)} backup(s). "
            "Use backup_id to rollback to a specific version."
        )
        return "\n".join(lines)

    async def _rollback_to_backup(
        self,
        real_path: str,
        backup_id: str,
        *,
        context,
        local_env: bool,
        approval,
        path,
        workspace_root,
        reason,
    ) -> str:
        if local_env:

            async def read_current() -> bytes | None:
                return await asyncio.to_thread(self._read_optional, real_path)

            async def write_bytes(data: bytes) -> None:
                await asyncio.to_thread(_write_file_bytes, real_path, data)

            runtime = "local"
        else:
            sb = await get_booter(
                context.context.context,
                str(context.context.event.unified_msg_origin),
            )

            async def read_current() -> bytes | None:
                try:
                    return await _sandbox_read_bytes(sb, real_path)
                except OSError:
                    return None

            async def write_bytes(data: bytes) -> None:
                await _sandbox_write_bytes(sb, real_path, data, create_parents=True)

            runtime = "sandbox"

        history = get_history_manager()
        try:
            entry, backup_bytes = await asyncio.to_thread(
                history.read_backup, real_path, backup_id
            )
        except (ValueError, FileNotFoundError) as exc:
            return f"Error: {exc}"

        review = nullcontext()
        if approval:
            before = await read_current()
            details = {
                "reason": reason,
                "backup_id": backup_id,
                "changes": [
                    {
                        "operation": "rollback",
                        "path": real_path,
                        "diff": _review_diff(before or b"", backup_bytes),
                    }
                ],
            }
            reviewed = deepcopy(details)

            async def validate_rollback():
                """Bind the decision to both the backup and the current file."""
                if details != reviewed or await _preflight_write(
                    context, path, workspace_root
                ) != (real_path, True):
                    return False
                if collect_directory_instructions(
                    context, workspace_root, [Path(real_path)], before_write=True
                )[0]:
                    return False
                _, latest = await asyncio.to_thread(
                    history.read_backup, real_path, backup_id
                )
                return latest == backup_bytes and await read_current() == before

            review = file_approval.registry.request(
                context,
                self,
                operation="rollback",
                details=details,
                validate=validate_rollback,
            )

        lock = get_file_lock(real_path)
        async with review, lock:
            snapshot_id = ""
            current = await read_current()
            if approval and (current != before or not await validate_rollback()):
                raise PermissionError("Rollback target changed after approval.")
            if current is not None:
                try:
                    snapshot = await asyncio.to_thread(
                        history.save_backup,
                        real_path,
                        current,
                        runtime=runtime,
                        diff_preview="[pre-rollback snapshot]",
                    )
                    snapshot_id = snapshot.id
                except Exception as exc:
                    logger.warning(
                        "Failed to save pre-rollback snapshot for %s: %s",
                        real_path,
                        exc,
                    )
            try:
                await write_bytes(backup_bytes)
            except Exception as exc:
                if approval:
                    raise OSError(str(exc)) from exc
                return f"Error: {exc}"
            _record_changed_file(context, real_path, "rollback", runtime, snapshot_id)

        if subcall := current_subcall.get():
            subcall.value = {
                "mode": "rollback",
                "path": real_path,
                "backup_id": entry.id,
            }

        return (
            f"Successfully rolled back {real_path} to backup "
            f"{entry.id} ({entry.timestamp}, {entry.size} bytes)."
        )

    @staticmethod
    def _confirmation(plan) -> str:
        lines = ["This patch contains destructive changes and was NOT applied."]
        for item in plan.destructive:
            suffix = f" -> {item.move_to}" if item.move_to else ""
            lines.append(f"- {item.destructive_reason}: {item.path}{suffix}")
        lines.append("Retry with confirm=true after the user approves.")
        return "\n".join(lines)

    @staticmethod
    def _preview(plan) -> str:
        lines = [
            f"Dry run: no files were written. {len(plan.files)} files, "
            f"+{plan.added} -{plan.removed}"
        ]
        for item in plan.files:
            suffix = f" -> {item.move_to}" if item.move_to else ""
            lines.append(f"{item.kind.upper()} {item.path}{suffix}")
        if plan.destructive:
            lines.extend(["", "Destructive changes (need confirm=true when applying):"])
            for item in plan.destructive:
                lines.append(f"- {item.destructive_reason}: {item.path}")
        body = "\n\n".join(item.diff for item in plan.files if item.diff)
        if body:
            lines.extend(["", body[:40000]])
        return "\n".join(lines)

    async def _commit(
        self, plan, resolved, link_paths, *, context, local_env, sb, validate=None
    ) -> str:
        if local_env:

            async def read_at(path: str) -> bytes | None:
                return await asyncio.to_thread(self._read_optional, path)

            async def write_at(path: str, data: bytes) -> None:
                await asyncio.to_thread(_write_file_bytes, path, data)

            async def remove_at(path: str) -> None:
                await asyncio.to_thread(_remove_file, path)

            async def remove_link_at(path: str) -> None:
                await asyncio.to_thread(_remove_link, path)

            runtime = "local"
        else:

            async def read_at(path: str) -> bytes | None:
                try:
                    return await _sandbox_read_bytes(sb, path)
                except OSError:
                    return None

            async def write_at(path: str, data: bytes) -> None:
                await _sandbox_write_bytes(sb, path, data, create_parents=True)

            async def remove_at(path: str) -> None:
                await _sandbox_remove_file(sb, path)

            async def remove_link_at(path: str) -> None:
                await _sandbox_remove_file(sb, path)

            runtime = "sandbox"

        writes = []
        moves = []
        deletes = []
        for item in plan.files:
            real = resolved[item.path]
            if item.kind == "delete":
                deletes.append((item, real))
            elif item.move_to is not None:
                moves.append((item, real, resolved[item.move_to]))
            elif item.new_bytes is not None:
                writes.append((item, real))

        paths = sorted(
            {real for _, real in writes}
            | {src for _, src, _ in moves}
            | {dst for _, _, dst in moves}
            | {real for _, real in deletes}
        )
        locks = []
        committed: list[tuple[str, bytes | None]] = []
        try:
            for path in paths:
                lock = get_file_lock(path)
                await lock.acquire()
                locks.append(lock)

            if validate is not None:
                # Other writers can hold these locks after the decision arrives.
                if not await validate():
                    raise PermissionError("Patch changed after approval.")
            else:
                for item, real in writes:
                    if await read_at(real) != item.original:
                        raise RuntimeError(f"file changed since plan: {item.path}")
                for item, src, dst in moves:
                    if await read_at(src) != item.original:
                        raise RuntimeError(f"file changed since plan: {item.path}")
                    if await read_at(dst) != item.target_original:
                        raise RuntimeError(f"file changed since plan: {item.move_to}")
                for item, real in deletes:
                    if item.path in link_paths:
                        # The target is never touched, so there is nothing to
                        # verify against the plan.
                        continue
                    if await read_at(real) != item.original:
                        raise RuntimeError(f"file changed since plan: {item.path}")

            history = get_history_manager()
            for item, real in writes:
                backup_id = ""
                if item.original is not None:
                    entry = await asyncio.to_thread(
                        history.save_backup, real, item.original, runtime=runtime
                    )
                    backup_id = entry.id
                await write_at(real, item.new_bytes or b"")
                committed.append((real, item.original))
                _record_changed_file(
                    context,
                    real,
                    "created" if item.original is None else "edit",
                    runtime,
                    backup_id,
                )
            for item, src, dst in moves:
                backup_id = ""
                if item.target_original is not None:
                    entry = await asyncio.to_thread(
                        history.save_backup,
                        dst,
                        item.target_original,
                        runtime=runtime,
                    )
                    backup_id = entry.id
                await write_at(dst, item.new_bytes or b"")
                committed.append((dst, item.target_original))
                _record_changed_file(context, dst, "write", runtime, backup_id)
            for item, real in deletes:
                link = link_paths.get(item.path)
                if link:
                    # Remove the link itself: its target is untouched, so
                    # there is nothing to back up and nothing to roll back.
                    await remove_link_at(link)
                    _record_changed_file(context, link, "remove", runtime, "")
                    continue
                entry = await asyncio.to_thread(
                    history.save_backup,
                    real,
                    item.original or b"",
                    runtime=runtime,
                )
                await remove_at(real)
                committed.append((real, item.original))
                _record_changed_file(context, real, "remove", runtime, entry.id)
            for item, src, _ in moves:
                entry = await asyncio.to_thread(
                    history.save_backup,
                    src,
                    item.original or b"",
                    runtime=runtime,
                )
                await remove_at(src)
                committed.append((src, item.original))
                _record_changed_file(context, src, "remove", runtime, entry.id)

            return self._success(plan)
        except Exception as exc:
            if subcall := current_subcall.get():
                subcall.error = "PATCH_FAILED"
            failures = await self._rollback(committed, write_at, remove_at)
            if failures:
                return (
                    f"Error: {exc}\nRollback failed for: {', '.join(failures)}\n"
                    "Manual cleanup required."
                )
            return f"Error: {exc}\nNo files were modified."
        finally:
            for lock in reversed(locks):
                lock.release()

    @staticmethod
    def _read_optional(path: str) -> bytes | None:
        try:
            return _read_file_bytes(path)
        except FileNotFoundError:
            return None

    @staticmethod
    async def _rollback(committed, write_at, remove_at) -> list[str]:
        failures: list[str] = []
        for path, original in reversed(committed):
            try:
                if original is None:
                    await remove_at(path)
                else:
                    await write_at(path, original)
            except Exception:
                failures.append(path)
        return failures

    @staticmethod
    def _success(plan) -> str:
        lines = [
            f"Applied patch: {len(plan.files)} files changed "
            f"(+{plan.added} -{plan.removed})"
        ]
        for item in plan.files:
            suffix = f" -> {item.move_to}" if item.move_to else ""
            lines.append(f"{item.kind.upper()} {item.path}{suffix}")
        body = "\n\n".join(item.diff for item in plan.files if item.diff)
        if body:
            lines.extend(["", body[:40000]])
        return "\n".join(lines)
