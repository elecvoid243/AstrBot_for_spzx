"""PTC shell execution through the ordinary computer tools."""

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.computer.booters.local import LocalShellComponent
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools import shell
from astrbot.core.tools.computer_tools.fs import FileReadTool
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_local_shell_between_reads(workspace, monkeypatch):  # noqa: F811
    context = _context()
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    booter = SimpleNamespace(shell=LocalShellComponent())
    monkeypatch.setattr(shell, "get_booter", AsyncMock(return_value=booter))
    local = shell.LocalExecuteShellTool()
    entry = RunCodeTool({"shell": local, "read_file": FileReadTool()})
    entry.request = SimpleNamespace(denied_tools=[])
    entry.runtime = PtcRuntime()
    assert (
        "yield_time_ms?:" in entry.description
        and "background?:" not in entry.description
    )
    (workspace / "data.txt").write_text("before", encoding="utf-8")
    command = (
        "Set-Content data.txt $env:PTC_SAMPLE -Encoding ascii; Write-Output PERMISSION_DENIED; exit 7"
        if os.name == "nt"
        else 'echo "$PTC_SAMPLE" > data.txt; echo PERMISSION_DENIED; exit 7'
    )
    try:
        result = await entry.call(
            context,
            description="Test command",
            code="const command = "
            + json.dumps(command)
            + """ ;
            const [a,b,c] = await Promise.all([
                tools.read_file({path:"data.txt"}),
                tools.shell({command,env:{PTC_SAMPLE:"after"}}),
                tools.read_file({path:"data.txt"})
            ]);
            return [a.content.trim(), b.exit_code, b.stdout.trim(), b.session_closed, c.content.trim()];
            """,
        )
        assert json.loads(result) == ["before", 7, "PERMISSION_DENIED", True, "after"]
        ordinary = await local.call(context, "echo report; exit 7")
        assert ordinary.startswith("Command completed with exit code 7 (wall time:")
        assert ordinary.rstrip().endswith("Output:\nreport")
        entry.request.denied_tools = [local.name]
        denied = (
            'try {await tools.shell({command:"echo test"})} catch(e){return e.code}'
        )
        result = await entry.call(context, description="Denied", code=denied)
        assert "Permission denied #1 " in result.content[0].text
        assert result.content[0].text.endswith("\nPERMISSION_DENIED")
        for ending in ["return 'done'", "throw Error('failed')"]:
            result = await entry.call(
                context,
                description="Hidden denial",
                code="""try {await tools.shell({command:"echo test"})} catch {}
                await tools.read_file({path:"data.txt"});
                """
                + ending,
            )
            text = result.content[0].text
            assert text.startswith(
                f"Permission denied #1 {local.name}: Blocked by the current tool blacklist."
            )
            assert "after" not in text
            assert (
                "done" if ending.startswith("return") else "run_code failed"
            ) in text
        entry.request.denied_tools = []
        context.context.event.role = "member"
        context.context.context.get_config = lambda umo: {
            "provider_settings": {
                "computer_use_runtime": "local",
                "computer_use_require_admin": True,
            }
        }
        result = await entry.call(context, description="Role changed", code=denied)
        assert "Permission denied #1 " in result.content[0].text
        assert result.content[0].text.endswith("\nPERMISSION_DENIED")
    finally:
        await entry.runtime.close()


async def test_sandbox_shell_results_and_denial(monkeypatch):
    context = _context(runtime="sandbox")
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    execute = AsyncMock(
        side_effect=[
            {"success": False, "exit_code": 3, "stdout": "report", "stderr": "issue"},
            {
                "success": True,
                "exit_code": 0,
                "stdout": "submitted",
                "stderr": "",
                "pid": 123,
            },
            OSError("launch failed"),
        ]
    )
    monkeypatch.setattr(
        shell,
        "get_booter",
        AsyncMock(return_value=SimpleNamespace(shell=SimpleNamespace(exec=execute))),
    )
    entry = RunCodeTool({"shell": shell.ExecuteShellTool()})
    entry.runtime = PtcRuntime()
    entry.request = SimpleNamespace(denied_tools=[])
    assert (
        "background?:" in entry.description and "yield_time_ms" not in entry.description
    )
    try:
        result = await entry.call(
            context,
            description="Sandbox",
            code="""
            const a = await tools.shell({command:"test"});
            const b = await tools.shell({command:"build", background:true, timeout:12});
            const errors = [];
            try { await tools.shell({command:"bad",yield_time_ms:0}) } catch(e){errors.push(e.code)}
            try { await tools.shell({command:"bad"}) } catch(e){errors.push(e.code)}
            return [a.exit_code,a.stdout,a.stderr,b.pid,b.stdout_file,...errors];
        """,
        )
        data = json.loads(result)
        assert data[:4] == [3, "report", "issue", 123]
        assert (
            data[4].startswith("/tmp/")
            and data[4] in execute.await_args_list[1].args[0]
        )
        assert data[5:] == ["INVALID_ARGUMENT", "TOOL_ERROR"]
        assert execute.await_args_list[0].kwargs["timeout"] == 300
        assert execute.await_args_list[1].kwargs["timeout"] == 12
        context.context.context = _context(
            runtime="sandbox", mode="readonly"
        ).context.context
        denied = 'try {await tools.shell({command:"test"})} catch(e){return e.code}'
        result = await entry.call(context, description="Denied", code=denied)
        assert "Permission denied #1 " in result.content[0].text
        assert result.content[0].text.endswith("\nPERMISSION_DENIED")
        assert execute.await_count == 3
    finally:
        await entry.runtime.close()
