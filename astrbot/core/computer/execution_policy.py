"""Bind the authority of a managed command through asynchronous process creation."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from astrbot.core.tools import fs_access

from .process_sandbox.base import ProcessGrant, SandboxSpec


@dataclass(frozen=True)
class LaunchPolicy:
    """Capture only access dependencies, independent of later directory changes."""

    owner: str
    mode: fs_access.FileAccessMode
    custom_roots: tuple[Path, ...]
    process_grant: ProcessGrant | None = None
    host_launch: fs_access.ApprovedHostLaunch | None = None

    @classmethod
    def capture(cls, owner: str, spec: SandboxSpec | None) -> LaunchPolicy:
        """Identify dependencies from the actual execution policy.

        Args:
            owner: Authority origin, including the parent for side chats.
            spec: Restricted process policy, or None for host execution.

        Returns:
            The access required by this command.
        """
        mode = fs_access.FileAccessMode.FULL
        roots = ()
        if spec is not None:
            mode = fs_access.FileAccessMode.READONLY
            if spec.workspace_writable:
                mode = fs_access.FileAccessMode.WORKSPACE
                roots = fs_access.cached_custom_roots(owner)
        if spec is not None and (
            spec.approved_host_execution or spec.temporary_writable_roots
        ):
            return cls(
                owner,
                mode,
                roots,
                spec.process_grant,
                fs_access.ApprovedHostLaunch(owner, mode),
            )
        return cls(owner, mode, roots)

    def revoked(self) -> bool:
        """Check synchronously immediately before resume and during revocation.

        Returns:
            Whether the current policy no longer permits this execution.
        """
        if self.host_launch and self.host_launch.revoked:
            return True
        current = fs_access.get_mode_for_umo(self.owner, default=self.mode)
        return fs_access.is_tightening(self.mode, current) or (
            current is fs_access.FileAccessMode.WORKSPACE
            and bool(
                set(self.custom_roots).difference(
                    fs_access.cached_custom_roots(self.owner)
                )
            )
        )


launch_policy: ContextVar[LaunchPolicy | None] = ContextVar(
    "launch_policy", default=None
)
