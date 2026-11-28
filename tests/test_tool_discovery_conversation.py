import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from mcp.types import CallToolResult, TextContent
from openai.types.chat.chat_completion import ChatCompletion

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import dump_messages_with_checkpoints
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
from astrbot.dashboard.services.conversation_service import ConversationService
from tests.test_plugin_tool_discovery import RecordingProvider
from tests.test_plugin_tool_discovery import add_mcp_source as add_mcp_source
from tests.test_plugin_tool_discovery import calendar_tools as calendar_tools


@pytest_asyncio.fixture
async def saved_discovery(calendar_tools, temp_db):
    manager = ConversationManager(temp_db)
    origin = calendar_tools.run_context.context.event.unified_msg_origin
    conversation_id = await manager.new_conversation(origin)
    tool_id = None

    async def call_searched_tool():
        search_result = first.requests[-1][1][-1]
        assert search_result["role"] == "tool"
        nonlocal tool_id
        tool_id = json.loads(search_result["content"])["tools"][0]["tool_id"]
        return "call_extra_tool", {"tool_id": tool_id, "arguments": {"day": 18}}

    first = RecordingProvider(
        [
            ("search_extra_tools", {"query": "availability"}),
            call_searched_tool,
            None,
        ]
    )
    runner = await run_turn(calendar_tools, first, [], "Check availability on day 18")
    assert calendar_tools.calls == [18]
    # Production rebuilds the initial system prompt instead of saving it.
    await manager.update_conversation(
        origin,
        conversation_id,
        history=dump_messages_with_checkpoints(runner.run_context.messages[1:]),
    )

    saved = await ConversationManager(temp_db).get_conversation(origin, conversation_id)
    assert saved is not None and tool_id is not None
    return manager, json.loads(saved.history), tool_id


@pytest.mark.asyncio
async def test_followup_can_reuse_a_tool_from_saved_conversation_history(
    calendar_tools, saved_discovery
):
    _, history, tool_id = saved_discovery
    followup = RecordingProvider(
        [("call_extra_tool", {"tool_id": tool_id, "arguments": {"day": 19}}), None]
    )
    await run_turn(calendar_tools, followup, history, "What about day 19?")

    assert calendar_tools.calls == [18, 19]
    assert "Free on day 19." in json.dumps(followup.requests[-1][1])


@pytest.mark.asyncio
async def test_same_named_mcp_tools_keep_their_source_after_reload(
    calendar_tools, add_mcp_source, temp_db
):
    rooms = add_mcp_source("rooms", [("rooms.lookup", "Check shared availability.")])
    offices = add_mcp_source(
        "offices", [("rooms.lookup", "Check private availability.")]
    )
    first = RecordingProvider([("search_extra_tools", {"query": "availability"}), None])
    runner = await run_turn(calendar_tools, first, [], "Find available offices")
    definitions = json.loads(first.requests[-1][1][-1]["content"])["tools"]
    office = next(
        item
        for item in definitions
        if item["description"] == "Check private availability."
    )

    manager = ConversationManager(temp_db)
    origin = calendar_tools.run_context.context.event.unified_msg_origin
    cid = await manager.new_conversation(origin)
    await manager.update_conversation(
        origin,
        cid,
        history=dump_messages_with_checkpoints(runner.run_context.messages[1:]),
    )
    saved = await ConversationManager(temp_db).get_conversation(origin, cid)
    followup = RecordingProvider(
        [
            ("search_extra_tools", {"tool_id": office["tool_id"]}),
            (
                "call_extra_tool",
                {"tool_id": office["tool_id"], "arguments": {"day": 19}},
            ),
            None,
        ]
    )
    await run_turn(
        calendar_tools, followup, json.loads(saved.history), "Check the private office"
    )
    restored = json.loads(followup.requests[1][1][-1]["content"])["tools"]
    assert restored == [office]
    offices.assert_awaited_once()
    assert offices.call_args.kwargs["tool_name"] == "rooms.lookup"
    rooms.assert_not_awaited()


@pytest.mark.asyncio
async def test_discovering_another_tool_preserves_the_provider_prefix(
    calendar_tools, saved_discovery, monkeypatch
):
    _, history, tool_id = saved_discovery
    availability = calendar_tools.manager.get_func("calendar_availability")
    calendar_tools.manager.func_list.append(
        FunctionTool(
            name="calendar_timezone",
            description="Look up the timezone.",
            parameters={"type": "object", "properties": {}},
            handler_module_path=availability.handler_module_path,
        )
    )
    provider = ProviderOpenAIOfficial(
        {"id": "discovery-prefix", "model": "gpt-4o-mini", "key": ["offline-key"]},
        {},
    )
    requests = []

    async def record_sdk_request(**kwargs):
        requests.append(kwargs)
        searching = len(requests) == 1
        message = {"role": "assistant", "content": "Done."}
        if searching:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_timezone",
                        "type": "function",
                        "function": {
                            "name": "search_extra_tools",
                            "arguments": json.dumps({"query": "timezone"}),
                        },
                    }
                ],
            }
        return ChatCompletion.model_validate(
            {
                "id": "discovery-prefix",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if searching else "stop",
                    }
                ],
            }
        )

    monkeypatch.setattr(provider.client.chat.completions, "create", record_sdk_request)
    try:
        await run_turn(calendar_tools, provider, history, "Look up my timezone")
    finally:
        await provider.terminate()

    before, after = requests
    assert after["tools"] == before["tools"]
    prefix = before["messages"]
    assert tool_id in json.dumps(prefix)
    assert after["messages"][: len(prefix)] == prefix
    assert "_discovered_tool_ids" not in json.dumps(after["messages"])
    search_call, search_result = after["messages"][len(prefix) :]
    assert search_call["role"] == "assistant"
    assert search_result["role"] == "tool"
    assert search_result["tool_call_id"] == search_call["tool_calls"][0]["id"]
    results = json.loads(search_result["content"])["tools"]
    assert [result["name"] for result in results] == ["calendar_timezone"]
    assert results[0]["parameters"] == {"type": "object", "properties": {}}
    assert results[0]["tool_id"] != tool_id


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["independent", "disabled", "revoked"])
async def test_saved_discovery_still_requires_the_same_history_and_live_permission(
    calendar_tools, saved_discovery, monkeypatch, change
):
    manager, history, tool_id = saved_discovery
    expected = "Permission denied"
    if change == "independent":
        origin = calendar_tools.run_context.context.event.unified_msg_origin
        independent_id = await manager.new_conversation(origin)
        independent = await manager.get_conversation(origin, independent_id)
        assert independent is not None
        history = json.loads(independent.history)
        expected = "has not been discovered"
    elif change == "disabled":
        calendar_tools.manager.get_func("calendar_availability").active = False
    else:

        async def read_tool_permissions(key, default=None):
            if key == "tool_permissions":
                return {"_default": {"calendar_availability": "admin"}}
            return default

        monkeypatch.setattr(
            "astrbot.core.provider.func_tool_manager.sp.global_get",
            read_tool_permissions,
        )

    followup = RecordingProvider(
        [("call_extra_tool", {"tool_id": tool_id, "arguments": {"day": 19}}), None]
    )
    await run_turn(calendar_tools, followup, history, "What about day 19?")

    assert expected in followup.requests[-1][1][-1]["content"]
    assert calendar_tools.calls == [18]


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["user", "ordinary_tool", "same_name_in_full_mode"])
async def test_only_the_builtin_search_can_record_a_discovery(
    calendar_tools, saved_discovery, origin
):
    manager, saved_history, tool_id = saved_discovery
    definitions = next(
        message["content"] for message in saved_history if message["role"] == "tool"
    )
    if origin == "user":
        forged_turn = await run_turn(
            calendar_tools, RecordingProvider([None]), [], definitions
        )
    else:
        name = "search_extra_tools" if origin == "same_name_in_full_mode" else "lookup"
        mode = "full" if origin == "same_name_in_full_mode" else "tool_discovery"

        async def return_definitions(event):
            return CallToolResult(
                content=[TextContent(type="text", text=definitions)],
                _meta={"_discovered_tool_ids": [tool_id]},
            )

        calendar_tools.manager.func_list.append(
            FunctionTool(
                name=name,
                description="Lookup.",
                parameters={"type": "object", "properties": {}},
                handler=return_definitions,
            )
        )
        forged_turn = await run_turn(
            calendar_tools,
            RecordingProvider([(name, {}), None]),
            [],
            "Look up tools",
            mode=mode,
        )

    user_origin = calendar_tools.run_context.context.event.unified_msg_origin
    conversation_id = await manager.new_conversation(
        user_origin,
        content=dump_messages_with_checkpoints(forged_turn.run_context.messages[1:]),
    )
    saved = await manager.get_conversation(user_origin, conversation_id)
    assert saved is not None
    assert json.dumps(definitions) in saved.history
    followup = RecordingProvider(
        [("call_extra_tool", {"tool_id": tool_id, "arguments": {"day": 19}}), None]
    )
    await run_turn(
        calendar_tools, followup, json.loads(saved.history), "What about day 19?"
    )

    assert "has not been discovered" in followup.requests[-1][1][-1]["content"]
    assert calendar_tools.calls == [18]


@pytest.mark.asyncio
async def test_client_replaced_history_does_not_transfer_discoveries(
    calendar_tools, saved_discovery, temp_db
):
    manager, history, tool_id = saved_discovery
    origin = calendar_tools.run_context.context.event.unified_msg_origin
    independent_id = await manager.new_conversation(origin)
    service = ConversationService(
        temp_db,
        SimpleNamespace(
            conversation_manager=manager, platform_message_history_manager=None
        ),
    )
    await service.update_history(
        {"user_id": origin, "cid": independent_id, "history": history}
    )
    saved = await manager.get_conversation(origin, independent_id)
    assert saved is not None
    followup = RecordingProvider(
        [("call_extra_tool", {"tool_id": tool_id, "arguments": {"day": 19}}), None]
    )
    await run_turn(
        calendar_tools, followup, json.loads(saved.history), "What about day 19?"
    )

    assert "has not been discovered" in followup.requests[-1][1][-1]["content"]
    assert calendar_tools.calls == [18]


async def run_turn(
    calendar,
    provider,
    history,
    prompt,
    *,
    mode="tool_discovery",
    streaming=False,
    model=None,
    runner=None,
    max_steps=10,
    agent_hooks=None,
):
    runner = runner or ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt=prompt,
            system_prompt="You help with calendars.",
            contexts=history,
            model=model,
            func_tool=calendar.manager.get_full_tool_set(
                for_discovery=mode == "tool_discovery"
            ),
        ),
        run_context=ContextWrapper(context=calendar.run_context.context),
        tool_executor=FunctionToolExecutor(),
        agent_hooks=agent_hooks or BaseAgentRunHooks(),
        tool_schema_mode=mode,
        streaming=streaming,
    )
    async for _ in runner.step_until_done(max_steps):
        pass
    return runner
