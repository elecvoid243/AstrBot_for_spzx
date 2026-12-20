"""PTC handoff integration with a scripted provider and real V8 workers."""

from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.star.context import Context
from astrbot.core.subagent_manager import (
    SubAgentConfig,
    SubAgentManager,
    SubAgentSession,
)
from astrbot.core.tools.computer_tools import FileReadTool, LocalExecuteShellTool
from astrbot.core.workspace import RunWorkspace
from tests.test_plugin_tool_discovery import RecordingProvider
from tests.test_subagent_fork_mode import (
    UMO,
    _FakeMainRunner,
    make_handoff_tool,
    make_main_messages,
    make_run_context,
    mock_ctx,  # noqa: F401
    mock_event,  # noqa: F401
    mock_provider,  # noqa: F401
    restore_manager_state,  # noqa: F401
    run_handoff,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "fork"])
@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize("schema", ["full", "tool_discovery"])
async def test_ptc_handoff(
    mode,
    allowed,
    schema,
    mock_ctx,  # noqa: F811
    mock_event,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    child = tmp_path / "child"
    child.mkdir()
    (tmp_path / "file").write_text("parent directory", encoding="utf-8")
    (child / "file").write_text("child directory", encoding="utf-8")
    mock_event.role = "admin"
    profile = {
        "provider_settings": {
            "computer_use_runtime": "local",
            "file_access_default_mode": "full",
        },
        "agent_runner": {"config": {"misc": {"ptc_enabled": True}}},
        "subagent_policy": {"dynamic_agents": {"tools_blacklist": []}},
    }
    mock_ctx.get_config.return_value = profile
    mock_ctx.astrbot_config_mgr = None
    mock_ctx.get_llm_tool_manager.return_value = FunctionToolManager()
    handoff = make_handoff_tool()
    session = SubAgentSession(UMO)
    session.protected_agents.add(handoff.agent.name)
    session.subagents[handoff.agent.name] = SubAgentConfig(
        handoff.agent.name, workdir=str(child)
    )
    SubAgentManager._sessions[UMO] = session
    other = FunctionTool(
        name="echo", description="echo", parameters={"type": "object", "properties": {}}
    )
    read = FileReadTool()
    shell = LocalExecuteShellTool()
    monkeypatch.setattr(shell, "call", AsyncMock())
    handoff.agent.tools = [other, read.name]
    if not allowed:
        profile["subagent_policy"]["dynamic_agents"]["tools_blacklist"] = [read.name]
    entry = RunCodeTool({"read_file": read, "shell": shell})
    tools = ToolSet([other, entry])
    main = _FakeMainRunner(tools, schema)
    main.tool_discovery_raw_tool_set = tools
    main.tool_discovery_summary = ""
    context = make_run_context(
        mock_ctx, mock_event, make_main_messages(), {"main_agent_runner": main}
    )
    context.context.run_workspace = RunWorkspace(tmp_path, tmp_path)
    parent = PtcRuntime()
    captured = []

    async def run_agent(**kwargs):
        capture = kwargs["on_runner_ready"]

        def ready(runner):
            captured.append(runner)
            capture(runner)

        kwargs["on_runner_ready"] = ready
        return await Context.tool_loop_agent(mock_ctx, **kwargs)

    mock_ctx.tool_loop_agent.side_effect = run_agent

    async def revoke():
        assert captured[0]._ptc_runtime.process.pid != parent.process.pid
        profile["subagent_policy"]["dynamic_agents"]["tools_blacklist"] = [read.name]
        return "run_code", {
            "description": "Check revocation",
            "code": """
        try { await tools.read_file({path:"file"}) } catch(e) { return [state.owner,e.code] }
        """,
        }

    code = """
    const before = state.owner ?? "empty"
    state.owner = "child"
    let denial = typeof tools.shell
    if (tools.shell) {
        try { await tools.shell({command:"echo blocked",full_access:true,justification:"test"}) } catch(e) { denial = e.code }
    }
    return [before, denial, (await tools.read_file({path:"file"})).content]
    """
    provider = RecordingProvider(
        [
            ("run_code", {"description": "Test", "code": code}),
            *([revoke] if allowed else []),
            None,
        ]
    )
    provider.provider_config.update(id="provider-1", max_context_tokens=0)
    mock_ctx.provider_manager.get_provider_by_id.return_value = provider
    try:
        await parent.execute("state.owner='parent'", [], None, 30000)
        await run_handoff(handoff, context, context_mode=mode)
        schema, messages = provider.requests[0]
        definitions = {
            record["function"]["name"]: record["function"] for record in schema
        }
        assert tools.get_tool("run_code") is entry and "shell" in entry.tools
        assert read.name not in definitions
        assert ("run_code" in definitions) == allowed
        output = provider.requests[1][1][-1]["content"]
        if not allowed:
            assert "not found" in output
            return
        description = definitions["run_code"]["description"]
        assert "tools.read_file(" in description
        if mode == "fork":
            assert description == entry.description
            assert messages[0]["content"] == "MAIN SYSTEM PROMPT"
            assert "Denied PTC tools for this subagent: tools.shell" in str(
                messages[-1]
            )
            assert "PERMISSION_DENIED" in output
            assert f"{shell.name}: Tool is outside this Agent" in output
        else:
            assert "tools.shell(" not in description
            assert "undefined" in output
        assert "empty" in output and "child directory" in output
        assert "child" in provider.requests[2][1][-1]["content"]
        assert "PERMISSION_DENIED" in provider.requests[2][1][-1]["content"]
        shell.call.assert_not_awaited()
        assert captured[0]._ptc_runtime.process is None
        assert captured[0]._ptc_runtime._state == "{}"
        assert await parent.execute("return state.owner", [], None, 30000) == "parent"
    finally:
        await parent.close()
