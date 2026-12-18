"""Resolve assistant review directives against the active run workspace."""

from __future__ import annotations

import json
import re
import stat
from pathlib import Path

from astrbot.core.workspace_file_preview import build_file_response

GUIDANCE_MARKER = "# Inline file review comments"
GUIDANCE = f"""
{GUIDANCE_MARKER}
When reviewing local code, attach actionable findings to the source using one
standalone directive per finding in your final reply, outside Markdown fences:
::code-comment{{title="Short title" body="Explain the issue and its impact." file="src/example.py" start=12 end=14 priority=2}}
Use paths relative to the active worktree (forward slashes), and the exact
one-based inclusive line numbers from the current file. Use JSON string quoting
for title, body and file. Omit end for a single line and priority when it does
not apply. Priority ranges from 0 to 3. Only annotate files you have inspected.
"""

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DIRECTIVE = re.compile(r"^ {0,3}::code-comment\{(.+)\}[ \t]*$")
_ATTRIBUTE = re.compile(r'([a-z]+)\s*=\s*("(?:[^"\\]|\\.)*"|[0-9]{1,9})')
_FIELDS = {"title", "body", "file", "start", "end", "priority"}
_MAX_COMMENTS = 20
_MAX_COMMENT_BYTES = 48 * 1024


def collect_assistant_comments(text: str, worktree: str) -> list[dict]:
    """Read the file revisions addressed by valid, standalone comments.

    Args:
        text: Completed assistant response.
        worktree: Trusted run workspace root captured for this response.

    Returns:
        Comments that can be anchored to an existing source file and line.
    """
    if "::code-comment{" not in text:
        return []
    try:
        root = Path(worktree).resolve(strict=True)
    except (OSError, ValueError, RuntimeError):
        return []
    comments = []
    bytes_remaining = _MAX_COMMENT_BYTES
    snapshots: dict[Path, tuple[str, int] | None] = {}
    fence = ""
    seen: set[str] = set()
    for line in text.replace("\r\n", "\n").split("\n"):
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            continue
        match = _DIRECTIVE.fullmatch(line)
        directive = line.strip()
        if not match or len(line) > 4096 or directive in seen:
            continue
        seen.add(directive)
        if len(seen) > _MAX_COMMENTS:
            break

        attrs = {}
        position = 0
        try:
            for attribute in _ATTRIBUTE.finditer(match[1]):
                key, value = attribute.groups()
                gap = match[1][position : attribute.start()]
                if (
                    gap.strip()
                    or (position and not gap)
                    or key in attrs
                    or key not in _FIELDS
                ):
                    break
                attrs[key] = json.loads(value) if value.startswith('"') else int(value)
                position = attribute.end()
            else:
                if not match[1][position:].strip():
                    comment = _resolve_comment(attrs, root, snapshots)
                    if comment is not None:
                        comment["directive"] = directive
                        size = len(
                            json.dumps(comment, ensure_ascii=False).encode("utf-8")
                        )
                        if size > bytes_remaining:
                            break
                        comments.append(comment)
                        bytes_remaining -= size
        except (OSError, ValueError, RuntimeError):
            continue
    return comments


def _resolve_comment(
    attrs: dict,
    root: Path,
    snapshots: dict[Path, tuple[str, int] | None],
) -> dict | None:
    """Validate one comment and anchor it to the current preview revision.

    Args:
        attrs: Attributes parsed from one assistant directive.
        root: Canonical run workspace root.
        snapshots: Revisions and line counts already read for this response.

    Returns:
        A comment with a validated file anchor, or None when invalid.
    """
    title, body, file = (attrs.get(key) for key in ("title", "body", "file"))
    if not all(
        isinstance(value, str) and value.strip() for value in (title, body, file)
    ):
        return None
    start = attrs.get("start")
    end = attrs.get("end", start)
    priority = attrs.get("priority")
    if not isinstance(start, int) or not isinstance(end, int) or not 1 <= start <= end:
        return None
    if priority is not None and (
        not isinstance(priority, int) or not 0 <= priority <= 3
    ):
        return None
    if len(title) > 160 or len(body) > 2000 or any(ord(char) < 32 for char in file):
        return None

    candidate = Path(file)
    try:
        relative = candidate.relative_to(root) if candidate.is_absolute() else candidate
    except ValueError:
        return None
    if ":" in str(relative) or any(
        part.casefold() == ".git" for part in relative.parts
    ):
        return None
    if ".." in relative.parts:
        return None
    try:
        path = (root / relative).resolve(strict=True)
        resolved_relative = path.relative_to(root)
    except (OSError, ValueError, RuntimeError):
        return None
    if not resolved_relative.parts or any(
        part.casefold() == ".git" for part in resolved_relative.parts
    ):
        return None
    if path not in snapshots:
        snapshots[path] = None
        try:
            file_stat = path.stat()
        except (OSError, RuntimeError):
            return None
        if stat.S_ISREG(file_stat.st_mode):
            snapshot = build_file_response(path, file_st=file_stat)
            content = snapshot.get("content")
            if isinstance(content, str):
                line_count = content.count("\n") + int(not content.endswith("\n"))
                snapshots[path] = (snapshot["revision"], line_count)
    anchor = snapshots[path]
    if anchor is None or end > anchor[1]:
        return None
    return {
        "title": title.strip(),
        "body": body.strip(),
        "path": str(path),
        "file": path.relative_to(root).as_posix(),
        "start_line": start,
        "end_line": end,
        "priority": priority,
        "revision": anchor[0],
    }
