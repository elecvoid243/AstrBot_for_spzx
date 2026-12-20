"""Windows integration tests for host-managed temporary directory permissions."""

import asyncio
import os
import sys

import pytest

from astrbot.core.computer.booters.local import (
    LocalPythonComponent,
    LocalShellComponent,
    ShellSpec,
)
from astrbot.core.computer.process_sandbox.base import SandboxSpec, SandboxTimeoutError
from astrbot.core.computer.process_sandbox.windows_acl import (
    SandboxUnavailableError,
    WindowsAclProcessSandbox,
)

if sys.platform == "win32":
    from astrbot.core.computer.process_sandbox import windows_acl_temporary as acl

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Requires native Windows ACLs"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("writable", [True, False])
@pytest.mark.parametrize("tool", ["python", "shell"])
async def test_local_temporary_permissions(tmp_path, writable, tool):
    workspace, extra, target, outside = (
        tmp_path / name for name in ("ws", "extra", "approved", "outside")
    )
    nested = target / "nested"
    for root in (workspace, extra, nested, outside):
        root.mkdir(parents=True)
        (root / "delete").touch()
    (nested / "existing").touch()
    before = {
        path: acl._security(path) for path in (target, nested, nested / "existing")
    }
    spec = SandboxSpec(
        workspace,
        workspace_writable=writable,
        writable_roots=(extra,),
        temporary_writable_roots=(nested, target, target),
    )
    if tool == "python":
        result = await LocalPythonComponent().exec(
            """from pathlib import Path
for path in [Path('.'),Path('../extra'),Path('../approved/nested'),Path('../outside')]:
    try:
        (path/'new').write_text(str(Path.cwd()))
    except PermissionError:
        pass
    try:
        (path/'delete').unlink()
    except PermissionError:
        pass
""",
            sandbox_spec=spec,
        )
    else:
        result = await LocalShellComponent().exec(
            " & ".join(
                f"cd > {path}\\new & del {path}\\delete"
                for path in (".", r"..\extra", r"..\approved\nested", r"..\outside")
            ),
            shell_spec=ShellSpec("cmd", os.environ["COMSPEC"], ("/d", "/c")),
            sandbox_spec=spec,
        )
    for root, allowed in (
        (workspace, writable),
        (extra, writable),
        (nested, True),
        (outside, False),
    ):
        assert (root / "new").exists() == allowed, result
        assert (root / "delete").exists() != allowed, result
        if allowed:
            assert (root / "new").read_text().strip().lower() == str(workspace).lower()
    assert all(acl._security(path) == entries for path, entries in before.items())
    assert acl._security(nested / "new") == before[nested / "existing"]


@pytest.mark.asyncio
async def test_early_stop_keeps_other_acl_changes(tmp_path):
    ws, target = tmp_path / "ws", tmp_path / "target"
    ws.mkdir()
    target.mkdir()
    spec = SandboxSpec(ws, False, temporary_writable_roots=(target,))
    (target / "standard").touch()
    old, labels = acl._security(target)
    sandbox = WindowsAclProcessSandbox()
    process = await sandbox.spawn_argv(
        [
            sys.executable,
            "-c",
            r"import time; open('../target/new','w').close(); print('ready',flush=True); time.sleep(30)",
        ],
        spec,
    )
    try:
        assert b"ready" in await asyncio.wait_for(process.stdout.read(100), 10)
        # A concurrent user adds an unrelated, non-inheritable read ACE.
        extra = bytes.fromhex("0000140001000000010100000000000100000000")
        current, _ = acl._security(target)
        acl._set(target, [extra, *current])
        denied = await asyncio.to_thread(
            sandbox.run,
            [sys.executable, "-c", "open('../target/denied','w')"],
            SandboxSpec(ws, False),
            timeout=10,
        )
        assert denied.returncode != 0 and not (target / "denied").exists()
    finally:
        process.kill()
        await process.wait()
    assert acl._security(target) == ([extra, *old], labels)
    assert acl._security(target / "new") == acl._security(target / "standard")


@pytest.mark.parametrize("case", ["timeout", "launch", "missing", "cleanup", "partial"])
def test_temporary_failure_paths(tmp_path, monkeypatch, case):
    ws, target = tmp_path / "ws", tmp_path / "target"
    ws.mkdir()
    target.mkdir()
    (target / "child").touch()
    before = {path: acl._security(path) for path in (target, target / "child")}
    sandbox = WindowsAclProcessSandbox()
    spec = SandboxSpec(ws, False, temporary_writable_roots=(target,))
    argv = [
        sys.executable,
        "-c",
        "import time;time.sleep(5)"
        if case == "timeout"
        else "open('../target/ran','w').close()",
    ]
    if case == "launch":
        argv = [str(tmp_path / "nonexistent.exe")]
    elif case == "missing":
        spec = SandboxSpec(ws, False, temporary_writable_roots=(tmp_path / "missing",))
    elif case == "cleanup":
        release = acl._release

        def fail(*args):
            release(*args)
            raise SandboxUnavailableError("cleanup failed")

        monkeypatch.setattr(acl, "_release", fail)
    elif case == "partial":
        other = tmp_path / "other"
        other.mkdir()
        (ws / "file").touch()
        (other / "hardlink").hardlink_to(ws / "file")
        spec = SandboxSpec(ws, False, temporary_writable_roots=(target, other))
    with pytest.raises(
        SandboxTimeoutError if case == "timeout" else SandboxUnavailableError
    ):
        sandbox.run(argv, spec, timeout=0.5 if case == "timeout" else 10)
    assert (target / "ran").exists() == (case == "cleanup")
    assert not (tmp_path / "missing").exists()
    assert all(acl._security(path) == entries for path, entries in before.items())


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["same", "parent", "child"])
@pytest.mark.parametrize("first_stop", [0, 1])
async def test_concurrent_temporary_access(tmp_path, order, first_stop):
    ws, parent = tmp_path / "ws", tmp_path / "parent"
    child = parent / "child"
    ws.mkdir()
    child.mkdir(parents=True)
    standard = child / "existing"
    standard.touch()
    before = {p: acl._security(p) for p in (ws, parent, child, standard)}
    roots = {
        "same": (child, child),
        "parent": (parent, child),
        "child": (child, parent),
    }[order]
    sandbox = WindowsAclProcessSandbox()
    jobs = []
    try:
        for index, root in enumerate(roots):
            job = await sandbox.spawn_argv(
                [
                    sys.executable,
                    "-u",
                    "-c",
                    f"""
from pathlib import Path
for stage in ('ready','done'):
    for directory in (Path('.'),Path('../parent'),Path('../parent/child')):
        try:
            (directory / (stage+'{index}')).touch()
        except PermissionError:
            pass
    print(stage)
    if stage=='ready':
        input()
""",
                ],
                SandboxSpec(ws, False, temporary_writable_roots=(root,)),
            )
            jobs.append(job)
            assert b"ready" in await asyncio.wait_for(job.stdout.read(100), 10)
            assert (child / f"ready{index}").exists()
            assert (parent / f"ready{index}").exists() == (root == parent)
            assert not (ws / f"ready{index}").exists()
        denied = await asyncio.to_thread(
            sandbox.run,
            [sys.executable, "-c", "open('../parent/child/denied','w')"],
            SandboxSpec(ws, False),
            timeout=10,
        )
        assert denied.returncode != 0 and not (child / "denied").exists()
        jobs[first_stop].kill()
        await jobs[first_stop].wait()
        survivor = 1 - first_stop
        job = jobs[survivor]
        job.stdin.write(b"continue\n")
        assert await asyncio.wait_for(job.wait(), 10) == 0
        assert (child / f"done{survivor}").exists()
        assert (parent / f"done{survivor}").exists() == (roots[survivor] == parent)
        assert not (ws / f"done{survivor}").exists()
    finally:
        for job in jobs:
            if job.returncode is None:
                job.kill()
            await job.wait()
    for path, security in before.items():
        assert acl._security(path) == security
    for path in child.iterdir():
        assert acl._security(path) == before[standard]
    assert not acl._active


def test_concurrent_acl_and_label_edits(tmp_path):
    parent, ws = tmp_path / "parent", tmp_path / "ws"
    child = parent / "child"
    child.mkdir(parents=True)
    ws.mkdir()
    original = acl._security(parent)
    read = bytes.fromhex("0000140001000000010100000000000100000000")
    low = bytes.fromhex("1103140001000000010100000000001000100000")
    edited = low[:4] + b"\x03" + low[5:]
    spec = SandboxSpec(ws, False, temporary_writable_roots=(parent,))
    # Set a pre-existing explicit low label on a child of an unlabeled parent.
    with acl.temporary_access(spec, str(tmp_path / "seed")):
        entries, _ = acl._security(child)
        acl._set(child, [read, *entries], [low])
    before = acl._security(child)
    assert before[1] == [low]
    with acl.temporary_access(spec, str(tmp_path / "one")):
        with acl.temporary_access(spec, str(tmp_path / "two")):
            entries, _ = acl._security(parent)
            acl._set(parent, [read, *entries], [edited])
    assert acl._security(parent) == ([read, *original[0]], [edited])
    assert acl._security(child) == before


def test_failed_overlap_preserves_active_grant(tmp_path, monkeypatch):
    ws, parent, other = (tmp_path / name for name in ("ws", "parent", "other"))
    child = parent / "child"
    for path in (ws, child, other):
        path.mkdir(parents=True)
    paths = (parent, child, other)
    original = {p: acl._security(p) for p in paths}
    spec = SandboxSpec(ws, False, temporary_writable_roots=(child,))
    apply = acl._set

    def fail_label(path, entries, labels=None):
        if path == other and labels:
            raise OSError("injected label failure")
        apply(path, entries, labels)

    with acl.temporary_access(spec, str(tmp_path / "active")):
        active = {p: acl._security(p) for p in paths}
        monkeypatch.setattr(acl, "_set", fail_label)
        with pytest.raises(SandboxUnavailableError, match="injected label failure"):
            with acl.temporary_access(
                SandboxSpec(ws, False, temporary_writable_roots=(parent, other)),
                str(tmp_path / "failed"),
            ):
                pytest.fail("Partial grant must not launch")
        assert {p: acl._security(p) for p in paths} == active
        with pytest.raises(SandboxUnavailableError):
            WindowsAclProcessSandbox().run(
                [str(tmp_path / "missing.exe")], spec, timeout=10
            )
        assert {p: acl._security(p) for p in paths} == active
    assert {p: acl._security(p) for p in paths} == original


def test_unverified_cleanup_is_reported(tmp_path, monkeypatch):
    ws, target = tmp_path / "ws", tmp_path / "approved"
    ws.mkdir()
    target.mkdir()
    original = acl._security(target)
    apply = acl._set
    spec = SandboxSpec(ws, False, temporary_writable_roots=(target,))
    try:
        with pytest.raises(
            SandboxUnavailableError, match="cleanup failed.*capability remains"
        ):
            with acl.temporary_access(spec, str(tmp_path / "active")):
                monkeypatch.setattr(acl, "_set", lambda *args: None)
    finally:
        apply(target, *original)
    assert acl._security(target) == original


@pytest.mark.asyncio
async def test_workspace_inside_approved_tree(tmp_path):
    target = tmp_path / "approved"
    ws = target / "ws"
    ws.mkdir(parents=True)
    original = {p: acl._security(p) for p in (target, ws)}
    sandbox = WindowsAclProcessSandbox()
    argv = [sys.executable, "-c", "open('inside','w').close()"]
    result = await asyncio.to_thread(
        sandbox.run,
        argv,
        SandboxSpec(ws, False, temporary_writable_roots=(target,)),
        timeout=10,
    )
    assert result.returncode == 0 and (ws / "inside").exists()
    assert {p: acl._security(p) for p in original} == original
    with pytest.raises(SandboxUnavailableError, match="standing grant"):
        await sandbox.spawn_argv(
            argv, SandboxSpec(ws, True, temporary_writable_roots=(target,))
        )
    assert {p: acl._security(p) for p in original} == original


@pytest.mark.asyncio
async def test_cancel_overlapping_launch(tmp_path, monkeypatch):
    import threading

    ws, parent = tmp_path / "ws", tmp_path / "approved"
    child = parent / "child"
    child.mkdir(parents=True)
    ws.mkdir()
    before = {p: acl._security(p) for p in (parent, child)}
    sandbox = WindowsAclProcessSandbox()
    started, finish = threading.Event(), threading.Event()
    apply = acl._set

    def pause(path, entries, labels=None):
        apply(path, entries, labels)
        if path == child and labels:
            started.set()
            assert finish.wait(10)

    spec = SandboxSpec(ws, False, temporary_writable_roots=(parent,))
    with acl.temporary_access(spec, str(tmp_path / "active")):
        active = {p: acl._security(p) for p in before}
        monkeypatch.setattr(acl, "_set", pause)
        launch = asyncio.create_task(
            sandbox.spawn_argv(
                [sys.executable, "-c", "open('../approved/child/ran','w')"],
                SandboxSpec(ws, False, temporary_writable_roots=(child,)),
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 10)
            launch.cancel()
        finally:
            finish.set()
        with pytest.raises(asyncio.CancelledError):
            await launch
        assert not (child / "ran").exists()
        assert {p: acl._security(p) for p in before} == active
    assert {p: acl._security(p) for p in before} == before
