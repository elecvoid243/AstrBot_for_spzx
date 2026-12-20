"""PTC projection in real main Agent requests."""

import copy
from unittest.mock import AsyncMock, patch

import pytest

from astrbot.core import astr_main_agent as main
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.ptc.tool import project_ptc_tools
from astrbot.core.tools.computer_tools import FileReadTool, LocalExecuteShellTool
from tests.test_apply_patch_tool import _context
from tests.test_apply_patch_tool import workspace as workspace
from tests.test_plugin_tool_discovery import (  # noqa: F401
    RecordingProvider,
    add_mcp_source,
    calendar_tools,
)
from tests.unit.test_build_main_agent_workspace_injection import (
    _make_fake_context,
    _make_fake_event,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("schema", ["full", "tool_discovery"])
@pytest.mark.parametrize(
    "runtime,mode,enabled",
    [
        ("local", "patch", True),
        ("local", "legacy", True),
        ("sandbox", "patch", True),
        ("sandbox", "legacy", True),
        ("none", "patch", True),
        ("local", "patch", False),
    ],
)
async def test_main_projection(
    schema,
    runtime,
    mode,
    enabled,
    calendar_tools,  # noqa: F811
    add_mcp_source,  # noqa: F811
    monkeypatch,
    tmp_path,
):
    context = _make_fake_context()
    context._cfg = copy.deepcopy(context._cfg)
    context._cfg.update(calendar_tools.profile)
    context._tool_mgr = calendar_tools.manager
    add_mcp_source("rooms", [("rooms.lookup", "Look up rooms.")])
    if schema == "tool_discovery" and enabled and runtime != "none":
        add_mcp_source("other", [(FileReadTool.name, "Unrelated lookup.")])
    settings = context._cfg["provider_settings"]
    settings.update(computer_use_runtime=runtime, file_tool_mode=mode)
    context._cfg["agent_runner"]["config"]["misc"].update(
        ptc_enabled=enabled, tool_schema_mode=schema
    )
    event = _make_fake_event()
    event.role = "admin"
    provider = RecordingProvider(
        [
            ("astrbot_file_read_tool", {"path": "missing"})
            if enabled and runtime != "none"
            else ("run_code", {"description": "Check", "code": "return 'unreachable'"}),
            None,
        ]
    )
    provider.provider_config.update(id="fake", max_context_tokens=64000)
    monkeypatch.setattr(main, "llm_tools", calendar_tools.manager)
    monkeypatch.setattr(main, "_select_provider", AsyncMock(return_value=provider))
    monkeypatch.setattr(main, "retrieve_knowledge_base", AsyncMock(return_value=None))
    with patch.object(main, "SkillManager") as skills:
        skills.return_value.list_skills.return_value = []
        skills.return_value.list_workspace_skills.return_value = []
        result = await main.build_main_agent(
            apply_reset=False,
            event=event,
            plugin_context=context,
            config=main.MainAgentBuildConfig(
                tool_call_timeout=120,
                tool_schema_mode=schema,
                computer_use_runtime=runtime,
                provider_settings=settings,
                streaming_response=False,
                sandbox_cfg={"booter": "cua"},
            ),
        )
    # The pipeline runs request hooks between assembly and reset.
    if enabled and schema == "tool_discovery":
        result.provider_request.denied_tools.add("astrbot_execute_python")
    await result.reset_coro
    runner = result.agent_runner
    async for _ in runner.step_until_done(3):
        pass
    tools, messages = provider.requests[0]
    by_name = {item["function"]["name"]: item["function"] for item in tools}
    assert "todo_manage" in by_name
    assert ("search_extra_tools" in by_name) == (schema == "tool_discovery")
    assert ("calendar_availability" in by_name) == (schema == "full")
    assert ("rooms_lookup" in by_name) == (schema == "full")
    if schema == "tool_discovery" and enabled and runtime != "none":
        assert (
            "mcp:runtime:other:astrbot_file_read_tool"
            in runner._plugin_tool_search.candidates
        )
    assert "not found" in provider.requests[1][1][-1]["content"]
    if not enabled or runtime == "none":
        assert "run_code" not in by_name
        assert ("astrbot_file_read_tool" in by_name) == (runtime == "local")
        return
    assert "astrbot_file_read_tool" not in by_name
    assert "astrbot_file_" not in str(messages)
    assert "astrbot_execute_" not in str(messages)
    if runtime == "local":
        assert runner.tool_result_overflow_dir
        runner.tool_result_overflow_dir = str(tmp_path)
        runner.TOOL_RESULT_MAX_ESTIMATED_TOKENS = 10
        notice = await runner._materialize_large_tool_result(
            tool_call_id="large", content="overflow " * 100
        )
        assert "tools.read_file" in notice and "run_code" in notice
    else:
        assert runner.tool_result_overflow_dir is None
    desc = by_name["run_code"]["description"]
    aliases = {"shell", "read_file", "grep"}
    aliases.update(
        {"shell_session", "remove_file"}
        if runtime == "local"
        else {"ipython", "upload_file", "download_file"}
    )
    if runtime == "local" and schema == "full":
        aliases.add("python")
    aliases.update({"apply_patch"} if mode == "patch" else {"write_file", "edit_file"})
    original_names = {
        "shell": "astrbot_execute_shell",
        "shell_session": "astrbot_shell_session",
        "python": "astrbot_execute_python",
        "ipython": "astrbot_execute_ipython",
        "read_file": "astrbot_file_read_tool",
        "write_file": "astrbot_file_write_tool",
        "edit_file": "astrbot_file_edit_tool",
        "apply_patch": "astrbot_apply_patch",
        "remove_file": "astrbot_file_remove",
        "grep": "astrbot_grep_tool",
        "upload_file": "astrbot_upload_file",
        "download_file": "astrbot_download_file",
    }
    projected = result.provider_request.func_tool.get_tool("run_code").tools
    assert {k: v.name for k, v in projected.items()} == {
        k: original_names[k] for k in aliases
    }
    assert "Promise<never>" not in desc
    assert "128 calls" in desc and "4 parallel" in desc
    for alias in aliases:
        assert f"tools.{alias}(args:" in desc
        if alias in {"shell", "python", "ipython"}:
            signature = desc.split(f"tools.{alias}(args:", 1)[1].splitlines()[0]
            for field in (
                "writable_roots?: string[]",
                "full_access?: boolean",
                "justification?: string",
            ):
                assert (field in signature) == (runtime == "local")
    assert '"-C"?: number' in desc
    assert ("background?:" in desc) == (runtime == "sandbox")
    assert ("yield_time_ms?:" in desc) == (runtime == "local")
    assert "calendar_availability" not in desc


@pytest.mark.asyncio
async def test_projection_rechecks_identity_and_authority():
    context = _context()
    context.context.event.role = "member"
    context.context.context.get_config = lambda umo: {
        "provider_settings": {"computer_use_runtime": "local"}
    }
    plugin = FunctionTool(name=FileReadTool.name, parameters={}, description="plugin")
    impostor = ToolSet([plugin])
    assert await project_ptc_tools(impostor, context, set()) is None
    assert impostor.tools == [plugin]
    tools = ToolSet([plugin, FileReadTool(), LocalExecuteShellTool()])
    assert await project_ptc_tools(tools, context, {FileReadTool.name}) is None
    assert tools.tools == [plugin]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "schema,mode", [("full", "patch"), ("tool_discovery", "legacy")]
)
async def test_main_agent_batch_search_and_edit(
    workspace,
    calendar_tools,  # noqa: F811
    monkeypatch,
    schema,
    mode,
):
    context = _make_fake_context()
    context._cfg = copy.deepcopy(context._cfg)
    context._cfg.update(calendar_tools.profile)
    context._tool_mgr = calendar_tools.manager
    settings = context._cfg["provider_settings"]
    settings.update(
        computer_use_runtime="local",
        file_tool_mode=mode,
        file_access_default_mode="workspace",
    )
    context._cfg["agent_runner"]["config"]["misc"].update(
        ptc_enabled=True, tool_schema_mode=schema
    )
    event = _make_fake_event("qq:friend:user-1")
    event.role = "admin"
    event.get_sender_id = lambda: "user-1"
    for batch in range(5):
        (workspace / f"{batch}.txt").write_text(
            "".join(f"row-{batch * 100 + i}\n" for i in range(100)), encoding="utf-8"
        )
    report = workspace / "report.txt"
    report.write_text("pending\n", encoding="utf-8")
    search = r"""
    const files = [0,1,2,3,4].map(i => i + ".txt");
    const groups = await Promise.all(files.map(async path => {
        const hits = await tools.grep({path, pattern:"^row-"});
        if (hits.truncated) throw Error("incomplete batch");
        const lines = (await tools.read_file({path})).content.trim().split(/\r?\n/);
        return hits.matches.map(hit => lines[hit.line - 1]);
    }));
    state.rows = groups.flat();
    console.log(state.rows.length);
    return [state.rows[0],state.rows[249],state.rows[499]];
    """
    edit = (
        r'await tools.apply_patch({patch:"*** Update File: report.txt\n-pending\n+" + total});'
        if mode == "patch"
        else 'await tools.edit_file({path:"report.txt",old:"pending",new:total});'
    )
    verify = (
        """
    const total = String(state.rows.reduce((sum,row) => sum + Number(row.slice(4)),0));
    """
        + edit
        + """
    return (await tools.read_file({path:"report.txt"})).content.trim() === total;
    """
    )
    provider = RecordingProvider(
        [
            ("run_code", {"description": "Find and sample records", "code": search}),
            (
                "run_code",
                {
                    "description": "Sum all records and verify the report",
                    "code": verify,
                },
            ),
            None,
        ]
    )
    provider.provider_config.update(id="fake", max_context_tokens=64000)
    monkeypatch.setattr(main, "llm_tools", calendar_tools.manager)
    monkeypatch.setattr(main, "_select_provider", AsyncMock(return_value=provider))
    monkeypatch.setattr(main, "retrieve_knowledge_base", AsyncMock(return_value=None))
    with patch.object(main, "SkillManager") as skills:
        skills.return_value.list_skills.return_value = []
        skills.return_value.list_workspace_skills.return_value = []
        result = await main.build_main_agent(
            apply_reset=False,
            event=event,
            plugin_context=context,
            config=main.MainAgentBuildConfig(
                tool_call_timeout=120,
                tool_schema_mode=schema,
                computer_use_runtime="local",
                provider_settings=settings,
                streaming_response=False,
            ),
        )
    await result.reset_coro
    async for _ in result.agent_runner.step_until_done(4):
        pass
    assert [messages[-1]["content"] for _, messages in provider.requests[1:]] == [
        '500\n["row-0","row-249","row-499"]',
        "true",
    ]
    assert "row-123" not in str(provider.requests)
    assert report.read_text(encoding="utf-8") == "124750\n"
