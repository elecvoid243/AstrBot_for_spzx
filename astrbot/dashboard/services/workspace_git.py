"""Git workspace operations for ChatUI sessions."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrbot.core.git_exec import (
    GIT_DEFAULT_TIMEOUT_SECONDS,
    GIT_PROBE_TIMEOUT_SECONDS,
    GIT_REMOTE_TIMEOUT_SECONDS,
    GIT_STASH_TIMEOUT_SECONDS,
    run_git_async,
)
from astrbot.core.git_remote import (
    classify_remote_error,
    is_already_up_to_date,
    is_everything_up_to_date,
    is_valid_remote_name,
    is_valid_remote_url,
    mask_remote_url,
    parse_upstream,
    read_current_branch,
    read_head_sha,
    read_remote_url,
    read_upstream,
)
from astrbot.core.git_workspace import GitWorkspace
from astrbot.core.utils.astrbot_path import (
    get_astrbot_data_path,
    get_astrbot_temp_path,
)
from astrbot.core.workspace import (
    WorkspaceUnavailable,
    parse_webchat_umo,
    resolve_run_workspace,
)
from astrbot.core.workspace_file_preview import (
    DEFAULT_TEXT_FILE_FORMAT,
    decode_text_bytes,
    detect_text_format,
    encode_content,
)

logger = logging.getLogger(__name__)

MAX_PARAM_LENGTH = 512
MAX_FILES = 1000

# Diff endpoint limits.
MAX_GIT_DIFF_BYTES = 1 * 1024 * 1024
MAX_FILE_DIFF_BYTES = 256 * 1024
DEFAULT_PAGE_LIMIT = 200
MAX_PAGE_LIMIT = 1000
VALID_DIFF_SCOPES = frozenset({"unstaged", "staged", "all"})
SCOPE_GIT_ARGS: dict[str, list[str]] = {
    "unstaged": [],
    "staged": ["--cached"],
    "all": ["HEAD"],
}
DEFAULT_DIFF_SCOPE = "unstaged"

# Log endpoint limits.
MAX_LOG_N = 200
DEFAULT_LOG_N = 20
MAX_LOG_BYTES = 1 * 1024 * 1024
LOG_FORMAT = (
    "%H%x00%h%x00%an%x00%ae%x00%cn%x00%ce%x00%aI%x00%cI%x00%s%x00%b%x00%P"
    "%x00@@SPREC_END@@"
)
TAG_REF_FORMAT = "%(refname:short)%00%(objectname)%00%(*objectname)"
SENTINEL_END = "@@SPREC_END@@"

# Show endpoint limits.
MAX_SHOW_BYTES = 1 * 1024 * 1024
MAX_SHOW_FILE_BYTES = 256 * 1024
MAX_BASE_BLOB_BYTES = 1 * 1024 * 1024
MAX_SHOW_FULL_PATCH_BYTES = 256 * 1024
MAX_FILES_DEFAULT = 500
MAX_FILES_LIMIT = 2000
SHOW_FORMAT = "%H%x00%P%x00%an%x00%ae%x00%aI%x00%s%x00%b%x00@@SPREC_END@@"

# Stats endpoint limits.
MAX_COMMITS_DEFAULT = 5000
MAX_COMMITS_HARD = 20000
TOP_FILES_DEFAULT = 10
TOP_FILES_HARD = 50
MAX_STATS_BYTES = 8 * 1024 * 1024
STATS_SENTINEL = "@@STATS@@"
STATS_PRETTY = f"tformat:{STATS_SENTINEL}%x00%aI"

# File endpoints.
MAX_FILE_BLOB_BYTES = 1 * 1024 * 1024
HEAD_BYTES = 8000
MAX_PATCH_BYTES = 1 * 1024 * 1024
NO_STORE = {"Cache-Control": "no-store"}

# Local write endpoints.
MAX_COMMIT_MESSAGE_LENGTH = 8192
MAX_STAGE_FILES = 100
STAGE_STDERR_TRUNCATE_BYTES = 1024
COMMIT_STDERR_TRUNCATE_BYTES = 4096
GIT_INIT_STDERR_TRUNCATE_BYTES = 4096
DISCARD_HUNK_MAX_PATCH_BYTES = 256 * 1024

# History, conflict, stash and tag endpoints.
MAX_SQUASH_COMMITS = 100
MAX_STASHES = 50
MAX_TAG_LENGTH = 256
MAX_CONFLICT_CONTENT_BYTES = 1 * 1024 * 1024
MAX_HUNK_FILES = 20
MAX_CONFLICT_FILE_BYTES = 1 * 1024 * 1024
MAX_THREE_WAY_BYTES = 1 * 1024 * 1024
STASH_LIST_FORMAT = "%gd%x00%H%x00%ct%x00%s"
VALID_RESET_MODES = ("soft", "mixed", "hard")
_CONTINUE_COMMANDS: dict[str, list[str]] = {
    "cherry_pick": ["cherry-pick", "--continue", "--no-edit"],
    "revert": ["revert", "--continue", "--no-edit"],
    "rebase": [
        "-c",
        "core.editor=true",
        "-c",
        "sequence.editor=true",
        "rebase",
        "--continue",
    ],
}
_ABORT_COMMANDS: dict[str, list[str]] = {
    "merge": ["merge", "--abort"],
    "cherry_pick": ["cherry-pick", "--abort"],
    "revert": ["revert", "--abort"],
    "rebase": ["rebase", "--abort"],
}
_SENTINEL_BY_OPERATION = {
    "merge": "MERGE_HEAD",
    "cherry_pick": "CHERRY_PICK_HEAD",
    "revert": "REVERT_HEAD",
    "rebase": "REBASE_HEAD",
}
_UNMERGED_XY = frozenset({"UU", "AA", "DD", "AU", "UA", "DU", "UD"})

_STAGED_X = frozenset({"M", "A", "D", "R", "C", "T"})
_WORKTREE_Y = frozenset({"M", "A", "D", "R", "C", "T"})
_X_TRULY_STAGED = frozenset({"M", "D", "R", "C", "T"})
_CONFLICT_CHARS = frozenset({"U", "A", "D"})

_ISO_PARAM_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}([+-]\d{2}:?\d{2}|Z)?)?$"
)
_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})T\d{2}:\d{2}:\d{2}")
_TAG_REF_RE = re.compile(r"^[0-9a-f]{40}$")
_NAME_STATUS_RE = re.compile(
    r"^(?P<status>[AMDRCT])(?P<sim>\d{1,3})?\t(?P<old>[^\t\n]+)"
    r"(?:\t(?P<new>[^\t\n]+))?$"
)
_NUMSTAT_RE = re.compile(
    r"^(?P<add>\d+|-)\t(?P<del>\d+|-)\t(?P<old>[^\t\n]+)"
    r"(?:\t(?P<new>[^\t\n]+))?$"
)
_REMOTE_URL_SUFFIX_RE = re.compile(r"\s+\((?:fetch|push)\)$")
_PATCH_DIFF_HEADER_RE = re.compile(
    r"^diff --git a/(?P<a>\S+) b/(?P<b>\S+)$", re.MULTILINE
)
_PATCH_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.MULTILINE)
_PATCH_BINARY_RE = re.compile(r"^Binary files .* differ$", re.MULTILINE)
_FOR_EACH_REF_FORMAT = (
    "%(if)%(HEAD)%(then)*%(else) %(end)"
    "%(refname:short)%09%(objectname:short)%09"
    "%(upstream:short)%09%(upstream:track)"
)


@dataclass
class WorkspaceGitError(Exception):
    """A request outside the authorized workspace or its owned session."""

    message: str = "Resource is unavailable"
    status_code: int = 403


@dataclass
class GitHttpResult:
    """Status, response body and headers for one Git request."""

    status_code: int = 200
    body: dict[str, Any] | None = None
    headers: dict[str, str] = field(default_factory=dict)


def _make_envelope(
    *,
    success: bool,
    reason: str | None = None,
    stderr: str = "",
    elapsed_ms: int = 0,
    **fields: Any,
) -> dict[str, Any]:
    """Build the existing Dashboard Git response envelope."""
    return {
        "status": "ok",
        "data": {
            "success": success,
            **fields,
            "reason": None if success else reason,
            "stderr": stderr,
            "elapsed_ms": elapsed_ms,
        },
    }


def _cache_headers(etag: str | None) -> dict[str, str]:
    """Build shared private revalidation headers."""
    headers: dict[str, str] = {
        "Cache-Control": "private, must-revalidate",
        "Vary": "Cookie",
    }
    if etag:
        headers["ETag"] = etag
    return headers


def _parse_tristate_bool(raw: str | None) -> bool | None:
    """Parse the all/topo boolean query values or return None when invalid."""
    value = (raw or "").strip().lower()
    if value in ("1", "true"):
        return True
    if value in ("", "0", "false"):
        return False
    return None


def _classify_file_scope(x_status: str, y_status: str) -> str:
    """Classify a porcelain status pair using the existing scope names."""
    if x_status == "?" and y_status == "?":
        return "untracked"
    if x_status in _CONFLICT_CHARS and y_status in _CONFLICT_CHARS:
        return "conflict"
    if x_status == " " and y_status == "A":
        return "intent_to_add"
    is_staged = x_status in _STAGED_X
    is_worktree = y_status in _WORKTREE_Y
    if is_staged and is_worktree:
        return "modified_both"
    if is_staged:
        return "staged"
    if is_worktree:
        return "unstaged"
    return "unstaged"


def _parse_porcelain_v1_z(porcelain: str) -> list[dict[str, Any]]:
    """Parse NUL-delimited porcelain v1 records."""
    files: list[dict[str, Any]] = []
    records = porcelain.split("\0")
    cursor = 0
    while cursor < len(records):
        record = records[cursor]
        cursor += 1
        if not record:
            continue
        if len(record) < 4 or record[2] != " ":
            continue
        x_status = record[0]
        y_status = record[1]
        path = record[3:]
        if not path:
            continue
        if x_status in ("R", "C") or y_status in ("R", "C"):
            if cursor >= len(records) or not records[cursor]:
                continue
            cursor += 1
        files.append(
            {
                "path": path,
                "x_status": x_status,
                "y_status": y_status,
                "scope": _classify_file_scope(x_status, y_status),
            }
        )
        if len(files) >= MAX_FILES:
            break
    return files


def _parse_ahead_behind(output: str) -> tuple[int, int]:
    """Parse Git's ahead/behind count output."""
    parts = output.split("\t")
    if len(parts) < 2:
        return 0, 0
    try:
        return int(parts[0].strip() or "0"), int(parts[1].strip() or "0")
    except ValueError:
        return 0, 0


def _parse_raw_numstat_z(metadata_output: str) -> list[dict[str, Any]]:
    """Parse combined raw and numstat NUL-delimited diff records."""
    tokens = metadata_output.split("\0")
    cursor = 0
    raw_files: list[dict[str, Any]] = []
    while cursor < len(tokens) and tokens[cursor].startswith(":"):
        header = tokens[cursor]
        cursor += 1
        fields = header.split()
        if len(fields) != 5 or not fields[4]:
            raise ValueError(f"Invalid raw metadata header: {header!r}")
        raw_status = fields[4][0]
        status = raw_status if raw_status in {"A", "D", "R", "C"} else "M"
        if raw_status in {"R", "C"}:
            if cursor + 1 >= len(tokens):
                raise ValueError("Missing rename or copy path fields")
            source_path = tokens[cursor]
            path = tokens[cursor + 1]
            cursor += 2
            if not source_path or not path:
                raise ValueError("Empty rename or copy path field")
        else:
            if cursor >= len(tokens):
                raise ValueError("Missing raw metadata path field")
            path = tokens[cursor]
            cursor += 1
            if not path:
                raise ValueError("Empty raw metadata path field")
        raw_files.append({"path": path, "status": status})

    counts_by_path: dict[str, tuple[int, int]] = {}
    binary_by_path: dict[str, bool] = {}
    while cursor < len(tokens):
        record = tokens[cursor]
        cursor += 1
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            raise ValueError(f"Invalid numstat record: {record!r}")
        add_raw, delete_raw, path = parts
        if not path:
            if cursor + 1 >= len(tokens):
                raise ValueError("Missing numstat rename or copy path fields")
            source_path = tokens[cursor]
            path = tokens[cursor + 1]
            cursor += 2
            if not source_path or not path:
                raise ValueError("Empty numstat rename or copy path field")
        try:
            additions = 0 if add_raw == "-" else int(add_raw)
            deletions = 0 if delete_raw == "-" else int(delete_raw)
        except ValueError as exc:
            raise ValueError(f"Invalid numstat counts: {record!r}") from exc
        counts_by_path[path] = (additions, deletions)
        binary_by_path[path] = add_raw == "-" and delete_raw == "-"
    return [
        {
            "path": item["path"],
            "status": item["status"],
            "additions": counts_by_path.get(item["path"], (0, 0))[0],
            "deletions": counts_by_path.get(item["path"], (0, 0))[1],
            "is_binary": binary_by_path.get(item["path"], False),
        }
        for item in raw_files
    ]


def _build_stat_text(files_changed: list[dict[str, Any]]) -> str:
    """Build the legacy diff stat summary text."""
    if not files_changed:
        return ""
    max_path_len = max(len(f["path"]) for f in files_changed)
    max_change_len = max(
        len(str(f["additions"] + f["deletions"])) for f in files_changed
    )
    lines: list[str] = []
    total_add = 0
    total_del = 0
    for f in files_changed:
        total = f["additions"] + f["deletions"]
        add = f["additions"]
        delete = f["deletions"]
        bar = "+" * min(add, 50) + "-" * min(delete, 50)
        if not bar:
            bar = "|"
        lines.append(f" {f['path']:<{max_path_len}} | {total:>{max_change_len}} {bar}")
        total_add += add
        total_del += delete
    if len(files_changed) == 1:
        summary = (
            f" 1 file changed, {total_add} insertions(+), {total_del} deletions(-)"
        )
    else:
        summary = (
            f" {len(files_changed)} files changed, "
            f"{total_add} insertions(+), {total_del} deletions(-)"
        )
    return "\n".join(lines) + "\n" + summary


def _parse_for_each_ref(raw: str) -> list[dict[str, Any]]:
    """Parse for-each-ref branch rows preserving the current marker."""
    result: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        line_clean = line.rstrip("\r\n")
        parts = line_clean.split("\t")
        if len(parts) < 2:
            continue
        name_part = parts[0]
        is_current = name_part.startswith("*")
        name = name_part[1:].strip()
        sha = parts[1].strip() if len(parts) > 1 else ""
        upstream = parts[2].strip() if len(parts) > 2 else ""
        upstream_track = parts[3].strip() if len(parts) > 3 else ""
        result.append(
            {
                "name": name,
                "sha": sha,
                "upstream": upstream,
                "upstream_track": upstream_track,
                "current": is_current,
                "remote": name.startswith("origin/") or name.startswith("remotes/"),
            }
        )
    return result


def _parse_tag_refs(raw: str) -> list[dict[str, Any]]:
    """Parse tags from the NUL-delimited for-each-ref format."""
    tags: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x00")
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        obj = parts[1].strip()
        peeled = parts[2].strip() if len(parts) > 2 else ""
        sha = peeled or obj
        if not name or len(sha) != 40:
            continue
        tags.append(
            {"name": name, "sha": sha, "annotated": bool(peeled and peeled != obj)}
        )
    return tags


def _parse_remote_verbose(stdout: str) -> list[dict[str, str]]:
    """Parse git remote -v into name/url pairs sorted by name."""
    by_name: dict[str, str] = {}
    for line in stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        url_part = parts[1].strip()
        if not name or not url_part:
            continue
        url = _REMOTE_URL_SUFFIX_RE.sub("", url_part)
        if not url:
            continue
        is_fetch = "(fetch)" in url_part
        if name in by_name:
            if is_fetch:
                by_name[name] = url
        else:
            by_name[name] = url
    return [{"name": n, "url": by_name[n]} for n in sorted(by_name)]


def _validate_repo_relative_file(file_path: str, repo_root: Path) -> str | None:
    """Validate a repository-relative path inside the project subdirectory."""
    if not file_path:
        return "path_unsafe"
    file_path = file_path.replace("\\", "/")
    if file_path.startswith("/"):
        return "path_unsafe"
    if ".." in file_path.split("/"):
        return "path_unsafe"
    root_resolved = repo_root.resolve()
    target = (root_resolved / file_path).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError:
        return "path_unsafe"
    if any(part == ".git" for part in target.parts):
        return "path_unsafe"
    real = os.path.realpath(target)
    if os.path.normcase(real) != os.path.normcase(str(target)):
        return "path_unsafe"
    return None


def _empty_diff_envelope(
    umo: str | None,
    reason: str,
    directory: str | None = None,
    stderr: str = "",
    elapsed_ms: int = 0,
) -> dict[str, Any]:
    """Build the legacy diff failure envelope."""
    return {
        "status": "ok",
        "data": {
            "loaded": False,
            "directory": directory,
            "umo": umo,
            "reason": reason,
            "files_changed": [],
            "elapsed_ms": elapsed_ms,
        },
    }


@dataclass
class ConflictHunk:
    """One conflict-marker region parsed from a conflicted file.

    Attributes:
        index: Zero-based hunk ordinal within the file.
        start_line: One-based line number of the opening marker.
        end_line: One-based line number of the closing marker.
        ours: Text between the opening marker and the base or separator.
        theirs: Text between the separator and the closing marker.
        base: Base text for diff3 conflicts, otherwise None.
        ours_label: Label after the opening marker.
        theirs_label: Label after the closing marker.
    """

    index: int
    start_line: int
    end_line: int
    ours: str
    theirs: str
    base: str | None
    ours_label: str
    theirs_label: str


@dataclass
class _PatchMeta:
    """Parsed metadata for one single-file unified patch.

    Attributes:
        hunk_count: Number of hunk headers present in a valid patch.
        source_path: Path from the `a/` diff header.
        target_path: Path from the `b/` diff header.
        err: Reason code on validation failure, otherwise None.
    """

    hunk_count: int = 0
    source_path: str = ""
    target_path: str = ""
    err: str | None = None


def _is_valid_ref_name(ref: str | None) -> bool:
    """Validate a Git ref or revision expression for local writes.

    Allows branch names, tag names, short or full commit SHAs and
    HEAD revision expressions. Rejects values that Git check-ref-format
    or local mutation arguments cannot safely accept.

    Args:
        ref: Caller-supplied reference or revision.

    Returns:
        True when the value is safe to pass to a branch command.
    """
    if not ref or not isinstance(ref, str):
        return False
    if len(ref) > 1024:
        return False
    is_head_expr = ref == "HEAD" or ref.startswith(("HEAD~", "HEAD^"))
    forbidden = set(
        " ~^:?*[\\\x00\x01\x02\x03\x04\x05\x06\x07"
        "\x08\x09\x0a\x0b\x0c\x0d\x0e\x0f"
        "\x10\x11\x12\x13\x14\x15\x16\x17"
        "\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f"
    )
    if is_head_expr:
        forbidden -= {"~", "^"}
    if any(char in forbidden for char in ref):
        return False
    if ".." in ref or ref.startswith("-") or "@{" in ref:
        return False
    return not (ref.endswith(".") or ref.endswith(".lock") or ref.endswith("/"))


def _classify_commit_error(stderr: str) -> str:
    """Map git commit stderr text to the existing reason codes."""
    text = (stderr or "").lower()
    if any(
        keyword in text
        for keyword in (
            "pre-commit hook",
            "commit-msg hook",
            "hook declined",
            "hook script",
            "hook failed",
            "rejected by hook",
        )
    ):
        return "hook_rejected"
    if any(
        keyword in text
        for keyword in (
            "please tell me who you are",
            "author identity unknown",
            "please set your name and email",
            "'git config user.email'",
            "empty ident name",
            "empty ident",
        )
    ):
        return "identity_not_set"
    if any(
        keyword in text
        for keyword in (
            "nothing to commit",
            "no changes added to commit",
            "your branch is up to date",
        )
    ):
        return "nothing_to_commit"
    return "git_error"


def _classify_switch_stderr(stderr: str) -> str:
    """Map git switch failure output to the existing reason codes."""
    text = (stderr or "").lower()
    if "already exists" in text:
        return "branch_exists"
    if "invalid reference" in text or "did not match" in text or "not found" in text:
        return "branch_not_found"
    if "your local changes" in text or "would be overwritten" in text:
        return "worktree_dirty"
    if "not a valid branch name" in text:
        return "invalid_branch"
    return "git_error"


def _classify_apply_failure(stderr: str) -> str:
    """Map git apply --check failure output to the existing reason codes."""
    text = (stderr or "").lower()
    if "corrupt patch" in text or "unable to read" in text:
        return "patch_malformed"
    if (
        "patch does not apply" in text
        or "context does not match" in text
        or "whitespace" in text
        or "trailing whitespace" in text
        or "indent" in text
        or "no such line" in text
    ):
        return "patch_check_failed"
    return "git_error"


def _classify_merge_stderr(stderr: str, stdout: str = "") -> str:
    """Map git merge failure output to the existing reason codes."""
    combined = f"{stderr} {stdout}".lower()
    if "already up to date" in combined or "already up-to-date" in combined:
        return "merge_already_up_to_date"
    if "conflict" in combined:
        return "merge_conflict"
    if "unrelated histories" in combined:
        return "unrelated_histories"
    if "not something we can merge" in combined or "unknown revision" in combined:
        return "ref_not_found"
    if "your local changes" in combined or "would be overwritten" in combined:
        return "worktree_dirty"
    classified = _classify_commit_error(stderr)
    return classified if classified != "git_error" else "git_error"


def _classify_cherry_pick_stderr(stderr: str) -> str:
    """Map git cherry-pick failure output to the existing reason codes."""
    text = (stderr or "").lower()
    if "conflict" in text:
        return "cherry_pick_conflict"
    if "empty commit" in text or "now empty" in text:
        return "cherry_pick_empty"
    if "bad object" in text or "unknown revision" in text:
        return "commit_not_found"
    if "your local changes" in text or "would be overwritten" in text:
        return "worktree_dirty"
    classified = _classify_commit_error(stderr)
    return classified if classified != "git_error" else "git_error"


def _classify_revert_stderr(stderr: str) -> str:
    """Map git revert failure output to the existing reason codes."""
    classified = _classify_commit_error(stderr)
    if classified != "git_error":
        return classified
    text = (stderr or "").lower()
    if "merge conflict" in text or "conflict" in text:
        return "revert_conflict"
    if "nothing to revert" in text or "no changes" in text:
        return "nothing_to_revert"
    if "your local changes" in text or "would be overwritten" in text:
        return "worktree_dirty"
    return "git_error"


def _classify_reset_stderr(stderr: str) -> str:
    """Map git reset failure output to the existing reason codes."""
    text = (stderr or "").lower()
    if (
        "middle of a merge" in text
        or "middle of a cherry-pick" in text
        or "middle of a revert" in text
        or "you need to resolve your current index first" in text
    ):
        return "operation_in_progress"
    return "git_error"


def _classify_tag_error(stderr: str) -> str:
    """Map git tag failure output to the existing reason codes."""
    text = (stderr or "").lower()
    if "already exists" in text:
        return "tag_already_exists"
    if "not a valid tag name" in text:
        return "invalid_param"
    if (
        "is not a valid" in text
        or "failed to resolve" in text
        or "unknown revision" in text
    ):
        return "ref_not_found"
    return "git_error"


def _parse_conflict_hunks(content: str) -> list[ConflictHunk]:
    """Parse standard and diff3 conflict markers from file content.

    Args:
        content: Decoded conflict-affected text.

    Returns:
        Conflict hunks in file order, or an empty list for binary content
        without markers.
    """
    if not content or "\x00" in content:
        return []
    lines = content.split("\n")
    hunks: list[ConflictHunk] = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        if not line.startswith("<<<<<<< "):
            index += 1
            continue
        ours_label = line[8:].strip()
        start_line = index + 1
        ours_parts: list[str] = []
        base_parts: list[str] = []
        theirs_parts: list[str] = []
        base: str | None = None
        theirs_label = ""
        state = "ours"
        cursor = index + 1
        while cursor < total:
            current = lines[cursor]
            if current.startswith("||||||| ") and state == "ours":
                state = "base"
                cursor += 1
                continue
            if current.startswith("=======") and state in ("ours", "base"):
                if state == "base":
                    base = "".join(base_parts)
                state = "theirs"
                cursor += 1
                continue
            if current.startswith(">>>>>>> "):
                theirs_label = current[8:].strip()
                hunks.append(
                    ConflictHunk(
                        index=len(hunks),
                        start_line=start_line,
                        end_line=cursor + 1,
                        ours="".join(ours_parts),
                        theirs="".join(theirs_parts),
                        base=base,
                        ours_label=ours_label,
                        theirs_label=theirs_label,
                    )
                )
                index = cursor + 1
                break
            if state == "ours":
                ours_parts.append(current + "\n")
            elif state == "base":
                base_parts.append(current + "\n")
            elif state == "theirs":
                theirs_parts.append(current + "\n")
            cursor += 1
        else:
            index += 1
    return hunks


def _rebuild_file_from_hunks(
    original_lines: list[str],
    hunks: list[ConflictHunk],
    choices: dict[int, str],
) -> str | None:
    """Rebuild conflict-marker text by replacing resolved hunks.

    Args:
        original_lines: File lines from splitting decoded content on newlines.
        hunks: Parsed conflict hunks.
        choices: Mapping of hunk index to ours, theirs or base.

    Returns:
        Rebuilt text, or None when any hunk has no choice.
    """
    for hunk in hunks:
        if hunk.index not in choices:
            return None
    output_parts: list[str] = []
    line_idx = 0
    for hunk in sorted(hunks, key=lambda item: item.start_line):
        hunk_start = hunk.start_line - 1
        hunk_end = hunk.end_line
        while line_idx < hunk_start and line_idx < len(original_lines):
            output_parts.append(original_lines[line_idx] + "\n")
            line_idx += 1
        choice = choices[hunk.index]
        if choice == "ours":
            output_parts.append(hunk.ours)
        elif choice == "theirs":
            output_parts.append(hunk.theirs)
        elif choice == "base" and hunk.base is not None:
            output_parts.append(hunk.base)
        line_idx = hunk_end
    while line_idx < len(original_lines):
        output_parts.append(original_lines[line_idx] + "\n")
        line_idx += 1
    result = "".join(output_parts)
    if result.endswith("\n") and original_lines and original_lines[-1] == "":
        result = result[:-1]
    return result


def _parse_stash_numstat_lines(
    stdout: str, *, untracked: bool
) -> list[dict[str, object]]:
    """Parse stash numstat lines into file change entries.

    Args:
        stdout: Git numstat output.
        untracked: Whether entries come from the untracked stash commit.

    Returns:
        File entries with path and optional addition/deletion counts.
    """
    files: list[dict[str, object]] = []
    for line in stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 3 or not parts[2]:
            continue
        add_raw, delete_raw, path = parts
        files.append(
            {
                "path": path,
                "additions": int(add_raw) if add_raw.isdigit() else None,
                "deletions": int(delete_raw) if delete_raw.isdigit() else None,
                "untracked": untracked,
            }
        )
    return files


def _parse_stash_list(stdout: str) -> list[dict[str, object]]:
    """Parse git stash list rows into indexed entries."""
    entries: list[dict[str, object]] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        fields = line.split("\x00", 3)
        if len(fields) < 4:
            continue
        ref, sha, timestamp_raw, message = fields
        try:
            timestamp = int(timestamp_raw)
        except ValueError:
            timestamp = 0
        entries.append(
            {
                "index": 0,
                "ref": ref,
                "sha": sha,
                "timestamp": timestamp,
                "message": message,
            }
        )
    for index, entry in enumerate(entries):
        entry["index"] = index
    return entries


def _parse_patch_header(patch_text: str, expected_file: str) -> _PatchMeta:
    """Validate one single-file patch before reverse-applying it.

    Args:
        patch_text: Unified diff text supplied by the caller.
        expected_file: Repository-relative path requested by the caller.

    Returns:
        Parsed patch metadata, or validation failure reason.
    """
    if not patch_text or not expected_file:
        return _PatchMeta(err="patch_malformed")
    diff_headers = list(_PATCH_DIFF_HEADER_RE.finditer(patch_text))
    if not diff_headers:
        return _PatchMeta(err="patch_malformed")
    if len(diff_headers) > 1:
        return _PatchMeta(err="multi_file_patch")
    first = diff_headers[0]
    source = first.group("a")
    target = first.group("b")
    for patch_path in (source, target):
        if ".." in patch_path.split("/"):
            return _PatchMeta(err="patch_unsafe_path")
        if patch_path.startswith(("/", "\\")):
            return _PatchMeta(err="patch_unsafe_path")
        if any(seg == ".git" for seg in patch_path.split("/")):
            return _PatchMeta(err="patch_unsafe_path")
    if target.strip() != expected_file.strip():
        return _PatchMeta(err="patch_file_mismatch")
    if _PATCH_BINARY_RE.search(patch_text):
        return _PatchMeta(err="patch_binary")
    hunk_matches = list(_PATCH_HUNK_HEADER_RE.finditer(patch_text))
    if not hunk_matches:
        return _PatchMeta(err="patch_malformed")
    return _PatchMeta(
        hunk_count=len(hunk_matches),
        source_path=source,
        target_path=target,
    )


def _make_file_restore_envelope(
    *,
    restored: bool,
    umo: str | None,
    file: str,
    directory: str | None,
    scope: str = "unstaged",
    reason: str | None = None,
    stderr: str = "",
    elapsed_ms: int = 0,
) -> dict[str, Any]:
    """Build the legacy file-restore result shape."""
    return {
        "status": "ok",
        "data": {
            "restored": restored,
            "directory": directory,
            "umo": umo,
            "worktree": directory,
            "file": file,
            "scope": scope,
            "elapsed_ms": elapsed_ms,
            "stderr": stderr,
            "reason": None if restored else reason,
        },
    }


def _make_file_discard_hunk_envelope(
    *,
    discarded: bool,
    umo: str | None,
    file: str,
    directory: str | None,
    scope: str = "unstaged",
    hunks: int = 0,
    patch_sha: str = "",
    reason: str | None = None,
    stderr: str = "",
    elapsed_ms: int = 0,
) -> dict[str, Any]:
    """Build the legacy file-discard-hunk result shape."""
    return {
        "status": "ok",
        "data": {
            "discarded": discarded,
            "directory": directory,
            "umo": umo,
            "worktree": directory,
            "file": file,
            "scope": scope,
            "hunks_reverted": hunks if discarded else 0,
            "patch_sha256": patch_sha,
            "elapsed_ms": elapsed_ms,
            "stderr": "" if discarded else stderr,
            "reason": None if discarded else reason,
        },
    }


class WorkspaceGitService:
    """Resolve owned workspaces and serve Git operations."""

    def __init__(self, db: Any, config: Any = None) -> None:
        """Store the ownership database and optional active configuration.

        Args:
            db: Production account/session database.
            config: Active AstrBot configuration mapping for Git overrides.
        """
        self.db = db
        self.config = config

    async def _require_owned_origin(self, owner: str, umo: str) -> None:
        """Verify the exact origin belongs to the authenticated account."""
        parsed = parse_webchat_umo(umo)
        if parsed is None or parsed[0] != owner:
            raise WorkspaceGitError("Permission denied", 403)
        _, resource_id = parsed
        session = await self.db.get_platform_session_by_id(resource_id)
        if session is not None:
            if session.creator != owner or session.platform_id != "webchat":
                raise WorkspaceGitError("Permission denied", 403)
            kind = "GroupMessage" if session.is_group else "FriendMessage"
            if umo != f"webchat:{kind}:webchat!{owner}!{resource_id}":
                raise WorkspaceGitError("Permission denied", 403)
            return
        thread = await self.db.get_webchat_thread_by_id(resource_id)
        if thread is None or thread.creator != owner:
            raise WorkspaceGitError("Permission denied", 403)
        if umo != f"webchat:FriendMessage:webchat!{owner}!{resource_id}":
            raise WorkspaceGitError("Permission denied", 403)

    async def _workspace_root(
        self,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None,
    ) -> Path:
        """Resolve the owned session's canonical Git working directory."""
        await self._require_owned_origin(owner, umo)
        try:
            selected = await resolve_run_workspace(umo, self.db)
        except (WorkspaceUnavailable, ValueError, OSError, RuntimeError) as exc:
            raise WorkspaceGitError("Workspace is unavailable", 403) from exc
        root = selected.cwd
        if worktree is not None:
            if not isinstance(worktree, str) or not worktree.strip():
                raise WorkspaceGitError("Invalid worktree", 403)
            tree = Path(worktree)
            if tree != root:
                if role != "admin" or not selected.project_id:
                    raise WorkspaceGitError("Worktree selection is unavailable", 403)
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
                    raise WorkspaceGitError("Worktree is unavailable", 403) from exc
        if not root.is_dir():
            raise WorkspaceGitError("Workspace is unavailable", 403)
        return root.resolve()

    async def _probe_repo(self, root: Path) -> tuple[str | None, str]:
        """Probe whether the owned directory is inside a Git work tree."""
        probe = await run_git_async(
            root,
            "rev-parse",
            "--is-inside-work-tree",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if probe.get("ok") and str(probe.get("stdout", "")).strip() == "true":
            return None, ""
        if probe.get("missing"):
            return "git_unavailable", probe.get("error", "")
        if not probe.get("ok"):
            combined = (
                str(probe.get("stderr", "")) + str(probe.get("error", ""))
            ).lower()
            if "not a git repository" in combined:
                return "not_a_git_repo", str(probe.get("stderr", ""))
            return "git_error", str(probe.get("stderr", "") or probe.get("error", ""))
        return "not_a_git_repo", ""

    async def _git_porcelain_paths(self, root: Path) -> tuple[str, str, str]:
        """Collect unstaged, staged and untracked path listings for ETags."""
        prefix = ("-c", "color.ui=never")
        r1 = await run_git_async(
            root,
            *prefix,
            "diff-files",
            "--name-only",
            "-z",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        r2 = await run_git_async(
            root,
            *prefix,
            "diff-index",
            "--cached",
            "--name-only",
            "-z",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        r3 = await run_git_async(
            root,
            *prefix,
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
            "-u",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        return (
            str(r1.get("stdout", "")) if r1.get("ok") else "",
            str(r2.get("stdout", "")) if r2.get("ok") else "",
            str(r3.get("stdout", "")) if r3.get("ok") else "",
        )

    async def _compute_git_etag(
        self, root: Path, *, extra_inputs: tuple[str, ...] = ()
    ) -> str:
        """Compute a weak worktree ETag including changed path metadata."""
        head_sha = "no-head"
        head_result = await run_git_async(
            root,
            "rev-parse",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if head_result.get("ok") and head_result.get("stdout"):
            head_sha = str(head_result["stdout"]).strip()
        wt_mtime = 0
        try:
            wt_mtime = int(root.stat().st_mtime)
        except OSError:
            pass
        unstaged, staged, untracked = await self._git_porcelain_paths(root)
        path_stats: list[str] = []
        for blob in (unstaged, staged, untracked):
            for name in blob.split("\0"):
                if not name:
                    continue
                target = root / name
                try:
                    st = target.lstat()
                    path_stats.append(f"{name}:{st.st_mtime_ns}:{st.st_size}")
                except OSError:
                    path_stats.append(f"{name}:-")
        porcelain_src = "\x00".join([unstaged, staged, untracked, *path_stats])
        if extra_inputs:
            porcelain_src = f"{porcelain_src}\x00\x00" + "\x00".join(extra_inputs)
        porcelain_sha = hashlib.sha1(porcelain_src.encode("utf-8")).hexdigest()[:16]
        return f'W/"{head_sha}-{wt_mtime}-{porcelain_sha}"'

    async def _compute_ref_etag(
        self, root: Path, *, extra_inputs: tuple[str, ...] = ()
    ) -> str:
        """Compute a weak ETag for payloads depending on refs and config."""
        head_sha = "no-head"
        head_result = await run_git_async(
            root,
            "rev-parse",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if head_result.get("ok") and head_result.get("stdout"):
            head_sha = str(head_result["stdout"]).strip()
        payload = "\x00".join(extra_inputs)
        digest = (
            hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
            if payload
            else "no-refs"
        )
        return f'W/"{head_sha}-{digest}"'

    async def _detect_conflict_operation(self, root: Path) -> str | None:
        """Detect an in-progress merge, revert, cherry-pick or rebase."""
        result = await run_git_async(
            root,
            "rev-parse",
            "--git-dir",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            return None
        git_dir = Path(str(result["stdout"]).strip())
        if not git_dir.is_absolute():
            git_dir = root / git_dir
        if (git_dir / "rebase-merge").is_dir() or (git_dir / "rebase-apply").is_dir():
            return "rebase"
        if (git_dir / "MERGE_HEAD").exists():
            return "merge"
        if (git_dir / "CHERRY_PICK_HEAD").exists():
            return "cherry_pick"
        if (git_dir / "REVERT_HEAD").exists():
            return "revert"
        return None

    async def _show_prefix(self, root: Path) -> str:
        """Return the workspace's repository-relative path prefix.

        Args:
            root: Owned workspace directory.

        Returns:
            POSIX prefix such as "module/", or an empty string at the root.
        """
        result = await run_git_async(
            root,
            "rev-parse",
            "--show-prefix",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if result.get("ok"):
            return str(result.get("stdout", "")).strip().replace("\\", "/")
        return ""

    async def _is_commit_ref(self, root: Path, ref: str) -> bool:
        """Return whether a reference resolves to a commit."""
        result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            f"{ref}^{{commit}}",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        return bool(result.get("ok"))

    async def _list_conflicted_files(self, root: Path) -> list[dict[str, str]]:
        """List unmerged files inside the owned workspace directory."""
        result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "status",
            "--porcelain=v1",
            "-z",
            "-u",
            "--",
            ".",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            return []
        files = _parse_porcelain_v1_z(str(result.get("stdout", "")))
        prefix = await self._show_prefix(root) if files else ""
        conflicted: list[dict[str, str]] = []
        for item in files:
            xy_status = item["x_status"] + item["y_status"]
            if xy_status not in _UNMERGED_XY:
                continue
            path = item["path"]
            if prefix:
                if not path.startswith(prefix):
                    continue
                path = path[len(prefix) :]
            conflicted.append({"path": path, "status": xy_status})
        return conflicted

    async def _read_operation_ref(self, root: Path, operation: str) -> tuple[str, str]:
        """Read the pending operation head SHA and commit subject."""
        sentinel_name = _SENTINEL_BY_OPERATION.get(operation)
        if not sentinel_name:
            return "", ""
        git_dir_result = await run_git_async(
            root,
            "rev-parse",
            "--git-dir",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not git_dir_result.get("ok"):
            return "", ""
        git_dir = Path(str(git_dir_result["stdout"]).strip())
        if not git_dir.is_absolute():
            git_dir = root / git_dir
        sentinel = git_dir / sentinel_name
        if not sentinel.exists():
            return "", ""
        try:
            sha = sentinel.read_text(encoding="utf-8").strip()
        except OSError:
            return "", ""
        subject_result = await run_git_async(
            root,
            "log",
            "-1",
            "--pretty=%s",
            sha,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        subject = (
            str(subject_result.get("stdout", "")).strip()
            if subject_result.get("ok")
            else ""
        )
        return sha, subject

    async def _read_three_way(self, root: Path, file_path: str) -> dict[str, Any]:
        """Read base, ours and theirs blobs for one conflicted file."""
        result: dict[str, Any] = {
            "base": None,
            "ours": None,
            "theirs": None,
            "truncated": False,
        }
        prefix = await self._show_prefix(root)
        normalized = file_path.replace("\\", "/")
        index_path = f"{prefix}{normalized}"
        for stage, key in (("1", "base"), ("2", "ours"), ("3", "theirs")):
            blob = await run_git_async(
                root,
                "show",
                f":{stage}:{index_path}",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if not blob.get("ok"):
                continue
            content = str(blob.get("stdout", ""))
            if len(content.encode("utf-8", errors="replace")) > MAX_THREE_WAY_BYTES:
                result["truncated"] = True
            else:
                result[key] = content
        return result

    async def _list_stash_files(self, root: Path, sha: str) -> list[dict[str, object]]:
        """List tracked and untracked files recorded in one stash."""
        files: list[dict[str, object]] = []
        tracked = await run_git_async(
            root,
            "diff",
            "--numstat",
            "--relative",
            f"{sha}^",
            sha,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if tracked.get("ok"):
            files.extend(
                _parse_stash_numstat_lines(
                    str(tracked.get("stdout", "")), untracked=False
                )
            )
        untracked = await run_git_async(
            root,
            "diff-tree",
            "--root",
            "-r",
            "--numstat",
            "--format=",
            "--relative",
            f"{sha}^3",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if untracked.get("ok"):
            files.extend(
                _parse_stash_numstat_lines(
                    str(untracked.get("stdout", "")), untracked=True
                )
            )
        return files

    async def _stash_count(self, root: Path) -> int:
        """Return the number of stash entries in the repository."""
        result = await run_git_async(
            root,
            "stash",
            "list",
            "--format=%H",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            return 0
        return len(
            [
                line
                for line in str(result.get("stdout", "")).splitlines()
                if line.strip()
            ]
        )

    async def repo_check(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        path: str = "",
        worktree: str | None = None,
    ) -> GitHttpResult:
        """Probe whether the owned project directory is a Git repository."""
        started = time.monotonic()

        def elapsed() -> float:
            return round((time.monotonic() - started) * 1000, 2)

        root = await self._workspace_root(owner, role, umo, worktree)
        if not path or not path.strip():
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    is_git_repo=None,
                    git_available=None,
                    directory=path,
                )
            )
        candidate = Path(path)
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            resolved = candidate
        if resolved != root:
            raise WorkspaceGitError("Path is outside the owned workspace", 403)
        if not root.is_dir():
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="path_not_directory",
                    elapsed_ms=elapsed(),
                    is_git_repo=None,
                    git_available=None,
                    directory=str(root),
                )
            )
        probe = await run_git_async(
            root,
            "rev-parse",
            "--is-inside-work-tree",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if probe.get("ok") and str(probe.get("stdout", "")).strip() == "true":
            return GitHttpResult(
                body=_make_envelope(
                    success=True,
                    elapsed_ms=elapsed(),
                    is_git_repo=True,
                    git_available=True,
                    directory=str(root),
                )
            )
        if probe.get("missing"):
            reason = "git_unavailable"
            is_git_repo: bool | None = None
            git_available: bool | None = False
            stderr = probe.get("error", "")
        else:
            combined = (
                str(probe.get("stderr", "")) + str(probe.get("error", ""))
            ).lower()
            if "not a git repository" in combined:
                reason = "not_a_git_repo"
                is_git_repo = False
                git_available = True
            else:
                reason = "git_error"
                is_git_repo = None
                git_available = None
            stderr = str(probe.get("stderr", "") or probe.get("error", ""))
        return GitHttpResult(
            body=_make_envelope(
                success=False,
                reason=reason,
                elapsed_ms=elapsed(),
                is_git_repo=is_git_repo,
                git_available=git_available,
                directory=str(root),
                stderr=stderr,
            )
        )

    async def status(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Return the working tree status with ETag revalidation."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        etag = await self._compute_git_etag(root)
        cache_headers = _cache_headers(etag)
        if if_none_match and if_none_match == etag:
            return GitHttpResult(status_code=304, headers=cache_headers)
        git_prefix = ("-c", "color.ui=never")
        status_result = await run_git_async(
            root,
            *git_prefix,
            "status",
            "--porcelain=v1",
            "-z",
            "-u",
            "--",
            ".",
            config=self.config,
        )
        if not status_result.get("ok"):
            failure = str(
                status_result.get("stderr", "") or status_result.get("error", "")
            )
            failure_reason = (
                "empty_repository"
                if "does not have any commits" in failure
                or "ambiguous" in failure.lower()
                else "git_error"
            )
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=failure_reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=failure,
                )
            )
        branch_result = await run_git_async(
            root,
            *git_prefix,
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            config=self.config,
        )
        branch: str | None = None
        if branch_result.get("ok"):
            value = str(branch_result["stdout"]).strip()
            branch = value if value and value != "HEAD" else None
        upstream_result = await run_git_async(
            root,
            *git_prefix,
            "rev-parse",
            "--abbrev-ref",
            "@{upstream}",
            config=self.config,
        )
        upstream_branch: str | None = None
        if upstream_result.get("ok"):
            value = str(upstream_result["stdout"]).strip()
            if value and value != "HEAD":
                upstream_branch = value
        ahead = 0
        behind = 0
        if upstream_branch:
            rev_list = await run_git_async(
                root,
                *git_prefix,
                "rev-list",
                "--left-right",
                "--count",
                f"HEAD...{upstream_branch}",
                config=self.config,
            )
            if rev_list.get("ok"):
                ahead, behind = _parse_ahead_behind(str(rev_list["stdout"]))
        files = _parse_porcelain_v1_z(str(status_result["stdout"]))
        if files and not (root / ".git").exists():
            prefix_result = await run_git_async(
                root,
                *git_prefix,
                "rev-parse",
                "--show-prefix",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if not prefix_result.get("ok"):
                return GitHttpResult(
                    body=_make_envelope(
                        success=False,
                        reason="git_error",
                        loaded=False,
                        elapsed_ms=elapsed(),
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                    )
                )
            prefix = str(prefix_result["stdout"])
            files = [
                {**item, "path": item["path"].removeprefix(prefix)}
                for item in files
                if item["path"].startswith(prefix)
            ]
        truncated = bool(status_result["stdout"]) and len(files) >= MAX_FILES
        summary = {
            "staged": 0,
            "unstaged": 0,
            "untracked": 0,
            "conflicts": 0,
            "total": len(files),
        }
        for item in files:
            scope = item["scope"]
            if scope in {"staged", "modified_both"}:
                summary["staged"] += 1
            elif scope == "unstaged":
                summary["unstaged"] += 1
            elif scope == "untracked":
                summary["untracked"] += 1
            elif scope == "conflict":
                summary["conflicts"] += 1
            elif scope == "intent_to_add":
                summary["unstaged"] += 1
        upstream_data = None
        if upstream_branch:
            upstream_data = {
                "branch": upstream_branch,
                "ahead": ahead,
                "behind": behind,
            }
        operation = await self._detect_conflict_operation(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                loaded=True,
                directory=directory,
                umo=umo,
                worktree=directory,
                branch=branch,
                upstream=upstream_data,
                files=files,
                summary=summary,
                truncated=truncated,
                max_files=MAX_FILES,
                operation=operation,
                in_conflict=operation is not None,
            ),
            headers=cache_headers,
        )

    def _parse_scope(self, raw: str | None) -> tuple[str | None, str | None]:
        """Normalize the diff scope query parameter."""
        if raw is None:
            return DEFAULT_DIFF_SCOPE, None
        candidate = raw.strip().lower()
        if candidate and candidate not in VALID_DIFF_SCOPES:
            return None, "invalid_scope"
        return candidate or DEFAULT_DIFF_SCOPE, None

    async def _diff_context(
        self,
        *,
        root: Path,
        umo: str,
        scope: str,
        http_cache: bool,
        if_none_match: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Load the shared diff metadata context for all diff endpoints."""
        etag = await self._compute_git_etag(root)
        cache_headers = _cache_headers(etag)
        if http_cache and if_none_match and if_none_match == etag:
            return None, {
                "not_modified": True,
                "etag": etag,
                "cache_headers": cache_headers,
            }
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return (
                _empty_diff_envelope(
                    umo=umo,
                    reason=reason,
                    directory=str(root),
                    stderr=stderr,
                ),
                {},
            )
        metadata = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "diff",
            "--relative",
            "--raw",
            "--numstat",
            "-z",
            *SCOPE_GIT_ARGS[scope],
            config=self.config,
        )
        if not metadata.get("ok"):
            return (
                _empty_diff_envelope(umo=umo, reason="git_error", directory=str(root)),
                {},
            )
        try:
            records = _parse_raw_numstat_z(str(metadata.get("stdout", "")))
        except ValueError as exc:
            logger.warning("git-diff metadata parse failed: %s", exc)
            return (
                _empty_diff_envelope(umo=umo, reason="git_error", directory=str(root)),
                {},
            )
        return None, {
            "directory": str(root),
            "umo": umo,
            "records": records,
            "stat": _build_stat_text(records),
            "totals": {
                "files": len(records),
                "additions": sum(r["additions"] for r in records),
                "deletions": sum(r["deletions"] for r in records),
            },
            "etag": etag,
            "cache_headers": cache_headers,
            "started": time.monotonic(),
        }

    async def diff(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        scope: str | None = None,
        offset: str | None = None,
        limit: str | None = None,
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Return paged diff metadata for the owned project directory."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        root = await self._workspace_root(owner, role, umo, worktree)
        parsed_scope, scope_error = self._parse_scope(scope)
        if scope_error is not None:
            return GitHttpResult(
                body=_empty_diff_envelope(umo=None, reason=scope_error, elapsed_ms=0)
            )
        parsed_offset = 0
        parsed_limit = DEFAULT_PAGE_LIMIT
        try:
            if offset is not None:
                parsed_offset = max(0, int(offset))
        except (TypeError, ValueError):
            parsed_offset = 0
        try:
            if limit is not None:
                parsed_limit = min(MAX_PAGE_LIMIT, max(1, int(limit)))
        except (TypeError, ValueError):
            parsed_limit = DEFAULT_PAGE_LIMIT
        error, ctx = await self._diff_context(
            root=root,
            umo=umo,
            scope=parsed_scope,
            http_cache=True,
            if_none_match=if_none_match,
        )
        if error is not None:
            error["data"]["elapsed_ms"] = elapsed()
            return GitHttpResult(body=error)
        if ctx.get("not_modified"):
            return GitHttpResult(status_code=304, headers=ctx["cache_headers"])
        records = ctx["records"]
        page = records[parsed_offset : parsed_offset + parsed_limit]
        return GitHttpResult(
            body={
                "status": "ok",
                "data": {
                    "loaded": True,
                    "directory": ctx["directory"],
                    "umo": ctx["umo"],
                    "scope": parsed_scope,
                    "etag": ctx["etag"],
                    "files_changed": page,
                    "stat": ctx["stat"],
                    "total_files": ctx["totals"]["files"],
                    "total_additions": ctx["totals"]["additions"],
                    "total_deletions": ctx["totals"]["deletions"],
                    "offset": parsed_offset,
                    "limit": parsed_limit,
                    "has_more": parsed_offset + parsed_limit < len(records),
                    "elapsed_ms": elapsed(),
                    "reason": None,
                },
            },
            headers=ctx["cache_headers"],
        )

    async def diff_file(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        path: str = "",
        scope: str | None = None,
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Return the on-demand patch for one changed file."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        root = await self._workspace_root(owner, role, umo, worktree)
        parsed_scope, scope_error = self._parse_scope(scope)
        if scope_error is not None:
            return GitHttpResult(
                body=_empty_diff_envelope(
                    umo=None, reason=scope_error, elapsed_ms=elapsed()
                )
            )
        file_path = path.strip() if isinstance(path, str) else ""
        if not file_path:
            return GitHttpResult(
                body=_empty_diff_envelope(
                    umo=umo, reason="path_required", elapsed_ms=elapsed()
                )
            )
        error, ctx = await self._diff_context(
            root=root,
            umo=umo,
            scope=parsed_scope,
            http_cache=False,
            if_none_match=if_none_match,
        )
        if error is not None:
            error["data"]["elapsed_ms"] = elapsed()
            return GitHttpResult(body=error)
        records: list[dict[str, Any]] = ctx["records"]
        match = next((r for r in records if r["path"] == file_path), None)
        if match is None:
            return GitHttpResult(
                body=_empty_diff_envelope(
                    umo=ctx["umo"],
                    reason="path_not_in_diff",
                    directory=ctx["directory"],
                    elapsed_ms=elapsed(),
                )
            )
        if match.get("is_binary"):
            return GitHttpResult(
                body={
                    "status": "ok",
                    "data": {
                        "loaded": True,
                        "path": file_path,
                        "scope": parsed_scope,
                        "is_binary": True,
                        "diff": None,
                        "truncated": False,
                        "truncated_at_bytes": 0,
                        "max_bytes": MAX_FILE_DIFF_BYTES,
                        "elapsed_ms": elapsed(),
                        "reason": None,
                    },
                }
            )
        patch_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "diff",
            "--relative",
            *SCOPE_GIT_ARGS[parsed_scope],
            "--",
            file_path,
            config=self.config,
        )
        if not patch_result.get("ok"):
            return GitHttpResult(
                body=_empty_diff_envelope(
                    umo=ctx["umo"],
                    reason="git_error",
                    directory=ctx["directory"],
                    stderr=str(patch_result.get("stderr", "")),
                    elapsed_ms=elapsed(),
                )
            )
        raw = str(patch_result["stdout"])
        truncated = len(raw) > MAX_FILE_DIFF_BYTES
        patch = raw[:MAX_FILE_DIFF_BYTES]
        return GitHttpResult(
            body={
                "status": "ok",
                "data": {
                    "loaded": True,
                    "path": file_path,
                    "scope": parsed_scope,
                    "is_binary": False,
                    "diff": patch,
                    "truncated": truncated,
                    "truncated_at_bytes": MAX_FILE_DIFF_BYTES if truncated else 0,
                    "max_bytes": MAX_FILE_DIFF_BYTES,
                    "elapsed_ms": elapsed(),
                    "reason": None,
                },
            }
        )

    async def diff_full(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        scope: str | None = None,
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Return the complete scoped patch up to the 1 MiB limit."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        root = await self._workspace_root(owner, role, umo, worktree)
        parsed_scope, scope_error = self._parse_scope(scope)
        if scope_error is not None:
            return GitHttpResult(
                body=_empty_diff_envelope(umo=None, reason=scope_error, elapsed_ms=0)
            )
        error, ctx = await self._diff_context(
            root=root,
            umo=umo,
            scope=parsed_scope,
            http_cache=True,
            if_none_match=if_none_match,
        )
        if error is not None:
            error["data"]["elapsed_ms"] = elapsed()
            return GitHttpResult(body=error)
        if ctx.get("not_modified"):
            return GitHttpResult(status_code=304, headers=ctx["cache_headers"])
        raw_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "diff",
            "--relative",
            *SCOPE_GIT_ARGS[parsed_scope],
            config=self.config,
        )
        if not raw_result.get("ok"):
            return GitHttpResult(
                body=_empty_diff_envelope(
                    umo=ctx["umo"],
                    reason="git_error",
                    directory=ctx["directory"],
                    stderr=str(raw_result.get("stderr", "")),
                    elapsed_ms=elapsed(),
                )
            )
        raw = str(raw_result["stdout"])
        truncated = len(raw) > MAX_GIT_DIFF_BYTES
        diff = raw[:MAX_GIT_DIFF_BYTES]
        return GitHttpResult(
            body={
                "status": "ok",
                "data": {
                    "loaded": True,
                    "directory": ctx["directory"],
                    "umo": ctx["umo"],
                    "scope": parsed_scope,
                    "diff": diff,
                    "stat": ctx["stat"],
                    "files_changed": ctx["records"],
                    "truncated": truncated,
                    "truncated_at_bytes": MAX_GIT_DIFF_BYTES if truncated else 0,
                    "max_bytes": MAX_GIT_DIFF_BYTES,
                    "elapsed_ms": elapsed(),
                    "reason": None,
                },
            },
            headers=ctx["cache_headers"],
        )

    async def _compute_log_etag(
        self,
        root: Path,
        *,
        query_fingerprint: str = "",
        extra_inputs: tuple[str, ...] = (),
    ) -> str:
        """Compute the log/stats weak ETag including query dimensions."""
        query_digest = (
            hashlib.sha1(query_fingerprint.encode("utf-8")).hexdigest()[:12]
            if query_fingerprint
            else ""
        )
        head_sha = "no-head"
        head_result = await run_git_async(
            root,
            "rev-parse",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if head_result.get("ok") and head_result.get("stdout"):
            head_sha = str(head_result["stdout"]).strip()
        wt_mtime = 0
        try:
            wt_mtime = int(root.stat().st_mtime)
        except OSError:
            pass
        idx_mtime = 0
        try:
            idx_mtime = int((root / ".git" / "index").stat().st_mtime)
        except OSError:
            pass
        extra_digest = (
            hashlib.sha1("\x00".join(extra_inputs).encode("utf-8")).hexdigest()[:12]
            if extra_inputs
            else ""
        )
        if query_digest or extra_digest:
            return (
                f'W/"{head_sha}-{wt_mtime}-{idx_mtime}-{query_digest}-{extra_digest}"'
            )
        return f'W/"{head_sha}-{wt_mtime}-{idx_mtime}"'

    async def log(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        n: str | None = None,
        ref: str | None = None,
        path: str | None = None,
        author: str | None = None,
        since: str | None = None,
        until: str | None = None,
        grep: str | None = None,
        all_refs: str | None = None,
        topo: str | None = None,
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Return the filtered Git history list."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def invalid() -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    umo=umo,
                    worktree=worktree,
                )
            )

        if n is not None and n != "":
            try:
                count = int(n)
            except ValueError:
                return invalid()
            count = max(1, min(count, MAX_LOG_N))
        else:
            count = DEFAULT_LOG_N
        ref_value = ref or "HEAD"
        path = path or None
        author = author or None
        since = since or None
        until = until or None
        grep = grep or None
        all_flag = _parse_tristate_bool(all_refs)
        topo_flag = _parse_tristate_bool(topo)
        if all_flag is None or topo_flag is None:
            return invalid()
        for value in (ref_value, path, author, grep):
            if value and len(value) > MAX_PARAM_LENGTH:
                return invalid()
        if ref_value.startswith("-"):
            return invalid()
        for value in (since, until):
            if value and (
                len(value) > MAX_PARAM_LENGTH or not _ISO_PARAM_RE.match(value)
            ):
                return invalid()
        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        if path and _validate_repo_relative_file(path, root) is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            )
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        resolved_ref: str | None = None
        if re.fullmatch(r"[0-9a-fA-F]{4,40}", ref_value):
            resolve_result = await run_git_async(
                root,
                "rev-parse",
                "--verify",
                f"{ref_value}^{{commit}}",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            resolved_ref = str(resolve_result.get("stdout", "")).strip() or None
            if resolved_ref is None:
                resolve_stderr = str(resolve_result.get("stderr", ""))
                failure_reason = (
                    "ref_ambiguous"
                    if "ambiguous" in resolve_stderr.lower()
                    else "ref_not_found"
                )
                return GitHttpResult(
                    body=_make_envelope(
                        success=False,
                        reason=failure_reason,
                        elapsed_ms=elapsed(),
                        loaded=False,
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                        stderr=resolve_stderr,
                    )
                )
            ref_value = resolved_ref
        tag_map: dict[str, list[str]] = {}
        tag_blob = ""
        tag_result = await run_git_async(
            root,
            "for-each-ref",
            f"--format={TAG_REF_FORMAT}",
            "refs/tags/",
            config=self.config,
        )
        if tag_result.get("ok"):
            tag_blob = str(tag_result.get("stdout", "")).strip()
            for tag in _parse_tag_refs(tag_blob):
                tag_map.setdefault(tag["sha"], []).append(tag["name"])
            for names in tag_map.values():
                names.sort()
        query_fingerprint = (
            f"{ref_value or 'HEAD'}|{count}|{path or ''}|{author or ''}"
            f"|{since or ''}|{until or ''}|{grep or ''}"
            f"|{int(all_flag)}|{int(topo_flag)}"
        )
        etag = await self._compute_log_etag(
            root,
            query_fingerprint=query_fingerprint,
            extra_inputs=(tag_blob,) if tag_blob else (),
        )
        cache_headers = _cache_headers(etag)
        if if_none_match and if_none_match == etag:
            return GitHttpResult(status_code=304, headers=cache_headers)
        log_args = [
            "-c",
            "color.ui=never",
            "log",
            "--relative",
            f"--pretty=format:{LOG_FORMAT}",
            "--shortstat",
            f"-n{count + 1}",
        ]
        if topo_flag:
            log_args.append("--topo-order")
        if all_flag:
            log_args.append("--all")
        if grep:
            log_args += [f"--grep={grep}", "-i", "--fixed-strings"]
        if author:
            log_args.append(f"--author={author}")
        if since:
            log_args.append(f"--since={since}")
        if until:
            log_args.append(f"--until={until}")
        if ref_value:
            log_args.append(ref_value)
        if path:
            log_args += ["--", path]
        raw_result = await run_git_async(root, *log_args, config=self.config)
        if not raw_result.get("ok"):
            log_stderr = str(raw_result.get("stderr", ""))
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=_classify_log_failure(log_stderr),
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=log_stderr,
                )
            )
        raw = str(raw_result["stdout"])
        truncated = len(raw) > MAX_LOG_BYTES
        if truncated:
            raw = raw[:MAX_LOG_BYTES]
            last_sentinel_end = raw.rfind(SENTINEL_END)
            if last_sentinel_end != -1:
                raw = raw[: last_sentinel_end + len(SENTINEL_END)]
        commits = _parse_combined_log_output(raw)
        for commit in commits:
            commit["tags"] = tag_map.get(commit["sha"], [])
        has_more = len(commits) > count
        if has_more:
            commits = commits[:count]
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                loaded=True,
                directory=directory,
                umo=umo,
                worktree=directory,
                ref=ref_value,
                resolved_ref=resolved_ref,
                count=len(commits),
                has_more=has_more,
                commits=commits,
                truncated=truncated,
                max_bytes=MAX_LOG_BYTES,
            ),
            headers=cache_headers,
        )

    async def _compute_show_etag(self, root: Path, *, fingerprint: str = "") -> str:
        """Compute the commit detail weak ETag including the query shape."""
        head_sha = "no-head"
        head_result = await run_git_async(
            root,
            "rev-parse",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if head_result.get("ok") and head_result.get("stdout"):
            head_sha = str(head_result["stdout"]).strip()
        wt_mtime = 0
        try:
            wt_mtime = int(root.stat().st_mtime)
        except OSError:
            pass
        idx_mtime = 0
        try:
            idx_mtime = int((root / ".git" / "index").stat().st_mtime)
        except OSError:
            pass
        if fingerprint:
            digest = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()[:12]
            return f'W/"{head_sha}-{wt_mtime}-{idx_mtime}-{digest}"'
        return f'W/"{head_sha}-{wt_mtime}-{idx_mtime}"'

    async def show(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        ref: str | None = None,
        max_files: str | None = None,
        path: str | None = None,
        full_patch: str | None = None,
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Return one commit's metadata, file list and optional patch views."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def invalid() -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    umo=umo,
                    worktree=worktree,
                )
            )

        ref_value = ref or "HEAD"
        if max_files is not None and max_files != "":
            try:
                file_limit = int(max_files)
            except ValueError:
                return invalid()
            file_limit = max(1, min(file_limit, MAX_FILES_LIMIT))
        else:
            file_limit = MAX_FILES_DEFAULT
        if len(ref_value) > MAX_PARAM_LENGTH:
            return invalid()
        target_path = path.strip() if isinstance(path, str) else None
        if target_path is not None:
            if not target_path or len(target_path) > MAX_PARAM_LENGTH:
                return invalid()
            if "\n" in target_path or "\r" in target_path or "\x00" in target_path:
                return invalid()
        full_patch_flag = full_patch is not None and full_patch.strip().lower() in (
            "1",
            "true",
        )
        if full_patch_flag and target_path is not None:
            return invalid()
        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        if (
            target_path is not None
            and _validate_repo_relative_file(target_path, root) is not None
        ):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            )
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        etag = await self._compute_show_etag(
            root,
            fingerprint=(
                f"{ref_value}|{file_limit}|{target_path or ''}|{int(full_patch_flag)}"
            ),
        )
        cache_headers = _cache_headers(etag)
        if if_none_match and if_none_match == etag:
            return GitHttpResult(status_code=304, headers=cache_headers)
        git_prefix = ("-c", "color.ui=never")
        ns_result = await run_git_async(
            root,
            *git_prefix,
            "show",
            "--relative",
            f"--pretty=format:{SHOW_FORMAT}",
            "--name-status",
            ref_value,
            config=self.config,
        )
        if not ns_result.get("ok"):
            show_stderr = str(ns_result.get("stderr", ""))
            show_lower = show_stderr.lower()
            if (
                "bad object" in show_lower
                or "unknown revision" in show_lower
                or "bad revision" in show_lower
                or "not a commit" in show_lower
            ):
                failure_reason = "ref_not_found"
            elif (
                "does not have any commits" in show_stderr or "ambiguous" in show_lower
            ):
                failure_reason = "empty_repository"
            else:
                failure_reason = "git_error"
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=failure_reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=show_stderr,
                )
            )
        raw_ns = str(ns_result["stdout"])
        if SENTINEL_END not in raw_ns:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr="git show output is missing the sentinel",
                )
            )
        format_text, _, after_sentinel = raw_ns.partition(SENTINEL_END)
        name_status_block = after_sentinel.lstrip("\n").lstrip("\r")
        commit_meta = _parse_format_block(format_text)
        if commit_meta is None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr="Unable to parse git show format block",
                )
            )
        files = _parse_name_status_lines(name_status_block)
        if not files:
            return GitHttpResult(
                body=_make_envelope(
                    success=True,
                    elapsed_ms=elapsed(),
                    loaded=True,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    ref=ref_value,
                    resolved_sha=commit_meta["sha"],
                    files=[],
                    count=0,
                    truncated=False,
                    max_files=file_limit,
                    parents=commit_meta["parents"],
                    author=commit_meta["author"],
                    date=commit_meta["date"],
                    subject=commit_meta["subject"],
                    body=commit_meta["body"],
                ),
                headers=cache_headers,
            )
        numstat_result = await run_git_async(
            root,
            *git_prefix,
            "show",
            "--relative",
            "--pretty=format:",
            "--numstat",
            ref_value,
            config=self.config,
        )
        numstat_map: dict[str, tuple[int, int]] = {}
        if numstat_result.get("ok"):
            stdout2 = str(numstat_result.get("stdout", ""))
            if len(stdout2) > MAX_SHOW_BYTES:
                return GitHttpResult(
                    body=_make_envelope(
                        success=False,
                        reason="commit_too_large",
                        elapsed_ms=elapsed(),
                        loaded=False,
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                        stderr=(
                            f"numstat output {len(stdout2)} bytes exceeds "
                            f"{MAX_SHOW_BYTES}"
                        ),
                    )
                )
            numstat_map = _parse_numstat_lines(stdout2)
        else:
            logger.warning(
                "git show --numstat failed, using 0/0: %s",
                numstat_result.get("stderr", ""),
            )
        for entry in files:
            add, delete = numstat_map.get(entry["path"], (0, 0))
            entry["additions"] = add
            entry["deletions"] = delete
        target_entry = (
            next((e for e in files if e["path"] == target_path), None)
            if target_path is not None
            else None
        )
        truncated = len(files) > file_limit
        if truncated:
            files = files[:file_limit]
        file_view: dict[str, Any] | None = None
        if target_path is not None:
            patch_paths = [target_path]
            if (
                target_entry is not None
                and target_entry["status"] in ("R", "C")
                and target_entry.get("old_path")
            ):
                patch_paths.append(target_entry["old_path"])
            patch_args = [
                *git_prefix,
                "show",
                "--relative",
                "-M",
                "--no-color",
                "--no-ext-diff",
                ref_value,
                "--",
                *patch_paths,
            ]
            patch_result = await run_git_async(root, *patch_args, config=self.config)
            if patch_result.get("ok"):
                stdout_p = str(patch_result.get("stdout", ""))
                if len(stdout_p) > MAX_SHOW_FILE_BYTES:
                    return GitHttpResult(
                        body=_make_envelope(
                            success=False,
                            reason="commit_too_large",
                            elapsed_ms=elapsed(),
                            loaded=False,
                            directory=directory,
                            umo=umo,
                            worktree=directory,
                            stderr=(
                                f"single-file patch {len(stdout_p)} bytes exceeds "
                                f"{MAX_SHOW_FILE_BYTES}"
                            ),
                        )
                    )
                file_view = _parse_single_file_patch(stdout_p, target_path)
                if target_entry is not None and target_entry["status"] in (
                    "R",
                    "C",
                ):
                    file_view["status"] = target_entry["status"]
                    file_view["old_path"] = target_entry["old_path"]
            else:
                logger.warning(
                    "git show %s -- %s failed: %s",
                    ref_value,
                    target_path,
                    patch_result.get("stderr", ""),
                )
                file_view = None
            if (
                file_view is not None
                and len(commit_meta["parents"]) == 1
                and file_view["status"] in ("M", "D", "R", "C")
            ):
                parent_sha = commit_meta["parents"][0]
                base_path = file_view.get("old_path") or file_view["path"]
                base_result = await run_git_async(
                    root,
                    *git_prefix,
                    "show",
                    f"{parent_sha}:./{base_path}",
                    bytes_stdout=True,
                    config=self.config,
                )
                if base_result.get("ok"):
                    raw_base = base_result["stdout"]
                    if isinstance(raw_base, str):
                        raw_base = raw_base.encode("utf-8")
                    base_size = len(raw_base)
                    base_binary = b"\x00" in raw_base[:8192]
                    base_truncated = base_size > MAX_BASE_BLOB_BYTES
                    file_view["base_size"] = base_size
                    file_view["base_binary"] = base_binary
                    file_view["base_truncated"] = base_truncated
                    file_view["base_content"] = (
                        ""
                        if base_binary or base_truncated
                        else raw_base.decode("utf-8", errors="replace")
                    )
                else:
                    logger.warning(
                        "git show %s:%s (history base) failed: %s",
                        parent_sha,
                        base_path,
                        base_result.get("stderr", "") or base_result.get("error", ""),
                    )
        patch_view: dict[str, Any] | None = None
        if full_patch_flag:
            fp_result = await run_git_async(
                root,
                "-c",
                "color.ui=never",
                "show",
                "--relative",
                "--no-color",
                "--no-ext-diff",
                "--pretty=format:",
                ref_value,
                config=self.config,
            )
            if fp_result.get("ok"):
                stdout_fp = str(fp_result.get("stdout", ""))
                fp_truncated = len(stdout_fp) > MAX_SHOW_FULL_PATCH_BYTES
                if fp_truncated:
                    stdout_fp = stdout_fp[:MAX_SHOW_FULL_PATCH_BYTES]
                patch_view = {
                    "patch": stdout_fp,
                    "patch_truncated": fp_truncated,
                }
            else:
                logger.warning(
                    "git show --pretty=format: %s (full_patch) failed: %s",
                    ref_value,
                    fp_result.get("stderr", ""),
                )
                patch_view = None
        response_data = _make_envelope(
            success=True,
            elapsed_ms=elapsed(),
            loaded=True,
            directory=directory,
            umo=umo,
            worktree=directory,
            ref=ref_value,
            resolved_sha=commit_meta["sha"],
            files=files,
            count=len(files),
            truncated=truncated,
            max_files=file_limit,
            parents=commit_meta["parents"],
            author=commit_meta["author"],
            date=commit_meta["date"],
            subject=commit_meta["subject"],
            body=commit_meta["body"],
        )
        if file_view is not None:
            response_data["data"]["file"] = file_view
        if patch_view is not None:
            response_data["data"]["patch"] = patch_view["patch"]
            response_data["data"]["patch_truncated"] = patch_view["patch_truncated"]
        return GitHttpResult(body=response_data, headers=cache_headers)

    async def branches(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Return local and remote branches, tags and configured remote names."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    umo=umo,
                    worktree=directory,
                    directory=directory,
                    stderr=stderr,
                )
            )
        extra_inputs: list[str] = []
        track_result = await run_git_async(
            root,
            "for-each-ref",
            "--format=%(upstream:track)",
            "refs/heads/",
            "refs/remotes/",
            config=self.config,
        )
        if track_result.get("ok"):
            track_blob = str(track_result.get("stdout", "")).strip()
            if track_blob:
                extra_inputs.append(track_blob)
        remotes: list[str] = []
        remote_result = await run_git_async(root, "remote", config=self.config)
        if remote_result.get("ok"):
            remotes = [
                line.strip()
                for line in str(remote_result.get("stdout", "")).splitlines()
                if line.strip()
            ]
            if remotes:
                extra_inputs.append("\n".join(remotes))
        tags: list[dict[str, Any]] = []
        tags_result = await run_git_async(
            root,
            "for-each-ref",
            f"--format={TAG_REF_FORMAT}",
            "refs/tags/",
            config=self.config,
        )
        if tags_result.get("ok"):
            tags_blob = str(tags_result.get("stdout", "")).strip()
            if tags_blob:
                extra_inputs.append(tags_blob)
            tags = _parse_tag_refs(tags_blob)
        etag = await self._compute_ref_etag(root, extra_inputs=tuple(extra_inputs))
        cache_headers = _cache_headers(etag)
        if if_none_match and etag == if_none_match:
            return GitHttpResult(status_code=304, headers=cache_headers)
        result = await run_git_async(
            root,
            "for-each-ref",
            f"--format={_FOR_EACH_REF_FORMAT}",
            "refs/heads/",
            "refs/remotes/",
            config=self.config,
        )
        if not result.get("ok"):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="git_error",
                    stderr=str(result.get("stderr", "")),
                    elapsed_ms=elapsed(),
                    umo=umo,
                    worktree=directory,
                )
            )
        branches = _parse_for_each_ref(str(result.get("stdout", "")))
        detached = False
        current_name: str | None = None
        for branch in branches:
            if branch["current"]:
                current_name = branch["name"]
                break
        if current_name is None:
            head_result = await run_git_async(
                root,
                "rev-parse",
                "--abbrev-ref",
                "HEAD",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if (
                head_result.get("ok")
                and str(head_result.get("stdout", "")).strip() == "HEAD"
            ):
                detached = True
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                reason=None,
                branches=branches,
                total=len(branches),
                current=current_name,
                detached=detached,
                remotes=remotes,
                tags=tags,
                elapsed_ms=elapsed(),
            ),
            headers=cache_headers,
        )

    async def remotes(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
    ) -> GitHttpResult:
        """Return configured Git remotes with their URLs."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    remotes=[],
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        result = await run_git_async(
            root,
            "remote",
            "-v",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    remotes=[],
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=str(result.get("stderr", "") or result.get("error", ""))[
                        :4096
                    ],
                )
            )
        remotes = _parse_remote_verbose(str(result.get("stdout", "")))
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                reason=None,
                elapsed_ms=elapsed(),
                remotes=remotes,
                total=len(remotes),
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def _compute_stats_etag(
        self, root: Path, *, query_fingerprint: str = ""
    ) -> tuple[str, str]:
        """Compute the stats weak ETag and resolved HEAD SHA."""
        query_digest = (
            hashlib.sha1(query_fingerprint.encode("utf-8")).hexdigest()[:12]
            if query_fingerprint
            else ""
        )
        head_sha = "no-head"
        head_result = await run_git_async(
            root,
            "rev-parse",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if head_result.get("ok") and head_result.get("stdout"):
            head_sha = str(head_result["stdout"]).strip()
        wt_mtime = 0
        try:
            wt_mtime = int(root.stat().st_mtime)
        except OSError:
            pass
        idx_mtime = 0
        try:
            idx_mtime = int((root / ".git" / "index").stat().st_mtime)
        except OSError:
            pass
        if query_digest:
            etag = f'W/"{head_sha}-{wt_mtime}-{idx_mtime}-{query_digest}"'
        else:
            etag = f'W/"{head_sha}-{wt_mtime}-{idx_mtime}"'
        return etag, head_sha

    async def stats(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        max_commits: str | None = None,
        top_files: str | None = None,
        ref: str | None = None,
        since: str | None = None,
        until: str | None = None,
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Return per-day and hot-file change statistics."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def invalid() -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    umo=umo,
                    worktree=worktree,
                )
            )

        if max_commits:
            try:
                commit_limit = int(max_commits)
            except ValueError:
                return invalid()
            if not (1 <= commit_limit <= MAX_COMMITS_HARD):
                return invalid()
        else:
            commit_limit = MAX_COMMITS_DEFAULT
        if top_files:
            try:
                file_limit = int(top_files)
            except ValueError:
                return invalid()
            if not (1 <= file_limit <= TOP_FILES_HARD):
                return invalid()
        else:
            file_limit = TOP_FILES_DEFAULT
        ref_value = ref or "HEAD"
        since_value = since or None
        until_value = until or None
        if len(ref_value) > MAX_PARAM_LENGTH or ref_value.startswith("-"):
            return invalid()
        for value in (since_value, until_value):
            if value and (
                len(value) > MAX_PARAM_LENGTH or not _ISO_PARAM_RE.match(value)
            ):
                return invalid()
        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        query_fingerprint = (
            f"{ref_value}|{commit_limit}|{file_limit}|{since_value or ''}"
            f"|{until_value or ''}"
        )
        etag, resolved_sha = await self._compute_stats_etag(
            root, query_fingerprint=query_fingerprint
        )
        cache_headers = _cache_headers(etag)
        if if_none_match and if_none_match == etag:
            return GitHttpResult(status_code=304, headers=cache_headers)
        log_args = [
            "-c",
            "color.ui=never",
            "log",
            "--relative",
            f"--pretty={STATS_PRETTY}",
            "--numstat",
            "--no-renames",
            f"-n{commit_limit + 1}",
        ]
        if since_value:
            log_args.append(f"--since={since_value}")
        if until_value:
            log_args.append(f"--until={until_value}")
        log_args.append(ref_value)
        raw_result = await run_git_async(root, *log_args, config=self.config)
        if not raw_result.get("ok"):
            log_stderr = str(raw_result.get("stderr", ""))
            failure_reason = (
                "empty_repository"
                if "does not have any commits" in log_stderr
                or "ambiguous" in log_stderr.lower()
                else "git_error"
            )
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=failure_reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=log_stderr,
                )
            )
        raw = str(raw_result.get("stdout", ""))
        if len(raw) > MAX_STATS_BYTES:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=f"git output exceeded {MAX_STATS_BYTES} bytes",
                )
            )
        commits = _parse_stats_log_output(raw)
        truncated = len(commits) > commit_limit
        if truncated:
            commits = commits[:commit_limit]
        aggregated = _aggregate_stats(commits, file_limit)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                loaded=True,
                directory=directory,
                umo=umo,
                worktree=directory,
                ref=ref_value,
                resolved_sha=resolved_sha,
                days=aggregated["days"],
                hot_files=aggregated["hot_files"],
                totals=aggregated["totals"],
                range=aggregated["range"],
                truncated=truncated,
                max_commits=commit_limit,
            ),
            headers=cache_headers,
        )

    async def file(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        ref: str | None = None,
        path: str = "",
    ) -> GitHttpResult:
        """Read a historical blob or the staged blob for one file."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def invalid() -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    umo=umo,
                    worktree=worktree,
                )
            )

        ref_value = (ref or "HEAD").strip()
        if not ref_value or len(ref_value) > MAX_PARAM_LENGTH:
            return invalid()
        target_path = path.strip() if isinstance(path, str) else ""
        if not target_path or len(target_path) > MAX_PARAM_LENGTH:
            return invalid()
        if "\n" in target_path or "\r" in target_path or "\x00" in target_path:
            return invalid()
        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        if _validate_repo_relative_file(target_path, root) is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            )
        git_prefix = ("-c", "color.ui=never")
        revision = (
            f":./{target_path}" if ref_value == ":index" else f"{ref_value}^{{commit}}"
        )
        resolve = await run_git_async(
            root,
            *git_prefix,
            "rev-parse",
            "--verify",
            "--end-of-options",
            revision,
            config=self.config,
        )
        resolved_stdout = str(resolve.get("stdout", "")).strip()
        if not resolve.get("ok") or not resolved_stdout:
            resolve_stderr = str(resolve.get("stderr", "") or resolve.get("error", ""))
            resolve_lower = resolve_stderr.lower()
            if ref_value == ":index":
                failure_reason = "file_missing_at_ref"
            elif (
                "bad revision" in resolve_lower
                or "unknown revision" in resolve_lower
                or "bad object" in resolve_lower
                or "not a commit" in resolve_lower
                or "needed a single revision" in resolve_lower
            ):
                failure_reason = "ref_not_found"
            elif (
                "does not have any commits" in resolve_lower
                or "ambiguous" in resolve_lower
            ):
                failure_reason = "empty_repository"
            else:
                failure_reason = "git_error"
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=failure_reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=resolve_stderr,
                )
            )
        resolved_sha = resolved_stdout
        blob = (
            resolved_sha if ref_value == ":index" else f"{resolved_sha}:./{target_path}"
        )
        show = await run_git_async(
            root,
            *git_prefix,
            "show",
            blob,
            bytes_stdout=True,
            config=self.config,
        )
        if not show.get("ok"):
            show_stderr = str(show.get("stderr", "") or show.get("error", ""))
            show_lower = show_stderr.lower()
            if (
                "exists on disk, but not in" in show_lower
                or "does not exist in" in show_lower
                or "path not in" in show_lower
            ):
                return GitHttpResult(
                    body=_make_envelope(
                        success=False,
                        reason="file_missing_at_ref",
                        elapsed_ms=elapsed(),
                        loaded=False,
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                        ref=ref_value,
                        resolved_sha=resolved_sha,
                        path=target_path,
                        stderr=show_stderr,
                    )
                )
            if "bad revision" in show_lower or "bad object" in show_lower:
                return GitHttpResult(
                    body=_make_envelope(
                        success=False,
                        reason="ref_not_found",
                        elapsed_ms=elapsed(),
                        loaded=False,
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                        stderr=str(show.get("stderr", "")),
                    )
                )
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    loaded=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=show_stderr,
                )
            )
        raw_bytes = show.get("stdout", b"")
        if isinstance(raw_bytes, str):
            raw_bytes = raw_bytes.encode("utf-8")
        is_binary = b"\x00" in raw_bytes[:HEAD_BYTES]
        truncated = False
        content = raw_bytes.decode("utf-8", errors="replace")
        if is_binary:
            content = ""
        elif len(raw_bytes) > MAX_FILE_BLOB_BYTES:
            truncated = True
            content = raw_bytes[:MAX_FILE_BLOB_BYTES].decode("utf-8", errors="replace")
        size = len(content.encode("utf-8"))
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                loaded=True,
                directory=directory,
                umo=umo,
                worktree=directory,
                ref=ref_value,
                resolved_sha=resolved_sha,
                path=target_path,
                content=content,
                is_binary=is_binary,
                size=size,
                truncated=truncated,
                max_bytes=MAX_FILE_BLOB_BYTES,
            ),
            headers=NO_STORE,
        )

    async def file_diff(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        from_ref: str = "",
        to_ref: str = "",
        path: str = "",
        if_none_match: str = "",
    ) -> GitHttpResult:
        """Compare one file between two revisions with its base content."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    loaded=False,
                    umo=umo,
                    worktree=worktree,
                    **fields,
                )
            )

        from_value = from_ref.strip() if isinstance(from_ref, str) else ""
        to_value = to_ref.strip() if isinstance(to_ref, str) else ""
        target_path = path.strip() if isinstance(path, str) else ""
        for value in (from_value, to_value, target_path):
            if (
                not value
                or len(value) > MAX_PARAM_LENGTH
                or "\n" in value
                or "\r" in value
                or "\x00" in value
            ):
                return failure("invalid_param")
        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(reason, directory=directory, stderr=stderr)
        if _validate_repo_relative_file(target_path, root) is not None:
            return failure("path_unsafe", directory=directory)
        git_prefix = ("-c", "color.ui=never", "-c", "core.quotePath=false")
        resolved: dict[str, str] = {}
        for side, ref_value in (("from", from_value), ("to", to_value)):
            resolve = await run_git_async(
                root,
                *git_prefix,
                "rev-parse",
                ref_value + "^{commit}",
                config=self.config,
            )
            resolved_stdout = str(resolve.get("stdout", "")).strip()
            if not resolve.get("ok") or not resolved_stdout:
                resolve_stderr = str(
                    resolve.get("stderr", "") or resolve.get("error", "")
                )
                return failure(
                    _bad_ref_reason(resolve_stderr.lower()),
                    directory=directory,
                    failing_ref=side,
                    stderr=resolve_stderr,
                )
            resolved[side] = resolved_stdout
        from_sha = resolved["from"]
        to_sha = resolved["to"]
        etag = (
            'W/"'
            + hashlib.sha1(f"{from_sha}|{to_sha}|{target_path}|v1".encode()).hexdigest()
            + '"'
        )
        cache_headers = _cache_headers(etag)
        if _is_full_sha(from_value) and _is_full_sha(to_value):
            cache_headers["Cache-Control"] = "private, immutable"
        else:
            cache_headers["Cache-Control"] = "private, no-cache"
        if if_none_match and if_none_match == etag:
            return GitHttpResult(status_code=304, headers=cache_headers)
        ns = await run_git_async(
            root,
            *git_prefix,
            "diff",
            "--relative",
            "--name-status",
            from_sha,
            to_sha,
            config=self.config,
        )
        if not ns.get("ok"):
            return failure(
                "git_error",
                directory=directory,
                stderr=str(ns.get("stderr", "") or ns.get("error", "")),
            )
        status = "unchanged"
        old_path: str | None = None
        for line in str(ns.get("stdout", "")).splitlines():
            parts = line.split("\t")
            if not parts or not parts[0]:
                continue
            code = parts[0]
            if code.startswith(("R", "C")):
                if len(parts) >= 3 and parts[2] == target_path:
                    status = "renamed"
                    old_path = parts[1]
                    break
                if len(parts) >= 3 and parts[1] == target_path:
                    status = "deleted"
                    break
            elif len(parts) >= 2 and parts[1] == target_path:
                status = {"A": "added", "D": "deleted"}.get(code[0], "modified")
                break
        patch_text = ""
        additions = 0
        deletions = 0
        if status != "unchanged":
            pathspec = [old_path, target_path] if old_path else [target_path]
            diff_result = await run_git_async(
                root,
                *git_prefix,
                "diff",
                "--relative",
                from_sha,
                to_sha,
                "--",
                *pathspec,
                config=self.config,
            )
            if not diff_result.get("ok"):
                return failure(
                    "git_error",
                    directory=directory,
                    stderr=str(
                        diff_result.get("stderr", "") or diff_result.get("error", "")
                    ),
                )
            patch_text = str(diff_result.get("stdout", ""))
            for line in patch_text.splitlines():
                if line.startswith("+") and not line.startswith("+++"):
                    additions += 1
                elif line.startswith("-") and not line.startswith("---"):
                    deletions += 1
        truncated = len(patch_text) > MAX_PATCH_BYTES
        if truncated:
            patch_text = patch_text[:MAX_PATCH_BYTES]
        base_content = ""
        base_size = 0
        base_truncated = False
        is_binary = False
        if status != "added":
            blob_path = old_path or target_path
            show = await run_git_async(
                root,
                *git_prefix,
                "show",
                f"{from_sha}:./{blob_path}",
                bytes_stdout=True,
                config=self.config,
            )
            if not show.get("ok"):
                return failure(
                    "git_error",
                    directory=directory,
                    stderr=str(show.get("stderr", "") or show.get("error", "")),
                )
            raw_blob = show.get("stdout", b"")
            if isinstance(raw_blob, str):
                raw_blob = raw_blob.encode("utf-8")
            base_size = len(raw_blob)
            if b"\x00" in raw_blob[:8000]:
                is_binary = True
            base_truncated = len(raw_blob) > MAX_BASE_BLOB_BYTES
            if base_truncated:
                raw_blob = raw_blob[:MAX_BASE_BLOB_BYTES]
            base_content = raw_blob.decode("utf-8", errors="replace")
        if any(line.startswith("Binary files") for line in patch_text.splitlines()):
            is_binary = True
        if is_binary:
            patch_text_out: str | None = None
            additions_out: int | None = None
            deletions_out: int | None = None
            base_content = ""
        else:
            patch_text_out = patch_text
            additions_out = additions
            deletions_out = deletions
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                loaded=True,
                directory=directory,
                umo=umo,
                worktree=directory,
                **{"from": from_value, "to": to_value},
                from_sha=from_sha,
                to_sha=to_sha,
                path=target_path,
                status=status,
                old_path=old_path,
                is_binary=is_binary,
                base_content=base_content,
                base_size=base_size,
                base_truncated=base_truncated,
                patch=patch_text_out,
                additions=additions_out,
                deletions=deletions_out,
                truncated=truncated,
                truncated_at_bytes=MAX_PATCH_BYTES if truncated else 0,
                max_bytes=MAX_PATCH_BYTES,
            ),
            headers=cache_headers,
        )

    async def file_export(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Export a historical file blob to the core temp directory."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    exported=False,
                    umo=umo,
                    worktree=worktree,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        raw_path = body.get("path")
        raw_ref = body.get("ref")
        target_path = raw_path.strip() if isinstance(raw_path, str) else ""
        ref_value = raw_ref.strip() if isinstance(raw_ref, str) else ""
        for value in (target_path, ref_value):
            if (
                not value
                or len(value) > MAX_PARAM_LENGTH
                or "\n" in value
                or "\r" in value
                or "\x00" in value
            ):
                return failure("invalid_param")
        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(reason, directory=directory, stderr=stderr, loaded=False)
        if _validate_repo_relative_file(target_path, root) is not None:
            return failure("path_unsafe", directory=directory)
        git_prefix = ("-c", "color.ui=never")
        resolve = await run_git_async(
            root,
            *git_prefix,
            "rev-parse",
            ref_value + "^{commit}",
            config=self.config,
        )
        resolved_stdout = str(resolve.get("stdout", "")).strip()
        if not resolve.get("ok") or not resolved_stdout:
            resolve_stderr = str(resolve.get("stderr", "") or resolve.get("error", ""))
            return failure(
                _bad_ref_reason(resolve_stderr.lower()),
                directory=directory,
                stderr=resolve_stderr,
            )
        resolved_sha = resolved_stdout
        show = await run_git_async(
            root,
            *git_prefix,
            "show",
            f"{resolved_sha}:./{target_path}",
            bytes_stdout=True,
            config=self.config,
        )
        if not show.get("ok"):
            show_stderr = str(show.get("stderr", "") or show.get("error", ""))
            show_lower = show_stderr.lower()
            if (
                "exists on disk, but not in" in show_lower
                or "does not exist in" in show_lower
                or "path not in" in show_lower
            ):
                failure_reason = "file_missing_at_ref"
            elif "bad revision" in show_lower or "bad object" in show_lower:
                failure_reason = "ref_not_found"
            else:
                failure_reason = "git_error"
            return failure(
                failure_reason,
                directory=directory,
                path=target_path,
                ref=ref_value,
                stderr=show_stderr,
            )
        raw = show.get("stdout", b"")
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        sha7 = resolved_sha[:7]
        export_root = (
            Path(get_astrbot_temp_path())
            / "git-history"
            / hashlib.sha256(owner.encode("utf-8")).hexdigest()
        )
        target = export_root / sha7 / Path(target_path)
        try:
            export_root_resolved = export_root.resolve()
            resolved_target = target.resolve()
            if not resolved_target.is_relative_to(export_root_resolved):
                return failure("path_unsafe", directory=directory)
            target.parent.mkdir(parents=True, exist_ok=True)
            overwritten = target.exists()
            target.write_bytes(raw)
        except OSError as exc:
            logger.error("git-file-export write failed: %s", exc)
            return failure(
                "git_error",
                directory=directory,
                path=target_path,
                ref=ref_value,
                stderr=str(exc),
            )
        response = _make_envelope(
            success=True,
            elapsed_ms=elapsed(),
            exported=True,
            directory=directory,
            umo=umo,
            worktree=directory,
            path=target_path,
            ref=ref_value,
            resolved_sha=resolved_sha,
            abs_path=str(target).replace("\\", "/"),
            size=len(raw),
            is_binary=b"\x00" in raw[:8000],
            overwritten=overwritten,
        )
        try:
            from astrbot.core.platform.sources.webchat.message_parts_helper import (
                _copy_file_to_attachment_part,
            )

            attachments_dir = Path(get_astrbot_data_path()) / "attachments"
            attachments_dir.mkdir(parents=True, exist_ok=True)
            part = await _copy_file_to_attachment_part(
                file_path=str(target),
                attach_type="file",
                insert_attachment=self.db.insert_attachment,
                attachments_dir=attachments_dir,
                display_name=Path(target_path).name,
            )
            if part is not None and part.get("attachment_id"):
                response["data"]["attachment_id"] = part["attachment_id"]
        except Exception as exc:
            logger.warning("git-file-export attachment copy failed: %s", exc)
        return GitHttpResult(body=response)

    async def _staged_files(self, root: Path) -> list[str]:
        """Return staged repository-relative paths for the owned workspace.

        Args:
            root: Owned workspace directory.

        Returns:
            Staged paths in Git output order, or an empty list on failure.
        """
        result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "diff",
            "--relative",
            "--cached",
            "--name-only",
            "-z",
            "--diff-filter=AMRD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            return []
        return [path for path in str(result.get("stdout", "")).split("\0") if path]

    async def _post_mutation_branch_state(self, root: Path) -> dict[str, Any]:
        """Read the branch snapshot returned by branch mutations.

        Args:
            root: Owned workspace directory.

        Returns:
            Branch list, count, current branch and detached flag.
        """
        branches: list[dict[str, Any]] = []
        result = await run_git_async(
            root,
            "for-each-ref",
            f"--format={_FOR_EACH_REF_FORMAT}",
            "refs/heads/",
            "refs/remotes/",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if result.get("ok"):
            branches = _parse_for_each_ref(str(result.get("stdout", "")))
        current_name = next((b["name"] for b in branches if b["current"]), None)
        detached = False
        if current_name is None:
            head_result = await run_git_async(
                root,
                "rev-parse",
                "--abbrev-ref",
                "HEAD",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if (
                head_result.get("ok")
                and str(head_result.get("stdout", "")).strip() == "HEAD"
            ):
                detached = True
        return {
            "branches": branches,
            "total": len(branches),
            "current": current_name,
            "detached": detached,
        }

    async def init_repo(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Initialize a Git repository in an owned plain directory."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        if not isinstance(body, dict):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path="",
                )
            )
        path = body.get("path")
        initial_branch = body.get("initial_branch", "main")
        bare = body.get("bare", False)
        force = body.get("force", False)
        if not isinstance(path, str):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=str(path or ""),
                )
            )
        if not path or not path.strip():
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )
        if not isinstance(initial_branch, str):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )
        if not isinstance(bare, bool):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )
        if not isinstance(force, bool):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )

        root = await self._workspace_root(owner, role, umo, worktree)
        candidate = Path(path)
        if not candidate.is_absolute():
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )
        try:
            target = candidate.resolve()
        except (OSError, RuntimeError):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )
        if target != root:
            raise WorkspaceGitError("Path is outside the owned workspace", 403)
        if not target.is_dir():
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="path_not_directory",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )
        if (target / ".git").exists():
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="already_a_git_repo",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )
        if not force and any(target.iterdir()):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="directory_not_empty",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=path,
                )
            )

        args = ["init"]
        if bare:
            args.append("--bare")
        args.extend(["-b", initial_branch])
        result = await run_git_async(target, *args, timeout=30.0, config=self.config)
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            lower = stderr_text.lower()
            if (
                "unknown switch" in lower
                or "unknown option" in lower
                or "usage:" in lower
            ):
                fallback_args = ["init"]
                if bare:
                    fallback_args.append("--bare")
                result = await run_git_async(
                    target, *fallback_args, timeout=30.0, config=self.config
                )
                if result.get("ok"):
                    ref_result = await run_git_async(
                        target,
                        "symbolic-ref",
                        "HEAD",
                        f"refs/heads/{initial_branch}",
                        config=self.config,
                    )
                    if not ref_result.get("ok"):
                        logger.warning(
                            "git init fallback symbolic-ref failed: %s",
                            ref_result.get("stderr", ""),
                        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            error_text = str(result.get("error", "")).lower()
            missing = bool(result.get("missing")) or (
                "not installed" in error_text or "not found" in error_text
            )
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="git_unavailable" if missing else "init_failed",
                    elapsed_ms=elapsed(),
                    initialized=False,
                    path=str(target),
                    stderr=stderr_text[:GIT_INIT_STDERR_TRUNCATE_BYTES],
                )
            )
        git_dir = str(target) if bare else f"{target}/.git"
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                initialized=True,
                path=str(target),
                initial_branch=initial_branch,
                bare=bare,
                force=force,
                git_dir=git_dir,
                umo=umo,
                worktree="",
            )
        )

    async def _stage_files(
        self,
        *,
        action: str,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Stage or unstage files using the shared request validation."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        flag_name = "staged" if action == "stage" else "unstaged"

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    **{flag_name: False},
                    files=[],
                    staged_count=0,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body", umo=umo, worktree=worktree)
        files = body.get("files")
        all_flag = body.get("all")
        has_files = files is not None
        has_all = all_flag is not None
        if has_files and has_all:
            return failure("invalid_files", umo=umo, worktree=worktree)
        if not has_files and not has_all:
            return failure("invalid_files", umo=umo, worktree=worktree)
        if has_files:
            if (
                not isinstance(files, list)
                or not files
                or len(files) > MAX_STAGE_FILES
                or not all(isinstance(item, str) for item in files)
            ):
                return failure("invalid_files", umo=umo, worktree=worktree)
        elif not isinstance(all_flag, bool):
            return failure("invalid_files", umo=umo, worktree=worktree)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        if has_files:
            for file_path in files:
                if _validate_repo_relative_file(file_path, root) is not None:
                    return failure(
                        "path_unsafe",
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                    )

        if action == "stage":
            if has_files:
                args = ["-c", "color.ui=never", "add", "-f", "--", *files]
            else:
                args = ["-c", "color.ui=never", "add", "-A", "--", "."]
        else:
            if has_files:
                args = [
                    "-c",
                    "color.ui=never",
                    "reset",
                    "HEAD",
                    "--quiet",
                    "--",
                    *files,
                ]
            else:
                args = ["-c", "color.ui=never", "reset", "HEAD", "--quiet", "--", "."]
        result = await run_git_async(root, *args, config=self.config)
        if not result.get("ok"):
            return failure(
                "git_error",
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=str(result.get("stderr", "") or result.get("error", ""))[
                    :STAGE_STDERR_TRUNCATE_BYTES
                ],
            )
        staged_files = await self._staged_files(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                **{flag_name: True},
                files=staged_files,
                staged_count=len(staged_files),
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def stage(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Stage selected files or all workspace changes."""
        return await self._stage_files(
            action="stage",
            owner=owner,
            role=role,
            umo=umo,
            worktree=worktree,
            body=body,
        )

    async def unstage(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Unstage selected files or all staged workspace changes."""
        return await self._stage_files(
            action="unstage",
            owner=owner,
            role=role,
            umo=umo,
            worktree=worktree,
            body=body,
        )

    async def commit(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Create a commit from staged changes using a stdin message."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    committed=False,
                    sha="",
                    files=[],
                    committed_count=0,
                    staged_count=0,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body", umo=umo, worktree=worktree)
        message = body.get("message")
        if (
            not isinstance(message, str)
            or not message
            or len(message) > MAX_COMMIT_MESSAGE_LENGTH
        ):
            return failure("invalid_message", umo=umo, worktree=worktree)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        pre_staged = await self._staged_files(root)
        if not pre_staged:
            return failure(
                "nothing_to_commit",
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "commit",
            "-F",
            "-",
            input_text=message,
            encoding="utf-8",
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            return failure(
                _classify_commit_error(stderr_text),
                files=pre_staged,
                staged_count=len(pre_staged),
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        sha = ""
        sha_result = await run_git_async(
            root,
            "rev-parse",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if sha_result.get("ok") and sha_result.get("stdout"):
            sha = str(sha_result["stdout"]).strip()
        post_staged = await self._staged_files(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                committed=True,
                sha=sha,
                files=pre_staged,
                committed_count=len(pre_staged),
                staged_count=len(post_staged),
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def commit_amend(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Amend the current HEAD commit message with protection checks."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    amended=False,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        message = body.get("message")
        if (
            not isinstance(message, str)
            or not message
            or len(message) > MAX_COMMIT_MESSAGE_LENGTH
        ):
            return failure("invalid_message")

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        head_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not head_result.get("ok"):
            stderr_text = str(
                head_result.get("stderr", "") or head_result.get("error", "")
            )
            lower = stderr_text.lower()
            head_reason = (
                "empty_repository"
                if "needed a single revision" in lower or "ambiguous" in lower
                else "git_error"
            )
            return failure(
                head_reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        operation = await self._detect_conflict_operation(root)
        if operation is not None:
            return failure(
                "operation_in_progress",
                operation=operation,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        parents_result = await run_git_async(
            root,
            "rev-list",
            "--parents",
            "-n",
            "1",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if parents_result.get("ok"):
            if len(str(parents_result.get("stdout", "")).split()) > 2:
                return failure(
                    "cannot_amend_merge_commit",
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
        staged = await self._staged_files(root)
        if staged:
            return failure(
                "staged_changes_present",
                staged_files=staged,
                staged_count=len(staged),
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        before_sha = str(head_result.get("stdout", "")).strip()
        result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "commit",
            "--amend",
            "-F",
            "-",
            input_text=message,
            encoding="utf-8",
            timeout=30.0,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            amend_reason = _classify_commit_error(stderr_text)
            if amend_reason == "git_error":
                amend_reason = "amend_failed"
            return failure(
                amend_reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        after_result = await run_git_async(
            root,
            "rev-parse",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        after_sha = (
            str(after_result.get("stdout", "")).strip()
            if after_result.get("ok")
            else ""
        )
        subject_result = await run_git_async(
            root,
            "log",
            "-1",
            "--pretty=%s",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        subject = str(subject_result.get("stdout", "")).strip()
        message_result = await run_git_async(
            root,
            "log",
            "-1",
            "--pretty=%B",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        full_message = (
            str(message_result.get("stdout", "")).rstrip("\n")
            if message_result.get("ok")
            else message
        )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                amended=True,
                before_sha=before_sha,
                after_sha=after_sha,
                subject=subject,
                message=full_message,
                files_changed=[],
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def branch_create(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Create a local branch from HEAD or an explicit start point."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, name: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    created=False,
                    name=name,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body", "")
        name = body.get("name")
        start_point = body.get("start_point", "HEAD")
        force = bool(body.get("force", False))
        if not isinstance(name, str) or not name:
            return failure("invalid_param", str(name or ""))
        if not isinstance(start_point, str):
            return failure("invalid_param", name)
        if not _is_valid_ref_name(name):
            return failure("invalid_branch", name)
        if start_point != "HEAD" and not _is_valid_ref_name(start_point):
            return failure("invalid_param", name)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                name,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        args = ["branch"]
        if force:
            args.append("-f")
        args.append(name)
        if start_point != "HEAD":
            args.append(start_point)
        result = await run_git_async(
            root,
            *args,
            timeout=GIT_DEFAULT_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            lower = stderr_text.lower()
            branch_reason = "git_error"
            if "already exists" in lower:
                branch_reason = "branch_exists"
            elif "not a valid branch name" in lower:
                branch_reason = "invalid_branch"
            return failure(
                branch_reason,
                name,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        sha_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            f"{name}^{{commit}}",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        sha = str(sha_result.get("stdout", "")).strip() if sha_result.get("ok") else ""
        post_state = await self._post_mutation_branch_state(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                created=True,
                name=name,
                sha=sha,
                start_point=start_point,
                force=force,
                current=post_state["current"],
                detached=post_state["detached"],
                branches=post_state["branches"],
                total=post_state["total"],
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def branch_switch(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Switch the current branch with dirty-tree and field checks."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, name: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    switched=False,
                    name=name,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body", "")
        name = body.get("name")
        create = bool(body.get("create", False))
        start_point = body.get("start_point")
        force = bool(body.get("force", False))
        detach = bool(body.get("detach", False))
        if not isinstance(name, str) or not name:
            return failure("invalid_param", str(name or ""))
        if start_point is not None and not isinstance(start_point, str):
            return failure("invalid_param", name)
        if not _is_valid_ref_name(name):
            return failure("invalid_branch", name)
        if (
            create
            and start_point is not None
            and start_point != "HEAD"
            and not _is_valid_ref_name(start_point)
        ):
            return failure("invalid_param", name)
        cross_err: str | None = None
        if create and detach:
            cross_err = "create and detach are mutually exclusive"
        elif start_point is not None and not create:
            cross_err = "start_point only valid with create=true"
        if cross_err is not None:
            return failure("invalid_body", name, stderr=cross_err)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                name,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        head_result = await run_git_async(
            root,
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        head_out = (
            str(head_result.get("stdout", "")).strip() if head_result.get("ok") else ""
        )
        previous = head_out if head_out and head_out != "HEAD" else None
        if not force:
            status_result = await run_git_async(
                root,
                "status",
                "--porcelain",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if status_result.get("ok") and str(status_result.get("stdout", "")).strip():
                return failure(
                    "worktree_dirty",
                    name,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr="working tree has uncommitted changes",
                )
        args = ["switch"]
        if create:
            args.append("-c")
        if force and not create:
            args.append("-f")
        if detach:
            args.append("--detach")
        args.append(name)
        if create and start_point is not None and start_point != "HEAD":
            args.append(start_point)
        result = await run_git_async(
            root,
            *args,
            timeout=GIT_DEFAULT_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            return failure(
                _classify_switch_stderr(stderr_text),
                name,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        post_state = await self._post_mutation_branch_state(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                switched=True,
                name=name,
                previous=previous,
                created=create,
                force=force,
                detach=detach,
                current=post_state["current"],
                detached=post_state["detached"],
                branches=post_state["branches"],
                total=post_state["total"],
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def branch_delete(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Delete a local branch while hard-rejecting the current branch."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, name: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    deleted=False,
                    name=name,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body", "")
        name = body.get("name")
        force = bool(body.get("force", False))
        if not isinstance(name, str) or not name:
            return failure("invalid_param", str(name or ""))
        if not _is_valid_ref_name(name):
            return failure("invalid_branch", name)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                name,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        head_result = await run_git_async(
            root,
            "rev-parse",
            "--abbrev-ref",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        current = (
            str(head_result.get("stdout", "")).strip()
            if head_result.get("ok")
            else None
        )
        if (current == name) and current not in (None, "", "HEAD"):
            return failure(
                "branch_is_current",
                name,
                was_current=True,
                current=current,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=f"cannot delete current branch '{name}'",
            )
        flag = "-D" if force else "-d"
        result = await run_git_async(
            root,
            "branch",
            flag,
            name,
            timeout=GIT_DEFAULT_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            lower = stderr_text.lower()
            delete_reason = "git_error"
            if "not found" in lower:
                delete_reason = "branch_not_found"
            elif "not fully merged" in lower:
                delete_reason = "branch_not_merged"
            elif "checked out" in lower:
                delete_reason = "branch_is_current"
            return failure(
                delete_reason,
                name,
                was_current=False,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        post_state = await self._post_mutation_branch_state(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                deleted=True,
                name=name,
                force=force,
                was_current=False,
                current=post_state["current"],
                detached=post_state["detached"],
                branches=post_state["branches"],
                total=post_state["total"],
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def file_restore(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Restore a workspace file using the legacy scope auto-detection."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        if not isinstance(body, dict):
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=False,
                    umo=None,
                    file="",
                    directory=None,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                )
            )
        file_field = body.get("file", "")
        if not isinstance(file_field, str) or not file_field.strip():
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=False,
                    umo=None,
                    file="",
                    directory=None,
                    reason="missing_file",
                    elapsed_ms=elapsed(),
                )
            )
        file_path = file_field.strip()
        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    reason=reason,
                    stderr=stderr,
                    elapsed_ms=elapsed(),
                )
            )
        if _validate_repo_relative_file(file_path, root) is not None:
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                )
            )
        root_resolved = root.resolve()
        target = (root_resolved / file_path.replace("\\", "/")).resolve()
        status = await run_git_async(
            root,
            "status",
            "--porcelain",
            "--",
            file_path,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not status.get("ok"):
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    reason="git_error",
                    stderr=str(status.get("stderr", "") or status.get("error", "")),
                    elapsed_ms=elapsed(),
                )
            )
        porcelain = str(status.get("stdout", ""))
        if not porcelain.strip():
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    reason="not_modified",
                    elapsed_ms=elapsed(),
                )
            )
        first_line = porcelain.splitlines()[0] if porcelain else ""
        x_status = first_line[0] if len(first_line) >= 1 else " "
        y_status = first_line[1] if len(first_line) >= 2 else " "
        if x_status == "?" and y_status == "?":
            if not target.exists():
                return GitHttpResult(
                    body=_make_file_restore_envelope(
                        restored=False,
                        umo=umo,
                        file=file_path,
                        directory=directory,
                        reason="not_modified",
                        elapsed_ms=elapsed(),
                    )
                )
            try:
                target.unlink()
            except OSError as exc:
                return GitHttpResult(
                    body=_make_file_restore_envelope(
                        restored=False,
                        umo=umo,
                        file=file_path,
                        directory=directory,
                        reason="git_error",
                        stderr=str(exc),
                        elapsed_ms=elapsed(),
                    )
                )
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=True,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    scope="unstaged",
                    elapsed_ms=elapsed(),
                )
            )
        is_intent_to_add = x_status == " " and y_status == "A"
        is_added_staged = x_status == "A"
        is_truly_staged = x_status in _X_TRULY_STAGED
        is_worktree_dirty = y_status in _WORKTREE_Y
        if is_intent_to_add or is_added_staged:
            scope = "unstaged"
            restore_args = ["-c", "color.ui=never", "reset", "HEAD", "--", file_path]
        elif is_truly_staged:
            scope = "staged"
            restore_args = [
                "-c",
                "color.ui=never",
                "checkout",
                "HEAD",
                "--",
                file_path,
            ]
        elif is_worktree_dirty:
            scope = "unstaged"
            restore_args = ["-c", "color.ui=never", "checkout", "--", file_path]
        else:
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    reason="not_modified",
                    elapsed_ms=elapsed(),
                )
            )
        result = await run_git_async(root, *restore_args, config=self.config)
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            lower = stderr_text.lower()
            restore_reason = (
                "untracked_file"
                if "did not match any file" in lower or "unknown revision" in lower
                else "git_error"
            )
            return GitHttpResult(
                body=_make_file_restore_envelope(
                    restored=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    scope=scope,
                    reason=restore_reason,
                    stderr=stderr_text,
                    elapsed_ms=elapsed(),
                )
            )
        return GitHttpResult(
            body=_make_file_restore_envelope(
                restored=True,
                umo=umo,
                file=file_path,
                directory=directory,
                scope=scope,
                elapsed_ms=elapsed(),
            )
        )

    async def file_discard_hunk(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Discard one unified-diff hunk using git apply --reverse."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        if not isinstance(body, dict):
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=None,
                    file="",
                    directory=None,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                )
            )
        file_field = body.get("file", "")
        if not isinstance(file_field, str) or not file_field.strip():
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=None,
                    file="",
                    directory=None,
                    reason="missing_file",
                    elapsed_ms=elapsed(),
                )
            )
        file_path = file_field.strip()
        patch_text = body.get("patch_text", "")
        if not isinstance(patch_text, str):
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=None,
                    file="",
                    directory=None,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                )
            )
        if not patch_text:
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=None,
                    file=file_path,
                    directory=None,
                    reason="patch_empty",
                    elapsed_ms=elapsed(),
                )
            )
        patch_bytes = patch_text.encode("utf-8")
        if len(patch_bytes) > DISCARD_HUNK_MAX_PATCH_BYTES:
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=None,
                    file=file_path,
                    directory=None,
                    reason="patch_too_large",
                    elapsed_ms=elapsed(),
                )
            )
        patch_sha = hashlib.sha256(patch_bytes).hexdigest()[:16]

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    patch_sha=patch_sha,
                    reason=reason,
                    stderr=stderr,
                    elapsed_ms=elapsed(),
                )
            )
        if _validate_repo_relative_file(file_path, root) is not None:
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    patch_sha=patch_sha,
                    reason="path_unsafe",
                    elapsed_ms=elapsed(),
                )
            )
        target = (root.resolve() / file_path.replace("\\", "/")).resolve()
        if not target.exists():
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    patch_sha=patch_sha,
                    reason="file_not_found",
                    elapsed_ms=elapsed(),
                )
            )
        patch_meta = _parse_patch_header(patch_text, file_path)
        if patch_meta.err is not None:
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    patch_sha=patch_sha,
                    reason=patch_meta.err,
                    elapsed_ms=elapsed(),
                )
            )

        raw_scope = body.get("scope")
        client_scope = raw_scope if isinstance(raw_scope, str) else None
        if client_scope not in ("unstaged", "staged", "all"):
            client_scope = None
        if client_scope in ("unstaged", "staged"):
            scope = client_scope
        else:
            status = await run_git_async(
                root,
                "status",
                "--porcelain",
                "--",
                file_path,
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if not status.get("ok"):
                return GitHttpResult(
                    body=_make_file_discard_hunk_envelope(
                        discarded=False,
                        umo=umo,
                        file=file_path,
                        directory=directory,
                        scope="unstaged",
                        patch_sha=patch_sha,
                        reason="git_error",
                        stderr=str(status.get("stderr", "") or status.get("error", "")),
                        elapsed_ms=elapsed(),
                    )
                )
            porcelain = str(status.get("stdout", ""))
            if not porcelain.strip():
                return GitHttpResult(
                    body=_make_file_discard_hunk_envelope(
                        discarded=False,
                        umo=umo,
                        file=file_path,
                        directory=directory,
                        scope="unstaged",
                        patch_sha=patch_sha,
                        reason="not_modified",
                        elapsed_ms=elapsed(),
                    )
                )
            first_line = porcelain.splitlines()[0]
            x_status = first_line[0] if len(first_line) >= 1 else " "
            y_status = first_line[1] if len(first_line) >= 2 else " "
            if x_status == "?" and y_status == "?":
                return GitHttpResult(
                    body=_make_file_discard_hunk_envelope(
                        discarded=False,
                        umo=umo,
                        file=file_path,
                        directory=directory,
                        scope="unstaged",
                        patch_sha=patch_sha,
                        reason="untracked_file",
                        stderr=porcelain,
                        elapsed_ms=elapsed(),
                    )
                )
            is_intent_to_add = x_status == " " and y_status == "A"
            is_truly_staged = x_status in _X_TRULY_STAGED
            scope = "staged" if is_intent_to_add or is_truly_staged else "unstaged"

        apply_base = ["-c", "color.ui=never", "apply"]
        if scope == "staged":
            apply_base.extend(["--check", "--reverse", "--cached"])
        else:
            apply_base.extend(["--check", "--reverse"])
        apply_base.extend(["--whitespace=error", "--no-unsafe-paths"])
        check = await run_git_async(
            root,
            *apply_base,
            input_text=patch_text,
            encoding="utf-8",
            config=self.config,
        )
        if not check.get("ok"):
            stderr_text = str(check.get("stderr", "") or check.get("error", ""))
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    scope=scope,
                    patch_sha=patch_sha,
                    reason=_classify_apply_failure(stderr_text),
                    stderr=stderr_text,
                    elapsed_ms=elapsed(),
                )
            )
        apply_args = [item for item in apply_base if item != "--check"]
        apply_result = await run_git_async(
            root,
            *apply_args,
            input_text=patch_text,
            encoding="utf-8",
            config=self.config,
        )
        if not apply_result.get("ok"):
            return GitHttpResult(
                body=_make_file_discard_hunk_envelope(
                    discarded=False,
                    umo=umo,
                    file=file_path,
                    directory=directory,
                    scope=scope,
                    patch_sha=patch_sha,
                    reason="patch_apply_failed",
                    stderr=str(
                        apply_result.get("stderr", "") or apply_result.get("error", "")
                    ),
                    elapsed_ms=elapsed(),
                )
            )
        return GitHttpResult(
            body=_make_file_discard_hunk_envelope(
                discarded=True,
                umo=umo,
                file=file_path,
                directory=directory,
                scope=scope,
                hunks=patch_meta.hunk_count,
                patch_sha=patch_sha,
                elapsed_ms=elapsed(),
            )
        )

    async def merge(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Merge a reference into the owned workspace HEAD."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, source: str = "", **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    merged=False,
                    source=source,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        source = body.get("source")
        message = body.get("message", "")
        no_ff = bool(body.get("no_ff", False))
        ff_only = bool(body.get("ff_only", False))
        squash = bool(body.get("squash", False))
        if not isinstance(source, str) or not source.strip():
            return failure("invalid_body")
        source = source.strip()
        if not isinstance(message, str) or len(message) > MAX_COMMIT_MESSAGE_LENGTH:
            return failure("invalid_body", source=source)
        if (no_ff and ff_only) or (squash and no_ff) or (squash and ff_only):
            return failure(
                "invalid_body",
                source=source,
                stderr="no_ff/ff_only/squash mutual exclusion violated",
            )
        if not _is_valid_ref_name(source):
            return failure("invalid_branch", source=source)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                source=source,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        operation = await self._detect_conflict_operation(root)
        if operation is not None:
            return failure(
                "operation_in_progress",
                source=source,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=f"operation already in progress: {operation}",
            )
        if not squash:
            status_result = await run_git_async(
                root,
                "-c",
                "color.ui=never",
                "status",
                "--porcelain",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if status_result.get("ok") and str(status_result.get("stdout", "")).strip():
                return failure(
                    "worktree_dirty",
                    source=source,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr="working tree has uncommitted changes",
                )

        args = ["-c", "color.ui=never", "merge", "--no-edit"]
        if no_ff:
            args.append("--no-ff")
        if ff_only:
            args.append("--ff-only")
        if squash:
            args.append("--squash")
        if message:
            args.extend(["-m", message])
        args.append(source)
        result = await run_git_async(root, *args, timeout=30.0, config=self.config)
        stdout = str(result.get("stdout", ""))
        stderr_text = str(result.get("stderr", "") or result.get("error", ""))
        if result.get("ok"):
            lowered = stdout.lower()
            if "already up to date" in lowered or "already up-to-date" in lowered:
                return failure(
                    "merge_already_up_to_date",
                    source=source,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            if squash:
                files_result = await run_git_async(
                    root,
                    "-c",
                    "color.ui=never",
                    "diff",
                    "--cached",
                    "--name-only",
                    "--relative",
                    timeout=GIT_PROBE_TIMEOUT_SECONDS,
                    config=self.config,
                )
                files_touched = (
                    [
                        path
                        for path in str(files_result.get("stdout", "")).splitlines()
                        if path.strip()
                    ]
                    if files_result.get("ok")
                    else []
                )
                return GitHttpResult(
                    body=_make_envelope(
                        success=True,
                        elapsed_ms=elapsed(),
                        merged=False,
                        source=source,
                        squash=True,
                        files_touched=files_touched,
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                    )
                )
            fast_forward = "fast-forward" in lowered
            sha_result = await run_git_async(
                root,
                "rev-parse",
                "--verify",
                "HEAD",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            merge_sha = (
                str(sha_result.get("stdout", "")).strip()
                if sha_result.get("ok")
                else ""
            )
            message_result = await run_git_async(
                root,
                "log",
                "-1",
                "--pretty=%s",
                "HEAD",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            merge_message = (
                str(message_result.get("stdout", "")).strip()
                if message_result.get("ok")
                else ""
            )
            files_result = await run_git_async(
                root,
                "-c",
                "color.ui=never",
                "diff",
                "--name-only",
                "--relative",
                "HEAD^",
                "HEAD",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            files_touched = (
                [
                    path
                    for path in str(files_result.get("stdout", "")).splitlines()
                    if path.strip()
                ]
                if files_result.get("ok")
                else []
            )
            post_state = await self._post_mutation_branch_state(root)
            return GitHttpResult(
                body=_make_envelope(
                    success=True,
                    elapsed_ms=elapsed(),
                    merged=True,
                    source=source,
                    merge_sha=merge_sha,
                    merge_message=merge_message,
                    fast_forward=fast_forward,
                    squash=False,
                    files_touched=files_touched,
                    current=post_state["current"],
                    detached=post_state["detached"],
                    branches=post_state["branches"],
                    total=post_state["total"],
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            )

        failure_reason = _classify_merge_stderr(stderr_text, stdout)
        conflicted_files = (
            await self._list_conflicted_files(root)
            if failure_reason == "merge_conflict"
            else []
        )
        return failure(
            failure_reason,
            source=source,
            conflict=(failure_reason == "merge_conflict"),
            operation="merge",
            conflicted_files=conflicted_files,
            directory=directory,
            umo=umo,
            worktree=directory,
            stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
        )

    async def cherry_pick(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Cherry-pick one commit onto the owned workspace HEAD."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, ref: str = "", **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    picked=False,
                    ref=ref,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        ref = body.get("ref")
        mainline = body.get("mainline")
        if not isinstance(ref, str) or not ref.strip():
            return failure("invalid_body")
        ref = ref.strip()
        if mainline is not None:
            if (
                not isinstance(mainline, int)
                or isinstance(mainline, bool)
                or mainline < 1
            ):
                return failure(
                    "invalid_param",
                    ref=ref,
                    stderr="mainline must be a positive integer or null",
                )

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        operation = await self._detect_conflict_operation(root)
        if operation is not None:
            return failure(
                "operation_in_progress",
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=f"operation already in progress: {operation}",
            )
        if not _is_valid_ref_name(ref) or not await self._is_commit_ref(root, ref):
            return failure(
                "commit_not_found",
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=f"ref does not resolve to a commit: {ref}",
            )
        status_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "status",
            "--porcelain",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if status_result.get("ok") and str(status_result.get("stdout", "")).strip():
            return failure(
                "worktree_dirty",
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr="working tree has uncommitted changes",
            )

        args = ["-c", "color.ui=never", "cherry-pick", "--no-edit"]
        if mainline is not None:
            args.extend(["-m", str(mainline)])
        args.append(ref)
        result = await run_git_async(root, *args, timeout=30.0, config=self.config)
        if result.get("ok"):
            sha_result = await run_git_async(
                root,
                "rev-parse",
                "--verify",
                "HEAD",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            new_sha = (
                str(sha_result.get("stdout", "")).strip()
                if sha_result.get("ok")
                else ""
            )
            message_result = await run_git_async(
                root,
                "log",
                "-1",
                "--pretty=%s",
                "HEAD",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            original_message = (
                str(message_result.get("stdout", "")).strip()
                if message_result.get("ok")
                else ""
            )
            files_result = await run_git_async(
                root,
                "-c",
                "color.ui=never",
                "diff",
                "--name-only",
                "--relative",
                "HEAD^",
                "HEAD",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            files_touched = (
                [
                    path
                    for path in str(files_result.get("stdout", "")).splitlines()
                    if path.strip()
                ]
                if files_result.get("ok")
                else []
            )
            return GitHttpResult(
                body=_make_envelope(
                    success=True,
                    elapsed_ms=elapsed(),
                    picked=True,
                    ref=ref,
                    new_sha=new_sha,
                    original_message=original_message,
                    files_touched=files_touched,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            )

        stderr_text = str(result.get("stderr", "") or result.get("error", ""))
        failure_reason = _classify_cherry_pick_stderr(stderr_text)
        conflicted_files = (
            await self._list_conflicted_files(root)
            if failure_reason == "cherry_pick_conflict"
            else []
        )
        return failure(
            failure_reason,
            ref=ref,
            conflict=(failure_reason == "cherry_pick_conflict"),
            operation="cherry_pick",
            conflicted_files=conflicted_files,
            directory=directory,
            umo=umo,
            worktree=directory,
            stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
        )

    async def revert(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Create a revert commit for a reference in the owned workspace."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, ref: str = "", **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    reverted=False,
                    ref=ref,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        ref = body.get("ref", "HEAD")
        no_edit = body.get("no_edit", True)
        if not isinstance(ref, str) or not ref:
            return failure("invalid_param", ref=str(ref or ""))
        if no_edit is not True:
            return failure(
                "invalid_param",
                ref=ref,
                stderr="no_edit must be true (headless service, no editor)",
            )

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        if not _is_valid_ref_name(ref) or not await self._is_commit_ref(root, ref):
            return failure(
                "commit_not_found",
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=f"ref does not resolve to a commit: {ref}",
            )
        status_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "status",
            "--porcelain",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not status_result.get("ok"):
            stderr_text = str(
                status_result.get("stderr", "") or status_result.get("error", "")
            )
            lower = stderr_text.lower()
            status_reason = (
                "empty_repository"
                if "does not have any commits" in lower or "no commits" in lower
                else "git_error"
            )
            return failure(
                status_reason,
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text,
            )
        if str(status_result.get("stdout", "")).strip():
            return failure(
                "worktree_dirty",
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr="working tree has uncommitted changes",
            )
        result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "revert",
            "--no-edit",
            ref,
            timeout=30.0,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            return failure(
                _classify_revert_stderr(stderr_text),
                ref=ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        sha_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        revert_sha = (
            str(sha_result.get("stdout", "")).strip() if sha_result.get("ok") else ""
        )
        message_result = await run_git_async(
            root,
            "log",
            "-1",
            "--pretty=%s",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        revert_message = (
            str(message_result.get("stdout", "")).strip()
            if message_result.get("ok")
            else ""
        )
        files_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "diff",
            "--name-only",
            "--relative",
            "HEAD^",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        files_touched = (
            [
                line.strip()
                for line in str(files_result.get("stdout", "")).splitlines()
                if line.strip()
            ]
            if files_result.get("ok")
            else []
        )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                reverted=True,
                ref=ref,
                revert_sha=revert_sha,
                revert_message=revert_message,
                files_touched=files_touched,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def reset(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Reset the current branch to an explicit commit."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            body_ref = str(body.get("ref", "")) if isinstance(body, dict) else ""
            body_mode = str(body.get("mode", "")) if isinstance(body, dict) else ""
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    reset=False,
                    ref=fields.pop("ref", body_ref),
                    mode=fields.pop("mode", body_mode),
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        ref = body.get("ref")
        mode = body.get("mode", "mixed")
        if not isinstance(ref, str) or not ref:
            return failure(
                "invalid_param",
                stderr="ref is required (no HEAD default for a destructive op)",
            )
        if ref.startswith("-"):
            return failure("invalid_param", stderr="ref must not start with '-'")
        if mode not in VALID_RESET_MODES:
            return failure(
                "invalid_param", stderr=f"mode must be one of {VALID_RESET_MODES}"
            )

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        if not await self._is_commit_ref(root, ref):
            return failure(
                "commit_not_found",
                stderr=f"ref does not resolve to a commit: {ref}",
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        sha_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            f"{ref}^{{commit}}",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        target_sha = (
            str(sha_result.get("stdout", "")).strip() if sha_result.get("ok") else ""
        )
        conflict_operation = await self._detect_conflict_operation(root)
        if conflict_operation is not None:
            return failure(
                "operation_in_progress",
                stderr=f"a {conflict_operation} operation is in progress",
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        before_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        before_sha = (
            str(before_result.get("stdout", "")).strip()
            if before_result.get("ok")
            else ""
        )
        result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "reset",
            f"--{mode}",
            target_sha,
            timeout=30.0,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            return failure(
                _classify_reset_stderr(stderr_text),
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                reset=True,
                ref=ref,
                mode=mode,
                before_sha=before_sha,
                after_sha=target_sha,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def squash(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Squash contiguous commits from HEAD into one replacement commit."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        if not isinstance(body, dict):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                    squashed=False,
                )
            )
        commits_raw = body.get("commits")
        message = body.get("message")
        if (
            not isinstance(commits_raw, list)
            or len(commits_raw) < 2
            or len(commits_raw) > MAX_SQUASH_COMMITS
            or any(
                not isinstance(item, str) or not item.strip() for item in commits_raw
            )
        ):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    squashed=False,
                    stderr="commits must be a list of 2..100 non-empty sha strings",
                )
            )
        if (
            not isinstance(message, str)
            or not message.strip()
            or len(message) > MAX_COMMIT_MESSAGE_LENGTH
        ):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_message",
                    elapsed_ms=elapsed(),
                    squashed=False,
                    stderr="message must be a non-empty string (<= 8192 chars)",
                )
            )
        commits = [item.strip() for item in commits_raw]

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    squashed=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )

        def failure(reason_code: str, stderr_text: str = "") -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason_code,
                    elapsed_ms=elapsed(),
                    squashed=False,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
                )
            )

        in_progress = await self._detect_conflict_operation(root)
        if in_progress is not None:
            return failure(
                "operation_in_progress", f"{in_progress} already in progress"
            )
        status_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "status",
            "--porcelain",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not status_result.get("ok"):
            stderr_text = str(
                status_result.get("stderr", "") or status_result.get("error", "")
            )
            lower = stderr_text.lower()
            if "does not have any commits" in lower or "no commits" in lower:
                return failure("empty_repository", stderr_text)
            return failure("git_error", stderr_text)
        if str(status_result.get("stdout", "")).strip():
            return failure("worktree_dirty", "working tree has uncommitted changes")

        resolved: list[str] = []
        for item in commits:
            result = await run_git_async(
                root,
                "rev-parse",
                "--verify",
                f"{item}^{{commit}}",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if not result.get("ok"):
                return failure(
                    "commit_not_found",
                    f"cannot resolve commit: {item}\n{result.get('stderr', '')}",
                )
            resolved.append(str(result.get("stdout", "")).strip())
        resolved = list(dict.fromkeys(resolved))
        if len(resolved) < 2:
            return failure("invalid_param", "commits contain duplicate entries")
        head_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not head_result.get("ok"):
            return failure("git_error", str(head_result.get("stderr", "")))
        old_head_sha = str(head_result.get("stdout", "")).strip()
        rev_list = await run_git_async(
            root,
            "rev-list",
            "HEAD",
            "-n",
            str(len(resolved)),
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not rev_list.get("ok"):
            return failure("not_contiguous", str(rev_list.get("stderr", "")))
        top_shas = [
            line.strip()
            for line in str(rev_list.get("stdout", "")).splitlines()
            if line.strip()
        ]
        if len(top_shas) < len(resolved):
            return failure(
                "not_contiguous", "repository has fewer commits than the selection"
            )
        selected_set = set(resolved)
        if old_head_sha not in selected_set:
            return failure(
                "head_not_selected", "HEAD must be included in the selection"
            )
        if set(top_shas) != selected_set:
            return failure(
                "not_contiguous",
                "selected commits are not a contiguous range from HEAD",
            )
        oldest = top_shas[-1]
        parent = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            f"{oldest}^",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not parent.get("ok"):
            return failure("root_commit", "squashing the root commit is not supported")
        base = str(parent.get("stdout", "")).strip()
        reset_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "reset",
            "--soft",
            base,
            timeout=30.0,
            config=self.config,
        )
        if not reset_result.get("ok"):
            return failure("git_error", str(reset_result.get("stderr", "")))
        commit_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "commit",
            "-F",
            "-",
            input_text=message,
            encoding="utf-8",
            timeout=30.0,
            config=self.config,
        )
        if not commit_result.get("ok"):
            stderr_text = str(
                commit_result.get("stderr", "") or commit_result.get("error", "")
            )
            return failure(_classify_commit_error(stderr_text), stderr_text)
        sha_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        new_sha = (
            str(sha_result.get("stdout", "")).strip() if sha_result.get("ok") else ""
        )
        message_result = await run_git_async(
            root,
            "log",
            "-1",
            "--pretty=%s",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        new_message = (
            str(message_result.get("stdout", "")).strip()
            if message_result.get("ok")
            else ""
        )
        files_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "diff",
            "--name-only",
            "--relative",
            "HEAD^",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        files_touched = (
            [
                line.strip()
                for line in str(files_result.get("stdout", "")).splitlines()
                if line.strip()
            ]
            if files_result.get("ok")
            else []
        )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                squashed=True,
                new_sha=new_sha,
                message=new_message,
                squashed_count=len(resolved),
                old_head_sha=old_head_sha,
                files_touched=files_touched,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def conflict_status(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
    ) -> GitHttpResult:
        """Return the current conflict operation and hunk details."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        operation = await self._detect_conflict_operation(root)
        if operation is None:
            return GitHttpResult(
                body=_make_envelope(
                    success=True,
                    elapsed_ms=elapsed(),
                    in_conflict=False,
                    operation=None,
                    operation_ref=None,
                    operation_subject=None,
                    conflicted_files=[],
                    resolved_files=[],
                    total_conflicted=0,
                    total_resolved=0,
                    all_resolved=True,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            )
        operation_sha, operation_subject = await self._read_operation_ref(
            root, operation
        )
        conflicted = await self._list_conflicted_files(root)
        staged_paths = set(await self._staged_files(root))
        conflicted_paths = {item["path"] for item in conflicted}
        resolved_files = sorted(staged_paths - conflicted_paths)
        enriched: list[dict[str, Any]] = []
        for index, item in enumerate(conflicted):
            entry: dict[str, Any] = {
                "path": item["path"],
                "status": item["status"],
                "hunks": [],
                "three_way": {"base": None, "ours": None, "theirs": None},
                "binary": False,
                "truncated": False,
            }
            file_path = root / item["path"]
            if index < MAX_HUNK_FILES and file_path.exists():
                try:
                    raw = file_path.read_bytes()
                except OSError:
                    raw = b""
                if b"\x00" in raw:
                    entry["binary"] = True
                elif len(raw) > MAX_CONFLICT_FILE_BYTES:
                    entry["truncated"] = True
                elif raw:
                    content, _encoding = decode_text_bytes(raw)
                    entry["hunks"] = [
                        {
                            "index": hunk.index,
                            "start_line": hunk.start_line,
                            "end_line": hunk.end_line,
                            "ours": hunk.ours,
                            "theirs": hunk.theirs,
                            "base": hunk.base,
                            "ours_label": hunk.ours_label,
                            "theirs_label": hunk.theirs_label,
                        }
                        for hunk in _parse_conflict_hunks(content)
                    ]
            three_way = await self._read_three_way(root, item["path"])
            entry["three_way"] = {
                "base": three_way["base"],
                "ours": three_way["ours"],
                "theirs": three_way["theirs"],
            }
            if three_way.get("truncated"):
                entry["truncated"] = True
            enriched.append(entry)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                in_conflict=True,
                operation=operation,
                operation_ref=operation_sha,
                operation_subject=operation_subject,
                conflicted_files=enriched,
                resolved_files=resolved_files,
                total_conflicted=len(conflicted),
                total_resolved=len(resolved_files),
                all_resolved=(len(conflicted) == 0),
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def conflict_resolve(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Resolve conflicted files by hunk, side, custom content or all."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    resolved=False,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        file_field = body.get("file")
        all_flag = bool(body.get("all", False))
        hunks_field = body.get("hunks")
        resolution = body.get("resolution")
        content = body.get("content")
        has_file = isinstance(file_field, str) and bool(file_field.strip())
        if has_file and all_flag:
            return failure("invalid_body", stderr="file and all are mutually exclusive")
        if not has_file and not all_flag:
            return failure("invalid_body", stderr="either file or all must be provided")
        if hunks_field is not None and resolution is not None:
            return failure(
                "invalid_body", stderr="hunks and resolution are mutually exclusive"
            )
        if all_flag and resolution == "custom":
            return failure(
                "invalid_body", stderr="all=true does not support custom resolution"
            )
        if all_flag and hunks_field is not None:
            return failure(
                "invalid_body", stderr="all=true does not support per-hunk resolution"
            )
        if resolution == "custom" and (not isinstance(content, str) or not content):
            return failure(
                "invalid_body",
                stderr="resolution=custom requires non-empty content",
            )
        if (
            isinstance(content, str)
            and len(content.encode("utf-8")) > MAX_CONFLICT_CONTENT_BYTES
        ):
            return failure("invalid_param", stderr="content exceeds 1 MB limit")
        if resolution is not None and resolution not in ("ours", "theirs", "custom"):
            return failure(
                "invalid_body", stderr="resolution must be ours/theirs/custom"
            )

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        operation = await self._detect_conflict_operation(root)
        if operation is None:
            return failure(
                "no_conflict_in_progress",
                directory=directory,
                umo=umo,
                worktree=directory,
            )

        if all_flag:
            conflicted = await self._list_conflicted_files(root)
            checkout_side = "--ours" if resolution == "ours" else "--theirs"
            for item in conflicted:
                await run_git_async(
                    root,
                    "checkout",
                    checkout_side,
                    "--",
                    item["path"],
                    timeout=10.0,
                    config=self.config,
                )
            await run_git_async(
                root,
                "add",
                "-A",
                "--",
                ".",
                timeout=10.0,
                config=self.config,
            )
            remaining = await self._list_conflicted_files(root)
            return GitHttpResult(
                body=_make_envelope(
                    success=True,
                    elapsed_ms=elapsed(),
                    resolved=True,
                    file=None,
                    mode="all",
                    resolution=resolution,
                    files_resolved=len(conflicted),
                    remaining_conflicts=remaining,
                    all_resolved=(len(remaining) == 0),
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            )

        file_path = file_field.strip()
        if _validate_repo_relative_file(file_path, root) is not None:
            return failure(
                "path_unsafe",
                file=file_path,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        normalized_file = file_path.replace("\\", "/")
        target = (root.resolve() / normalized_file).resolve()
        conflicted = await self._list_conflicted_files(root)
        conflicted_paths = {item["path"] for item in conflicted}
        if file_path not in conflicted_paths:
            return failure(
                "file_not_conflicted",
                file=file_path,
                directory=directory,
                umo=umo,
                worktree=directory,
            )

        choices: dict[int, str] = {}
        parsed_hunks: list[ConflictHunk] = []
        if hunks_field is not None:
            if not isinstance(hunks_field, list):
                return failure("invalid_body", file=file_path)
            raw = target.read_bytes() if target.exists() else b""
            if b"\x00" in raw:
                return failure(
                    "invalid_param",
                    file=file_path,
                    stderr="binary file does not support hunk resolution",
                )
            file_content, file_encoding = decode_text_bytes(raw)
            parsed_hunks = _parse_conflict_hunks(file_content)
            for item in hunks_field:
                if not isinstance(item, dict):
                    continue
                index = item.get("index")
                choice = item.get("choice")
                if isinstance(index, int) and choice in ("ours", "theirs", "base"):
                    if choice == "base":
                        matching = [h for h in parsed_hunks if h.index == index]
                        if matching and matching[0].base is None:
                            return failure(
                                "invalid_param",
                                file=file_path,
                                stderr=f"hunk {index} has no base (not diff3 format)",
                            )
                    choices[index] = choice
            valid_indices = {hunk.index for hunk in parsed_hunks}
            for index in choices:
                if index not in valid_indices:
                    return failure(
                        "invalid_param",
                        file=file_path,
                        stderr=f"hunk index {index} out of range",
                    )
            lines = file_content.split("\n")
            rebuilt = _rebuild_file_from_hunks(lines, parsed_hunks, choices)
            if rebuilt is None:
                unresolved = [
                    hunk for hunk in parsed_hunks if hunk.index not in choices
                ]
                remaining = await self._list_conflicted_files(root)
                return GitHttpResult(
                    body=_make_envelope(
                        success=True,
                        elapsed_ms=elapsed(),
                        resolved=False,
                        file=file_path,
                        mode="hunks",
                        hunks_resolved=len(choices),
                        hunks_total=len(parsed_hunks),
                        partial=True,
                        unresolved_hunks=[
                            {
                                "index": hunk.index,
                                "start_line": hunk.start_line,
                                "end_line": hunk.end_line,
                            }
                            for hunk in unresolved
                        ],
                        remaining_conflicts=remaining,
                        all_resolved=False,
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                    )
                )
            target.write_bytes(rebuilt.encode(file_encoding))
            await run_git_async(
                root,
                "add",
                "--",
                normalized_file,
                timeout=10.0,
                config=self.config,
            )
        elif resolution in ("ours", "theirs"):
            checkout_side = "--ours" if resolution == "ours" else "--theirs"
            await run_git_async(
                root,
                "checkout",
                checkout_side,
                "--",
                normalized_file,
                timeout=10.0,
                config=self.config,
            )
            await run_git_async(
                root,
                "add",
                "--",
                normalized_file,
                timeout=10.0,
                config=self.config,
            )
        elif resolution == "custom":
            raw = target.read_bytes() if target.exists() else b""
            file_format = detect_text_format(raw) if raw else DEFAULT_TEXT_FILE_FORMAT
            try:
                output_bytes = encode_content(content, file_format)
            except (UnicodeEncodeError, LookupError) as exc:
                return failure(
                    "invalid_param",
                    file=file_path,
                    stderr=(
                        f"content cannot be encoded as {file_format.encoding}: {exc}"
                    ),
                )
            target.write_bytes(output_bytes)
            await run_git_async(
                root,
                "add",
                "--",
                normalized_file,
                timeout=10.0,
                config=self.config,
            )

        remaining = await self._list_conflicted_files(root)
        mode = (
            "hunks"
            if hunks_field is not None
            else ("custom" if resolution == "custom" else "whole_file")
        )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                resolved=True,
                file=file_path,
                mode=mode,
                hunks_resolved=len(choices) if hunks_field else None,
                hunks_total=len(parsed_hunks) if hunks_field else None,
                partial=False,
                remaining_conflicts=remaining,
                all_resolved=(len(remaining) == 0),
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def conflict_continue(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Complete a merge, cherry-pick, revert or rebase after resolution."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    continued=False,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            body = {}
        message = body.get("message", "")
        if not isinstance(message, str) or len(message) > MAX_COMMIT_MESSAGE_LENGTH:
            return failure("invalid_body")

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        operation = await self._detect_conflict_operation(root)
        if operation is None:
            return failure(
                "no_conflict_in_progress",
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        remaining = await self._list_conflicted_files(root)
        if remaining:
            return failure(
                "unresolved_conflicts_remain",
                operation=operation,
                remaining_conflicts=remaining,
                directory=directory,
                umo=umo,
                worktree=directory,
            )

        input_text: str | None = None
        if operation == "merge":
            if message:
                args = [
                    "-c",
                    "color.ui=never",
                    "commit",
                    "-F",
                    "-",
                ]
                input_text = message
            else:
                args = [
                    "-c",
                    "color.ui=never",
                    "commit",
                    "--no-edit",
                ]
        else:
            args = [
                "-c",
                "color.ui=never",
                *_CONTINUE_COMMANDS[operation],
            ]
        result = await run_git_async(
            root,
            *args,
            input_text=input_text,
            encoding="utf-8",
            timeout=30.0,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            return failure(
                _classify_commit_error(stderr_text),
                operation=operation,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        sha_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        commit_sha = (
            str(sha_result.get("stdout", "")).strip() if sha_result.get("ok") else ""
        )
        message_result = await run_git_async(
            root,
            "log",
            "-1",
            "--pretty=%s",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        commit_message = (
            str(message_result.get("stdout", "")).strip()
            if message_result.get("ok")
            else ""
        )
        files_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "diff",
            "--name-only",
            "--relative",
            "HEAD^",
            "HEAD",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        files_touched = (
            [
                path
                for path in str(files_result.get("stdout", "")).splitlines()
                if path.strip()
            ]
            if files_result.get("ok")
            else []
        )
        post_state = await self._post_mutation_branch_state(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                continued=True,
                operation=operation,
                commit_sha=commit_sha,
                commit_message=commit_message,
                files_touched=files_touched,
                current=post_state["current"],
                detached=post_state["detached"],
                branches=post_state["branches"],
                total=post_state["total"],
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def conflict_abort(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Abort an in-progress merge, cherry-pick, revert or rebase."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    aborted=False,
                    **fields,
                )
            )

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        operation = await self._detect_conflict_operation(root)
        if operation is None:
            return failure(
                "no_conflict_in_progress",
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        operation_sha, _ = await self._read_operation_ref(root, operation)
        result = await run_git_async(
            root,
            *_ABORT_COMMANDS[operation],
            timeout=GIT_DEFAULT_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            return failure(
                "git_error",
                operation=operation,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=str(result.get("stderr", ""))[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        still = await self._detect_conflict_operation(root)
        if still is not None:
            return failure(
                "git_error",
                operation=operation,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr="abort did not clear sentinel file",
            )
        post_state = await self._post_mutation_branch_state(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                aborted=True,
                operation=operation,
                operation_ref=operation_sha,
                current=post_state["current"],
                detached=post_state["detached"],
                branches=post_state["branches"],
                total=post_state["total"],
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def stash_list(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
    ) -> GitHttpResult:
        """List stash entries with per-file numstat details."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    stashes=[],
                    count=0,
                    truncated=False,
                    max_stashes=MAX_STASHES,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        result = await run_git_async(
            root,
            "stash",
            "list",
            f"--format={STASH_LIST_FORMAT}",
            "-n",
            str(MAX_STASHES + 1),
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="git_error",
                    elapsed_ms=elapsed(),
                    stashes=[],
                    count=0,
                    truncated=False,
                    max_stashes=MAX_STASHES,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
                )
            )
        entries = _parse_stash_list(str(result.get("stdout", "")))
        truncated = len(entries) > MAX_STASHES
        if truncated:
            entries = entries[:MAX_STASHES]
        stashes: list[dict[str, object]] = []
        for entry in entries:
            files = await self._list_stash_files(root, str(entry["sha"]))
            stashes.append({**entry, "files": files, "file_count": len(files)})
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                stashes=stashes,
                count=len(stashes),
                truncated=truncated,
                max_stashes=MAX_STASHES,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def stash_push(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Save tracked and untracked changes to a new stash entry."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    stashed=False,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        message = body.get("message")
        if message is not None:
            if not isinstance(message, str):
                return failure("invalid_message")
            message = message.strip()
            if not message or len(message) > MAX_COMMIT_MESSAGE_LENGTH:
                return failure("invalid_message")

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        operation = await self._detect_conflict_operation(root)
        if operation is not None:
            return failure(
                "operation_in_progress",
                operation=operation,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        status_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "status",
            "--porcelain",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not status_result.get("ok"):
            stderr_text = str(
                status_result.get("stderr", "") or status_result.get("error", "")
            )
            return failure(
                "git_error",
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        if not str(status_result.get("stdout", "")).strip():
            return failure(
                "nothing_to_stash",
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        args = ["-c", "color.ui=never", "stash", "push", "-u"]
        if message is not None:
            args.extend(["-m", message])
        result = await run_git_async(
            root,
            *args,
            timeout=GIT_STASH_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            failure_reason = (
                "nothing_to_stash"
                if "no local changes to save" in stderr_text.lower()
                else "stash_failed"
            )
            return failure(
                failure_reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        list_result = await run_git_async(
            root,
            "stash",
            "list",
            f"--format={STASH_LIST_FORMAT}",
            "-n",
            "1",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        entries = (
            _parse_stash_list(str(list_result.get("stdout", "")))
            if list_result.get("ok")
            else []
        )
        if entries:
            new_stash = entries[0]
            files = await self._list_stash_files(root, str(new_stash["sha"]))
        else:
            new_stash = {
                "index": 0,
                "ref": "stash@{0}",
                "sha": "",
                "timestamp": 0,
                "message": message or "",
            }
            files = []
        stash_count = await self._stash_count(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                stashed=True,
                ref=new_stash["ref"],
                sha=new_stash["sha"],
                message=new_stash["message"],
                timestamp=new_stash["timestamp"],
                files=files,
                file_count=len(files),
                stash_count=stash_count,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def stash_pop(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Apply one stash entry to the clean workspace and drop it."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    popped=False,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        index = body.get("index", 0)
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            return failure("invalid_param")
        stash_ref = f"stash@{{{index}}}"

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        operation = await self._detect_conflict_operation(root)
        if operation is not None:
            return failure(
                "operation_in_progress",
                operation=operation,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        status_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "status",
            "--porcelain",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not status_result.get("ok"):
            stderr_text = str(
                status_result.get("stderr", "") or status_result.get("error", "")
            )
            return failure(
                "git_error",
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        if str(status_result.get("stdout", "")).strip():
            return failure(
                "worktree_dirty",
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        verify = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            "--quiet",
            stash_ref,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not verify.get("ok"):
            return failure(
                "stash_not_found",
                ref=stash_ref,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        sha = str(verify.get("stdout", "")).strip()
        files = await self._list_stash_files(root, sha)
        result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "stash",
            "pop",
            stash_ref,
            timeout=GIT_STASH_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stdout = str(result.get("stdout", ""))
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            combined = f"{stdout} {stderr_text}".lower()
            if (
                "is not a valid reference" in combined
                or "too many revisions" in combined
                or "is not a stash reference" in combined
            ):
                failure_reason = "stash_not_found"
            elif "conflict" in combined or "could not restore untracked" in combined:
                failure_reason = "stash_conflict"
            else:
                failure_reason = "stash_failed"
            return failure(
                failure_reason,
                ref=stash_ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        stash_count = await self._stash_count(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                popped=True,
                ref=stash_ref,
                sha=sha,
                files=files,
                file_count=len(files),
                stash_count=stash_count,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def stash_drop(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Delete one stash entry without touching the working tree."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    dropped=False,
                    **fields,
                )
            )

        if not isinstance(body, dict):
            return failure("invalid_body")
        index = body.get("index", 0)
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            return failure("invalid_param")
        stash_ref = f"stash@{{{index}}}"

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        verify = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            "--quiet",
            stash_ref,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not verify.get("ok"):
            return failure(
                "stash_not_found",
                ref=stash_ref,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        sha = str(verify.get("stdout", "")).strip()
        result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "stash",
            "drop",
            stash_ref,
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            combined = f"{result.get('stdout', '')} {stderr_text}".lower()
            if (
                "is not a valid reference" in combined
                or "too many revisions" in combined
                or "is not a stash reference" in combined
            ):
                failure_reason = "stash_not_found"
            else:
                failure_reason = "stash_drop_failed"
            return failure(
                failure_reason,
                ref=stash_ref,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        stash_count = await self._stash_count(root)
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                dropped=True,
                ref=stash_ref,
                sha=sha,
                stash_count=stash_count,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def tag_create(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Create a lightweight tag pinned to a resolved commit."""
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        if not isinstance(body, dict):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_body",
                    elapsed_ms=elapsed(),
                    created=False,
                    tag="",
                    rev="HEAD",
                )
            )
        tag = body.get("tag")
        rev = body.get("rev", "HEAD")
        if not isinstance(tag, str) or not tag.strip():
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    created=False,
                    tag=str(tag or ""),
                    rev=str(rev or "HEAD"),
                )
            )
        if not isinstance(rev, str):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    created=False,
                    tag=tag,
                    rev="HEAD",
                )
            )
        if len(tag) > MAX_TAG_LENGTH or not _is_valid_ref_name(tag):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    created=False,
                    tag=tag,
                    rev=rev,
                )
            )
        if not _is_valid_ref_name(rev):
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason="invalid_param",
                    elapsed_ms=elapsed(),
                    created=False,
                    tag=tag,
                    rev=rev,
                )
            )

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    created=False,
                    tag=tag,
                    rev=rev,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr,
                )
            )
        args = ["-c", "color.ui=never", "tag", tag]
        if rev != "HEAD":
            args.append(rev)
        result = await run_git_async(
            root,
            *args,
            timeout=GIT_DEFAULT_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=_classify_tag_error(stderr_text),
                    elapsed_ms=elapsed(),
                    created=False,
                    tag=tag,
                    rev=rev,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
                )
            )
        sha_result = await run_git_async(
            root,
            "rev-parse",
            "--verify",
            f"{tag}^{{commit}}",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        sha = str(sha_result.get("stdout", "")).strip() if sha_result.get("ok") else ""
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                created=True,
                tag=tag,
                rev=rev,
                sha=sha,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    @staticmethod
    def _require_admin(role: str | None) -> None:
        """Reject every non-administrator before any Git command runs.

        Args:
            role: Authenticated Dashboard account role.

        Raises:
            WorkspaceGitError: The account may not run remote Git operations.
        """
        if role != "admin":
            raise WorkspaceGitError("Permission denied", 403)

    async def pull(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Pull a remote into the owned workspace (administrator only).

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI origin of the owned session.
            worktree: Optional active worktree selection.
            body: Request body with the optional remote, branch, ff_only
                and rebase fields.

        Returns:
            The pull envelope describing the applied change.
        """
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    pulled=False,
                    updated=False,
                    **fields,
                )
            )

        self._require_admin(role)
        if not isinstance(body, dict):
            return failure("invalid_body")
        ff_only = body.get("ff_only", False)
        rebase = body.get("rebase", False)
        if (
            type(ff_only) is not bool
            or type(rebase) is not bool
            or (ff_only and rebase)
        ):
            return failure("invalid_body")
        explicit_remote = body.get("remote")
        explicit_branch = body.get("branch")
        if explicit_remote is not None and not is_valid_remote_name(explicit_remote):
            return failure("invalid_remote", remote=str(explicit_remote or ""))
        if explicit_branch is not None and not _is_valid_ref_name(explicit_branch):
            return failure("invalid_branch", branch=str(explicit_branch or ""))

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )
        mode = "ff_only" if ff_only else ("rebase" if rebase else "merge")
        operation = await self._detect_conflict_operation(root)
        if operation is not None:
            return failure(
                "operation_in_progress",
                mode=mode,
                operation=operation,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        status_result = await run_git_async(
            root,
            "-c",
            "color.ui=never",
            "status",
            "--porcelain",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not status_result.get("ok"):
            stderr_text = str(
                status_result.get("stderr", "") or status_result.get("error", "")
            )
            return failure(
                "git_error",
                mode=mode,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )
        if str(status_result.get("stdout", "")).strip():
            return failure(
                "worktree_dirty",
                mode=mode,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr="working tree has uncommitted changes",
            )

        upstream = await read_upstream(root, self.config)
        if explicit_remote is None:
            if upstream is None:
                return failure(
                    "no_upstream",
                    mode=mode,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            remote, branch = parse_upstream(upstream)
            pull_target_args: list[str] = []
        else:
            remote = explicit_remote
            current_branch = await read_current_branch(root, self.config)
            branch = explicit_branch or current_branch
            if branch is None:
                return failure(
                    "detached_head",
                    mode=mode,
                    remote=remote,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                )
            exists, _, probe_error = await read_remote_url(root, remote, self.config)
            if not exists:
                return failure(
                    "remote_not_found",
                    mode=mode,
                    remote=remote,
                    branch=branch,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=probe_error[:COMMIT_STDERR_TRUNCATE_BYTES],
                )
            pull_target_args = [remote, branch]

        before_sha = await read_head_sha(root, self.config)
        args = ["-c", "color.ui=never", "pull", "--no-edit"]
        if ff_only:
            args.append("--ff-only")
        elif rebase:
            args.append("--rebase")
        args.extend(pull_target_args)
        result = await run_git_async(
            root,
            *args,
            timeout=GIT_REMOTE_TIMEOUT_SECONDS,
            config=self.config,
        )
        stdout = str(result.get("stdout", ""))
        stderr_text = str(result.get("stderr", "") or result.get("error", ""))
        if not result.get("ok"):
            operation = await self._detect_conflict_operation(root)
            if operation == "rebase":
                failure_reason = "rebase_conflict"
            elif operation == "merge":
                failure_reason = "merge_conflict"
            else:
                failure_reason = classify_remote_error(stderr_text, stdout)
            conflicted_files: list[dict[str, str]] = []
            if failure_reason in ("merge_conflict", "rebase_conflict"):
                conflicted_files = await self._list_conflicted_files(root)
            return failure(
                failure_reason,
                mode=mode,
                remote=remote,
                branch=branch,
                before_sha=before_sha,
                operation=operation,
                conflicted_files=conflicted_files,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )

        already = is_already_up_to_date(stdout, stderr_text)
        after_sha = await read_head_sha(root, self.config)
        files_touched: list[str] = []
        if before_sha and after_sha and before_sha != after_sha:
            files_result = await run_git_async(
                root,
                "diff",
                "--name-only",
                f"{before_sha}..{after_sha}",
                timeout=GIT_PROBE_TIMEOUT_SECONDS,
                config=self.config,
            )
            if files_result.get("ok"):
                files_touched = [
                    line
                    for line in str(files_result.get("stdout", "")).splitlines()
                    if line
                ]

        updated = bool(before_sha and after_sha and before_sha != after_sha)
        new_upstream = await read_upstream(root, self.config)
        combined = f"{stdout} {stderr_text}".lower()
        fast_forward = "fast-forward" in combined

        logger.info(
            "git-pull: %s/%s (updated=%s, mode=%s, umo=%s)",
            remote,
            branch,
            updated,
            mode,
            umo,
        )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                pulled=updated,
                updated=updated,
                mode=mode,
                remote=remote,
                branch=branch,
                before_sha=before_sha,
                after_sha=after_sha,
                fast_forward=fast_forward,
                files_touched=files_touched,
                upstream=new_upstream,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr="" if not already else stderr_text,
            )
        )

    async def push(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Push the current branch to a remote (administrator only).

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI origin of the owned session.
            worktree: Optional active worktree selection.
            body: Request body with the optional remote, branch and
                remote_branch fields.

        Returns:
            The push envelope describing the pushed refs.
        """
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    pushed=False,
                    **fields,
                )
            )

        self._require_admin(role)
        if not isinstance(body, dict):
            return failure("invalid_body")
        explicit_remote = body.get("remote")
        explicit_branch = body.get("branch")
        explicit_remote_branch = body.get("remote_branch")
        if explicit_remote is not None and not is_valid_remote_name(explicit_remote):
            return failure("invalid_remote", remote=str(explicit_remote or ""))
        if explicit_branch is not None and not _is_valid_ref_name(explicit_branch):
            return failure("invalid_branch", branch=str(explicit_branch or ""))
        if explicit_remote_branch is not None and not _is_valid_ref_name(
            explicit_remote_branch
        ):
            return failure(
                "invalid_branch",
                remote=str(explicit_remote or ""),
                branch=str(explicit_branch or ""),
            )

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )

        operation = await self._detect_conflict_operation(root)
        if operation is not None:
            return failure(
                "operation_in_progress",
                operation=operation,
                directory=directory,
                umo=umo,
                worktree=directory,
            )

        current_branch = await read_current_branch(root, self.config)
        if current_branch is None:
            return failure(
                "detached_head",
                directory=directory,
                umo=umo,
                worktree=directory,
            )

        upstream = await read_upstream(root, self.config)
        if upstream and explicit_remote is None and explicit_branch is None:
            remote, branch = parse_upstream(upstream)
            push_args = ["-c", "color.ui=never", "push"]
            set_upstream = False
        else:
            remote = (
                explicit_remote
                if explicit_remote is not None
                else (parse_upstream(upstream)[0] if upstream else "origin")
            )
            branch = explicit_branch or current_branch
            assert isinstance(remote, str)
            assert isinstance(branch, str)

            exists, _, probe_error = await read_remote_url(root, remote, self.config)
            if not exists:
                return failure(
                    "remote_not_found",
                    remote=remote,
                    branch=branch,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=probe_error[:COMMIT_STDERR_TRUNCATE_BYTES],
                )

            if explicit_branch is not None:
                ref_result = await run_git_async(
                    root,
                    "rev-parse",
                    "--verify",
                    f"{branch}^{{commit}}",
                    timeout=GIT_PROBE_TIMEOUT_SECONDS,
                    config=self.config,
                )
                if not ref_result.get("ok"):
                    return failure(
                        "branch_not_found",
                        remote=remote,
                        branch=branch,
                        directory=directory,
                        umo=umo,
                        worktree=directory,
                        stderr=str(ref_result.get("stderr", ""))[
                            :COMMIT_STDERR_TRUNCATE_BYTES
                        ],
                    )

            push_args = ["-c", "color.ui=never", "push"]
            set_upstream = upstream is None
            if set_upstream:
                push_args.append("-u")
            if explicit_remote_branch is not None and explicit_remote_branch != branch:
                push_args.extend([remote, f"{branch}:{explicit_remote_branch}"])
            else:
                push_args.extend([remote, branch])

        result = await run_git_async(
            root,
            *push_args,
            timeout=GIT_REMOTE_TIMEOUT_SECONDS,
            config=self.config,
        )
        stdout = str(result.get("stdout", ""))
        stderr_text = str(result.get("stderr", "") or result.get("error", ""))
        if not result.get("ok"):
            failure_reason = classify_remote_error(stderr_text, stdout)
            if (
                "src refspec" in stderr_text.lower()
                or "does not match any" in stderr_text.lower()
            ):
                failure_reason = "branch_not_found"
            return failure(
                failure_reason,
                remote=remote,
                branch=branch,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )

        pushed = not is_everything_up_to_date(stdout, stderr_text)
        local_sha = await read_head_sha(root, self.config)
        new_upstream = await read_upstream(root, self.config)
        actual_remote_branch = explicit_remote_branch or branch
        remote_branch_label = f"{remote}/{actual_remote_branch}"

        logger.info(
            "git-push: %s -> %s (pushed=%s, set_upstream=%s, umo=%s)",
            branch,
            remote_branch_label,
            pushed,
            set_upstream,
            umo,
        )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                pushed=pushed,
                set_upstream=set_upstream,
                remote=remote,
                branch=branch,
                remote_branch=remote_branch_label,
                local_sha=local_sha,
                upstream=new_upstream,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def remote_set_url(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Add or update a remote URL (administrator only).

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI origin of the owned session.
            worktree: Optional active worktree selection.
            body: Request body with the remote name and its URL.

        Returns:
            The remote configuration envelope.
        """
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    configured=False,
                    **fields,
                )
            )

        self._require_admin(role)
        if not isinstance(body, dict):
            return failure("invalid_body")
        remote = body.get("remote", "origin")
        url = body.get("url")
        if not is_valid_remote_name(remote):
            return failure("invalid_remote", remote=str(remote or ""))
        if not is_valid_remote_url(url):
            return failure("invalid_url", remote=remote)
        assert isinstance(remote, str)
        assert isinstance(url, str)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                remote=remote,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )

        exists, current_url, probe_error = await read_remote_url(
            root, remote, self.config
        )
        if exists and current_url == url:
            action = "unchanged"
        else:
            result = await run_git_async(
                root,
                "remote",
                "add" if not exists else "set-url",
                remote,
                url,
                timeout=GIT_DEFAULT_TIMEOUT_SECONDS,
                config=self.config,
            )
            if not result.get("ok"):
                stderr_text = str(
                    result.get("stderr", "") or result.get("error", "") or probe_error
                )
                return failure(
                    "git_error",
                    remote=remote,
                    url=url,
                    directory=directory,
                    umo=umo,
                    worktree=directory,
                    stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
                )
            action = "added" if not exists else "updated"

        remotes: list[str] = []
        list_result = await run_git_async(
            root,
            "remote",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if list_result.get("ok"):
            remotes = [
                line.strip()
                for line in str(list_result.get("stdout", "")).splitlines()
                if line.strip()
            ]

        logger.info(
            "git-remote-set-url: %s %s (%s, umo=%s)",
            remote,
            mask_remote_url(url),
            action,
            umo,
        )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                configured=True,
                action=action,
                remote=remote,
                url=url,
                remotes=remotes,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )

    async def remote_remove(
        self,
        *,
        owner: str,
        role: str | None,
        umo: str,
        worktree: str | None = None,
        body: Any = None,
    ) -> GitHttpResult:
        """Remove a configured remote (administrator only).

        Args:
            owner: Authenticated account's stable resource owner.
            role: Authenticated Dashboard account role.
            umo: Exact ChatUI origin of the owned session.
            worktree: Optional active worktree selection.
            body: Request body with the remote name.

        Returns:
            The remote removal envelope with the remaining remote names.
        """
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(reason: str, **fields: Any) -> GitHttpResult:
            return GitHttpResult(
                body=_make_envelope(
                    success=False,
                    reason=reason,
                    elapsed_ms=elapsed(),
                    removed=False,
                    **fields,
                )
            )

        self._require_admin(role)
        if not isinstance(body, dict):
            return failure("invalid_body")
        remote = body.get("remote")
        if not is_valid_remote_name(remote):
            return failure("invalid_remote", remote=str(remote or ""))
        assert isinstance(remote, str)

        root = await self._workspace_root(owner, role, umo, worktree)
        directory = str(root)
        reason, stderr = await self._probe_repo(root)
        if reason is not None:
            return failure(
                reason,
                remote=remote,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr,
            )

        exists, _, probe_error = await read_remote_url(root, remote, self.config)
        if not exists:
            return failure(
                "remote_not_found",
                remote=remote,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=probe_error[:COMMIT_STDERR_TRUNCATE_BYTES],
            )

        result = await run_git_async(
            root,
            "remote",
            "remove",
            remote,
            timeout=GIT_DEFAULT_TIMEOUT_SECONDS,
            config=self.config,
        )
        if not result.get("ok"):
            stderr_text = str(result.get("stderr", "") or result.get("error", ""))
            return failure(
                classify_remote_error(stderr_text, str(result.get("stdout", ""))),
                remote=remote,
                directory=directory,
                umo=umo,
                worktree=directory,
                stderr=stderr_text[:COMMIT_STDERR_TRUNCATE_BYTES],
            )

        remotes: list[str] = []
        list_result = await run_git_async(
            root,
            "remote",
            timeout=GIT_PROBE_TIMEOUT_SECONDS,
            config=self.config,
        )
        if list_result.get("ok"):
            remotes = [
                line.strip()
                for line in str(list_result.get("stdout", "")).splitlines()
                if line.strip()
            ]

        logger.info(
            "git-remote-remove: %s (remaining=%d, umo=%s)",
            remote,
            len(remotes),
            umo,
        )
        return GitHttpResult(
            body=_make_envelope(
                success=True,
                elapsed_ms=elapsed(),
                removed=True,
                remote=remote,
                remotes=remotes,
                directory=directory,
                umo=umo,
                worktree=directory,
            )
        )


def _is_full_sha(ref: str) -> bool:
    """Return whether a ref is a complete 40-character hexadecimal SHA."""
    return len(ref) == 40 and all(char in "0123456789abcdef" for char in ref.lower())


def _bad_ref_reason(stderr_lower: str) -> str:
    """Map revision resolution errors to the existing reason codes."""
    if (
        "bad revision" in stderr_lower
        or "unknown revision" in stderr_lower
        or "bad object" in stderr_lower
        or "not a commit" in stderr_lower
    ):
        return "ref_not_found"
    if "does not have any commits" in stderr_lower or "ambiguous" in stderr_lower:
        return "empty_repository"
    return "git_error"


def _classify_log_failure(stderr: str) -> str:
    """Map git log failures to existing reason codes."""
    lowered = (stderr or "").lower()
    if "does not have any commits" in stderr:
        return "empty_repository"
    if "short object id" in lowered and "is ambiguous" in lowered:
        return "ref_ambiguous"
    if any(
        token in lowered
        for token in (
            "ambiguous argument",
            "unknown revision",
            "bad revision",
            "not a valid object name",
            "does not point to a valid object",
        )
    ):
        return "ref_not_found"
    return "git_error"


def _parse_log_format(raw: str) -> list[dict[str, Any]]:
    """Parse the NUL-delimited log format fields."""
    commits: list[dict[str, Any]] = []
    raw_clean = raw.replace("\n", "").replace("\r", "")
    parts = raw_clean.split("\x00")
    if parts and parts[-1] == "":
        parts.pop()
    if not parts:
        return commits
    count = len(parts) // 11
    for index in range(count):
        fields = parts[index * 11 : (index + 1) * 11]
        sha, sha_short, an, ae, cn, ce, aI, cI, subject, body, parents_raw = fields
        if not _TAG_REF_RE.match(sha):
            continue
        parents = parents_raw.split() if parents_raw.strip() else []
        commits.append(
            {
                "sha": sha,
                "sha_short": sha_short,
                "author": {"name": an, "email": ae},
                "committer": {"name": cn, "email": ce},
                "date": aI,
                "subject": subject,
                "body": body if body else None,
                "parents": parents,
            }
        )
    return commits


def _parse_log_shortstat(raw: str) -> list[dict[str, int]]:
    """Parse shortstat summary lines."""
    result: list[dict[str, int]] = []
    pattern = re.compile(
        r"\s*(\d+) files? changed(?:, (\d+) insertions?\(\+\))?"
        r"(?:, (\d+) deletions?\(-\))?"
    )
    for line in raw.splitlines():
        matched = pattern.match(line)
        if not matched:
            continue
        result.append(
            {
                "files": int(matched.group(1) or 0),
                "additions": int(matched.group(2) or 0),
                "deletions": int(matched.group(3) or 0),
            }
        )
    return result


def _parse_combined_log_output(raw: str) -> list[dict[str, Any]]:
    """Parse interleaved pretty-format and shortstat output by sentinel."""
    if not raw:
        return []
    sha_anchor = re.compile(r"[0-9a-f]{40}\x00")
    zero_stat = {"files": 0, "additions": 0, "deletions": 0}
    segments = raw.split(SENTINEL_END)
    commits: list[dict[str, Any]] = []
    pending_format: dict[str, Any] | None = None
    pending_stat_lines: list[str] = []

    def finalize_current() -> None:
        nonlocal pending_format, pending_stat_lines
        if pending_format is None:
            return
        stat = zero_stat
        if pending_stat_lines:
            stats = _parse_log_shortstat("\n".join(pending_stat_lines))
            if stats:
                stat = stats[0]
        commits.append({**pending_format, "shortstat": stat})
        pending_format = None
        pending_stat_lines = []

    for segment in segments:
        if not segment:
            continue
        matched = sha_anchor.search(segment)
        if matched is None:
            for line in segment.split("\n"):
                if line.strip():
                    pending_stat_lines.append(line.strip())
            continue
        fmt_start = matched.start()
        stat_residue = segment[:fmt_start]
        fmt_text = segment[fmt_start:]
        if stat_residue.strip():
            for line in stat_residue.split("\n"):
                if line.strip():
                    pending_stat_lines.append(line.strip())
        finalize_current()
        fields = fmt_text.split("\x00")
        if len(fields) < 11:
            continue
        sha, sha_short, an, ae, cn, ce, aI, cI, subject, body, parents_raw = fields[:11]
        if not _TAG_REF_RE.match(sha):
            continue
        parents = parents_raw.split() if parents_raw.strip() else []
        pending_format = {
            "sha": sha,
            "sha_short": sha_short,
            "author": {"name": an, "email": ae},
            "committer": {"name": cn, "email": ce},
            "date": aI,
            "subject": subject,
            "body": body if body else None,
            "parents": parents,
        }
    finalize_current()
    return commits


def _parse_name_status_lines(block: str) -> list[dict[str, Any]]:
    """Parse git show name-status rows."""
    entries: list[dict[str, Any]] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched = _NAME_STATUS_RE.match(line)
        if not matched:
            continue
        status = matched.group("status")
        sim_raw = matched.group("sim")
        sim = int(sim_raw) if sim_raw is not None else 100
        old = matched.group("old")
        new = matched.group("new")
        if status in ("R", "C"):
            entries.append(
                {
                    "path": new or old,
                    "status": status,
                    "old_path": old,
                    "similarity": sim,
                }
            )
        else:
            entries.append({"path": old, "status": status if status != "T" else "M"})
    return entries


def _parse_numstat_lines(block: str) -> dict[str, tuple[int, int]]:
    """Parse git show numstat rows keyed by destination path."""
    result: dict[str, tuple[int, int]] = {}
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched = _NUMSTAT_RE.match(line)
        if not matched:
            continue
        add_raw = matched.group("add")
        del_raw = matched.group("del")
        add = int(add_raw) if add_raw.isdigit() else 0
        delete = int(del_raw) if del_raw.isdigit() else 0
        new = matched.group("new")
        key = new if new is not None else matched.group("old")
        result[key] = (add, delete)
    return result


def _is_target_diff_line(line: str, target_path: str) -> bool:
    """Check whether a diff header addresses the target destination path."""
    parts = line.split(" ")
    if len(parts) < 4:
        return False
    b_path = parts[3]
    if b_path.startswith("b/"):
        return b_path[2:] == target_path
    return b_path == target_path


def _parse_single_file_patch(raw: str, target_path: str) -> dict[str, Any]:
    """Extract one file's unified patch from git show output."""
    result: dict[str, Any] = {
        "path": target_path,
        "old_path": None,
        "status": "unknown",
        "additions": 0,
        "deletions": 0,
        "is_binary": False,
        "patch": None,
    }
    if not raw or not target_path:
        return result
    in_target_diff = False
    in_hunk = False
    patch_lines: list[str] = []
    for line in raw.splitlines(keepends=True):
        stripped = line.rstrip("\n").rstrip("\r")
        if stripped.startswith("diff --git "):
            in_target_diff = _is_target_diff_line(stripped, target_path)
            in_hunk = False
            if in_target_diff:
                result["status"] = "M"
                patch_lines.append(line)
            continue
        if not in_target_diff:
            continue
        if stripped.startswith("new file mode"):
            result["status"] = "A"
            patch_lines.append(line)
            continue
        if stripped.startswith("deleted file mode"):
            result["status"] = "D"
            patch_lines.append(line)
            continue
        if stripped.startswith("rename from "):
            result["old_path"] = stripped[len("rename from ") :]
            result["status"] = "R"
            patch_lines.append(line)
            continue
        if stripped.startswith("rename to "):
            result["path"] = stripped[len("rename to ") :]
            patch_lines.append(line)
            continue
        if stripped.startswith("copy from "):
            result["old_path"] = stripped[len("copy from ") :]
            result["status"] = "C"
            patch_lines.append(line)
            continue
        if stripped.startswith("copy to "):
            result["path"] = stripped[len("copy to ") :]
            patch_lines.append(line)
            continue
        if stripped.startswith("Binary files "):
            result["is_binary"] = True
            result["status"] = "M"
            patch_lines.append(line)
            break
        if stripped.startswith("@@"):
            in_hunk = True
            patch_lines.append(line)
            continue
        if in_hunk:
            if stripped.startswith("+") and not stripped.startswith("+++"):
                result["additions"] += 1
            elif stripped.startswith("-") and not stripped.startswith("---"):
                result["deletions"] += 1
            patch_lines.append(line)
        else:
            patch_lines.append(line)
    if result["is_binary"]:
        result["patch"] = None
    elif patch_lines:
        result["patch"] = "".join(patch_lines)
    return result


def _parse_format_block(format_text: str) -> dict[str, Any] | None:
    """Parse the git show commit metadata block."""
    fmt_clean = format_text.replace("\n", "").replace("\r", "")
    parts = fmt_clean.split("\x00")
    if len(parts) < 8:
        return None
    sha = parts[0]
    if not _TAG_REF_RE.match(sha):
        return None
    parents_raw = parts[1] if len(parts) > 1 else ""
    an = parts[2] if len(parts) > 2 else ""
    ae = parts[3] if len(parts) > 3 else ""
    aI = parts[4] if len(parts) > 4 else ""
    subject = parts[5] if len(parts) > 5 else ""
    body = parts[6] if len(parts) > 6 else ""
    parents = parents_raw.split() if parents_raw.strip() else []
    return {
        "sha": sha,
        "parents": parents,
        "author": {"name": an, "email": ae},
        "date": aI,
        "subject": subject,
        "body": body if body else None,
    }


def _parse_stats_log_output(raw: str) -> list[dict[str, Any]]:
    """Parse the sentinel-delimited stats log output."""
    commits: list[dict[str, Any]] = []
    if not raw:
        return commits
    segments = raw.split(STATS_SENTINEL + "\x00")
    for segment in segments:
        if not segment.strip():
            continue
        lines = segment.split("\n")
        matched = _ISO_DATE_RE.match(lines[0].strip())
        if matched is None:
            continue
        files: list[dict[str, Any]] = []
        for line in lines[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            adds_raw, dels_raw, path = parts
            files.append(
                {
                    "path": path,
                    "additions": int(adds_raw) if adds_raw.isdigit() else 0,
                    "deletions": int(dels_raw) if dels_raw.isdigit() else 0,
                }
            )
        commits.append({"date": matched.group(1), "files": files})
    return commits


def _aggregate_stats(commits: list[dict[str, Any]], top_files: int) -> dict[str, Any]:
    """Aggregate parsed commits into days, hot files, totals and range."""
    days_map: dict[str, dict[str, Any]] = {}
    files_map: dict[str, dict[str, Any]] = {}
    total_adds = 0
    total_dels = 0
    for commit in commits:
        date = commit["date"]
        day = days_map.setdefault(
            date,
            {"date": date, "commits": 0, "additions": 0, "deletions": 0},
        )
        day["commits"] += 1
        for file_item in commit["files"]:
            day["additions"] += file_item["additions"]
            day["deletions"] += file_item["deletions"]
            total_adds += file_item["additions"]
            total_dels += file_item["deletions"]
            hot = files_map.setdefault(
                file_item["path"],
                {
                    "path": file_item["path"],
                    "commits": 0,
                    "additions": 0,
                    "deletions": 0,
                },
            )
            hot["commits"] += 1
            hot["additions"] += file_item["additions"]
            hot["deletions"] += file_item["deletions"]
    days = sorted(days_map.values(), key=lambda item: item["date"])
    hot_files = sorted(
        files_map.values(),
        key=lambda item: (
            -item["commits"],
            -(item["additions"] + item["deletions"]),
            item["path"],
        ),
    )[:top_files]
    dates = sorted(days_map.keys())
    return {
        "days": days,
        "hot_files": hot_files,
        "totals": {
            "commits": len(commits),
            "additions": total_adds,
            "deletions": total_dels,
            "files_changed": len(files_map),
        },
        "range": {
            "first": dates[0] if dates else None,
            "last": dates[-1] if dates else None,
        },
    }
