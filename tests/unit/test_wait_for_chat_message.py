"""Behavior of ChatUI's blocking message wait and follow-up delivery."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.builtin_stars.session_messages.tools import WaitForChatMessageTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.base import AgentState
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor

pytestmark = pytest.mark.asyncio


@pytest.fixture
def waiting_context():
    runner = ToolLoopAgentRunner()
    runner._state = AgentState.RUNNING
    runner._abort_signal = asyncio.Event()
    runner._follow_up_event = asyncio.Event()
    runner._uncaptured_user_input = False
    runner._chat_message_waiters = 0
    runner._chat_message_arrivals = {}
    runner._chat_message_user_arrived = False
    runner._pending_follow_ups = []
    runner._all_follow_ups = []
    runner._follow_up_seq = 0
    runner._pending_system_notices = []
    event = object()
    runner.run_context = SimpleNamespace(context=SimpleNamespace(event=event))
    service = SimpleNamespace(list_message_sessions=AsyncMock(return_value=[]))
    agent = SimpleNamespace(
        context=SimpleNamespace(session_message_service=service),
        event=event,
        extra={"main_agent_runner": runner},
    )
    return runner, SimpleNamespace(context=agent)


async def test_pending_agent_and_user_messages_are_delivered_once(waiting_context):
    runner, context = waiting_context
    runner.follow_up(message_text="agent says hello", agent_message=True)
    runner.follow_up(message_text="human instruction")

    result = json.loads(await WaitForChatMessageTool().call(context))
    assert result == {
        "status": "message",
        "agent_message": True,
        "user_input": True,
        "matched_count": 1,
        "matches": [],
    }
    # Waiting only reports readiness: normal delivery preserves order and ownership.
    content = runner._merge_follow_up_notice("tool status")
    assert content.index("1. Agent: agent says hello") < content.index(
        "2. Human: human instruction"
    )
    assert "Agent:" in content and "Human:" in content
    assert runner._merge_follow_up_notice("next") == "next"


@pytest.mark.parametrize("is_agent", [True, False])
async def test_input_arriving_during_wait_wakes_with_appropriate_status(
    waiting_context, is_agent
):
    runner, context = waiting_context
    task = asyncio.create_task(
        WaitForChatMessageTool().call(context, timeout_seconds=1)
    )
    await asyncio.sleep(0)
    assert not task.done()
    runner.follow_up(message_text="arrived", agent_message=is_agent)
    result = json.loads(await asyncio.wait_for(task, 0.5))
    assert result == {
        "status": "message" if is_agent else "user_input",
        "agent_message": is_agent,
        "user_input": not is_agent,
        "matched_count": int(is_agent),
        "matches": [],
    }
    assert "arrived" in runner._merge_follow_up_notice("result")


async def test_timeout_does_not_stop_runner_and_later_input_is_received(
    waiting_context,
):
    runner, context = waiting_context
    assert json.loads(
        await WaitForChatMessageTool().call(context, timeout_seconds=1)
    ) == {"status": "timeout", "matched_count": 0, "matches": []}
    assert not runner.done()
    runner.follow_up(message_text="late reply", agent_message=True)
    assert (
        json.loads(await WaitForChatMessageTool().call(context))["status"] == "message"
    )


async def test_cancellation_propagates_and_next_wait_still_works(waiting_context):
    runner, context = waiting_context
    task = asyncio.create_task(
        WaitForChatMessageTool().call(context, timeout_seconds=30)
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    runner.follow_up(message_text="after cancel", agent_message=True)
    assert (
        json.loads(await WaitForChatMessageTool().call(context))["status"] == "message"
    )


async def test_non_chat_context_cannot_wait(waiting_context):
    _, context = waiting_context
    context.context.extra.clear()
    result = await WaitForChatMessageTool().call(context)
    assert result.startswith("error:")


async def test_wait_manages_its_own_timeout_through_executor(waiting_context):
    runner, context = waiting_context
    run_context = ContextWrapper(context=context.context, tool_call_timeout=0.01)

    async def deliver():
        await asyncio.sleep(0.05)
        runner.follow_up(message_text="reply", agent_message=True)

    delivery = asyncio.create_task(deliver())
    results = [
        result
        async for result in FunctionToolExecutor._execute_local(
            WaitForChatMessageTool(), run_context, timeout_seconds=1
        )
    ]
    await delivery
    assert json.loads(results[0].content[0].text)["status"] == "message"


@pytest.mark.parametrize("value", [0, 3601, -1, True, 1.5, "30"])
async def test_rejects_invalid_timeout(waiting_context, value):
    _, context = waiting_context
    result = await WaitForChatMessageTool().call(context, timeout_seconds=value)
    assert result.startswith("error:")


async def test_remote_filter_requires_support_before_waiting(waiting_context):
    _, context = waiting_context
    result = await WaitForChatMessageTool().call(
        context, from_target_ids=["remote:binding:revision:B"]
    )
    assert isinstance(result, str) and "unsupported" in result


@pytest.mark.parametrize("human", [False, True])
async def test_timeout_and_user_input_while_checking_sources(waiting_context, human):
    runner, context = waiting_context
    started = asyncio.Event()
    finished = asyncio.Event()

    async def delayed_check(event):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    context.context.context.session_message_service.list_message_sessions = (
        delayed_check
    )
    task = asyncio.create_task(
        WaitForChatMessageTool().call(
            context, timeout_seconds=30 if human else 1, from_target_ids=["local:B"]
        )
    )
    await asyncio.wait_for(started.wait(), 2)
    if human:
        runner.follow_up(message_text="change of plans")
    raw = await asyncio.wait_for(task, 2)
    assert isinstance(raw, str)
    result = json.loads(raw)
    assert result["status"] == ("user_input" if human else "timeout")
    assert finished.is_set()
