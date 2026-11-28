import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import mcp
import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.mcp_client import MCPClient, MCPTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.provider.provider import Provider
from astrbot.core.star import context as star_context
from astrbot.core.star.star import StarMetadata, star_map

CALENDAR_TOOL_ID = "plugin:data.plugins.discovery_calendar.main:calendar_availability"


class RecordingProvider(Provider):
    def __init__(self, responses):
        super().__init__({"modalities": ["text", "tool_use"]}, {})
        self.responses = iter(responses)
        self.requests = []

    def get_current_key(self):
        return "test"

    def set_key(self, key):
        pass

    async def get_models(self):
        return ["scripted"]

    async def text_chat(self, **kwargs):
        tools = kwargs["func_tool"]
        messages = copy.deepcopy(kwargs["contexts"])
        self.requests.append((copy.deepcopy(tools.openai_schema()), messages))
        response = next(self.responses)
        if callable(response):
            response = await response()
        if response is None:
            return LLMResponse(role="assistant", completion_text="Done.")
        name, args = response
        return LLMResponse(
            role="assistant",
            tools_call_name=[name],
            tools_call_args=[args],
            tools_call_ids=[f"call_{len(self.requests)}"],
        )


@pytest.fixture
def calendar_tools(monkeypatch):
    module = "data.plugins.discovery_calendar.main"
    reserved_module = "astrbot.builtin_stars.discovery_builtin.main"
    monkeypatch.setitem(
        star_map,
        module,
        StarMetadata(
            name="calendar",
            short_desc="Look up free time and calendar availability.",
            desc="Long fallback description.",
            module_path=module,
        ),
    )
    monkeypatch.setitem(
        star_map,
        reserved_module,
        StarMetadata(name="test_builtin", module_path=reserved_module, reserved=True),
    )
    monkeypatch.setattr(
        star_context, "star_registry", [star_map[module], star_map[reserved_module]]
    )
    schema = {
        "type": "object",
        "properties": {"day": {"type": "integer", "minimum": 1, "maximum": 31}},
        "required": ["day"],
        "additionalProperties": False,
    }
    calls = []

    async def availability(event, day):
        calls.append(day)
        return f"Free on day {day}."

    manager = FunctionToolManager()
    manager.func_list.extend(
        [
            FunctionTool(
                name="calendar_availability",
                description="Find availability for a single day.",
                parameters=schema,
                handler=availability,
                handler_module_path=module,
            ),
            FunctionTool(
                name="reserved_tool",
                description="Reserved plugin tool.",
                parameters=schema,
                handler_module_path=reserved_module,
            ),
        ]
    )
    event = SimpleNamespace(
        unified_msg_origin="test:FriendMessage:discovery-calendar",
        get_extra=lambda _key: None,
        is_admin=lambda: False,
        get_sender_id=lambda: "member",
        plugins_name=None,
    )
    profile = {"plugin_set": ["*"]}
    context = SimpleNamespace(
        get_config=lambda **_kwargs: profile,
        get_llm_tool_manager=lambda: manager,
    )
    return SimpleNamespace(
        calls=calls,
        schema=schema,
        profile=profile,
        manager=manager,
        run_context=ContextWrapper(
            context=SimpleNamespace(event=event, context=context, extra={})
        ),
    )


async def run_calendar_turn(
    calendar, provider, mode="tool_discovery", *, explicit_tools=False, **runner_options
):
    tools = (
        ToolSet([calendar.manager.get_func("calendar_availability")])
        if explicit_tools
        else calendar.manager.get_full_tool_set(for_discovery=mode == "tool_discovery")
    )
    tools.add_tool(
        FunctionTool(
            name="core_tool",
            description="Core tool.",
            parameters=calendar.schema,
        )
    )
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=ProviderRequest(prompt="Check my calendar", func_tool=tools),
        run_context=calendar.run_context,
        tool_executor=FunctionToolExecutor(),
        agent_hooks=BaseAgentRunHooks(),
        tool_schema_mode=mode,
        **runner_options,
    )
    async for _ in runner.step_until_done(10):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("registration", ["current", "legacy", "legacy_submodule"])
async def test_provider_discovers_and_executes_a_plugin_tool(
    calendar_tools, registration
):
    if registration != "current":
        tool = calendar_tools.manager.get_func("calendar_availability")
        module = tool.handler_module_path
        if registration == "legacy_submodule":
            module = module.removesuffix(".main") + ".tools"
        tool.handler.__module__ = module
        tool.handler_module_path = None
    provider = RecordingProvider(
        [
            ("search_extra_tools", {"query": "空闲时间 availability"}),
            (
                "call_extra_tool",
                {"tool_id": CALENDAR_TOOL_ID, "arguments": {"day": 18}},
            ),
            None,
        ]
    )

    await run_calendar_turn(calendar_tools, provider)

    first_tools, first_messages = provider.requests[0]
    by_name = {item["function"]["name"]: item["function"] for item in first_tools}
    assert set(by_name) == {
        "call_extra_tool",
        "core_tool",
        "reserved_tool",
        "search_extra_tools",
    }
    for name in ("core_tool", "reserved_tool"):
        assert by_name[name]["parameters"] == calendar_tools.schema
    assert by_name["search_extra_tools"]["parameters"]["oneOf"] == [
        {"required": ["query"]},
        {"required": ["tool_id"]},
    ]
    assert by_name["call_extra_tool"]["parameters"]["required"] == [
        "tool_id",
        "arguments",
    ]
    first_context = json.dumps(first_messages)
    assert "Look up free time and calendar availability." in first_context
    assert "Long fallback description." not in first_context
    assert "calendar_availability" not in first_context

    search_tools, search_messages = provider.requests[1]
    assert search_tools == first_tools
    search_result = next(
        message for message in search_messages if message["role"] == "tool"
    )
    assert json.loads(search_result["content"]) == {
        "tools": [
            {
                "tool_id": CALENDAR_TOOL_ID,
                "name": "calendar_availability",
                "description": "Find availability for a single day.",
                "parameters": calendar_tools.schema,
            }
        ]
    }
    assert "Free on day 18." in json.dumps(provider.requests[2][1])
    assert calendar_tools.calls == [18]


@pytest.fixture
def add_mcp_source(calendar_tools, monkeypatch):
    def register(server, tools, *, description="", schema=None):
        client = MCPClient()
        client.description = description
        mcp_call = AsyncMock(
            return_value=mcp.types.CallToolResult(
                content=[
                    mcp.types.TextContent(type="text", text=f"{server} confirmed.")
                ]
            )
        )
        monkeypatch.setattr(client, "call_tool_with_reconnect", mcp_call)
        calendar_tools.manager.func_list.extend(
            MCPTool(
                mcp.Tool(
                    name=name,
                    description=text,
                    inputSchema=schema or calendar_tools.schema,
                ),
                client,
                server,
            )
            for name, text in tools
        )
        return mcp_call

    return register


@pytest.mark.asyncio
async def test_provider_discovers_and_executes_an_mcp_tool(
    calendar_tools, add_mcp_source
):
    rooms_call = add_mcp_source(
        "rooms",
        [("rooms.lookup", "Check shared meeting room availability.")],
        description="Look up availability for shared meeting rooms.",
    )
    offices_call = add_mcp_source(
        "offices", [("rooms.lookup", "Check private office availability.")]
    )

    async def call_room_tool():
        result = provider.requests[-1][1][-1]["content"]
        rooms = [
            tool
            for tool in json.loads(result)["tools"]
            if tool["name"] == "rooms_lookup"
        ]
        assert len(rooms) == len({tool["tool_id"] for tool in rooms}) == 2
        room = next(tool for tool in rooms if "shared" in tool["description"])
        assert room["parameters"] == calendar_tools.schema
        return "call_extra_tool", {"tool_id": room["tool_id"], "arguments": {"day": 18}}

    provider = RecordingProvider(
        [
            ("search_extra_tools", {"query": "空闲时间 availability"}),
            call_room_tool,
            None,
        ]
    )
    await run_calendar_turn(calendar_tools, provider)

    first_tools, first_messages = provider.requests[0]
    assert "rooms_lookup" not in json.dumps(first_tools)
    assert "MCP rooms: Look up availability for shared meeting rooms." in json.dumps(
        first_messages
    )
    assert "MCP offices: Check private office availability" in json.dumps(
        first_messages
    )
    assert "rooms confirmed." in json.dumps(provider.requests[-1][1])
    rooms_call.assert_awaited_once()
    assert rooms_call.call_args.kwargs["tool_name"] == "rooms.lookup"
    assert rooms_call.call_args.kwargs["arguments"] == {"day": 18}
    offices_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_can_retrieve_one_discovered_mcp_definition(
    calendar_tools, add_mcp_source
):
    add_mcp_source("rooms", [("rooms.lookup", "Check room availability.")])
    room_id = "mcp:runtime:rooms:rooms.lookup"
    provider = RecordingProvider(
        [
            ("search_extra_tools", {"tool_id": room_id}),
            ("search_extra_tools", {"query": "availability"}),
            ("search_extra_tools", {"tool_id": room_id}),
            None,
        ]
    )
    await run_calendar_turn(calendar_tools, provider)

    first_result, search_result, exact_result = [
        message["content"]
        for message in provider.requests[-1][1]
        if message["role"] == "tool"
    ]
    assert "Search by keywords" in first_result
    search_tools = json.loads(search_result)["tools"]
    assert len(search_tools) == 2
    assert json.loads(exact_result)["tools"] == [
        next(tool for tool in search_tools if tool["tool_id"] == room_id)
    ]


@pytest.mark.asyncio
async def test_builtin_and_mcp_tools_with_the_same_name_are_both_available(
    calendar_tools, add_mcp_source
):
    add_mcp_source("rooms", [("core.tool", "Find a room reservation.")])
    provider = RecordingProvider(
        [("search_extra_tools", {"query": "reservation"}), None]
    )
    await run_calendar_turn(calendar_tools, provider)

    first_tools = [item["function"] for item in provider.requests[0][0]]
    assert [
        tool["description"] for tool in first_tools if tool["name"] == "core_tool"
    ] == ["Core tool."]
    results = json.loads(provider.requests[-1][1][-1]["content"])["tools"]
    assert [tool["tool_id"] for tool in results] == ["mcp:runtime:rooms:core.tool"]


@pytest.mark.asyncio
async def test_provider_receives_complete_large_discovery_definitions(
    calendar_tools, add_mcp_source, tmp_path
):
    schema = copy.deepcopy(calendar_tools.schema)
    schema["properties"]["day"]["description"] = "long schema documentation " * 11000
    add_mcp_source("rooms", [("room.lookup", "Find a reservation.")], schema=schema)
    provider = RecordingProvider(
        [("search_extra_tools", {"query": "reservation"}), None]
    )
    read_tool = FunctionTool(
        name="astrbot_file_read_tool",
        description="Read files.",
        parameters={"type": "object"},
    )
    await run_calendar_turn(
        calendar_tools,
        provider,
        read_tool=read_tool,
        tool_result_overflow_dir=str(tmp_path),
    )

    results = json.loads(provider.requests[1][1][-1]["content"])["tools"]
    assert results[0]["parameters"] == schema


@pytest.mark.asyncio
async def test_mixed_language_search_ranks_eight_authorized_extra_tools(
    calendar_tools, add_mcp_source, monkeypatch
):
    calendar = calendar_tools.manager.get_func("calendar_availability")
    calendar.description = "查询日历的空闲时间。"
    plugin = star_map[calendar.handler_module_path]
    plugin.short_desc = " "
    plugin.desc = "查看日历日程。"
    add_mcp_source(
        "rooms",
        [
            ("room.lookup", "Planner for availability. " + "Long capability. " * 40),
            *[(f"room_{i}", "Check room availability.") for i in range(9)],
        ],
    )
    blocked_call = add_mcp_source(
        "blocked", [("blocked", "Private planner availability available to admins.")]
    )

    async def read_permissions(key, default=None):
        return (
            {"_default": {"blocked": "admin"}} if key == "tool_permissions" else default
        )

    monkeypatch.setattr(
        "astrbot.core.provider.func_tool_manager.sp.global_get", read_permissions
    )
    responses = [
        ("search_extra_tools", {"query": "unmatched-quantum"}),
        ("search_extra_tools", {"query": "日历"}),
        ("search_extra_tools", {"query": "日历 availability planner"}),
        None,
    ]
    provider = RecordingProvider(responses)
    await run_calendar_turn(calendar_tools, provider)

    initial_system = provider.requests[0][1][0]["content"]
    assert "- calendar: 查看日历日程。" in initial_system
    assert "- MCP rooms:" in initial_system
    assert initial_system.count("- MCP rooms:") == 1
    assert "MCP blocked" not in initial_system
    no_match, chinese, mixed = [
        message["content"]
        for message in provider.requests[-1][1]
        if message["role"] == "tool"
    ]
    assert "Try different keywords" in no_match
    assert [tool["name"] for tool in json.loads(chinese)["tools"]] == [calendar.name]
    matches = json.loads(mixed)["tools"]
    assert len(matches) == 8
    assert {tool["name"] for tool in matches[:2]} == {calendar.name, "room_lookup"}
    assert all(tool["parameters"] == calendar_tools.schema for tool in matches)
    assert all(tool["name"] != "blocked" for tool in matches)
    blocked_call.assert_not_awaited()

    calendar_tools.manager.func_list.reverse()
    reversed_provider = RecordingProvider(responses)
    await run_calendar_turn(calendar_tools, reversed_provider)
    assert reversed_provider.requests[0][1][0]["content"] == initial_system
    assert [
        message["content"]
        for message in reversed_provider.requests[-1][1]
        if message["role"] == "tool"
    ] == [no_match, chinese, mixed]


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["tool_permission", "subagent_mcp_policy"])
async def test_revoked_mcp_permission_blocks_exact_lookup_and_execution(
    calendar_tools, add_mcp_source, monkeypatch, revocation
):
    denied_call = add_mcp_source(
        "rooms", [("rooms.lookup", "Check room availability.")]
    )
    permissions = {}

    async def read_permissions(key, default=None):
        return {"_default": permissions} if key == "tool_permissions" else default

    monkeypatch.setattr(
        "astrbot.core.provider.func_tool_manager.sp.global_get", read_permissions
    )
    if revocation == "subagent_mcp_policy":
        calendar_tools.run_context.context.extra["is_subagent"] = True

    async def revoke_access():
        if revocation == "tool_permission":
            permissions["rooms_lookup"] = "admin"
        else:
            calendar_tools.profile["subagent_policy"] = {
                "dynamic_agents": {"mcp_blacklist": ["runtime:rooms"]},
            }
        return "search_extra_tools", {"tool_id": room_id}

    room_id = "mcp:runtime:rooms:rooms.lookup"
    provider = RecordingProvider(
        [
            ("search_extra_tools", {"query": "rooms"}),
            revoke_access,
            ("call_extra_tool", {"tool_id": room_id, "arguments": {"day": 18}}),
            None,
        ]
    )
    await run_calendar_turn(calendar_tools, provider)

    found, unavailable, rejected = [
        message["content"]
        for message in provider.requests[-1][1]
        if message["role"] == "tool"
    ]
    assert json.loads(found)["tools"][0]["tool_id"] == room_id
    assert "No available discovered tool" in unavailable
    assert "Permission denied" in rejected
    denied_call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected",
    [
        ("undiscovered", "has not been discovered"),
        ("direct", "not found"),
        ("invalid", "Invalid extra tool arguments"),
        ("revoked", "Permission denied"),
        ("revoked_explicit", "Permission denied"),
        ("disabled", "Permission denied"),
        ("unregistered", "Permission denied"),
        ("profile_revocation", "Permission denied"),
    ],
)
async def test_provider_cannot_execute_unavailable_or_invalid_plugin_calls(
    calendar_tools, monkeypatch, failure, expected
):
    policy = {}

    async def read_tool_permissions(key, default=None):
        return {"_default": policy} if key == "tool_permissions" else default

    monkeypatch.setattr(
        "astrbot.core.provider.func_tool_manager.sp.global_get", read_tool_permissions
    )

    async def request_call():
        if failure in {"revoked", "revoked_explicit"}:
            policy["calendar_availability"] = "admin"
        elif failure == "disabled":
            calendar_tools.manager.get_func("calendar_availability").active = False
        elif failure == "unregistered":
            calendar_tools.manager.remove_func("calendar_availability")
        elif failure == "profile_revocation":
            calendar_tools.profile["plugin_set"] = []
        if failure == "direct":
            return "calendar_availability", {"day": 18}
        return "call_extra_tool", {
            "tool_id": CALENDAR_TOOL_ID,
            "arguments": {"day": 32 if failure == "invalid" else 18},
        }

    responses = []
    if failure not in {"undiscovered", "direct"}:
        responses.append(("search_extra_tools", {"query": "availability"}))
    provider = RecordingProvider([*responses, request_call, None])

    await run_calendar_turn(
        calendar_tools, provider, explicit_tools=failure == "revoked_explicit"
    )

    assert expected in json.dumps(provider.requests[-1][1])
    assert calendar_tools.calls == []


@pytest.mark.asyncio
async def test_unavailable_plugin_tools_are_omitted_from_sources_and_search(
    calendar_tools,
):
    calendar_tools.profile["plugin_set"] = []
    provider = RecordingProvider(
        [("search_extra_tools", {"query": "availability"}), None]
    )

    await run_calendar_turn(calendar_tools, provider)

    assert "Look up free time" not in json.dumps(provider.requests[0][1])
    assert "No matching extra tools" in json.dumps(provider.requests[-1][1])
    assert "calendar_availability" not in json.dumps(provider.requests[-1])
    assert calendar_tools.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "skills_like"])
async def test_existing_schema_modes_keep_plugin_tool_calls(calendar_tools, mode):
    selection = ("calendar_availability", {"day": 18})
    responses = (
        [selection, None]
        if mode == "full"
        else [("calendar_availability", {}), selection, None]
    )
    provider = RecordingProvider(responses)

    await run_calendar_turn(calendar_tools, provider, mode=mode)

    first_tools = {
        item["function"]["name"]: item["function"]["parameters"]
        for item in provider.requests[0][0]
    }
    assert set(first_tools) == {"calendar_availability", "core_tool", "reserved_tool"}
    if mode == "full":
        assert first_tools["calendar_availability"] == calendar_tools.schema
    else:
        assert first_tools["calendar_availability"]["properties"] == {}
        assert (
            provider.requests[1][0][0]["function"]["parameters"]
            == calendar_tools.schema
        )
    assert calendar_tools.calls == [18]
