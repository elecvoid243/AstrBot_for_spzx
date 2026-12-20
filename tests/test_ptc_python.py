"""Python subcalls through the real PTC dispatcher."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools import python
from astrbot.core.tools.computer_tools.fs import FileReadTool
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_local_python_execution(workspace):  # noqa: F811
    context = _context()
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    tool = python.LocalPythonTool()
    entry = RunCodeTool({"python": tool, "read_file": FileReadTool()})
    entry.request = SimpleNamespace(denied_tools=[])
    entry.runtime = PtcRuntime()
    (workspace / "test.txt").write_text("before", encoding="utf8")
    try:
        output = await entry.call(
            context,
            description="Run Python",
            code="""
        const [a,b,c] = await Promise.all([
            tools.read_file({path:"test.txt"}),
            tools.python({code:"from pathlib import Path; Path('test.txt').write_text('after'); print(123)"}),
            tools.read_file({path:"test.txt"})
        ]);
        const d = await tools.python({code:"raise RuntimeError('oops')"});
        const e = await tools.python({code:"raise SystemExit(7)"});
        return [a.content.trim(), b.text.trim(), b.success, c.content.trim(), d.success, d.error.includes('oops'), e.success];
        """,
        )
        assert json.loads(output) == [
            "before",
            "123",
            True,
            "after",
            False,
            True,
            False,
        ]
        assert (await tool.call(context, "print(123)", silent=True)).content[
            0
        ].text == "No output."
        entry.request.denied_tools = [tool.name]
        denied = 'try {await tools.python({code:"print(1)"})} catch(e){return e.code}'
        result = await entry.call(context, description="Denied", code=denied)
        assert "Permission denied #1 " in result.content[0].text
        assert result.content[0].text.endswith("\nPERMISSION_DENIED")
    finally:
        await entry.runtime.close()


async def test_ipython_output_and_errors(monkeypatch):
    context = _context(runtime="sandbox")
    context.context.extra = {}
    context.tool_call_timeout = 10
    event = context.context.event
    event.get_extra = lambda key: None
    event.get_platform_name = lambda: "webchat"
    event.send = AsyncMock()
    rich = {"data": {"output": {"text": "ok", "images": [{"image/png": "YQ=="}]}}}
    execute = AsyncMock(
        side_effect=[
            rich,
            rich,
            {"data": {"output": {"text": "partial"}, "error": "oops"}},
            OSError("offline"),
        ]
    )
    monkeypatch.setattr(
        python,
        "get_booter",
        AsyncMock(return_value=SimpleNamespace(python=SimpleNamespace(exec=execute))),
    )
    tool = python.PythonTool()
    entry = RunCodeTool({"ipython": tool})
    entry.request = SimpleNamespace(denied_tools=[])
    entry.runtime = PtcRuntime()
    try:
        result = await entry.call(
            context,
            description="Output",
            code='return await tools.ipython({code:"show()",timeout:20})',
        )
        value = json.loads(result)
        assert len(value.pop("images")) == 1
        assert value == {"text": "ok", "success": True, "error": ""}
        execute.assert_awaited_once_with("show()", timeout=10, silent=False)
        event.send.assert_not_awaited()
        ordinary = await tool.call(context, "show()")
        assert ordinary.content[0].data == "YQ==" and ordinary.content[1].text == "ok"
        event.send.assert_awaited_once()
        result = await entry.call(
            context,
            description="Failure",
            code='return await tools.ipython({code:"bad()"})',
        )
        assert json.loads(result) == {
            "text": "partial",
            "success": False,
            "error": "oops",
        }
        attempt = 'try {await tools.ipython({code:"print(1)"})} catch(e){return e.code}'
        assert (
            await entry.call(context, description="Offline", code=attempt)
            == "TOOL_ERROR"
        )
        event.role = "member"
        context.context.context.get_config = lambda umo: {
            "provider_settings": {
                "computer_use_runtime": "sandbox",
                "computer_use_require_admin": True,
            }
        }
        result = await entry.call(context, description="Denied", code=attempt)
        assert "Permission denied #1 " in result.content[0].text
        assert result.content[0].text.endswith("\nPERMISSION_DENIED")
        assert execute.await_count == 4
    finally:
        await entry.runtime.close()
