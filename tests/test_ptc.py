"""End-to-end program calls through the same Agent as ordinary file reads."""

import psutil
import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools.fs import FileReadTool
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401
from tests.test_plugin_tool_discovery import RecordingProvider


@pytest.mark.asyncio
async def test_program_reads(workspace):  # noqa: F811
    guidance = "Rule " * 500
    for folder in ("src", "lib"):
        (workspace / folder).mkdir()
        (workspace / folder / "AGENTS.md").write_text(
            guidance + "Rules for " + folder, encoding="utf-8"
        )
        (workspace / folder / "数据").write_text(
            "Error: legit\nsecret", encoding="utf-8"
        )
    code = """
    const result = await tools.read_file({path:"src/数据"});
    await tools.read_file({path:"lib/数据"});
    console.log(result.content.split("\\n")[0]);
    return [typeof process, typeof require, typeof fetch, typeof Deno, typeof tools.shell];
    """
    calls = [
        {"code": code, "description": "汇总"},
        {
            "code": "try { await tools.read_file({path:'missing'}) } catch(e){ return e.code }",
            "description": "检查",
        },
        {"code": "await tools.read_file({path:'missing'})", "description": "检查"},
        {"code": "return 'BAD'", "description": " "},
        {"code": "return 'BAD'"},
        {"description": "检查"},
        {"code": "return '下一次'", "description": "检查"},
    ]
    (workspace.parent / "outside").write_text("hidden outside", encoding="utf-8")
    config = {"computer_use_runtime": "local", "computer_use_require_admin": True}
    restricted_read = {
        "code": "return await tools.read_file({path:'../outside'})",
        "description": "检查",
    }

    children = psutil.Process()
    initial = set(children.children())
    observed = []

    async def restrict_role():
        observed.append(set(children.children()) - initial)
        context.context.event.role = "member"
        return "run_code", restricted_read

    async def deny_tool():
        observed.append(set(children.children()) - initial)
        context.context.extra["denied_tools"] = ["astrbot_file_read_tool"]
        return "run_code", {
            "code": "return await tools.read_file({path:'src/数据'})",
            "description": "检查",
        }

    calls.extend(
        [
            restricted_read,
            {
                "code": "return await tools.read_file({path:'src/数据',tool:'other'})",
                "description": "检查",
            },
            {
                "code": "return await tools.read_file({path:'src/数据', offset:1, limit:1})",
                "description": "检查",
            },
            {
                "code": "return await tools.read_file({path:'src/数据', offset:30})",
                "description": "检查",
            },
        ]
    )
    provider = RecordingProvider(
        [*(("run_code", args) for args in calls), restrict_role, deny_tool, None]
    )
    context = _context()
    context.context.context.get_config = lambda umo: {"provider_settings": config}
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    runner = ToolLoopAgentRunner()
    runner.TOOL_RESULT_MAX_ESTIMATED_TOKENS = 300
    runner.TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS = 100
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="Check files.",
            func_tool=ToolSet([RunCodeTool({"read_file": FileReadTool()})]),
        ),
        run_context=context,
        tool_executor=FunctionToolExecutor(),
        agent_hooks=BaseAgentRunHooks(),
        streaming=False,
        read_tool=FileReadTool(),
        tool_result_overflow_dir=str(workspace / "overflow"),
    )
    async for _ in runner.step_until_done(17):
        pass
    assert observed[0] & observed[1]
    assert not (observed[0] & observed[1] & set(children.children()))
    assert "tools.read_file" in str(provider.requests[0][0])
    results = [messages[-1]["content"] for _, messages in provider.requests[1:]]
    assert "Error: legit" in results[0]
    assert "secret" not in results[0]
    assert results[0].count("undefined") == 5
    for folder in ("src", "lib"):
        assert guidance + "Rules for " + folder in results[0]
        assert folder + "/AGENTS.md" in results[0].replace("\\", "/")
    assert results[1] == "FILE_NOT_FOUND"
    assert "failed" in results[2] and "FILE_NOT_FOUND" in results[2]
    assert all(result != "BAD" for result in results[3:6])
    assert "下一次" in results[6]
    assert "hidden outside" in results[7]
    assert "INVALID_ARGUMENT" in results[8]
    assert "secret" in results[9] and "legit" not in results[9]
    assert results[10] == '{"content":""}'
    assert "PERMISSION_DENIED" in results[11] and "hidden outside" not in results[11]
    assert "PERMISSION_DENIED" in results[12] and "secret" not in results[12]
