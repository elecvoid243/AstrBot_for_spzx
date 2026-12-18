"""Read-only workspace file operations for ChatUI sessions."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import os
import re
import shutil
import stat
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from astrbot.core.git_workspace import GitWorkspace
from astrbot.core.utils.astrbot_path import get_astrbot_path
from astrbot.core.workspace import (
    WorkspaceUnavailable,
    parse_webchat_umo,
    resolve_run_workspace,
)

FILE_BROWSER_MAX_BYTES = 5 * 1024 * 1024
FILE_BROWSER_MAX_ENTRIES = 1000
FILE_BROWSER_SNIFF_BYTES = 8192
FILE_BINARY_MAX_BYTES = 50 * 1024 * 1024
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
_TEXT_ENCODING_CANDIDATES = ("utf-8", "cp936", "gbk", "gb18030", "latin-1")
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


def _decode_text_bytes(raw: bytes) -> tuple[str, str]:
    """Decode text bytes using the preview endpoint's encoding chain."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8"), "utf-8-sig"
    for encoding in _TEXT_ENCODING_CANDIDATES:
        try:
            return raw.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1"), "latin-1"


def _detect_newline(text: str) -> str:
    """Return the dominant line ending, preferring CRLF on ties."""
    crlf_count = text.count("\r\n")
    without_crlf = text.replace("\r\n", "")
    candidates = (
        ("\r\n", crlf_count),
        ("\n", without_crlf.count("\n")),
        ("\r", without_crlf.count("\r")),
    )
    newline, count = max(candidates, key=lambda item: item[1])
    return newline if count else "\n"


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
    **fields: Any,
) -> dict[str, Any]:
    """Build the inner search/binary result fields."""
    return {
        "success": success,
        **fields,
        "reason": None if success else reason,
        "stderr": "",
        "elapsed_ms": elapsed_ms,
    }


def _build_error_response(path: str | Path, reason: str) -> dict[str, Any]:
    """Build the three-field file-browser error snapshot."""
    return {"type": None, "path": str(path), "reason": reason}


def _classify_oserror(exc: OSError) -> str:
    """Map filesystem failures to the existing preview reason names."""
    if isinstance(exc, PermissionError) or exc.errno == errno.EACCES:
        return "permission_denied"
    return "path_not_found"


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


def _safe_lstat_mtime(path: Path, st: os.stat_result | None = None) -> float | None:
    """Read mtime without failing the response on unusual filesystems."""
    if st is None:
        try:
            st = path.lstat()
        except OSError:
            return None
    try:
        return float(st.st_mtime)
    except (OSError, ValueError):
        return None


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


def _build_file_response(
    path: Path, file_st: os.stat_result | None = None
) -> dict[str, Any]:
    """Read bounded current text bytes and describe the file snapshot."""
    if file_st is None:
        try:
            file_st = path.lstat()
        except OSError as exc:
            return _build_error_response(path, _classify_oserror(exc))
    base: dict[str, Any] = {
        "type": "file",
        "path": str(path),
        "name": path.name,
        "size": file_st.st_size,
        "mtime": _safe_lstat_mtime(path, st=file_st),
        "max_bytes": FILE_BROWSER_MAX_BYTES,
    }
    if file_st.st_size > FILE_BROWSER_MAX_BYTES:
        return {
            **base,
            "encoding": None,
            "is_binary": False,
            "content": None,
            "reason": "file_too_large",
        }
    try:
        with path.open("rb") as stream:
            sniff = stream.read(FILE_BROWSER_SNIFF_BYTES)
            if b"\x00" in sniff:
                return {
                    **base,
                    "encoding": None,
                    "is_binary": True,
                    "content": None,
                    "reason": "binary_file",
                }
            stream.seek(0)
            raw = stream.read(FILE_BROWSER_MAX_BYTES + 1)
    except OSError as exc:
        return _build_error_response(path, _classify_oserror(exc))
    if len(raw) > FILE_BROWSER_MAX_BYTES:
        return {
            **base,
            "encoding": None,
            "is_binary": False,
            "content": None,
            "reason": "file_too_large",
        }
    content, encoding = _decode_text_bytes(raw)
    newline = _detect_newline(content)
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    return {
        **base,
        "encoding": encoding,
        "is_binary": False,
        "content": content,
        "revision": hashlib.sha256(raw).hexdigest(),
        "newline": newline,
        "reason": None,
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
    directory: Path, *args: str, timeout: float = GIT_DEFAULT_TIMEOUT_SECONDS
) -> tuple[bool, bytes, str]:
    """Run Git and capture stdout bytes with interactive prompts disabled."""
    bundled = (
        Path(get_astrbot_path())
        / "git"
        / ("cmd/git.exe" if os.name == "nt" else "bin/git")
    )
    executable = str(bundled) if bundled.is_file() else shutil.which("git")
    if not executable:
        return False, b"", "Git executable not found"
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(LC_ALL="C", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    try:
        result = subprocess.run(
            [executable, "-C", str(directory), *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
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

    def __init__(self, db: Any) -> None:
        """Store the account and session database used for ownership checks.

        Args:
            db: Production account/session database.
        """
        self.db = db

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
        candidate = Path(raw_path)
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
