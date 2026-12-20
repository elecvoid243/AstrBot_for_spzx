"""Legacy PTC file operations on local and simulated sandbox storage."""

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.computer.booters.local import LocalFileSystemComponent
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools import fs
from astrbot.core.tools.computer_tools.edit_history import EditHistoryManager
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture(params=["local", "sandbox"])
async def legacy(request, workspace, monkeypatch):  # noqa: F811
    runtime = request.param
    context = _context(runtime=runtime, mode="workspace")
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    settings = context.context.context.get_config()["provider_settings"]
    settings["file_tool_mode"] = "legacy"
    context.context.context.get_config = lambda umo=None: {
        "provider_settings": settings
    }
    history = EditHistoryManager(workspace.parent / "history")
    monkeypatch.setattr(fs, "get_history_manager", lambda: history)
    if runtime == "sandbox":
        # Run only the builtin tools' generated remote file I/O scripts.
        async def execute(script, timeout=10):
            proc = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=workspace,
            )
            output = {"text": proc.stdout}
            return {
                "success": proc.returncode == 0,
                "error": proc.stderr,
                "data": {"output": output},
            }

        booter = SimpleNamespace(
            fs=LocalFileSystemComponent(), python=SimpleNamespace(exec=execute)
        )
        monkeypatch.setattr(fs, "get_booter", AsyncMock(return_value=booter))
    tool = RunCodeTool(
        {
            "read_file": fs.FileReadTool(),
            "write_file": fs.FileWriteTool(),
            "edit_file": fs.FileEditTool(),
        }
    )
    tool.call_id = "legacy"
    context.context.event.get_platform_name = lambda: "webchat"
    context.context.event.send = AsyncMock()
    tool.request = SimpleNamespace(denied_tools=[])
    tool.runtime = PtcRuntime()
    target = workspace / "file.txt"
    path = target.name if runtime == "local" else str(target)

    async def run(code):
        return await tool.call(
            context, description="Edit", code=f"const path={json.dumps(path)};" + code
        )

    try:
        yield target, runtime, settings, context.context, run
    finally:
        await tool.runtime.close()


async def test_legacy_sequence_and_history(legacy):
    target, runtime, _, agent, run = legacy
    result = json.loads(
        await run("""
        const created = await tools.write_file({path,content:"old old",encoding:"utf8"});
        const [before,edit,after] = await Promise.all([
            tools.read_file({path}),
            tools.edit_file({path,old:"old",new:"new",replace_all:true}),
            tools.read_file({path})
        ]);
        const history = await tools.edit_file({path,list_history:true});
        const rollback = await tools.edit_file({path,backup_id:history.backups[0].id});
        return {created,before,edit,after,history,rollback};
    """)
    )
    assert result["created"]["encoding"] == "utf-8"
    assert result["before"]["content"].strip() == "old old"
    assert result["after"]["content"].strip() == "new new"
    assert result["edit"]["replacements"] == 2
    assert "+new new" in result["edit"]["diff"]
    backup = result["history"]["backups"][0]["id"]
    assert result["edit"]["backup_id"] == result["rollback"]["backup_id"] == backup
    assert target.read_bytes() == b"old old"
    displays = [
        call.args[0].chain[0].data["subcall"]
        for call in agent.event.send.await_args_list
        if "result" in call.args[0].chain[0].data.get("subcall", {})
    ]
    assert displays[0]["name"] == fs.FileWriteTool.name
    assert "File written successfully" in displays[0]["result"]
    assert displays[2]["name"] == fs.FileEditTool.name
    assert "Replaced 2 occurrence(s)" in displays[2]["result"]
    assert "Successfully rolled back" in displays[-1]["result"]
    changes = agent.extra["changed_files"]
    assert [e["kind"] for e in changes] == [
        "created" if runtime == "local" else "write",
        "edit",
        "rollback",
    ]
    assert changes[1]["backup_id"] == backup
    assert changes[2]["backup_id"] and all(e["runtime"] == runtime for e in changes)
    if runtime == "local":
        await run("""
            const {backup_id} = await tools.write_file({path,content:"overwrite"});
            await tools.edit_file({path,backup_id});
        """)
        assert target.read_bytes() == b"old old"


async def test_denied_and_failed_calls_do_not_mutate(legacy):
    target, runtime, settings, agent, run = legacy
    target.write_bytes(b"old")
    assert (
        await run(
            'try {await tools.edit_file({path,old:"missing",new:"bad"})}catch(e){return e.code}'
        )
        == "EDIT_FAILED"
    )
    attempt = """
        const errors=[];
        try {await tools.write_file({path,content:"bad"})}catch(e){errors.push(e.code)}
        try {await tools.edit_file({path,old:"old",new:"bad"})}catch(e){errors.push(e.code)}
        return errors;
    """
    for key, value in [
        ("file_tool_mode", "patch"),
        ("file_access_default_mode", "readonly"),
    ]:
        previous = settings[key]
        settings[key] = value
        assert (
            json.loads((await run(attempt)).content[0].text.splitlines()[-1])
            == ["PERMISSION_DENIED"] * 2
        )
        settings[key] = previous
    if runtime == "local":
        assert (
            json.loads(
                (await run(attempt.replace("{path,", '{path:"../private",')))
                .content[0]
                .text.splitlines()[-1]
            )
            == ["PERMISSION_DENIED"] * 2
        )
        assert not (target.parent.parent / "private").exists()
    assert target.read_bytes() == b"old"
    assert not agent.extra.get("changed_files")


@pytest.mark.parametrize("legacy", ["local"], indirect=True)
@pytest.mark.parametrize(
    "call",
    [
        'tools.write_file({path:"src/file",content:"bad"})',
        'tools.edit_file({path:"src/file",old:"old",new:"bad"})',
        'tools.edit_file({path:"src/file",backup_id:"previous"})',
    ],
)
async def test_directory_rules_stop_legacy_mutations(legacy, call):
    target, _, _, agent, run = legacy
    src = target.parent / "src"
    src.mkdir()
    (src / "AGENTS.md").write_bytes(b"Review these rules")
    (src / "file").write_bytes(b"old")
    result = await run(
        'try {await tools.write_file({path:"../private",content:"bad"})} catch {}'
        "try {await "
        + call
        + '}catch(e){} await tools.write_file({path,content:"later"})'
    )
    assert "Permission denied #1 " in result.content[0].text
    assert "Review these rules" in result.content[0].text
    assert "Operation not executed" in result.content[0].text
    assert (src / "file").read_bytes() == b"old"
    assert not target.exists() and not agent.extra.get("changed_files")
