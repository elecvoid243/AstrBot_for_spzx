"""Shared bounded file snapshot previews for ChatUI file consumers."""

from __future__ import annotations

import errno
import hashlib
import os
from pathlib import Path
from typing import Any

FILE_BROWSER_MAX_BYTES = 5 * 1024 * 1024
FILE_BROWSER_SNIFF_BYTES = 8192
_TEXT_ENCODING_CANDIDATES = ("utf-8", "cp936", "gbk", "gb18030", "latin-1")


def decode_text_bytes(raw: bytes) -> tuple[str, str]:
    """Decode preview bytes with the file browser's encoding chain.

    Args:
        raw: Raw file bytes to decode.

    Returns:
        The decoded text and the encoding that succeeded.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8"), "utf-8-sig"
    for encoding in _TEXT_ENCODING_CANDIDATES:
        try:
            return raw.decode(encoding), encoding
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1"), "latin-1"


def detect_newline(text: str) -> str:
    """Return the dominant line ending, preferring CRLF on ties.

    Args:
        text: Decoded file text.

    Returns:
        The dominant line ending, or LF when no line ending is present.
    """
    crlf_count = text.count("\r\n")
    without_crlf = text.replace("\r\n", "")
    candidates = (
        ("\r\n", crlf_count),
        ("\n", without_crlf.count("\n")),
        ("\r", without_crlf.count("\r")),
    )
    newline, count = max(candidates, key=lambda item: item[1])
    return newline if count else "\n"


def build_error_response(path: str | Path, reason: str) -> dict[str, Any]:
    """Build the three-field file-browser error snapshot.

    Args:
        path: Path being described.
        reason: Stable preview failure reason.

    Returns:
        The error snapshot shared with the file browser.
    """
    return {"type": None, "path": str(path), "reason": reason}


def classify_oserror(exc: OSError) -> str:
    """Map filesystem failures to the preview reason names.

    Args:
        exc: Filesystem error raised while reading a path.

    Returns:
        The preview reason string.
    """
    if isinstance(exc, PermissionError) or exc.errno == errno.EACCES:
        return "permission_denied"
    return "path_not_found"


def safe_lstat_mtime(path: Path, st: os.stat_result | None = None) -> float | None:
    """Read mtime without failing the response on unusual filesystems.

    Args:
        path: Path whose timestamp is needed.
        st: Optional already-collected stat result.

    Returns:
        The modification time, or None when unavailable.
    """
    if st is None:
        try:
            st = path.lstat()
        except OSError:
            return None
    try:
        return float(st.st_mtime)
    except (OSError, ValueError):
        return None


def build_file_response(
    path: Path, file_st: os.stat_result | None = None
) -> dict[str, Any]:
    """Read bounded current text bytes and describe the file snapshot.

    Args:
        path: File path to read.
        file_st: Optional already-collected stat result.

    Returns:
        A file snapshot with content and revision, or an error snapshot.
    """
    if file_st is None:
        try:
            file_st = path.lstat()
        except OSError as exc:
            return build_error_response(path, classify_oserror(exc))
    base: dict[str, Any] = {
        "type": "file",
        "path": str(path),
        "name": path.name,
        "size": file_st.st_size,
        "mtime": safe_lstat_mtime(path, st=file_st),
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
        return build_error_response(path, classify_oserror(exc))
    if len(raw) > FILE_BROWSER_MAX_BYTES:
        return {
            **base,
            "encoding": None,
            "is_binary": False,
            "content": None,
            "reason": "file_too_large",
        }
    content, encoding = decode_text_bytes(raw)
    newline = detect_newline(content)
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
