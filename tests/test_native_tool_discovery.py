import json

import httpx
import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import dump_messages_with_checkpoints
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.provider.sources.anthropic_source import ProviderAnthropic
from astrbot.core.provider.sources.openai_responses_source import (
    ProviderOpenAIResponses,
)
from astrbot.core.tools import fs_access
from tests.test_anthropic_source import sdk_httpx
from tests.test_plugin_tool_discovery import add_mcp_source as add_mcp_source
from tests.test_plugin_tool_discovery import calendar_tools as calendar_tools
from tests.test_subagent_tool_discovery import delegate
from tests.test_subagent_tool_discovery import delegation as delegation
from tests.test_tool_discovery_conversation import run_turn
from tests.test_tool_loop_context_budget import CharacterTokenCounter

CALENDAR_NAME = "calendar_availability"


@pytest.fixture
def responses_server(monkeypatch):
    def configure(
        replies,
        *,
        model="gpt-5.4",
        api_base="https://api.openai.com/v1",
        body_model=None,
    ):
        requests = []

        def respond(request):
            body = json.loads(request.content)
            requests.append(body)
            item = next(replies)
            if callable(item):
                item = item(body)
            index = len(requests)
            item = item or {
                "type": "message",
                "id": f"msg_{index}",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Done", "annotations": []}],
            }
            response = {
                "id": f"resp_{index}",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": body["model"],
                "output": [item],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            }
            if not body.get("stream"):
                return httpx.Response(200, json=response)
            return event_stream(
                [
                    {
                        "type": "response.output_item.done",
                        "sequence_number": 0,
                        "output_index": 0,
                        "item": item,
                    },
                    {
                        "type": "response.completed",
                        "sequence_number": 1,
                        "response": response,
                    },
                ]
            )

        monkeypatch.setattr(
            ProviderOpenAIResponses,
            "_create_http_client",
            lambda *_: httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        )
        provider = ProviderOpenAIResponses(
            {
                "id": "native-discovery",
                "model": model,
                "key": ["offline-key"],
                "api_base": api_base,
                "modalities": ["text", "tool_use"],
                "custom_extra_body": {"model": body_model} if body_model else {},
            },
            {},
        )
        return provider, requests

    return configure


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_responses_search_loads_named_tool_at_end_of_replayable_history(
    calendar_tools, responses_server, streaming
):
    replies = iter(
        [
            {
                "type": "tool_search_call",
                "execution": "client",
                "status": "completed",
                "call_id": "call_search",
                "arguments": {"query": "availability"},
            },
            {
                "type": "function_call",
                "status": "completed",
                "id": "fc_day18",
                "call_id": "call_day18",
                "namespace": CALENDAR_NAME,
                "name": CALENDAR_NAME,
                "arguments": '{"day":18}',
            },
            None,
            {
                "type": "function_call",
                "status": "completed",
                "id": "fc_day19",
                "call_id": "call_day19",
                "namespace": CALENDAR_NAME,
                "name": CALENDAR_NAME,
                "arguments": '{"day":19}',
            },
            None,
        ]
    )

    provider, requests = responses_server(replies)
    try:
        first = await run_turn(
            calendar_tools, provider, [], "Check day 18", streaming=streaming
        )
        history = json.loads(
            json.dumps(dump_messages_with_checkpoints(first.run_context.messages[1:]))
        )
        await run_turn(
            calendar_tools, provider, history, "What about day 19?", streaming=streaming
        )
    finally:
        await provider.terminate()

    assert requests[0]["store"] is False
    assert all(request["stream"] == streaming for request in requests)
    first_tools = requests[0]["tools"]
    assert [tool["name"] for tool in first_tools if tool["type"] == "function"] == [
        "reserved_tool"
    ]
    (search,) = [tool for tool in first_tools if tool["type"] == "tool_search"]
    assert search["execution"] == "client"
    assert search["parameters"]["properties"]["query"]["type"] == "string"
    assert all(request["tools"] == first_tools for request in requests)
    initial_input = requests[0]["input"]
    assert requests[1]["input"][: len(initial_input)] == initial_input
    search_call, search_output = requests[1]["input"][len(initial_input) :]
    assert search_call == {
        "type": "tool_search_call",
        "execution": "client",
        "status": "completed",
        "call_id": "call_search",
        "arguments": {"query": "availability"},
    }
    assert search_output == {
        "type": "tool_search_output",
        "execution": "client",
        "status": "completed",
        "call_id": "call_search",
        "tools": [
            {
                "type": "function",
                "name": CALENDAR_NAME,
                "description": (
                    "Find availability for a single day.\n"
                    "Tool ID: plugin:data.plugins.discovery_calendar.main:calendar_availability"
                ),
                "parameters": calendar_tools.schema,
                "defer_loading": True,
            }
        ],
    }
    assert requests[2]["input"][:-2] == requests[1]["input"]
    call, result = requests[2]["input"][-2:]
    assert call["type"] == "function_call"
    assert call["name"] == call["namespace"] == CALENDAR_NAME
    assert result == {
        "type": "function_call_output",
        "call_id": "call_day18",
        "output": "Free on day 18.",
    }
    assert requests[3]["input"][: len(requests[2]["input"])] == requests[2]["input"]
    assert requests[4]["input"][-1]["output"] == "Free on day 19."
    assert calendar_tools.calls == [18, 19]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_anthropic_search_expands_references_and_replays_named_tool(
    calendar_tools, monkeypatch, streaming
):
    runner = ToolLoopAgentRunner()
    requests = []
    replies = iter(
        [
            {
                "type": "tool_use",
                "id": "toolu_search",
                "name": "search_extra_tools",
                "input": {"query": "availability"},
            },
            {
                "type": "tool_use",
                "id": "toolu_day18",
                "name": CALENDAR_NAME,
                "input": {"day": 18},
            },
            {"type": "text", "text": "Done"},
            {
                "type": "tool_use",
                "id": "toolu_day19",
                "name": CALENDAR_NAME,
                "input": {"day": 19},
            },
            {"type": "text", "text": "Done"},
        ]
    )

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            assert runner.follow_up(message_text="Also check noon.") is not None
        block = next(replies)
        stop_reason = "tool_use" if block["type"] == "tool_use" else "end_turn"
        message = {
            "id": f"msg_{len(requests)}",
            "type": "message",
            "role": "assistant",
            "model": body["model"],
            "content": [block],
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 3},
        }
        if not body.get("stream"):
            return sdk_httpx.Response(200, json=message)
        initial = {**message, "content": [], "stop_reason": None}
        start, delta = (
            (
                {**block, "input": {}},
                {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(block["input"]),
                },
            )
            if block["type"] == "tool_use"
            else (
                {"type": "text", "text": ""},
                {"type": "text_delta", "text": block["text"]},
            )
        )
        events = [
            {"type": "message_start", "message": initial},
            {"type": "content_block_start", "index": 0, "content_block": start},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 3},
            },
            {"type": "message_stop"},
        ]
        return event_stream(events, sdk_httpx.Response)

    monkeypatch.setattr(
        ProviderAnthropic,
        "_create_http_client",
        lambda *_: sdk_httpx.AsyncClient(transport=sdk_httpx.MockTransport(respond)),
    )
    provider = ProviderAnthropic(
        {
            "id": "native-discovery",
            "model": "claude-sonnet-4-6",
            "key": ["offline-key"],
            "api_base": "https://api.anthropic.com",
        },
        {},
    )
    try:
        first = await run_turn(
            calendar_tools,
            provider,
            [],
            "Check day 18",
            streaming=streaming,
            runner=runner,
        )
        history = json.loads(
            json.dumps(dump_messages_with_checkpoints(first.run_context.messages[1:]))
        )
        await run_turn(
            calendar_tools, provider, history, "What about day 19?", streaming=streaming
        )
    finally:
        await provider.terminate()

    assert all(request["stream"] == streaming for request in requests)
    tools = requests[0]["tools"]
    assert {tool["name"] for tool in tools} == {
        "reserved_tool",
        "search_extra_tools",
        CALENDAR_NAME,
    }
    search = next(tool for tool in tools if tool["name"] == "search_extra_tools")
    assert search.get("defer_loading") is None
    assert search["input_schema"]["properties"]["tool_id"]["type"] == "string"
    calendar = next(tool for tool in tools if tool["name"] == CALENDAR_NAME)
    assert calendar["defer_loading"] is True
    assert calendar["input_schema"] == calendar_tools.schema
    assert all(request["tools"] == tools for request in requests)
    messages = requests[0]["messages"]
    assert requests[1]["messages"][: len(messages)] == messages
    search_call, search_output = requests[1]["messages"][len(messages) :]
    assert search_call["content"] == [
        {
            "type": "tool_use",
            "id": "toolu_search",
            "name": "search_extra_tools",
            "input": {"query": "availability"},
        }
    ]
    (search_result,) = search_output["content"]
    assert search_result["type"] == "tool_result"
    assert search_result["tool_use_id"] == "toolu_search"
    reference, notice = search_result["content"]
    assert reference == {"type": "tool_reference", "tool_name": CALENDAR_NAME}
    assert notice["type"] == "text"
    assert "Also check noon." in notice["text"]
    call, result = requests[2]["messages"][-2:]
    assert call["content"][0]["name"] == CALENDAR_NAME
    assert result["content"][0]["content"] == "Free on day 18."
    assert (
        requests[3]["messages"][: len(requests[2]["messages"])]
        == requests[2]["messages"]
    )
    assert requests[4]["messages"][-1]["content"][0]["content"] == "Free on day 19."
    assert calendar_tools.calls == [18, 19]


def event_stream(events, response_type=httpx.Response):
    """Build SSE frames for the real SDK to parse.

    Args:
        events: Provider events in wire order.
        response_type: HTTP response class used by the SDK.

    Returns:
        An HTTP response containing the serialized event stream.
    """
    return response_type(
        200,
        headers={"content-type": "text/event-stream"},
        content="".join(
            f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "violation",
    ["undiscovered", "invalid", "revoked", "revoked_at_hook", "revoked_in_executor"],
)
async def test_responses_named_calls_require_discovery_permission_and_valid_arguments(
    calendar_tools, responses_server, monkeypatch, violation
):
    pending_business_call = False
    revoked_in_executor = False
    load_mode = fs_access.load_mode_for_umo

    async def load_then_revoke(umo):
        nonlocal revoked_in_executor
        mode = await load_mode(umo)
        if pending_business_call and violation == "revoked_in_executor":
            calendar_tools.profile["plugin_set"] = []
            revoked_in_executor = True
        return mode

    monkeypatch.setattr(fs_access, "load_mode_for_umo", load_then_revoke)

    class RevokingHooks(BaseAgentRunHooks):
        async def on_tool_start(self, run_context, tool, tool_args):
            if tool.name == CALENDAR_NAME and violation == "revoked_at_hook":
                calendar_tools.profile["plugin_set"] = []

    def named_call(_body):
        nonlocal pending_business_call
        pending_business_call = True
        if violation == "revoked":
            calendar_tools.profile["plugin_set"] = []
        return {
            "type": "function_call",
            "status": "completed",
            "id": "fc_rejected",
            "call_id": "call_rejected",
            "namespace": CALENDAR_NAME,
            "name": CALENDAR_NAME,
            "arguments": json.dumps({"day": 32 if violation == "invalid" else 18}),
        }

    search = {
        "type": "tool_search_call",
        "execution": "client",
        "status": "completed",
        "call_id": "call_search",
        "arguments": {"query": "availability"},
    }
    replies = (
        [named_call, None]
        if violation == "undiscovered"
        else [search, named_call, None]
    )
    provider, requests = responses_server(iter(replies))
    try:
        await run_turn(
            calendar_tools,
            provider,
            [],
            "Check availability",
            agent_hooks=RevokingHooks(),
        )
    finally:
        await provider.terminate()

    if violation == "revoked_in_executor":
        assert revoked_in_executor
    assert calendar_tools.calls == []
    rejection = requests[-1]["input"][-1]
    assert rejection["call_id"] == "call_rejected"
    assert rejection["type"] == "function_call_output"
    assert {
        "undiscovered": "has not been discovered",
        "invalid": "Invalid extra tool arguments",
        "revoked": "Permission denied",
        "revoked_at_hook": "Permission denied",
        "revoked_in_executor": "Permission denied",
    }[violation] in rejection["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "api_base", "override", "body_model"),
    [
        ("gpt-5.4-nano", "https://api.openai.com/v1", None, None),
        ("gpt-5.5-pro", "https://api.openai.com/v1", None, None),
        ("gpt-5.4", "https://compatible.example/v1", None, None),
        ("gpt-5.4", "https://api.openai.com/v1", "gpt-5.4-nano", None),
        ("gpt-5.4", "https://api.openai.com/v1", None, "gpt-5.4-nano"),
    ],
)
async def test_responses_falls_back_to_fixed_search_and_call_functions(
    calendar_tools, responses_server, model, api_base, override, body_model
):
    def invoke(body):
        (definition,) = json.loads(body["input"][-1]["output"])["tools"]
        return {
            "type": "function_call",
            "status": "completed",
            "id": "fc_calendar",
            "call_id": "call_calendar",
            "name": "call_extra_tool",
            "arguments": json.dumps(
                {"tool_id": definition["tool_id"], "arguments": {"day": 18}}
            ),
        }

    replies = iter(
        [
            {
                "type": "function_call",
                "status": "completed",
                "id": "fc_search",
                "call_id": "call_search",
                "name": "search_extra_tools",
                "arguments": '{"query":"availability"}',
            },
            invoke,
            None,
        ]
    )
    provider, requests = responses_server(
        replies, model=model, api_base=api_base, body_model=body_model
    )
    try:
        await run_turn(
            calendar_tools, provider, [], "Check availability", model=override
        )
    finally:
        await provider.terminate()

    assert requests[0]["model"] == (body_model or override or model)

    assert {(tool["type"], tool["name"]) for tool in requests[0]["tools"]} == {
        ("function", "search_extra_tools"),
        ("function", "call_extra_tool"),
        ("function", "reserved_tool"),
    }
    assert requests[1]["input"][-1]["type"] == "function_call_output"
    assert requests[2]["input"][-1]["output"] == "Free on day 18."
    assert calendar_tools.calls == [18]


@pytest.mark.asyncio
@pytest.mark.parametrize("sources", ["stable", "removed", "added"])
async def test_responses_routes_same_named_tools_by_the_id_returned_from_search(
    calendar_tools, add_mcp_source, responses_server, sources
):
    if sources != "added":
        rooms = add_mcp_source(
            "rooms", [("rooms.lookup", "Check shared availability.")]
        )
    offices = add_mcp_source(
        "offices", [("rooms.lookup", "Check private availability.")]
    )
    office = {}

    def exact_search(_body):
        first_result = requests[1]["input"][-1]
        found = {
            tool["description"].splitlines()[0]: tool for tool in first_result["tools"]
        }
        office.update(found["Check private availability."])
        if sources != "added":
            assert found["Check shared availability."]["name"] != office["name"]
        current_result = next(
            item for item in _body["input"] if item["type"] == "tool_search_output"
        )
        assert office in current_result["tools"]
        _, tool_id = office["description"].split("\nTool ID: ")
        return {
            "type": "tool_search_call",
            "execution": "client",
            "status": "completed",
            "call_id": "call_exact",
            "arguments": {"tool_id": tool_id},
        }

    def invoke(body):
        (loaded,) = body["input"][-1]["tools"]
        assert loaded == office
        return {
            "type": "function_call",
            "status": "completed",
            "id": "fc_office",
            "call_id": "call_office",
            "namespace": loaded["name"],
            "name": loaded["name"],
            "arguments": '{"day":19}',
        }

    provider, requests = responses_server(
        iter(
            [
                {
                    "type": "tool_search_call",
                    "execution": "client",
                    "status": "completed",
                    "call_id": "call_search",
                    "arguments": {"query": "availability"},
                },
                None,
                exact_search,
                invoke,
                None,
            ]
        )
    )
    try:
        first = await run_turn(calendar_tools, provider, [], "Find available offices")
        history = dump_messages_with_checkpoints(first.run_context.messages[1:])
        if sources == "added":
            rooms = add_mcp_source(
                "rooms", [("rooms.lookup", "Check shared availability.")]
            )
        elif sources == "removed":
            tool_list = calendar_tools.manager.func_list
            tool_list[:] = [
                tool
                for tool in tool_list
                if getattr(tool, "mcp_server_name", None) != "rooms"
            ]
        await run_turn(
            calendar_tools,
            provider,
            json.loads(json.dumps(history)),
            "Use the private office",
        )
    finally:
        await provider.terminate()

    earlier_input = requests[2]["input"]
    assert requests[3]["input"][: len(earlier_input)] == earlier_input
    assert requests[-1]["input"][-1]["output"] == "offices confirmed."
    offices.assert_awaited_once()
    assert offices.call_args.kwargs["tool_name"] == "rooms.lookup"
    rooms.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "api_base"),
    [
        ("claude-sonnet-4-20250514", "https://api.anthropic.com"),
        ("claude-sonnet-4-6", "https://compatible.example"),
    ],
)
async def test_anthropic_keeps_function_discovery_for_unsupported_combinations(
    calendar_tools, monkeypatch, model, api_base
):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return sdk_httpx.Response(
            200,
            json={
                "id": "msg_done",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "Done"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
        )

    monkeypatch.setattr(
        ProviderAnthropic,
        "_create_http_client",
        lambda *_: sdk_httpx.AsyncClient(transport=sdk_httpx.MockTransport(respond)),
    )
    provider = ProviderAnthropic(
        {
            "id": "fallback",
            "model": model,
            "key": ["offline-key"],
            "api_base": api_base,
        },
        {},
    )
    try:
        await run_turn(calendar_tools, provider, [], "Check availability")
    finally:
        await provider.terminate()

    (request,) = requests
    assert {tool["name"] for tool in request["tools"]} == {
        "search_extra_tools",
        "call_extra_tool",
        "reserved_tool",
    }
    assert all("defer_loading" not in tool for tool in request["tools"])


@pytest.mark.asyncio
async def test_responses_delivers_native_search_notices_and_denies_tools_after_budget(
    calendar_tools, responses_server
):
    runner = ToolLoopAgentRunner()

    def begin_search(_body):
        assert runner.follow_up(message_text="Include noon in the summary.") is not None
        assert runner.inject_system_notice("The meeting is tentative.")
        return {
            "type": "tool_search_call",
            "execution": "client",
            "status": "completed",
            "call_id": "call_search",
            "arguments": {"query": "availability"},
        }

    provider, requests = responses_server(
        iter(
            [
                begin_search,
                {
                    "type": "function_call",
                    "status": "completed",
                    "id": "fc_forbidden",
                    "call_id": "call_forbidden",
                    "namespace": CALENDAR_NAME,
                    "name": CALENDAR_NAME,
                    "arguments": '{"day":18}',
                },
                None,
            ]
        )
    )
    try:
        await run_turn(
            calendar_tools,
            provider,
            [],
            "Check availability",
            runner=runner,
            max_steps=1,
        )
    finally:
        await provider.terminate()

    assert calendar_tools.calls == []
    assert "Permission denied" in requests[-1]["input"][-1]["output"]
    search_request = requests[1]["input"]
    search_index = next(
        index
        for index, item in enumerate(search_request)
        if item["type"] == "tool_search_output"
    )
    assert search_request[search_index]["tools"][0]["name"] == CALENDAR_NAME
    notice = search_request[search_index + 1]
    assert notice["role"] == "user"
    assert "Include noon in the summary." in notice["content"]
    assert "The meeting is tentative." in notice["content"]
    assert requests[1]["tools"] == requests[0]["tools"]


@pytest.mark.asyncio
async def test_responses_restores_a_tool_by_id_after_actual_compaction(
    calendar_tools, responses_server
):
    def restore(body):
        tool_id = first_definition["description"].split("\nTool ID: ")[-1]
        text = json.dumps(body["input"])
        assert tool_id in text
        assert "pass its tool_id to the native tool_search." in text
        assert "pass its tool_id to search_extra_tools." not in text
        assert not any(item["type"] == "tool_search_output" for item in body["input"])
        assert "Find availability for a single day." not in text
        assert "Check my availability." not in text
        return {
            "type": "tool_search_call",
            "execution": "client",
            "status": "completed",
            "call_id": "call_restore",
            "arguments": {"tool_id": tool_id},
        }

    def call_restored(body):
        output = body["input"][-1]
        assert output["type"] == "tool_search_output"
        assert output["call_id"] == "call_restore"
        (restored,) = output["tools"]
        assert restored["parameters"]["description"] == "Updated calendar schema."
        return {
            "type": "function_call",
            "status": "completed",
            "id": "fc_after_compaction",
            "call_id": "call_after_compaction",
            "name": restored["name"],
            "namespace": restored["name"],
            "arguments": '{"day":20}',
        }

    provider, requests = responses_server(
        iter(
            [
                {
                    "type": "tool_search_call",
                    "execution": "client",
                    "status": "completed",
                    "call_id": "call_first_search",
                    "arguments": {"query": "availability"},
                },
                None,
                restore,
                call_restored,
                None,
            ]
        )
    )
    try:
        first = await run_turn(
            calendar_tools, provider, [], "Check my availability. " * 160
        )
        (first_definition,) = requests[1]["input"][-1]["tools"]
        history = dump_messages_with_checkpoints(first.run_context.messages[1:])
        availability = calendar_tools.manager.get_func(CALENDAR_NAME)
        availability.parameters = {
            **availability.parameters,
            "description": "Updated calendar schema.",
        }
        provider.provider_config.update(
            max_context_tokens=8000, compaction_headroom_tokens=0
        )
        await run_turn(
            calendar_tools,
            provider,
            json.loads(json.dumps(history)),
            "Continue with my calendar.",
            new_context=True,
            context_limit_reached_strategy="token_budget",
            custom_token_counter=CharacterTokenCounter(),
        )
    finally:
        await provider.terminate()

    earlier_input = requests[2]["input"]
    assert requests[3]["input"][: len(earlier_input)] == earlier_input
    assert requests[4]["input"][:-2] == requests[3]["input"]
    assert requests[4]["input"][-1]["output"] == "Free on day 20."
    assert calendar_tools.calls == [20]


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_responses_fork_inherits_discovery_but_rechecks_named_call_permission(
    delegation, responses_server, revoked
):
    calendar, handoff = delegation

    def child_call(body):
        assert "[SUBAGENT MODE: FORK]" in json.dumps(body["input"])
        discoveries = [
            tool
            for item in body["input"]
            if item["type"] == "tool_search_output"
            for tool in item["tools"]
        ]
        assert any(tool["name"] == CALENDAR_NAME for tool in discoveries)
        if revoked:
            calendar.profile["subagent_policy"]["dynamic_agents"]["tools_blacklist"] = [
                CALENDAR_NAME
            ]
        return {
            "type": "function_call",
            "status": "completed",
            "id": "fc_child_calendar",
            "call_id": "call_child_calendar",
            "name": CALENDAR_NAME,
            "namespace": CALENDAR_NAME,
            "arguments": '{"day":17}',
        }

    provider, requests = responses_server(
        iter(
            [
                {
                    "type": "tool_search_call",
                    "execution": "client",
                    "status": "completed",
                    "call_id": "call_parent_search",
                    "arguments": {"query": "availability"},
                },
                {
                    "type": "function_call",
                    "status": "completed",
                    "id": "fc_fork",
                    "call_id": "call_fork",
                    "name": handoff.name,
                    "arguments": '{"input":"Check day 17"}',
                },
                child_call,
                None,
                None,
            ]
        )
    )
    try:
        await delegate(calendar, handoff, provider)
    finally:
        await provider.terminate()

    result = requests[3]["input"][-1]
    assert result["call_id"] == "call_child_calendar"
    if revoked:
        assert "Permission denied" in result["output"]
        assert calendar.calls == []
    else:
        assert result["output"] == "Free on day 17."
        assert calendar.calls == [17]


@pytest.mark.asyncio
async def test_responses_keeps_budget_notice_appended_after_native_search(
    calendar_tools, responses_server
):
    search_calls = [
        {
            "type": "tool_search_call",
            "execution": "client",
            "status": "completed",
            "call_id": f"call_search_{step}",
            "arguments": {"query": f"availability {step}"},
        }
        for step in range(1, 14)
    ]
    provider, requests = responses_server(iter([*search_calls, None]))
    try:
        await run_turn(calendar_tools, provider, [], "Check availability", max_steps=16)
    finally:
        await provider.terminate()

    final_input = requests[13]["input"]
    assert final_input[-2]["type"] == "tool_search_output"
    assert final_input[-2]["call_id"] == "call_search_13"
    assert final_input[-1]["role"] == "user"
    assert "Agent step budget 80%" in final_input[-1]["content"]
