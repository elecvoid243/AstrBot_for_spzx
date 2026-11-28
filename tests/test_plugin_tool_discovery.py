import copy
import json
from types import SimpleNamespace

import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.provider.provider import Provider
from astrbot.core.star import context as star_context
from astrbot.core.star.star import StarMetadata, star_map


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
    calendar, provider, mode="tool_discovery", *, explicit_tools=False
):
    tools = (
        ToolSet([calendar.manager.get_func("calendar_availability")])
        if explicit_tools
        else calendar.manager.get_full_tool_set()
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
                {"tool_id": "calendar_availability", "arguments": {"day": 18}},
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
    assert by_name["search_extra_tools"]["parameters"]["required"] == ["query"]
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
                "tool_id": "calendar_availability",
                "name": "calendar_availability",
                "description": "Find availability for a single day.",
                "parameters": calendar_tools.schema,
            }
        ]
    }
    assert "Free on day 18." in json.dumps(provider.requests[2][1])
    assert calendar_tools.calls == [18]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected",
    [
        ("undiscovered", "has not been discovered"),
        ("direct", "not found"),
        ("invalid", "Invalid plugin tool arguments"),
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
            "tool_id": "calendar_availability",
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
    assert "No matching plugin tools" in json.dumps(provider.requests[-1][1])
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
