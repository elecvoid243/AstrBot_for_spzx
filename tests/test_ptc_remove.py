"""Local removal through the PTC program boundary."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools import FileRemoveTool, fs, recycle_restore
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def program(workspace, monkeypatch):  # noqa: F811
    context = _context(mode="workspace")
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    tool = RunCodeTool({"remove_file": FileRemoveTool()})
    tool.request = SimpleNamespace(denied_tools=[])
    tool.runtime = PtcRuntime()
    trash = workspace.parent / "trash"
    trash.mkdir()

    def recycle(path):
        source = Path(path)
        assert source.resolve().is_relative_to(workspace.resolve())
        source.rename(trash / source.name)

    monkeypatch.setattr(
        fs, "_load_send2trash", lambda: SimpleNamespace(send2trash=recycle)
    )
    monkeypatch.setattr(recycle_restore, "get_recycle_entries", lambda path: [])
    monkeypatch.setattr(recycle_restore, "get_recycle_entry", lambda *a, **kw: "entry")

    async def run(code):
        return await tool.call(context, description="Remove", code=code)

    try:
        yield workspace, context.context.extra, run
    finally:
        await tool.runtime.close()


async def test_directory_and_batch_stop_before_retry(program):
    root, extra, run = program
    folder = root / "batch"
    folder.mkdir()
    for name in ("one", "two"):
        (folder / name).write_bytes(b"data")
    retry = 'tools.remove_file({path:"batch",confirm:true,max_items:3})'
    for args, option in [
        ("", "confirm_delete"),
        (",confirm:true,max_items:1", "confirm_batch_delete"),
    ]:
        result = await run(
            'state.pending=true; try {await tools.remove_file({path:"batch"'
            + args
            + "})} catch {await "
            + retry
            + "}"
        )
        notice = result.content[0].text
        assert "run_code interrupted: User confirmation required." in notice
        assert "Deletion not executed" in notice and str(folder) in notice
        assert option in notice
        assert folder.exists() and not extra.get("changed_files")
        assert await run("return String(state.pending)") == "undefined"

    data = json.loads(await run("return " + retry))
    assert data["deleted"] == 2 and data["path"] == str(folder)
    assert "_recycle_entry" not in data
    assert not folder.exists() and (root.parent / "trash/batch/one").exists()
    (change,) = extra["changed_files"]
    assert change["kind"] == "remove" and change["_recycle_entry"] == "entry"


async def test_confirmed_first_call_and_guards(program, monkeypatch):
    root, extra, run = program
    for name in ("approved", "system", "custom"):
        (root / name).mkdir()
    monkeypatch.setattr(fs, "_FORBIDDEN_PREFIXES", [(root / "system").as_posix()])
    monkeypatch.setattr(
        FileRemoveTool, "_user_blacklist", lambda *_: [str(root / "custom")]
    )
    outside = root.parent / "outside"
    outside.mkdir()
    for path in (root / "system", root / "custom", outside):
        result = await run(
            "try { await tools.remove_file({confirm:true,path:"
            + json.dumps(str(path))
            + "}) } catch (e) {return e.code}"
        )
        assert result.content[0].text.endswith("\nPERMISSION_DENIED")
        assert path.exists()
    assert not extra.get("changed_files")
    assert (
        await run(
            'return (await tools.remove_file({path:"approved",confirm:true})).deleted'
        )
        == "0"
    )
    assert not (root / "approved").exists()


async def test_unreviewed_rules_stop_removal(program):
    root, extra, run = program
    (root / "src").mkdir()
    (root / "src/AGENTS.md").write_bytes(b"Review before deleting")
    for name in ("src/file", "later"):
        (root / name).write_bytes(b"data")
    result = await run(
        'try {await tools.remove_file({path:"src/file",confirm:true})} catch {} await tools.remove_file({path:"later"})'
    )
    notice = result.content[0].text
    assert "Review before deleting" in notice
    assert "run_code interrupted: Directory instructions require review." in notice
    assert not extra.get("changed_files")
    assert (root / "src/file").exists() and (root / "later").exists()
