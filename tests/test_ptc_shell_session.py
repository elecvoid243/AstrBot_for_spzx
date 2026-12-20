"""PTC controls the same managed local processes as ordinary shell calls."""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.tool import ToolSet
from astrbot.core.computer.booters.local import LocalShellComponent
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import project_ptc_tools
from astrbot.core.tools.computer_tools import shell
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_managed_session_across_programs(workspace, monkeypatch):  # noqa: F811
    context = _context(role="member")
    event = context.context.event
    context.context.extra = {}
    event.get_extra = lambda key: None
    component = LocalShellComponent()
    monkeypatch.setattr(
        shell, "get_booter", AsyncMock(return_value=SimpleNamespace(shell=component))
    )
    sessions = shell.ShellSessionTool()
    entry = await project_ptc_tools(
        ToolSet([shell.LocalExecuteShellTool(), sessions]), context, []
    )
    assert entry and "written_chars?:" in entry.description
    entry.request = SimpleNamespace(denied_tools=[])
    entry.runtime = PtcRuntime()
    command = (
        "Write-Output ready; Write-Output ([Console]::ReadLine()); Start-Sleep 30"
        if os.name == "nt"
        else 'echo ready; read line; echo "$line"; sleep 30'
    )
    try:
        launch = json.loads(
            await entry.call(
                context,
                description="Start",
                code="const command="
                + json.dumps(command)
                + """;
            const start=await tools.shell({command,yield_time_ms:0,timeout:30});
            state.id=start.session_id;
            return start;
            """,
            )
        )
        assert launch["status"] == "running" and not launch["session_closed"]
        assert (
            json.loads(await sessions.call(context, "list"))["sessions"][0][
                "session_id"
            ]
            == launch["session_id"]
        )
        event.get_sender_id = lambda: "another"
        denied = """
            const {sessions}=await tools.shell_session({action:"list"});
            const errors=[];
            for (const action of ["poll","write_line","terminate"]) {
                try {await tools.shell_session({action,session_id:state.id,chars:"bad",yield_time_ms:0})}
                catch(e){errors.push(e.code)}
            }
            return [sessions,errors];
        """
        for role, origin in [
            ("member", event.unified_msg_origin),
            ("admin", "qq:friend:other"),
        ]:
            event.role, event.unified_msg_origin = role, origin
            assert json.loads(
                await entry.call(context, description="Check isolation", code=denied)
            ) == [[], ["TOOL_ERROR"] * 3]
        event.role, event.unified_msg_origin = "member", "qq:friend:user-1"
        event.get_sender_id = lambda: "user-1"
        progress = json.loads(
            await entry.call(
                context,
                description="Interact",
                code="""
            const session_id=state.id;
            const {sessions}=await tools.shell_session({action:"list"});
            const a=await tools.shell_session({action:"poll",session_id,cursor:0});
            const b=await tools.shell_session({action:"write",session_id,chars:"he",yield_time_ms:0});
            const c=await tools.shell_session({action:"write_line",session_id,chars:"llo"});
            return [sessions[0].pid,a.stdout.trim(),b.written_chars,c.written_chars,c.stdout.trim()];
            """,
            )
        )
        assert progress == [launch["pid"], "ready", 2, 4, "hello"]
        result = await entry.call(
            context,
            description="Stop",
            code="""
            const session_id=state.id;
            let r=await tools.shell_session({action:"interrupt",session_id,yield_time_ms:500});
            if(!r.session_closed) r=await tools.shell_session({action:"terminate",session_id});
            return [r.session_closed,(await tools.shell_session({action:"list"})).sessions];
            """,
        )
        assert json.loads(result) == [True, []]
    finally:
        await component.shutdown_sessions()
        await entry.runtime.close()


async def test_sandbox_has_no_local_session_tool():
    context = _context(runtime="sandbox")
    entry = await project_ptc_tools(
        ToolSet([shell.ExecuteShellTool(), shell.ShellSessionTool()]), context, []
    )
    assert entry and set(entry.tools) == {"shell"}
    assert "shell_session" not in entry.description
