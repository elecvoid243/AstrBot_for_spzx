"""Workspace file read and manual edit operations for ChatUI sessions."""

from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from astrbot.core.git_exec import run_git_bytes as core_run_git_bytes
from astrbot.core.git_workspace import GitWorkspace
from astrbot.core.workspace import (
    WorkspaceUnavailable,
    parse_webchat_umo,
    resolve_run_workspace,
)
from astrbot.core.workspace_file_preview import (
    DEFAULT_TEXT_FILE_FORMAT,
    encode_content,
    resolve_edit_format,
)
from astrbot.core.workspace_file_preview import (
    build_error_response as _build_error_response,
)
from astrbot.core.workspace_file_preview import (
    build_file_response as _build_file_response,
)
from astrbot.core.workspace_file_preview import (
    classify_oserror as _classify_oserror,
)
from astrbot.core.workspace_file_preview import (
    safe_lstat_mtime as _safe_lstat_mtime,
)

FILE_BROWSER_MAX_ENTRIES = 1000
FILE_BINARY_MAX_BYTES = 50 * 1024 * 1024
FILE_WRITE_MAX_BYTES = 2 * 1024 * 1024
HOST_FILE_MAX_BYTES = 5 * 1024 * 1024
MAX_PATH_LENGTH = 512
MAX_NAME_LENGTH = 255
SEARCH_TIMEOUT_SECONDS = 5.0
DEFAULT_MAX_RESULTS = 200
MAX_MAX_RESULTS = 1000
DEFAULT_CONTEXT_CHARS = 60
MAX_PATTERN_LENGTH = 256
MAX_SNIPPET_LENGTH = 160
GIT_DEFAULT_TIMEOUT_SECONDS = 45.0

MIME_BY_EXT: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
}

_TYPE_ORDER: dict[str, int] = {"directory": 0, "file": 1, "symlink": 2}
_RG_LINE_RE = re.compile(r"^(?P<path>.+?):(?P<line>\d+):(?P<content>.*)$")


@dataclass
class WorkspaceFileError(Exception):
    """A request outside the authorized workspace or its owned session."""

    message: str = "Resource is unavailable"
    status_code: int = 403


@dataclass
class FileHttpResult:
    """Status, response body and headers for one read-only file request."""

    status_code: int = 200
    body: bytes | dict | None = None
    headers: dict[str, str] = field(default_factory=dict)


def _compute_file_etag(path: Path, st: os.stat_result | None = None) -> str | None:
    """Build the weak mtime/size ETag for a file or directory."""
    if st is None:
        try:
            st = path.lstat()
        except OSError:
            return None
    return f'W/"{st.st_mtime_ns}-{st.st_size}"'


def _cache_headers(etag: str | None, *, directory: bool = False) -> dict[str, str]:
    """Build shared private revalidation headers."""
    headers: dict[str, str] = {
        "Cache-Control": (
            "private, max-age=2, must-revalidate"
            if directory
            else "private, must-revalidate"
        ),
        "Vary": "Cookie",
    }
    if etag:
        headers["ETag"] = etag
    return headers


def _make_envelope(
    *,
    success: bool,
    reason: str | None = None,
    elapsed_ms: int = 0,
    stderr: str = "",
    **fields: Any,
) -> dict[str, Any]:
    """Build the common inner operation result fields."""
    return {
        "success": success,
        **fields,
        "reason": None if success else reason,
        "stderr": stderr,
        "elapsed_ms": elapsed_ms,
    }


def _trash_file(target: Path) -> None:
    """Move one validated file to the system recycle bin without fallback.

    Args:
        target: Existing regular file inside an authorized boundary.

    Raises:
        OSError: The recycle bin dependency or platform operation is unavailable.
    """
    try:
        from send2trash import send2trash
    except ImportError as exc:
        raise OSError("System recycle bin is unavailable") from exc
    send2trash(str(target))


def _validate_write_path(path: object) -> str | None:
    """Validate a workspace path field for write, rename and remove requests.

    Args:
        path: Raw caller-supplied path.

    Returns:
        None when valid, otherwise the existing business reason code.
    """
    if not isinstance(path, str):
        return "invalid_body"
    stripped = path.strip()
    if not stripped or len(stripped) > MAX_PATH_LENGTH:
        return "invalid_param"
    if "\n" in stripped or "\r" in stripped or "\x00" in stripped:
        return "invalid_param"
    return None


def _validate_doc_path(path: object) -> str | None:
    """Validate a Markdown document path for the docs CRUD endpoints.

    Args:
        path: Raw caller-supplied document path.

    Returns:
        None when valid, otherwise the existing business reason code.
    """
    if not isinstance(path, str):
        return "invalid_body"
    stripped = path.strip()
    if not stripped or len(stripped) > MAX_PATH_LENGTH:
        return "invalid_param"
    if "\n" in stripped or "\r" in stripped or "\x00" in stripped:
        return "invalid_param"
    if not stripped.endswith(".md"):
        return "invalid_param"
    return None


def _validate_new_name(new_name: object) -> str | None:
    """Validate a pure filename for same-directory rename or host rename.

    Args:
        new_name: Raw caller-supplied destination name.

    Returns:
        None when valid, otherwise the existing business reason code.
    """
    if not isinstance(new_name, str) or not new_name.strip():
        return "invalid_param"
    if new_name != new_name.strip():
        return "invalid_param"
    if "/" in new_name or "\\" in new_name or "\n" in new_name or "\x00" in new_name:
        return "path_unsafe"
    if new_name in (".", ".."):
        return "path_unsafe"
    if len(new_name) > MAX_NAME_LENGTH:
        return "invalid_param"
    return None


def _git_internal_path(raw_path: str) -> bool:
    """Return whether a workspace path targets internal Git metadata.

    Args:
        raw_path: Caller-supplied workspace path.

    Returns:
        True when any path segment is exactly `.git`.
    """
    normalized = raw_path.replace("\\", "/")
    return any(part == ".git" for part in normalized.split("/"))


def _stage_text_file(target: Path, output: bytes, mode: int) -> Path:
    """Write new bytes to a same-directory staging file and fsync it.

    Args:
        target: Existing target file being replaced.
        output: Encoded replacement bytes.
        mode: Permission bits to preserve.

    Returns:
        The staged temporary path.
    """
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=".astrbot-save-", delete=False
    ) as stream:
        temporary = Path(stream.name)
        stream.write(output)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.chmod(mode)
    return temporary


def _replace_staged_file(target: Path, temporary: Path) -> None:
    """Atomically replace an existing target with its staged sibling.

    Args:
        target: Existing destination file.
        temporary: Staged replacement in the same directory.

    Raises:
        OSError: The platform cannot atomically replace the target.
    """
    if os.name == "nt":
        from ctypes import wintypes

        replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
        replace.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.LPVOID,
        ]
        replace.restype = wintypes.BOOL
        if not replace(str(target), str(temporary), None, 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        return
    os.replace(temporary, target)


def _exclusive_rename(source: Path, destination: Path) -> None:
    """Rename a file without replacing an existing destination.

    Args:
        source: Existing source path.
        destination: Non-existing destination path.

    Raises:
        FileExistsError: The destination already exists.
        OSError: The platform cannot perform an exclusive rename.
    """
    if sys.platform == "win32":
        source.rename(destination)
        return
    native = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux"):
        rename = getattr(native, "renameat2", None)
        arguments = (-100, os.fsencode(source), -100, os.fsencode(destination), 1)
        signature = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
    elif sys.platform == "darwin":
        rename = getattr(native, "renamex_np", None)
        arguments = (os.fsencode(source), os.fsencode(destination), 4)
        signature = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    else:
        rename = None
    if rename is None:
        raise OSError(errno.ENOTSUP, "Exclusive rename is unavailable")
    rename.argtypes = signature
    rename.restype = ctypes.c_int
    if rename(*arguments) != 0:
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise FileExistsError(code, os.strerror(code), str(destination))
        raise OSError(code, os.strerror(code), str(destination))


def _write_text_target(
    target: Path,
    content: str,
    *,
    base_revision: str | None,
    require_base_revision: bool,
    encoding_hint: str | None,
    newline_hint: str | None,
    max_bytes: int,
    not_a_file_reason: str,
    encoding_failure_reason: str,
) -> dict[str, Any]:
    """Save editor text while preserving disk format and checking revisions.

    Args:
        target: Resolved destination file path.
        content: Editor text to write.
        base_revision: Optional confirmed SHA256 disk revision.
        require_base_revision: Whether a missing base revision rejects saves.
        encoding_hint: Optional editor encoding hint.
        newline_hint: Optional editor newline hint.
        max_bytes: Maximum allowed existing or output file size.
        not_a_file_reason: Reason returned for a non-regular target.
        encoding_failure_reason: Reason returned when encoding fails.

    Returns:
        Save outcome fields shared by file-write, docs and host saves.
    """
    temporary: Path | None = None
    created = not target.exists()
    try:
        if created:
            if require_base_revision:
                return {"saved": False, "created": False, "reason": "path_not_found"}
            if base_revision is not None:
                return {"saved": False, "created": False, "reason": "conflict"}
            file_format = DEFAULT_TEXT_FILE_FORMAT
            output = encode_content(content, file_format)
            if len(output) > max_bytes:
                return {
                    "saved": False,
                    "created": False,
                    "reason": "file_too_large",
                }
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(output)
            return {
                "saved": True,
                "created": True,
                "reason": None,
                "revision": hashlib.sha256(output).hexdigest(),
                "encoding": file_format.encoding,
                "newline": file_format.newline,
                "size": len(output),
            }

        metadata = target.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            return {
                "saved": False,
                "created": False,
                "reason": not_a_file_reason,
            }
        with target.open("r+b") as source:
            raw = source.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return {"saved": False, "created": False, "reason": "file_too_large"}
        revision = hashlib.sha256(raw).hexdigest()
        if base_revision is not None and revision != base_revision:
            return {
                "saved": False,
                "created": False,
                "reason": "conflict",
                "revision": revision,
            }
        if b"\x00" in raw[:8192]:
            return {"saved": False, "created": False, "reason": "binary_file"}
        file_format = resolve_edit_format(raw, encoding_hint, newline_hint)
        try:
            output = encode_content(content, file_format)
        except (UnicodeEncodeError, LookupError) as exc:
            return {
                "saved": False,
                "created": False,
                "reason": encoding_failure_reason,
                "stderr": str(exc),
            }
        if len(output) > max_bytes:
            return {"saved": False, "created": False, "reason": "file_too_large"}

        temporary = _stage_text_file(target, output, stat.S_IMODE(metadata.st_mode))
        with target.open("rb") as source:
            current = source.read(max_bytes + 1)
        current_revision = hashlib.sha256(current).hexdigest()
        if current_revision != revision:
            return {
                "saved": False,
                "created": False,
                "reason": "conflict",
                "revision": current_revision,
            }
        if target.stat().st_ino != metadata.st_ino:
            return {"saved": False, "created": False, "reason": "target_changed"}
        _replace_staged_file(target, temporary)
        temporary = None
        return {
            "saved": True,
            "created": False,
            "reason": None,
            "revision": hashlib.sha256(output).hexdigest(),
            "encoding": file_format.encoding,
            "newline": file_format.newline,
            "size": len(output),
        }
    except PermissionError:
        return {"saved": False, "created": created, "reason": "permission_denied"}
    except FileNotFoundError:
        return {"saved": False, "created": created, "reason": "path_not_found"}
    except (UnicodeError, LookupError) as exc:
        return {
            "saved": False,
            "created": created,
            "reason": encoding_failure_reason,
            "stderr": str(exc),
        }
    except (OSError, RuntimeError) as exc:
        return {
            "saved": False,
            "created": created,
            "reason": "write_failed",
            "stderr": str(exc),
        }
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _classify_entry(path: Path) -> tuple[str, os.stat_result | None]:
    """Classify a path without following its final symbolic link."""
    try:
        st = path.lstat()
    except OSError:
        return "special", None
    if stat.S_ISLNK(st.st_mode):
        return "symlink", None
    mode = stat.S_IFMT(st.st_mode)
    if mode == stat.S_IFDIR:
        return "directory", st
    if mode == stat.S_IFREG:
        return "file", st
    return "special", None


def _make_entry(path: Path) -> dict[str, Any]:
    """Describe one directory entry from a single lstat call."""
    st = path.lstat()
    mode = st.st_mode
    is_symlink = stat.S_ISLNK(mode)
    if is_symlink:
        entry_type = "symlink"
    elif stat.S_ISDIR(mode):
        entry_type = "directory"
    elif stat.S_ISREG(mode):
        entry_type = "file"
    else:
        entry_type = "special"
    try:
        mtime: float | None = float(st.st_mtime)
    except (OSError, ValueError):
        mtime = None
    entry: dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "type": entry_type,
        "size": st.st_size,
        "mtime": mtime,
        "is_symlink": is_symlink,
    }
    if is_symlink:
        entry["target"] = os.readlink(path)
        target = entry["target"]
        if not os.path.isabs(target):
            target = os.path.join(str(path.parent), target)
        try:
            entry["target_exists"] = os.path.exists(target)
        except OSError:
            entry["target_exists"] = False
    return entry


def _build_directory_response(
    path: Path, parent_st: os.stat_result | None = None
) -> dict[str, Any]:
    """Build a sorted, bounded directory snapshot."""
    raw_entries: list[dict[str, Any]] = []
    for child in path.iterdir():
        if child.name.startswith("."):
            continue
        try:
            entry = _make_entry(child)
            if entry["type"] in _TYPE_ORDER:
                raw_entries.append(entry)
        except OSError:
            continue
    raw_entries.sort(key=lambda entry: (_TYPE_ORDER[entry["type"]], entry["name"]))
    truncated = len(raw_entries) > FILE_BROWSER_MAX_ENTRIES
    entries = raw_entries[:FILE_BROWSER_MAX_ENTRIES]
    return {
        "type": "directory",
        "path": str(path),
        "entry_count": len(entries),
        "truncated": truncated,
        "max_entries": FILE_BROWSER_MAX_ENTRIES,
        "entries": entries,
        "etag": _compute_file_etag(path, st=parent_st),
        "reason": "directory_listing_truncated" if truncated else None,
    }


def _build_symlink_response(path: Path) -> dict[str, Any]:
    """Describe a symbolic link without following it."""
    st = path.lstat()
    target = os.readlink(path)
    resolved = Path(target)
    if not resolved.is_absolute():
        resolved = path.parent / resolved
    return {
        "type": "symlink",
        "path": str(path),
        "name": path.name,
        "size": st.st_size,
        "mtime": _safe_lstat_mtime(path, st=st),
        "is_symlink": True,
        "target": target,
        "target_exists": resolved.exists(),
        "reason": None,
    }


def _content_disposition(name: str) -> str:
    """Encode a unicode filename for Content-Disposition."""
    safe_ascii = name.encode("ascii", "replace").decode("ascii")
    utf8 = quote(name, safe="")
    return f"inline; filename=\"{safe_ascii}\"; filename*=UTF-8''{utf8}"


def _binary_error(status: int, reason: str, path: str) -> FileHttpResult:
    """Build a binary-preview JSON error envelope."""
    return FileHttpResult(
        status_code=status,
        body={
            "status": "ok",
            "data": _make_envelope(
                success=False,
                reason=reason,
                path=path,
            ),
        },
        headers={"Content-Type": "application/json; charset=utf-8"},
    )


def _binary_response(
    data: bytes, mime: str, etag: str, filename: str
) -> FileHttpResult:
    """Build a raw byte preview response."""
    return FileHttpResult(
        status_code=200,
        body=data,
        headers={
            "Content-Type": mime,
            "Content-Disposition": _content_disposition(filename),
            "Content-Length": str(len(data)),
            **_cache_headers(etag),
        },
    )


def _path_is_in_subdir(rel_path: str, path_filter: str) -> bool:
    """Check a relative result path stays inside the requested subdirectory."""
    if not path_filter:
        return True
    prefix = path_filter if path_filter.endswith("/") else path_filter + "/"
    return rel_path.startswith(prefix)


def _run_git_bytes(
    directory: Path,
    *args: str,
    timeout: float = GIT_DEFAULT_TIMEOUT_SECONDS,
    config: Any = None,
) -> tuple[bool, bytes, str]:
    """Run Git and capture stdout bytes with interactive prompts disabled."""
    try:
        result = core_run_git_bytes(directory, *args, timeout=timeout, config=config)
    except FileNotFoundError:
        return False, b"", "Git executable not found"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, b"", str(exc)
    return (
        result.returncode == 0,
        result.stdout,
        result.stderr.decode("utf-8", errors="replace"),
    )


class WorkspaceFileService:
    """Resolve session workspaces and serve read-only file operations."""

    def __init__(self, db: Any, config: Any = None) -> None:
        """Store the account database and optional active configuration.

        Args:
            db: Production account/session database.
            config: Active AstrBot configuration mapping for Git overrides.
        """
        self.db = db
        self.config = config

    async def _require_owned_origin(self, owner: str, umo: str) -> None:
        """Verify the exact origin belongs to the authenticated account.

        Args:
            owner: Authenticated account's stable resource owner.
            umo: Exact ChatUI session or side-thread origin.

        Raises:
            WorkspaceFileError: The origin is malformed or belongs to another account.
        """
        parsed = parse_webchat_umo(umo)
        if parsed is None or parsed[0] != owner:
            raise WorkspaceFileError("Permission denied", 403)
        _, resource_id = parsed
        session = await self.db.get_platform_session_by_id(resource_id)
        if session is not None:
            if session.creator != owner or session.platform_id != "webchat":
                raise WorkspaceFileError("Permission denied", 403)
            kind = "GroupMessage" if session.is_group else "FriendMessage"
            if umo != f"webchat:{kind}:webchat!{owner}!{resource_id}":
                raise WorkspaceFileError("Permission denied", 403)
            return
        thread = await self.db.get_webchat_thread_by_id(resource_id)
        if thread is None or thread.creator != owner:
            raise WorkspaceFileError("Permission denied", 403)
        if umo != f"webchat:FriendMessage:webchat!{owner}!{resource_id}":
            raise WorkspaceFileError("Permission denied", 403)

    async def _workspace_root(
        self,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None,
    ) -> Path:
        """Resolve the owned session's canonical working directory.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            worktree: Optional registered checkout root selected by an admin.

        Returns:
            Canonical workspace or mapped active-worktree directory.

        Raises:
            WorkspaceFileError: Ownership, workspace or worktree validation failed.
        """
        await self._require_owned_origin(owner, umo)
        try:
            selected = await resolve_run_workspace(umo, self.db)
        except (WorkspaceUnavailable, ValueError, OSError, RuntimeError) as exc:
            raise WorkspaceFileError("Workspace is unavailable", 403) from exc
        root = selected.cwd
        if worktree is not None:
            if not isinstance(worktree, str) or not worktree.strip():
                raise WorkspaceFileError("Invalid worktree", 403)
            tree = Path(worktree)
            if tree != root:
                if role != "admin" or not selected.project_id:
                    raise WorkspaceFileError("Worktree selection is unavailable", 403)
                try:
                    repository = await asyncio.to_thread(
                        GitWorkspace.inspect, selected.project_root
                    )
                    root = await asyncio.to_thread(repository.working_directory, tree)
                except (
                    ValueError,
                    OSError,
                    RuntimeError,
                    subprocess.TimeoutExpired,
                ) as exc:
                    raise WorkspaceFileError("Worktree is unavailable", 403) from exc
        return root.resolve()

    def _workspace_target(self, root: Path, raw_path: str) -> Path:
        """Resolve a workspace path and reject traversal or symlink escapes.

        Args:
            root: Canonical workspace root.
            raw_path: Relative or workspace-contained absolute path.

        Returns:
            The validated target path.

        Raises:
            WorkspaceFileError: The path escapes the workspace or is malformed.
        """
        if not isinstance(raw_path, str) or "\x00" in raw_path:
            raise WorkspaceFileError("Path is outside the owned workspace", 403)
        normalized = raw_path.replace("\\", "/")
        if ".." in normalized.split("/"):
            raise WorkspaceFileError("Path is outside the owned workspace", 403)
        candidate = Path(normalized)
        target = candidate if candidate.is_absolute() else root / candidate
        try:
            resolved = target.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise WorkspaceFileError("Invalid workspace path", 403) from exc
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise WorkspaceFileError(
                "Path is outside the owned workspace", 403
            ) from exc
        return target

    async def file_browser(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: str,
        worktree: str | None = None,
        scope: str = "workspace",
        if_none_match: str = "",
    ) -> FileHttpResult:
        """Serve one directory listing, file snapshot or symlink description.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Workspace path or administrator host path.
            worktree: Optional registered checkout root selected by an admin.
            scope: Workspace mode or administrator-only host mode.
            if_none_match: Client-supplied ETag for conditional requests.

        Returns:
            A JSON envelope result, or an empty 304 result.

        Raises:
            WorkspaceFileError: Ownership or workspace path validation failed.
        """
        raw_path = path if isinstance(path, str) else ""
        if scope == "host":
            await self._require_owned_origin(owner, umo)
            candidate = Path(raw_path)
            if not raw_path or not candidate.is_absolute():
                return FileHttpResult(
                    body={
                        "status": "ok",
                        "data": _build_error_response(
                            raw_path, "absolute_path_required"
                        ),
                    },
                    headers={"Cache-Control": "no-store"},
                )
            if role != "admin":
                root = await self._workspace_root(owner, role, umo, worktree)
                self._workspace_target(root, raw_path)
            try:
                resolved = candidate.resolve(strict=True)
                file_st = resolved.stat()
                if stat.S_ISDIR(file_st.st_mode):
                    data = await asyncio.to_thread(
                        _build_directory_response, resolved, file_st
                    )
                elif not stat.S_ISREG(file_st.st_mode):
                    data = _build_error_response(resolved, "not_a_file")
                else:
                    data = await asyncio.to_thread(
                        _build_file_response, resolved, file_st
                    )
            except WorkspaceFileError:
                raise
            except (OSError, ValueError, RuntimeError) as exc:
                reason = (
                    _classify_oserror(exc)
                    if isinstance(exc, OSError)
                    else "path_not_found"
                )
                data = _build_error_response(raw_path, reason)
            return FileHttpResult(
                body={"status": "ok", "data": data},
                headers={"Cache-Control": "no-store"},
            )

        root = await self._workspace_root(owner, role, umo, worktree)
        if not raw_path.strip():
            return FileHttpResult(
                body={
                    "status": "ok",
                    "data": _build_error_response("", "path_not_found"),
                }
            )
        target = self._workspace_target(root, raw_path)
        if not target.exists() and not target.is_symlink():
            return FileHttpResult(
                body={
                    "status": "ok",
                    "data": _build_error_response(target, "path_not_found"),
                }
            )
        try:
            entry_type, path_st = _classify_entry(target)
            if entry_type == "directory":
                data = await asyncio.to_thread(
                    _build_directory_response, target, path_st
                )
                headers = _cache_headers(data.get("etag"), directory=True)
                if data.get("etag") and if_none_match == data["etag"]:
                    return FileHttpResult(status_code=304, headers=headers)
                return FileHttpResult(
                    body={"status": "ok", "data": data}, headers=headers
                )
            if entry_type == "file":
                etag = _compute_file_etag(target, st=path_st)
                headers = _cache_headers(etag)
                if etag and if_none_match == etag:
                    return FileHttpResult(status_code=304, headers=headers)
                data = await asyncio.to_thread(_build_file_response, target, path_st)
                return FileHttpResult(
                    body={"status": "ok", "data": data}, headers=headers
                )
            if entry_type == "symlink":
                data = _build_symlink_response(target)
            else:
                data = _build_error_response(target, "special_file")
        except (PermissionError, OSError) as exc:
            data = _build_error_response(target, _classify_oserror(exc))
        return FileHttpResult(body={"status": "ok", "data": data})

    async def file_binary(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: str,
        worktree: str | None = None,
        scope: str = "workspace",
        ref: str | None = None,
        if_none_match: str = "",
    ) -> FileHttpResult:
        """Serve whitelisted file bytes from the workspace, a ref or the host.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Workspace path or administrator host path.
            worktree: Optional registered checkout root selected by an admin.
            scope: Workspace mode or administrator-only host mode.
            ref: Optional Git ref for historical content.
            if_none_match: Client-supplied ETag for conditional requests.

        Returns:
            Raw bytes with preview headers, a 304, or a JSON error envelope.

        Raises:
            WorkspaceFileError: Ownership or workspace path validation failed.
        """
        raw_path = path if isinstance(path, str) else ""
        if scope == "host":
            await self._require_owned_origin(owner, umo)
            candidate = Path(raw_path)
            if not raw_path or not candidate.is_absolute():
                return _binary_error(400, "absolute_path_required", raw_path)
            if ref or worktree:
                return _binary_error(400, "invalid_param", raw_path)
            if role != "admin":
                root = await self._workspace_root(owner, role, umo, None)
                self._workspace_target(root, raw_path)
            try:
                resolved = candidate.resolve(strict=True)
                file_st = resolved.stat()
                if not stat.S_ISREG(file_st.st_mode):
                    return _binary_error(415, "special_file", raw_path)
                mime = MIME_BY_EXT.get(resolved.suffix.lower())
                if mime is None:
                    return _binary_error(415, "unsupported_media_type", raw_path)
                if file_st.st_size > FILE_BINARY_MAX_BYTES:
                    return _binary_error(413, "file_too_large", raw_path)
                with resolved.open("rb") as stream:
                    data = stream.read(FILE_BINARY_MAX_BYTES + 1)
                if len(data) > FILE_BINARY_MAX_BYTES:
                    return _binary_error(413, "file_too_large", raw_path)
            except WorkspaceFileError:
                raise
            except (OSError, ValueError, RuntimeError) as exc:
                if isinstance(exc, OSError):
                    status = (
                        403
                        if isinstance(exc, PermissionError) or exc.errno == errno.EACCES
                        else 404
                    )
                    reason = "permission_denied" if status == 403 else "path_not_found"
                else:
                    status, reason = 400, "path_unsafe"
                return _binary_error(status, reason, raw_path)
            etag = f'W/"{file_st.st_mtime_ns}-{file_st.st_size}"'
            response = _binary_response(data, mime, etag, resolved.name)
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-File-Path"] = quote(resolved.as_posix(), safe="/:")
            return response

        if not raw_path.strip():
            return _binary_error(400, "path_unsafe", "")
        normalized = raw_path.replace("\\", "/")
        if ".." in normalized.split("/"):
            return _binary_error(400, "path_unsafe", raw_path)
        suffix = Path(raw_path).suffix.lower()
        if suffix not in MIME_BY_EXT:
            return _binary_error(415, "unsupported_media_type", raw_path)

        root = await self._workspace_root(owner, role, umo, worktree)
        target = self._workspace_target(root, raw_path)
        if ref is None:
            try:
                file_st = target.lstat()
            except OSError as exc:
                status = (
                    403
                    if isinstance(exc, PermissionError) or exc.errno == errno.EACCES
                    else 404
                )
                reason = "permission_denied" if status == 403 else "path_not_found"
                return _binary_error(status, reason, raw_path)
            if stat.S_ISLNK(file_st.st_mode) or not stat.S_ISREG(file_st.st_mode):
                return _binary_error(415, "special_file", raw_path)
            if file_st.st_size > FILE_BINARY_MAX_BYTES:
                return _binary_error(413, "file_too_large", raw_path)
            etag = f'W/"{file_st.st_mtime_ns}-{file_st.st_size}"'
            if if_none_match == etag:
                return FileHttpResult(status_code=304, headers=_cache_headers(etag))
            try:
                with target.open("rb") as stream:
                    data = stream.read(FILE_BINARY_MAX_BYTES + 1)
            except OSError as exc:
                status = (
                    403
                    if isinstance(exc, PermissionError) or exc.errno == errno.EACCES
                    else 404
                )
                reason = "permission_denied" if status == 403 else "path_not_found"
                return _binary_error(status, reason, raw_path)
            if len(data) > FILE_BINARY_MAX_BYTES:
                return _binary_error(413, "file_too_large", raw_path)
            return _binary_response(data, MIME_BY_EXT[suffix], etag, target.name)

        relative = os.path.relpath(target, root).replace(os.sep, "/")
        if relative.startswith("../") or relative == "..":
            raise WorkspaceFileError("Path is outside the owned workspace", 403)
        if not isinstance(ref, str) or ref.startswith("-") or "\x00" in ref:
            return _binary_error(404, "ref_not_found", raw_path)
        ok, data, stderr = await asyncio.to_thread(
            _run_git_bytes,
            root,
            "-c",
            "color.ui=never",
            "show",
            f"{ref}:./{relative}",
            config=self.config,
        )
        if not ok:
            combined = stderr.lower()
            if any(
                token in combined
                for token in (
                    "invalid reference",
                    "unknown revision",
                    "not a valid ref",
                    "bad revision",
                    "bad object",
                    "not a commit",
                    "invalid object name",
                    "ambiguous",
                )
            ):
                return _binary_error(404, "ref_not_found", raw_path)
            if any(
                token in combined
                for token in (
                    "exists on disk, but not in",
                    "does not exist in",
                    "path not in",
                    "does not exist",
                )
            ):
                return _binary_error(422, "file_missing_at_ref", raw_path)
            return _binary_error(500, "git_error", raw_path)
        if len(data) > FILE_BINARY_MAX_BYTES:
            return _binary_error(413, "file_too_large", raw_path)
        try:
            worktree_st = target.lstat()
            etag = f'W/"{worktree_st.st_mtime_ns}-{worktree_st.st_size}"'
        except OSError:
            etag = 'W/"' + hashlib.sha1(data).hexdigest()[:16] + '"'
        if if_none_match == etag:
            return FileHttpResult(status_code=304, headers=_cache_headers(etag))
        resolved_suffix = Path(relative).suffix.lower()
        return _binary_response(
            data, MIME_BY_EXT[resolved_suffix], etag, Path(relative).name
        )

    async def search_files(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """Search file contents inside the owned workspace.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            worktree: Optional registered checkout root selected by an admin.
            body: Search filters and query parameters.

        Returns:
            The existing search response envelope.

        Raises:
            WorkspaceFileError: Ownership or workspace resolution failed.
        """
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        pattern = str(body.get("pattern") or "").strip()
        if not pattern:
            return self._search_error(
                "invalid_pattern", elapsed(), umo=umo, worktree=worktree
            )
        if len(pattern) > MAX_PATTERN_LENGTH:
            return self._search_error(
                "pattern_too_long", elapsed(), umo=umo, worktree=worktree
            )
        if "\n" in pattern or "\r" in pattern:
            return self._search_error(
                "invalid_pattern", elapsed(), umo=umo, worktree=worktree
            )
        case_sensitive = bool(body.get("case_sensitive", False))
        regex = bool(body.get("regex", False))
        try:
            max_results = max(
                1,
                min(int(body.get("max_results", DEFAULT_MAX_RESULTS)), MAX_MAX_RESULTS),
            )
            int(body.get("context_chars", DEFAULT_CONTEXT_CHARS))
        except (TypeError, ValueError):
            return self._search_error(
                "invalid_pattern", elapsed(), umo=umo, worktree=worktree
            )
        path_filter = str(body.get("path_filter") or "").strip() or None
        glob_filter = str(body.get("glob_filter") or "").strip() or None
        root = await self._workspace_root(owner, role, umo, worktree)
        if path_filter:
            if not self._valid_filter(path_filter, root):
                return self._search_error(
                    "path_unsafe_filter", elapsed(), umo=umo, worktree=worktree
                )
        try:
            if regex:
                re.compile(pattern)
                base_pattern = pattern
            else:
                base_pattern = re.escape(pattern)
        except re.error:
            return self._search_error(
                "invalid_pattern", elapsed(), umo=umo, worktree=worktree
            )
        rg_pattern = base_pattern if case_sensitive else f"(?i){base_pattern}"
        search_path = root / path_filter if path_filter else root
        try:
            from python_ripgrep import search as rg_search
        except ImportError:
            return self._search_error(
                "search_unavailable", elapsed(), umo=umo, worktree=worktree
            )

        def do_search() -> list[str]:
            return rg_search(
                patterns=[rg_pattern],
                paths=[str(search_path)],
                globs=[glob_filter] if glob_filter else None,
                line_number=True,
                heading=False,
            )

        try:
            raw_lines = await asyncio.wait_for(
                asyncio.to_thread(do_search),
                timeout=SEARCH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return self._search_error(
                "search_timeout", elapsed(), umo=umo, worktree=worktree
            )
        except ImportError:
            return self._search_error(
                "search_unavailable", elapsed(), umo=umo, worktree=worktree
            )
        except Exception:
            return self._search_error(
                "search_unavailable", elapsed(), umo=umo, worktree=worktree
            )
        results: list[dict[str, Any]] = []
        truncated = False
        root_resolved = root
        for raw in raw_lines:
            for line_str in raw.splitlines():
                if len(results) >= max_results:
                    truncated = True
                    break
                matched = _RG_LINE_RE.match(line_str)
                if matched is None:
                    continue
                abs_path = matched.group("path")
                try:
                    target = Path(abs_path).resolve(strict=False)
                    relative = target.relative_to(root_resolved).as_posix()
                except (OSError, ValueError):
                    continue
                if not relative or relative == ".":
                    continue
                if path_filter and not _path_is_in_subdir(relative, path_filter):
                    continue
                results.append(
                    {
                        "path": relative,
                        "line": int(matched.group("line")),
                        "column": 1,
                        "snippet": matched.group("content"),
                    }
                )
            if truncated:
                break
        return {
            "status": "ok",
            "data": _make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                umo=umo,
                worktree=str(root),
                pattern=pattern,
                result_count=len(results),
                max_results=max_results,
                truncated=truncated,
                results=results,
            ),
        }

    async def search_file_names(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        """Match workspace basenames while preserving the existing filters.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            worktree: Optional registered checkout root selected by an admin.
            body: Search filters and query parameters.

        Returns:
            The existing filename search response envelope.

        Raises:
            WorkspaceFileError: Ownership or workspace resolution failed.
        """
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        pattern = str(body.get("pattern") or "").strip()
        if not pattern:
            return self._search_error(
                "invalid_pattern", elapsed(), umo=umo, worktree=worktree
            )
        if len(pattern) > MAX_PATTERN_LENGTH:
            return self._search_error(
                "pattern_too_long", elapsed(), umo=umo, worktree=worktree
            )
        if "\n" in pattern or "\r" in pattern:
            return self._search_error(
                "invalid_pattern", elapsed(), umo=umo, worktree=worktree
            )
        case_sensitive = bool(body.get("case_sensitive", False))
        regex = bool(body.get("regex", False))
        try:
            max_results = max(
                1,
                min(int(body.get("max_results", DEFAULT_MAX_RESULTS)), MAX_MAX_RESULTS),
            )
        except (TypeError, ValueError):
            return self._search_error(
                "invalid_pattern", elapsed(), umo=umo, worktree=worktree
            )
        path_filter = str(body.get("path_filter") or "").strip() or None
        glob_filter = str(body.get("glob_filter") or "").strip() or None
        root = await self._workspace_root(owner, role, umo, worktree)
        if path_filter and not self._valid_filter(path_filter, root):
            return self._search_error(
                "path_unsafe_filter", elapsed(), umo=umo, worktree=worktree
            )
        try:
            if regex:
                re.compile(pattern)
                base_pattern = pattern
            else:
                base_pattern = re.escape(pattern)
        except re.error:
            return self._search_error(
                "invalid_pattern", elapsed(), umo=umo, worktree=worktree
            )
        matcher = re.compile(
            base_pattern, 0 if case_sensitive else re.IGNORECASE
        ).search
        search_path = root / path_filter if path_filter else root
        try:
            from python_ripgrep import files as rg_files
        except ImportError:
            return self._search_error(
                "search_unavailable", elapsed(), umo=umo, worktree=worktree
            )

        def do_list() -> list[str]:
            return rg_files(
                patterns=[],
                paths=[str(search_path)],
                globs=[glob_filter] if glob_filter else None,
            )

        try:
            raw_paths = await asyncio.wait_for(
                asyncio.to_thread(do_list),
                timeout=SEARCH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return self._search_error(
                "search_timeout", elapsed(), umo=umo, worktree=worktree
            )
        except ImportError:
            return self._search_error(
                "search_unavailable", elapsed(), umo=umo, worktree=worktree
            )
        except Exception:
            return self._search_error(
                "search_unavailable", elapsed(), umo=umo, worktree=worktree
            )
        results: list[dict[str, Any]] = []
        truncated = False
        for raw_path in raw_paths:
            if len(results) >= max_results:
                truncated = True
                break
            try:
                absolute = Path(raw_path)
                resolved = absolute.resolve(strict=False)
                relative = resolved.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            if not relative or relative == ".":
                continue
            if path_filter and not _path_is_in_subdir(relative, path_filter):
                continue
            basename = os.path.basename(relative)
            if not matcher(basename):
                continue
            target = root / relative
            if target.is_dir():
                entry_type, entry_size = "dir", 0
            else:
                entry_type = "file"
                try:
                    entry_size = target.stat().st_size
                except OSError:
                    entry_size = 0
            results.append(
                {
                    "path": relative,
                    "name": basename,
                    "type": entry_type,
                    "size": entry_size,
                }
            )
        return {
            "status": "ok",
            "data": _make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                umo=umo,
                worktree=str(root),
                pattern=pattern,
                result_count=len(results),
                max_results=max_results,
                truncated=truncated,
                results=results,
            ),
        }

    async def write_file(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: object,
        content: object,
        worktree: str | None = None,
        base_revision: str | None = None,
        encoding: str | None = None,
        newline: str | None = None,
    ) -> dict[str, Any]:
        """Save editor text into an owned workspace file.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Workspace-relative or contained absolute path.
            content: Editor text to upsert.
            worktree: Optional registered checkout root selected by an admin.
            base_revision: Optional confirmed SHA256 disk revision.
            encoding: Optional editor encoding hint.
            newline: Optional editor newline hint.

        Returns:
            The existing file-write envelope, including conflict revisions.

        Raises:
            WorkspaceFileError: Ownership or workspace boundary validation failed.
        """
        t0 = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - t0) * 1000)

        path_error = _validate_write_path(path)
        if path_error:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False, reason=path_error, elapsed_ms=elapsed(), saved=False
                ),
            }
        if not isinstance(content, str):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                    saved=False,
                ),
            }
        content_bytes = content.encode("utf-8")
        if len(content_bytes) > FILE_WRITE_MAX_BYTES:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    saved=False,
                    stderr=(
                        f"content bytes {len(content_bytes)} > limit "
                        f"{FILE_WRITE_MAX_BYTES}"
                    ),
                ),
            }
        if base_revision is not None and not isinstance(base_revision, str):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                    saved=False,
                ),
            }
        raw_path = path.strip()
        if _git_internal_path(raw_path):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    saved=False,
                ),
            }
        root = await self._workspace_root(owner, role, umo, worktree)
        target = self._workspace_target(root, raw_path)
        if target.exists() and not target.is_file():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="file_not_found",
                    elapsed_ms=elapsed(),
                    saved=False,
                    created=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=raw_path,
                ),
            }
        outcome = await asyncio.to_thread(
            _write_text_target,
            target,
            content,
            base_revision=base_revision,
            require_base_revision=False,
            encoding_hint=encoding if isinstance(encoding, str) else None,
            newline_hint=newline if isinstance(newline, str) else None,
            max_bytes=FILE_WRITE_MAX_BYTES,
            not_a_file_reason="file_not_found",
            encoding_failure_reason=(
                "encoding_error" if base_revision is not None else "invalid_param"
            ),
        )
        fields = dict(outcome)
        success = bool(fields.pop("saved", False))
        reason = fields.pop("reason", None)
        stderr = fields.pop("stderr", "")
        return {
            "status": "ok",
            "data": _make_envelope(
                success=success,
                reason=reason or ("unknown" if not success else None),
                elapsed_ms=elapsed(),
                stderr=stderr,
                saved=success,
                directory=str(root),
                umo=umo,
                worktree=str(root),
                path=raw_path,
                **fields,
            ),
        }

    async def rename_file(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: object,
        new_name: object,
        worktree: str | None = None,
    ) -> dict[str, Any]:
        """Rename a workspace file in its existing directory.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Workspace-relative or contained absolute source path.
            new_name: Pure destination filename.
            worktree: Optional registered checkout root selected by an admin.

        Returns:
            The existing file-rename envelope with the actual destination.

        Raises:
            WorkspaceFileError: Ownership or workspace boundary validation failed.
        """
        t0 = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - t0) * 1000)

        path_error = _validate_write_path(path)
        if path_error:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason=path_error,
                    elapsed_ms=elapsed(),
                    renamed=False,
                ),
            }
        name_error = _validate_new_name(new_name)
        if name_error:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason=name_error,
                    elapsed_ms=elapsed(),
                    renamed=False,
                    path=path,
                ),
            }
        normalized = path.strip().replace("\\", "/")
        is_absolute = Path(normalized).is_absolute()
        source_name = Path(normalized).name
        if new_name == source_name:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    path=normalized,
                    stderr="new_name equals current name",
                ),
            }
        parent = Path(normalized).parent
        if str(parent) in ("", "."):
            destination_input = str(new_name)
        else:
            destination_input = f"{parent.as_posix().rstrip('/')}/{new_name}"
        if is_absolute:
            destination_input = str(Path(normalized).with_name(str(new_name)))
        if _git_internal_path(normalized) or _git_internal_path(destination_input):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    renamed=False,
                ),
            }
        root = await self._workspace_root(owner, role, umo, worktree)
        old_target = self._workspace_target(root, normalized)
        new_target = self._workspace_target(root, destination_input)
        if not old_target.is_file() or old_target.is_symlink():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="file_not_found",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=normalized,
                ),
            }
        if new_target.exists() or new_target.is_symlink():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="file_exists",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=destination_input,
                ),
            }
        try:
            await asyncio.to_thread(_exclusive_rename, old_target, new_target)
        except FileExistsError:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="file_exists",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=destination_input,
                ),
            }
        except PermissionError:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="permission_denied",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=normalized,
                ),
            }
        except OSError as exc:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    stderr=str(exc),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=normalized,
                ),
            }
        return {
            "status": "ok",
            "data": _make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                renamed=True,
                directory=str(root),
                umo=umo,
                worktree=str(root),
                path=normalized,
                new_path=destination_input,
            ),
        }

    async def remove_file(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: object,
        worktree: str | None = None,
    ) -> dict[str, Any]:
        """Move one workspace file to the system recycle bin.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Workspace-relative or contained absolute file path.
            worktree: Optional registered checkout root selected by an admin.

        Returns:
            The existing file-remove envelope; failures never unlink the file.

        Raises:
            WorkspaceFileError: Ownership or workspace boundary validation failed.
        """
        t0 = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - t0) * 1000)

        path_error = _validate_write_path(path)
        if path_error:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason=path_error,
                    elapsed_ms=elapsed(),
                    deleted=False,
                ),
            }
        raw_path = path.strip()
        if _git_internal_path(raw_path):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    deleted=False,
                ),
            }
        root = await self._workspace_root(owner, role, umo, worktree)
        target = self._workspace_target(root, raw_path)
        if not target.exists() and not target.is_symlink():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="file_not_found",
                    elapsed_ms=elapsed(),
                    deleted=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=raw_path,
                ),
            }
        if target.is_symlink():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    deleted=False,
                ),
            }
        if not target.is_file():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    stderr=f"path {raw_path} is a directory, not a file",
                    deleted=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                ),
            }
        try:
            await asyncio.to_thread(_trash_file, target)
        except Exception:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="trash_failed",
                    elapsed_ms=elapsed(),
                    deleted=False,
                    path=raw_path,
                ),
            }
        return {
            "status": "ok",
            "data": _make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                deleted=True,
                directory=str(root),
                umo=umo,
                worktree=str(root),
                path=raw_path,
            ),
        }

    async def write_doc(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: object,
        content: object,
        worktree: str | None = None,
        base_revision: str | None = None,
        encoding: str | None = None,
        newline: str | None = None,
    ) -> dict[str, Any]:
        """Create or overwrite a Markdown workspace document.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Workspace-relative or contained absolute .md path.
            content: Document text to upsert.
            worktree: Optional registered checkout root selected by an admin.
            base_revision: Optional confirmed SHA256 disk revision.
            encoding: Optional editor encoding hint.
            newline: Optional editor newline hint.

        Returns:
            The existing docs POST envelope.

        Raises:
            WorkspaceFileError: Ownership or workspace boundary validation failed.
        """
        t0 = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - t0) * 1000)

        path_error = _validate_doc_path(path)
        if path_error:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False, reason=path_error, elapsed_ms=elapsed(), saved=False
                ),
            }
        if not isinstance(content, str):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                    saved=False,
                ),
            }
        content_bytes = content.encode("utf-8")
        if len(content_bytes) > FILE_WRITE_MAX_BYTES:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    saved=False,
                    stderr=(
                        f"content bytes {len(content_bytes)} > limit "
                        f"{FILE_WRITE_MAX_BYTES}"
                    ),
                ),
            }
        if base_revision is not None and not isinstance(base_revision, str):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                    saved=False,
                ),
            }
        raw_path = path.strip()
        if _git_internal_path(raw_path):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    saved=False,
                ),
            }
        root = await self._workspace_root(owner, role, umo, worktree)
        target = self._workspace_target(root, raw_path)
        outcome = await asyncio.to_thread(
            _write_text_target,
            target,
            content,
            base_revision=base_revision,
            require_base_revision=False,
            encoding_hint=encoding if isinstance(encoding, str) else None,
            newline_hint=newline if isinstance(newline, str) else None,
            max_bytes=FILE_WRITE_MAX_BYTES,
            not_a_file_reason="git_error",
            encoding_failure_reason=(
                "encoding_error" if base_revision is not None else "invalid_param"
            ),
        )
        fields = dict(outcome)
        success = bool(fields.pop("saved", False))
        reason = fields.pop("reason", None)
        stderr = fields.pop("stderr", "")
        return {
            "status": "ok",
            "data": _make_envelope(
                success=success,
                reason=reason or ("unknown" if not success else None),
                elapsed_ms=elapsed(),
                stderr=stderr,
                saved=success,
                directory=str(root),
                umo=umo,
                worktree=str(root),
                path=path.strip(),
                **fields,
            ),
        }

    async def rename_doc(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: object,
        new_path: object,
        worktree: str | None = None,
    ) -> dict[str, Any]:
        """Rename or move a Markdown workspace document.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Existing document path.
            new_path: Destination document path.
            worktree: Optional registered checkout root selected by an admin.

        Returns:
            The existing docs PATCH envelope.

        Raises:
            WorkspaceFileError: Ownership or workspace boundary validation failed.
        """
        t0 = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - t0) * 1000)

        for value in (path, new_path):
            path_error = _validate_doc_path(value)
            if path_error:
                return {
                    "status": "ok",
                    "data": _make_envelope(
                        success=False,
                        reason=path_error,
                        elapsed_ms=elapsed(),
                        renamed=False,
                    ),
                }
        old_path = path.strip()
        destination_input = new_path.strip()
        if old_path == destination_input:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    stderr="path and new_path are equal",
                ),
            }
        if _git_internal_path(old_path) or _git_internal_path(destination_input):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    renamed=False,
                ),
            }
        root = await self._workspace_root(owner, role, umo, worktree)
        old_target = self._workspace_target(root, old_path)
        new_target = self._workspace_target(root, destination_input)
        if not old_target.exists():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="file_not_found",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=old_path,
                ),
            }
        if new_target.exists() or new_target.is_symlink():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="file_exists",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=destination_input,
                ),
            }
        if not old_target.is_file() or old_target.is_symlink():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=old_path,
                ),
            }
        try:
            await asyncio.to_thread(
                new_target.parent.mkdir, parents=True, exist_ok=True
            )
            await asyncio.to_thread(_exclusive_rename, old_target, new_target)
        except FileExistsError:
            reason = "file_exists"
        except PermissionError:
            reason = "permission_denied"
        except OSError as exc:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    stderr=str(exc),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=old_path,
                ),
            }
        else:
            reason = None
        if reason is not None:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    renamed=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=old_path,
                ),
            }
        return {
            "status": "ok",
            "data": _make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                renamed=True,
                directory=str(root),
                umo=umo,
                worktree=str(root),
                path=old_path,
                new_path=destination_input,
            ),
        }

    async def delete_doc(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: object,
        worktree: str | None = None,
    ) -> dict[str, Any]:
        """Move one Markdown workspace document to the system recycle bin.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Workspace-relative or contained absolute .md path.
            worktree: Optional registered checkout root selected by an admin.

        Returns:
            The existing docs DELETE envelope; failures preserve the file.

        Raises:
            WorkspaceFileError: Ownership or workspace boundary validation failed.
        """
        t0 = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - t0) * 1000)

        path_error = _validate_doc_path(path)
        if path_error:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason=path_error,
                    elapsed_ms=elapsed(),
                    deleted=False,
                ),
            }
        raw_path = path.strip()
        if _git_internal_path(raw_path):
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    deleted=False,
                ),
            }
        root = await self._workspace_root(owner, role, umo, worktree)
        target = self._workspace_target(root, raw_path)
        if not target.exists() and not target.is_symlink():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="file_not_found",
                    elapsed_ms=elapsed(),
                    deleted=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                    path=raw_path,
                ),
            }
        if target.is_symlink():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    deleted=False,
                ),
            }
        if target.is_dir():
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    stderr=f"path {raw_path} is a directory, not a file",
                    deleted=False,
                    directory=str(root),
                    umo=umo,
                    worktree=str(root),
                ),
            }
        try:
            await asyncio.to_thread(_trash_file, target)
        except Exception:
            return {
                "status": "ok",
                "data": _make_envelope(
                    success=False,
                    reason="trash_failed",
                    elapsed_ms=elapsed(),
                    deleted=False,
                    path=raw_path,
                ),
            }
        return {
            "status": "ok",
            "data": _make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                deleted=True,
                directory=str(root),
                umo=umo,
                worktree=str(root),
                path=raw_path,
            ),
        }

    async def host_file_write(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: object,
        content: object,
        base_revision: object,
        encoding: object = None,
        newline: object = None,
        worktree: object = None,
        ref: object = None,
    ) -> dict[str, Any]:
        """Replace an admin-managed host text file against a confirmed revision.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            path: Absolute host file path.
            content: Replacement text.
            base_revision: SHA256 disk revision confirmed by the editor.
            encoding: Optional editor encoding hint.
            newline: Optional editor newline hint.
            worktree: Forbidden project selector field.
            ref: Forbidden historical ref field.

        Returns:
            The existing host-file-write envelope with conflict revisions.

        Raises:
            WorkspaceFileError: The caller is not an admin or does not own umo.
        """
        if role != "admin":
            raise WorkspaceFileError("Permission denied", 403)
        await self._require_owned_origin(owner, umo)
        result: dict[str, Any] = {"saved": False}
        if (
            not isinstance(path, str)
            or not isinstance(content, str)
            or not isinstance(base_revision, str)
        ):
            return {"status": "ok", "data": {**result, "reason": "invalid_body"}}
        candidate = Path(path)
        if not candidate.is_absolute() or len(base_revision) != 64 or worktree or ref:
            return {"status": "ok", "data": {**result, "reason": "invalid_param"}}
        try:
            target = await asyncio.to_thread(candidate.resolve, strict=True)
        except FileNotFoundError:
            return {"status": "ok", "data": {**result, "reason": "path_not_found"}}
        except OSError:
            return {"status": "ok", "data": {**result, "reason": "path_not_found"}}
        result["path"] = str(target)
        try:
            metadata = await asyncio.to_thread(target.lstat)
        except FileNotFoundError:
            return {"status": "ok", "data": {**result, "reason": "path_not_found"}}
        except PermissionError:
            return {
                "status": "ok",
                "data": {**result, "reason": "permission_denied"},
            }
        except OSError:
            return {"status": "ok", "data": {**result, "reason": "write_failed"}}
        if not stat.S_ISREG(metadata.st_mode):
            return {"status": "ok", "data": {**result, "reason": "not_a_file"}}
        outcome = await asyncio.to_thread(
            _write_text_target,
            target,
            content,
            base_revision=base_revision,
            require_base_revision=True,
            encoding_hint=encoding if isinstance(encoding, str) else None,
            newline_hint=newline if isinstance(newline, str) else None,
            max_bytes=HOST_FILE_MAX_BYTES,
            not_a_file_reason="not_a_file",
            encoding_failure_reason="encoding_error",
        )
        fields = dict(outcome)
        success = bool(fields.pop("saved", False))
        reason = fields.pop("reason", None)
        fields.pop("stderr", None)
        fields.pop("created", None)
        data = {
            **result,
            **fields,
            "saved": success,
            "reason": reason if not success else None,
        }
        return {"status": "ok", "data": data}

    async def host_file_manage(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        body: object,
    ) -> dict[str, Any]:
        """Rename or recycle one admin-managed host file.

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI session or side-thread origin.
            body: Explicit absolute path, operation and optional new name.

        Returns:
            The existing host-file-manage envelope; trash failures preserve files.

        Raises:
            WorkspaceFileError: The caller is not an admin or does not own umo.
        """
        if role != "admin":
            raise WorkspaceFileError("Permission denied", 403)
        await self._require_owned_origin(owner, umo)
        result: dict[str, Any] = {"renamed": False, "deleted": False}
        try:
            if not isinstance(body, dict) or not isinstance(body.get("path"), str):
                raise ValueError("invalid_body")
            operation = body.get("operation")
            target = Path(body["path"])
            if (
                not target.is_absolute()
                or operation not in ("rename", "trash")
                or body.get("worktree")
                or body.get("ref")
            ):
                raise ValueError("invalid_param")
            target = await asyncio.to_thread(target.resolve, strict=True)
            result["path"] = str(target)
            metadata = await asyncio.to_thread(target.lstat)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("not_a_file")
            if operation == "rename":
                name = body.get("new_name")
                error = _validate_new_name(name)
                if error:
                    raise ValueError(error)
                if name == target.name:
                    raise ValueError("invalid_param")
                destination = target.with_name(name)
                if destination.exists() or destination.is_symlink():
                    raise ValueError("file_exists")
                await asyncio.to_thread(_exclusive_rename, target, destination)
                result.update(renamed=True, new_path=str(destination))
            else:
                await asyncio.to_thread(_trash_file, target)
                result.update(deleted=True, trashed=True)
            result["reason"] = None
        except FileExistsError:
            result["reason"] = "file_exists"
        except PermissionError:
            result["reason"] = "permission_denied"
        except FileNotFoundError:
            result["reason"] = "path_not_found"
        except ValueError as exc:
            result["reason"] = str(exc)
        except Exception:
            result["reason"] = "operation_failed"
        return {"status": "ok", "data": result}

    def _valid_filter(self, path_filter: str, root: Path) -> bool:
        """Check a relative search filter stays inside the workspace root.

        Args:
            path_filter: Relative subdirectory filter from the request.
            root: Canonical workspace root.

        Returns:
            Whether the filter is a safe workspace-relative path.
        """
        normalized = path_filter.replace("\\", "/")
        if normalized.startswith("/") or ".." in normalized.split("/"):
            return False
        if any(part == ".git" for part in Path(normalized).parts):
            return False
        try:
            target = (root / normalized).resolve(strict=False)
            target.relative_to(root)
        except (OSError, ValueError):
            return False
        return True

    def _search_error(
        self,
        reason: str,
        elapsed_ms: int,
        *,
        umo: str,
        worktree: str | None,
    ) -> dict[str, Any]:
        """Build a search failure envelope with the shared success flag."""
        return {
            "status": "ok",
            "data": _make_envelope(
                success=False,
                reason=reason,
                elapsed_ms=elapsed_ms,
                umo=umo,
                worktree=worktree,
            ),
        }
