"""Shared bounded file snapshot previews for ChatUI file consumers."""

from __future__ import annotations

import errno
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FILE_BROWSER_MAX_BYTES = 5 * 1024 * 1024
FILE_BROWSER_SNIFF_BYTES = 8192
_TEXT_ENCODING_CANDIDATES = ("utf-8", "cp936", "gbk", "gb18030", "latin-1")


@dataclass(frozen=True)
class TextFileFormat:
    """Character encoding and dominant line ending for a text file."""

    encoding: str
    newline: str


DEFAULT_TEXT_FILE_FORMAT = TextFileFormat(encoding="utf-8", newline="\n")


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


def detect_text_format(raw: bytes) -> TextFileFormat:
    """Detect an existing text file's encoding and dominant newline.

    Args:
        raw: Original file bytes.

    Returns:
        The encoding and dominant newline to preserve on save.
    """
    text, encoding = decode_text_bytes(raw)
    return TextFileFormat(encoding=encoding, newline=detect_newline(text))


def resolve_edit_format(
    raw: bytes,
    encoding_hint: str | None = None,
    newline_hint: str | None = None,
) -> TextFileFormat:
    """Resolve the format for a save, honoring valid editor session hints.

    Args:
        raw: Current file bytes on disk.
        encoding_hint: Optional session encoding hint from the editor.
        newline_hint: Optional session newline hint from the editor.

    Returns:
        The disk format, adjusted only by hints that remain faithful to the
        decoded source text and present line endings.
    """
    file_format = detect_text_format(raw)
    text, _ = decode_text_bytes(raw)
    if encoding_hint in _TEXT_ENCODING_CANDIDATES:
        try:
            if raw.decode(encoding_hint) == text:
                file_format = TextFileFormat(
                    encoding=encoding_hint, newline=file_format.newline
                )
        except UnicodeError:
            pass
    if "\r" not in text and "\n" not in text and newline_hint in ("\r\n", "\n", "\r"):
        file_format = TextFileFormat(
            encoding=file_format.encoding, newline=newline_hint
        )
    return file_format


def encode_content(content: str, file_format: TextFileFormat) -> bytes:
    """Encode editor text with the target file's newline and encoding.

    Args:
        content: Text supplied by the editor.
        file_format: Encoding and dominant newline to preserve.

    Returns:
        Encoded bytes ready to write to disk.
    """
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    if file_format.newline != "\n":
        normalized = normalized.replace("\n", file_format.newline)
    return normalized.encode(file_format.encoding)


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
