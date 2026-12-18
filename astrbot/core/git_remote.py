"""Shared Git remote helpers for ChatUI remote operations.

Remote Git operations reach the network and use the host's Git credentials,
so the Dashboard restricts them to administrators. This module holds the
shared validation, error classification and repository reads used by the
pull, push and remote-configuration endpoints.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from astrbot.core.git_exec import GIT_PROBE_TIMEOUT_SECONDS, run_git_async

MAX_REMOTE_NAME_LENGTH = 128
MAX_REMOTE_URL_LENGTH = 2048

_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")


def is_valid_remote_name(remote: str | None) -> bool:
    """Return True when a Git remote name is safe to pass as an argv item.

    Args:
        remote: Caller-supplied remote name.

    Returns:
        True when the name is non-empty, short enough and free of option
        prefixes, path traversal and shell metacharacters.
    """
    if (
        not isinstance(remote, str)
        or not remote
        or len(remote) > MAX_REMOTE_NAME_LENGTH
    ):
        return False
    if remote.startswith("-") or ".." in remote:
        return False
    return bool(_REMOTE_NAME_RE.fullmatch(remote))


def is_valid_remote_url(url: str | None) -> bool:
    """Return True when a remote URL is non-empty and control-character free.

    Args:
        url: Caller-supplied remote URL.

    Returns:
        True when the URL can be handed to Git unchanged.
    """
    if not isinstance(url, str) or not url.strip() or len(url) > MAX_REMOTE_URL_LENGTH:
        return False
    return not any(ord(char) < 32 or ord(char) == 127 for char in url)


def mask_remote_url(url: str) -> str:
    """Mask credentials in HTTPS and scp-like SSH URLs.

    Args:
        url: Remote URL that may embed credentials.

    Returns:
        The URL with its user information replaced by a placeholder.
    """
    if "://" in url:
        parts = urlsplit(url)
        if "@" in parts.netloc:
            host = parts.hostname or ""
            try:
                port = parts.port
            except ValueError:
                port = None
            if port is not None:
                host = f"{host}:{port}"
            return urlunsplit(
                (parts.scheme, f"***@{host}", parts.path, parts.query, parts.fragment)
            )
        return url
    if "@" in url:
        return "***@" + url.split("@", 1)[1]
    return url


def classify_remote_error(stderr: str, stdout: str = "") -> str:
    """Classify pull, push and remote stderr into a stable reason code.

    Args:
        stderr: Git's standard error output.
        stdout: Git's standard output, used for messages Git writes there.

    Returns:
        One of "auth_required", "network_error", "remote_not_found",
        "non_fast_forward", "push_rejected" or "git_error".
    """
    combined = f"{stderr} {stdout}".lower()
    if any(
        token in combined
        for token in (
            "authentication failed",
            "authentication required",
            "could not read username",
            "permission denied",
            "access denied",
            "unauthorized",
            "terminal prompts disabled",
            "403",
        )
    ):
        return "auth_required"
    if any(
        token in combined
        for token in (
            "could not resolve host",
            "name or service not known",
            "temporary failure in name resolution",
            "failed to connect",
            "connection timed out",
            "operation timed out",
            "network is unreachable",
            "connection refused",
            "timeout",
            "timed out",
            "超时",
        )
    ):
        return "network_error"
    if "does not appear to be a git repository" in combined:
        return "remote_not_found"
    if "non-fast-forward" in combined or "not possible to fast-forward" in combined:
        return "non_fast_forward"
    if "fetch first" in combined or "update were rejected" in combined:
        return "non_fast_forward"
    if "hook declined" in combined or "remote rejected" in combined:
        return "push_rejected"
    return "git_error"


def is_already_up_to_date(stdout: str, stderr: str) -> bool:
    """Return True when git pull reports that no update was needed.

    Args:
        stdout: Git's standard output.
        stderr: Git's standard error output.

    Returns:
        True when the pull changed nothing because the branch was current.
    """
    combined = f"{stdout} {stderr}".lower()
    return "already up to date" in combined or "already up-to-date" in combined


def is_everything_up_to_date(stdout: str, stderr: str) -> bool:
    """Return True when git push reports that no ref update was needed.

    Args:
        stdout: Git's standard output.
        stderr: Git's standard error output.

    Returns:
        True when the remote already carried every pushed commit.
    """
    combined = f"{stdout} {stderr}".lower()
    return "everything up-to-date" in combined


def parse_upstream(upstream: str) -> tuple[str, str]:
    """Split an upstream short name into its remote and branch.

    Args:
        upstream: Upstream short name such as "origin/main".

    Returns:
        The remote name and the branch name.
    """
    if "/" not in upstream:
        return "origin", upstream
    remote, branch = upstream.split("/", 1)
    return remote, branch


async def read_current_branch(
    root: Path,
    config: Mapping[str, Any] | None = None,
) -> str | None:
    """Read the current branch of a work tree.

    Args:
        root: Approved repository directory.
        config: Explicit configuration mapping, or None for the active config.

    Returns:
        The branch name, or None for a detached HEAD or a failed read.
    """
    result = await run_git_async(
        root,
        "rev-parse",
        "--abbrev-ref",
        "HEAD",
        timeout=GIT_PROBE_TIMEOUT_SECONDS,
        config=config,
    )
    if not result.get("ok"):
        return None
    branch = str(result.get("stdout", "")).strip()
    return branch if branch and branch != "HEAD" else None


async def read_upstream(
    root: Path,
    config: Mapping[str, Any] | None = None,
) -> str | None:
    """Read the upstream short name of the current branch.

    Args:
        root: Approved repository directory.
        config: Explicit configuration mapping, or None for the active config.

    Returns:
        The upstream short name, or None when no upstream is configured.
    """
    result = await run_git_async(
        root,
        "rev-parse",
        "--abbrev-ref",
        "@{upstream}",
        timeout=GIT_PROBE_TIMEOUT_SECONDS,
        config=config,
    )
    if not result.get("ok"):
        return None
    upstream = str(result.get("stdout", "")).strip()
    return upstream if upstream and upstream != "HEAD" else None


async def read_remote_url(
    root: Path,
    remote: str,
    config: Mapping[str, Any] | None = None,
) -> tuple[bool, str, str]:
    """Read the URL configured for one remote.

    Args:
        root: Approved repository directory.
        remote: Remote name to read.
        config: Explicit configuration mapping, or None for the active config.

    Returns:
        A tuple of the remote's existence, its URL and the error text.
    """
    result = await run_git_async(
        root,
        "remote",
        "get-url",
        remote,
        timeout=GIT_PROBE_TIMEOUT_SECONDS,
        config=config,
    )
    if result.get("ok"):
        return True, str(result.get("stdout", "")).strip(), ""
    stderr = str(result.get("stderr", "") or result.get("error", ""))
    return False, "", stderr


async def read_head_sha(
    root: Path,
    config: Mapping[str, Any] | None = None,
) -> str:
    """Read the full HEAD SHA of a work tree.

    Args:
        root: Approved repository directory.
        config: Explicit configuration mapping, or None for the active config.

    Returns:
        The commit SHA, or an empty string when it cannot be read.
    """
    result = await run_git_async(
        root,
        "rev-parse",
        "HEAD",
        timeout=GIT_PROBE_TIMEOUT_SECONDS,
        config=config,
    )
    return str(result.get("stdout", "")).strip() if result.get("ok") else ""
