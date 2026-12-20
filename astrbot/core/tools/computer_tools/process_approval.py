"""Permission requests for local Windows processes."""

import os
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace

from astrbot.core.tools import fs_access

APPROVAL_PROPERTIES = {
    "writable_roots": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Optional existing directory trees to request write/delete access to before this Windows execution. Requires justification.",
    },
    "full_access": {
        "type": "boolean",
        "description": "Request one Windows execution outside the ACL sandbox with AstrBot's existing OS rights. Requires justification. Omit writable_roots. Never escalate automatically after failure.",
    },
    "justification": {
        "type": "string",
        "description": "Why the requested additional access is needed.",
    },
}


class ExecutionFailed(Exception):
    """Report a failed process to the approval registry while preserving its output."""


@asynccontextmanager
async def approve_process(
    context,
    tool,
    sandbox_spec,
    *,
    cwd,
    command,
    parameters,
    timeout,
    writable_roots,
    justification,
    full_access=False,
):
    """Review and consume a single Windows process request.

    Args:
        context: Live invocation context.
        tool: Original local tool.
        sandbox_spec: Current unmodified policy.
        cwd: Actual working directory.
        command: Complete command or source.
        parameters: Other effective execution arguments.
        timeout: Actual execution time limit in seconds, or None.
        writable_roots: Requested directories relative to cwd or absolute.
        justification: Agent-supplied explanation.
        full_access: Request host execution for this launch only.

    Yields:
        The launch policy for this invocation only.

    Raises:
        PermissionError: The request is invalid or approval is unavailable.
    """
    if type(full_access) is not bool or (full_access and writable_roots is not None):
        raise PermissionError("Use boolean full_access separately from writable_roots")
    if full_access and (
        not isinstance(justification, str) or not justification.strip()
    ):
        raise PermissionError("Full access requires a justification")
    if writable_roots is None and justification is None:
        yield sandbox_spec
        return

    from astrbot.core.tools.file_approval import registry

    if (
        sys.platform == "win32"
        and sandbox_spec is None
        and fs_access.get_mode(context) is fs_access.FileAccessMode.FULL
    ):
        yield None
        return
    if sandbox_spec is None:
        raise PermissionError("Process approval unavailable for this execution")
    if not isinstance(justification, str) or not justification.strip():
        raise PermissionError("Directory approval requires a justification")
    if not full_access and (
        not isinstance(writable_roots, list)
        or not writable_roots
        or not all(isinstance(root, str) and root.strip() for root in writable_roots)
    ):
        raise PermissionError("Supply existing directories in writable_roots")

    standing = (
        (sandbox_spec.workspace, *sandbox_spec.writable_roots)
        if sandbox_spec.workspace_writable
        else ()
    )
    if full_access:
        writable_roots = []
    paths = tuple(cwd / root for root in writable_roots)
    if any(path.drive.startswith("\\") for path in paths):
        raise PermissionError("Only local directories can be approved")
    original = tuple((path.resolve(strict=True), path.stat()) for path in (cwd, *paths))
    resolved = dict(original[1:])
    roots = tuple(
        sorted(
            root
            for root in resolved
            if not any(root.is_relative_to(parent) for parent in standing)
            and not any(parent in resolved for parent in root.parents)
        )
    )
    if not roots and not full_access:
        yield sandbox_spec
        return
    if any(
        not root.name
        or not root.is_dir()
        or root.drive.startswith("\\")
        or any(parent.is_relative_to(root) for parent in standing)
        for root in roots
    ):
        raise PermissionError("Cannot isolate the requested directory trees")
    details = {
        "reason": justification,
        "full_access": full_access,
        "command": command,
        "parameters": parameters,
        "timeout": timeout,
        "writable_roots": [str(root) for root in roots],
        "includes_workspace": any(cwd.is_relative_to(root) for root in roots),
    }
    from astrbot.core.computer.process_sandbox.windows_acl import (
        WindowsAclProcessSandbox,
        _console_python_exe,
    )

    python = tool.name == "astrbot_execute_python"
    if python:
        parameters["executable"] = _console_python_exe(
            os.environ.get("PYTHON", sys.executable)
        )
    extra_env = parameters.get("env", {})
    if roots and len({key.upper() for key in extra_env}) != len(extra_env):
        raise PermissionError("Windows environment names must be unique ignoring case")
    environment = WindowsAclProcessSandbox._build_env(extra_env)
    identities = tuple((resolved[root].st_dev, resolved[root].st_ino) for root in roots)
    cwd_info = original[0][1]
    reviewed = deepcopy(details)

    async def validate():
        """Check policy, displayed inputs and directory identities again."""
        return (
            await fs_access.sandbox_spec_for_context(
                context, current_workspace_root=cwd
            )
            == sandbox_spec
            and sandbox_spec.workspace == cwd
            and details == reviewed
            and (
                not python
                or parameters["executable"]
                == _console_python_exe(os.environ.get("PYTHON", sys.executable))
            )
            and environment
            == WindowsAclProcessSandbox._build_env(parameters.get("env"))
            and tuple(cwd / root for root in writable_roots) == paths
            and all(
                path.resolve(strict=True) == target
                and os.path.samestat(path.stat(), info)
                for path, (target, info) in zip((cwd, *paths), original, strict=True)
            )
        )

    async with registry.request(
        context,
        tool,
        operation="python" if python else "shell",
        process_key=(
            cwd_info.st_dev,
            cwd_info.st_ino,
            identities,
            tuple(sorted(environment.items())),
        )
        if roots
        else None,
        details=details,
        validate=validate,
    ) as dependency:
        yield replace(
            sandbox_spec,
            approved_host_execution=full_access,
            temporary_writable_roots=roots,
            temporary_root_identities=identities,
            process_grant=dependency,
        )
