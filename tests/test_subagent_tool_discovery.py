"""Observe tool discovery through a real subagent delegation."""

import json
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.agent import Agent
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.star.context import Context
from astrbot.core.subagent_manager import SubAgentManager
from tests.test_plugin_tool_discovery import RecordingProvider
from tests.test_plugin_tool_discovery import add_mcp_source as add_mcp_source
from tests.test_plugin_tool_discovery import calendar_tools as calendar_tools


@pytest.fixture
def delegation(calendar_tools, monkeypatch):
    """Wire a registered handoff to the production child runner and a test provider."""
    monkeypatch.setattr(SubAgentManager, "_sessions", {})
    monkeypatch.setattr(SubAgentManager, "_history_enabled", False)
    calendar = calendar_tools
    event = MagicMock(spec=AstrMessageEvent)
    event.unified_msg_origin = calendar.run_context.context.event.unified_msg_origin
    event.get_platform_name.return_value = "test"
    event.get_sender_name.return_value = "Tester"
    event.get_sender_id.return_value = "member"
    event.get_extra.return_value = None
    event.is_admin.return_value = False
    event.plugins_name = None
    event.trace = None
    event.message_obj = SimpleNamespace(message=[])
    SubAgentManager.set_shared_context_enabled(event.unified_msg_origin, False)
    context = Context.__new__(Context)
    context.get_config = lambda **_kwargs: calendar.profile
    context.get_llm_tool_manager = lambda: calendar.manager
    context.tool_loop_agent = MethodType(Context.tool_loop_agent, context)
    calendar.event = event
    calendar.context = context
    handoff = HandoffTool(Agent(name="researcher", tools=["calendar_availability"]))
    calendar.profile["subagent_policy"] = {
        "main_enable": True,
        "context_inherit_mode": "fork",
        "dynamic_agents": {"enabled": True},
    }
    return calendar, handoff


@pytest.mark.asyncio
async def test_fork_reuses_discovery_and_keeps_the_provider_prefix(delegation):
    """The delegate can execute a tool found by the parent without a search.

    Args:
        delegation: Configured real handoff with a recording provider boundary.
    """
    calendar, handoff = delegation

    async def call_discovered_tool():
        return extra_tool_call(provider, 1, day=17)

    provider = RecordingProvider(
        [
            ("search_extra_tools", {"query": "availability"}),
            (handoff.name, {"input": "Check day 17"}),
            call_discovered_tool,
            None,
            None,
        ]
    )
    await delegate(calendar, handoff, provider)

    parent_tools, parent_messages = provider.requests[1]
    child_tools, child_messages = provider.requests[2]
    assert "[SUBAGENT MODE: FORK]" in json.dumps(child_messages[-1]["content"])
    assert calendar.calls == [17]
    assert child_tools == parent_tools
    assert child_messages[:-1] == parent_messages
    assert "Free on day 17." in provider.requests[3][1][-1]["content"]


@pytest.mark.asyncio
async def test_independent_delegate_searches_its_own_sources(delegation, monkeypatch):
    """An independent delegate must discover the tool before it can call it.

    Args:
        delegation: Configured real handoff with a recording provider boundary.
        monkeypatch: Enables history for successive tasks in the child session.
    """
    calendar, handoff = delegation
    calendar.profile["subagent_policy"]["context_inherit_mode"] = "normal"
    monkeypatch.setattr(SubAgentManager, "_history_enabled", True)

    async def call_parent_tool():
        return extra_tool_call(provider, 1, day=17)

    async def call_child_tool():
        return extra_tool_call(provider, 4, day=18)

    async def reuse_child_tool():
        return extra_tool_call(provider, 4, day=19)

    provider = RecordingProvider(
        [
            ("search_extra_tools", {"query": "availability"}),
            (handoff.name, {"input": "Check available days."}),
            call_parent_tool,
            ("search_extra_tools", {"query": "availability"}),
            call_child_tool,
            None,
            (handoff.name, {"input": "Check the next day."}),
            reuse_child_tool,
            None,
            None,
        ]
    )
    await delegate(calendar, handoff, provider)

    child_tools, child_messages = provider.requests[2]
    assert {tool["function"]["name"] for tool in child_tools} == {
        "search_extra_tools",
        "call_extra_tool",
    }
    assert (
        "Look up free time and calendar availability." in child_messages[0]["content"]
    )
    assert "Check my calendar." not in json.dumps(child_messages)
    assert "has not been discovered" in provider.requests[3][1][-1]["content"]
    assert calendar.calls == [18, 19]
    assert "Free on day 18." in provider.requests[5][1][-1]["content"]
    assert "Free on day 19." in provider.requests[8][1][-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("revoke_before_child_starts", [True, False])
async def test_fork_checks_live_mcp_permissions_at_each_discovery_step(
    delegation, add_mcp_source, revoke_before_child_starts
):
    """A revoked MCP tool cannot be found, retrieved or called by the delegate.

    Args:
        delegation: Configured real handoff with a recording provider boundary.
        add_mcp_source: MCP registration with an observable transport.
        revoke_before_child_starts: Revoke access before or during delegation.
    """
    calendar, handoff = delegation
    rooms_call = add_mcp_source("rooms", [("rooms.lookup", "Check room booking.")])
    dynamic = calendar.profile["subagent_policy"]["dynamic_agents"]

    async def start_child():
        if revoke_before_child_starts:
            dynamic["mcp_blacklist"] = ["runtime:rooms"]
        return handoff.name, {"input": "Check room booking."}

    async def retrieve_definition():
        return "search_extra_tools", {"tool_id": found_tool_id(provider, 1)}

    async def revoke_and_retrieve():
        dynamic["mcp_blacklist"] = ["runtime:rooms"]
        return await retrieve_definition()

    async def call_revoked_tool():
        return extra_tool_call(provider, 1, day=17)

    provider = RecordingProvider(
        [
            ("search_extra_tools", {"query": "booking"}),
            start_child,
            retrieve_definition,
            revoke_and_retrieve,
            ("search_extra_tools", {"query": "booking"}),
            call_revoked_tool,
            None,
            None,
        ]
    )
    await delegate(calendar, handoff, provider)

    assert "MCP rooms" in provider.requests[1][1][0]["content"]
    initial_child_messages = provider.requests[2][1]
    assert "[SUBAGENT MODE: FORK]" in json.dumps(initial_child_messages[-1]["content"])
    assert (
        "MCP rooms" in initial_child_messages[0]["content"]
    ) != revoke_before_child_starts
    first_lookup = provider.requests[3][1][-1]["content"]
    if revoke_before_child_starts:
        assert "No available discovered tool" in first_lookup
    else:
        assert json.loads(first_lookup)["tools"][0]["tool_id"] == found_tool_id(
            provider, 1
        )
    assert "No available discovered tool" in provider.requests[4][1][-1]["content"]
    assert "No matching extra tools" in provider.requests[5][1][-1]["content"]
    assert "Permission denied" in provider.requests[6][1][-1]["content"]
    rooms_call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("inheritance", ["fork", "normal"])
async def test_delegate_can_discover_the_allowed_mcp_source_with_a_shared_tool_name(
    delegation, add_mcp_source, inheritance
):
    """A deny on one source leaves the other registration independently searchable.

    Args:
        delegation: Configured real handoff with a recording provider boundary.
        add_mcp_source: MCP registrations with observable transports.
        inheritance: Context mode the real delegation uses.
    """
    calendar, handoff = delegation
    handoff.agent.tools = None
    allowed_call = add_mcp_source("allowed", [("rooms.lookup", "Check room booking.")])
    blocked_call = add_mcp_source("blocked", [("rooms.lookup", "Check room booking.")])
    policy = calendar.profile["subagent_policy"]
    policy["context_inherit_mode"] = inheritance
    policy["dynamic_agents"]["mcp_blacklist"] = ["runtime:blocked"]

    async def call_child_search_result():
        return extra_tool_call(provider, 3, day=17)

    provider = RecordingProvider(
        [
            ("search_extra_tools", {"query": "booking"}),
            (handoff.name, {"input": "Check room booking."}),
            ("search_extra_tools", {"query": "booking"}),
            call_child_search_result,
            None,
            None,
        ]
    )
    await delegate(calendar, handoff, provider)

    parent_hits = json.loads(provider.requests[1][1][-1]["content"])["tools"]
    child_hits = json.loads(provider.requests[3][1][-1]["content"])["tools"]
    assert len(parent_hits) == 2
    assert len(child_hits) == 1
    assert child_hits[0] in parent_hits
    assert "allowed confirmed." in provider.requests[4][1][-1]["content"]
    allowed_call.assert_awaited_once()
    blocked_call.assert_not_awaited()


def found_tool_id(provider, request_index):
    """Read the opaque tool identifier advertised by the recorded search."""
    result = provider.requests[request_index][1][-1]["content"]
    return json.loads(result)["tools"][0]["tool_id"]


def extra_tool_call(provider, request_index, *, day):
    """Call the opaque identifier advertised in a recorded search result."""
    return "call_extra_tool", {
        "tool_id": found_tool_id(provider, request_index),
        "arguments": {"day": day},
    }


async def delegate(calendar, handoff, provider):
    """Run the parent's search and handoff through the production tool loop."""
    provider.provider_config["id"] = "recording"
    event = calendar.event
    context = calendar.context
    context.provider_manager = SimpleNamespace(
        get_provider_by_id=AsyncMock(return_value=provider),
        inst_map={"recording": provider},
    )
    agent = AstrAgentContext(context=context, event=event, extra={})
    tools = calendar.manager.get_full_tool_set(for_discovery=True)
    tools.add_tool(handoff)
    await context.tool_loop_agent(
        event=event,
        chat_provider_id="recording",
        prompt="Check my calendar.",
        system_prompt="Help with calendar requests.",
        tools=tools,
        agent_context=agent,
        on_runner_ready=lambda runner: agent.extra.update(main_agent_runner=runner),
        tool_schema_mode="tool_discovery",
    )
