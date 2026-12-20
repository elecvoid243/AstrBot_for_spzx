"""Program-level patch guards, result data and ordering."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.agent.message import Message
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools import ApplyPatchTool, FileReadTool
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def program(workspace):  # noqa: F811
    context = _context(mode="workspace")
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    context.context.event.get_platform_name = lambda: "webchat"
    context.context.event.send = AsyncMock()
    tool = RunCodeTool({"read_file": FileReadTool(), "apply_patch": ApplyPatchTool()})
    tool.call_id = "program"
    tool.request = SimpleNamespace(denied_tools=[])
    tool.runtime = PtcRuntime()

    async def run(code):
        return await tool.call(context, description="Patch", code=code)

    try:
        yield workspace, context, run
    finally:
        await tool.runtime.close()


async def test_preview_commit_history_and_rollback(program):
    root, _, run = program
    path = root / "file"
    path.write_bytes(b"old\n")
    result = await run(r"""
        const patch = "*** Update File: file\n-old\n+new";
        const preview = await tools.apply_patch({patch, dry_run:true});
        const [before, applied, after] = await Promise.all([
            tools.read_file({path:"file"}),
            tools.apply_patch({patch}),
            tools.read_file({path:"file"})
        ]);
        const history = await tools.apply_patch({path:"file",list_history:true});
        const rollback = await tools.apply_patch({path:"file",backup_id:history.backups[0].id});
        return {before, after, preview, applied, history, rollback};
    """)
    data = json.loads(result)
    assert data["before"]["content"].strip() == "old"
    assert data["after"]["content"].strip() == "new"
    assert data["preview"]["mode"] == "preview"
    assert data["applied"]["mode"] == "applied"
    assert data["preview"]["files"] == data["applied"]["files"]
    assert "+new" in data["applied"]["files"][0]["diff"]
    assert data["rollback"]["backup_id"] == data["history"]["backups"][0]["id"]
    assert path.read_bytes() == b"old\n"


async def test_review_all_targets_before_writing(program):
    root, context, run = program
    for folder in ("src", "lib"):
        (root / folder).mkdir()
        (root / folder / "AGENTS.md").write_text(
            "Rules for " + folder, encoding="utf-8"
        )
    (root / "src/data").write_bytes(b"hello")
    patch = r'tools.apply_patch({patch:"*** Add File: a\n+A\n*** Add File: src/b\n+B\n*** Add File: lib/c\n+C"})'
    result = await run(
        'await tools.read_file({path:"src/data"});'
        f"try {{await {patch};}} catch {{}}"
        r'await tools.apply_patch({patch:"*** Add File: later\n+later"});'
    )
    notice = result.content[0].text
    assert "run_code interrupted: Directory instructions require review." in notice
    final_event = context.context.event.send.await_args.args[0]
    assert final_event.chain[0].data["status"] == "interrupted"
    assert "Operation not executed" in notice
    for folder in ("src", "lib"):
        assert "Rules for " + folder in notice
        assert folder + "/AGENTS.md" in notice.replace("\\", "/")
    assert all(not (root / path).exists() for path in ["a", "src/b", "lib/c", "later"])
    context.messages.append(Message(role="tool", content=notice))
    assert await run(f"return (await {patch}).mode") == "applied"
    assert all((root / path).exists() for path in ["a", "src/b", "lib/c"])
    assert not (root / "later").exists()


async def test_confirmation_cannot_be_caught_or_replayed(program):
    root, context, run = program
    (root / "victim").write_bytes(b"data")
    await run("state.saved=1")
    result = await run(r"""
        state.saved=2;
        await tools.apply_patch({patch:"*** Add File: kept\n+kept"});
        const patch="*** Delete File: victim";
        try {
            await Promise.all([
                tools.apply_patch({patch}),
                tools.apply_patch({patch:"*** Add File: queued\n+queued"})
            ]);
        } catch {await tools.apply_patch({patch,confirm:true})}
    """)
    notice = result.content[0].text
    assert "run_code interrupted: User confirmation required." in notice
    final_event = context.context.event.send.await_args.args[0]
    assert final_event.chain[0].data["status"] == "interrupted"
    assert "delete: victim" in notice and "NOT applied" in notice
    assert (root / "victim").exists() and (root / "kept").exists()
    assert not (root / "queued").exists()
    assert await run("return state.saved") == "1"
    assert (
        await run(
            'return (await tools.apply_patch({patch:"*** Delete File: victim",confirm:true})).mode'
        )
        == "applied"
    )
    assert not (root / "victim").exists()


async def test_confirm_does_not_expand_workspace(program):
    root, _, run = program
    target = root.parent / "private"
    target.write_bytes(b"data")
    result = await run(
        'try { await tools.apply_patch({patch:"*** Delete File: ../private",confirm:true}) } catch (e) {return e.code}'
    )
    assert result.content[0].text.endswith("\nPERMISSION_DENIED")
    assert target.read_bytes() == b"data"
