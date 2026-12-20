"""Native process-tree checks through the existing /mode command."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from astrbot.builtin_stars.builtin_commands.commands.file_access import (
    FileAccessCommands,
)
from astrbot.core.computer import computer_client
from astrbot.core.computer.booters.local import LocalBooter, resolve_local_shell
from astrbot.core.computer.execution_policy import LaunchPolicy
from astrbot.core.computer.process_sandbox.base import SandboxSpec
from astrbot.core.tools import fs_access

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows jobs"),
]
OWNER = "test-tree-owner"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    fs_access.reset()
    monkeypatch.setattr(fs_access.sp, "session_put", AsyncMock())
    monkeypatch.setattr(computer_client, "local_booter", LocalBooter())
    yield
    fs_access.reset()


@pytest.mark.parametrize("restricted", [False, True, "approved"])
@pytest.mark.parametrize("shell", [False, True])
async def test_tighten_stops_delayed_child(tmp_path, shell, restricted):
    booter = computer_client.local_booter
    spec = (
        SandboxSpec(
            workspace=tmp_path,
            workspace_writable=True,
            approved_host_execution=restricted == "approved",
        )
        if restricted
        else None
    )
    fs_access.set_mode_for_umo(
        OWNER,
        fs_access.FileAccessMode.WORKSPACE
        if restricted
        else fs_access.FileAccessMode.FULL,
    )
    child = """import time, pathlib
time.sleep(3)
pathlib.Path('late').write_text('unexpected')
"""
    code = f"""import subprocess, sys, pathlib, time
p = subprocess.Popen([sys.executable, '-c', {child!r}], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
pathlib.Path('started').write_text(str(p.pid))
time.sleep({6 if restricted is True else 0})
"""
    marker = tmp_path / "started"
    task = None
    try:
        if shell:
            (tmp_path / "test.py").write_text(code)
            result = await booter.shell.exec_managed(
                f"& '{sys.executable}' test.py",
                owner_id=OWNER,
                creator_id="user",
                creator_is_admin=True,
                sandboxed=restricted is True,
                cwd=str(tmp_path),
                sandbox_spec=spec,
                timeout=10,
                yield_time_ms=0,
                shell_spec=resolve_local_shell("powershell"),
            )
            process = booter.shell._sessions[result["session_id"]].process
        else:
            task = asyncio.create_task(
                booter.python.exec(
                    code,
                    cwd=str(tmp_path),
                    sandbox_spec=spec,
                    owner_id=OWNER,
                    timeout=10,
                )
            )
        for _ in range(150):
            if marker.exists() and marker.stat().st_size:
                break
            if task and task.done():
                pytest.fail(str(task.result()))
            await asyncio.sleep(0.04)
        child_pid = int(marker.read_text())
        if not shell:
            process = next(iter(booter.python._active_sandbox_processes[OWNER]))
        if restricted is not True:
            for _ in range(50):
                if not psutil.pid_exists(process.pid):
                    break
                await asyncio.sleep(0.02)
            assert not psutil.pid_exists(process.pid)
        assert psutil.pid_exists(child_pid)
        assert process.returncode is None
        fs_access.set_dynamic_roots(OWNER, [tmp_path / "another-project"])
        assert psutil.pid_exists(child_pid)
        event = SimpleNamespace(unified_msg_origin=OWNER, set_result=Mock())
        await FileAccessCommands(
            SimpleNamespace(get_config=lambda **kwargs: {})
        ).set_mode(event, "readonly")
        assert fs_access.get_mode_for_umo(OWNER) is fs_access.FileAccessMode.READONLY
        # The PID may remain visible briefly after the job reports zero active processes.
        for _ in range(50):
            if not psutil.pid_exists(child_pid):
                break
            await asyncio.sleep(0.02)
        assert not psutil.pid_exists(child_pid)
        assert process.returncode is not None
        assert marker.exists()
        await asyncio.sleep(3.1)
        assert not (tmp_path / "late").exists()
    finally:
        await booter.shutdown()
        if task:
            await asyncio.wait_for(task, timeout=12)


@pytest.mark.parametrize("approved", [True, False])
async def test_revoked_during_suspended_start(tmp_path, monkeypatch, approved):
    if approved:
        fs_access.set_mode_for_umo(OWNER, fs_access.FileAccessMode.WORKSPACE)
    original = asyncio.create_subprocess_exec

    async def change_mode(*args, **kwargs):
        process = await original(*args, **kwargs)
        fs_access.set_mode_for_umo(OWNER, fs_access.FileAccessMode.READONLY)
        await computer_client.shutdown_local_execution_for_owner(OWNER)
        if approved:
            fs_access.set_mode_for_umo(OWNER, fs_access.FileAccessMode.FULL)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", change_mode)
    with pytest.raises(PermissionError, match="tightened"):
        await computer_client.local_booter.python.exec(
            "open('late', 'w').close()",
            owner_id=OWNER,
            cwd=str(tmp_path),
            timeout=5,
            sandbox_spec=SandboxSpec(workspace=tmp_path, approved_host_execution=True)
            if approved
            else None,
        )
    assert not (tmp_path / "late").exists()


async def test_workspace_default_and_readonly_survive_unrelated_changes(tmp_path):
    await fs_access.set_custom_roots(OWNER, [tmp_path / "extra"])
    workspace = LaunchPolicy.capture(
        OWNER, SandboxSpec(workspace=tmp_path, workspace_writable=True)
    )
    readonly = LaunchPolicy.capture(
        OWNER, SandboxSpec(workspace=tmp_path, workspace_writable=False)
    )
    await fs_access.set_custom_roots("other", [])
    assert not workspace.revoked()
    await fs_access.set_custom_roots(OWNER, [])
    assert workspace.revoked()
    assert not readonly.revoked()


async def test_directory_change_keeps_original_cwd_and_other_owner_running(tmp_path):
    old = tmp_path / "original"
    new = tmp_path / "new"
    old.mkdir()
    new.mkdir()
    booter = computer_client.local_booter
    script = """import time, pathlib
pathlib.Path('started').touch()
for _ in range(100):
    if pathlib.Path('resume').exists():
        pathlib.Path('finished').touch()
        break
    time.sleep(0.03)
"""
    task = asyncio.create_task(
        booter.python.exec(script, owner_id=OWNER, cwd=str(old), timeout=6)
    )
    try:
        for _ in range(100):
            if (old / "started").exists():
                break
            await asyncio.sleep(0.03)
        assert (old / "started").exists()
        fs_access.set_dynamic_roots(OWNER, [new])
        fs_access.set_mode_for_umo("other", fs_access.FileAccessMode.READONLY)
        await computer_client.shutdown_local_execution_for_owner("other")
        (old / "resume").touch()
        await asyncio.wait_for(task, timeout=8)
        assert (old / "finished").exists()
        assert not (new / "finished").exists()
    finally:
        await booter.shutdown()
        await asyncio.wait_for(task, timeout=8)
