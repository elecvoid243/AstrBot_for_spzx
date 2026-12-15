"""Delivery tracking through ordinary ChatUI, history and trusted session tools."""

import asyncio
import json

import pytest
from jsonschema import Draft202012Validator

from astrbot.builtin_stars.session_messages.tools import (
    CreateChatSessionTool,
    ListChatSessionsTool,
    ReadChatSessionTool,
    SendChatMessageTool,
)
from astrbot.core.provider.entities import LLMResponse
from tests.test_chat_session_creation import creation as creation
from tests.test_chat_session_inbox import send
from tests.test_chat_session_messages import (
    account_dashboard as account_dashboard,
)
from tests.test_chat_session_messages import (
    fake_core_lifecycle as fake_core_lifecycle,
)
from tests.test_chat_session_messages import (
    messaging as messaging,
)
from tests.test_chat_session_messages import (
    ordinary_chat as ordinary_chat,
)
from tests.test_chat_session_messages import (
    start_chat,
    tool_call,
    wait_until,
)


@pytest.mark.asyncio
async def test_read_follows_the_consuming_run_after_the_target_changes_turns(creation):
    """M21 an unattended first message has a durable result independent of newer history.

    Args:
        creation: Trusted sender, real SQLite and controlled ChatUI execution.
    """
    m, context, invoke = creation
    result = await invoke({"title": "Review", "text": "first assignment"})
    target = result["session_id"]
    m.ids.append(target)
    first = result["send"]
    creation_schema = CreateChatSessionTool().debug_output_contract
    assert creation_schema
    Draft202012Validator(creation_schema).validate(result)
    await wait_until(lambda: not m.service.chat_runs_by_session)
    read = ReadChatSessionTool()
    raw = await read.call(context, session_id=target, message_id=first["message_id"])
    assert isinstance(raw, str) and raw.startswith("{"), raw
    page = json.loads(raw)
    receipt = page["receipt"]
    assert receipt["inbox_status"] == "consumed"
    assert receipt["processing_status"] == "completed"
    assert receipt["processing_run_id"] == first["run_id"]
    assert receipt["input_message_id"] == first["input_message_id"]
    assert receipt["result_message_id"] == page["last_message_id"]
    send_schema = SendChatMessageTool().debug_output_contract
    assert send_schema
    Draft202012Validator(send_schema).validate(receipt)
    foreign = await m.db.create_platform_session(creator=m.foreign["resource_owner"])
    denied = await read.call(
        context, session_id=foreign.session_id, message_id=first["message_id"]
    )
    assert isinstance(denied, str) and denied.startswith("error:")
    assert first["message_id"] not in denied
    assert page["messages"][0]["agent_source"]["message_id"] == first["message_id"]
    await start_chat(m, target, "later unrelated work")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    raw = await read.call(
        context,
        session_id=target,
        run_id=first["run_id"],
        before_id=receipt["result_message_id"],
        limit=1,
    )
    assert isinstance(raw, str)
    older = json.loads(raw)
    assert older["receipt"] == receipt
    assert older["last_message_id"] > receipt["result_message_id"]
    assert older["messages"][0]["message_id"] == first["input_message_id"]


@pytest.mark.asyncio
async def test_multiple_follow_ups_track_one_main_run_through_a_choice(creation):
    """M26 input collectors ending cannot complete either assignment.

    Args:
        creation: Authenticated sender and real main execution with a blocking choice.
    """
    from astrbot.builtin_stars.ask_user_choice.ask_user_choice_tool import (
        AskUserChoiceTool,
    )
    from astrbot.core.tools.interactive_choice_registry import registry
    from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin

    m, context, _ = creation
    source, target = m.ids
    m.context.add_llm_tools(AskUserChoiceTool())
    started = asyncio.Event()
    submit = asyncio.Event()
    finishing = asyncio.Event()
    finish = asyncio.Event()
    provider = m.providers["gpt-mini"]

    async def respond(kwargs):
        if len(provider.calls) == 1:
            started.set()
            await asyncio.wait_for(submit.wait(), 10)
            return tool_call("list_chat_sessions", {})
        if len(provider.calls) == 2:
            return tool_call(
                "ask_user_choice",
                {
                    "prompt": "Proceed?",
                    "options": [
                        {"id": "yes", "label": "Yes"},
                        {"id": "no", "label": "No"},
                    ],
                },
            )
        finishing.set()
        await asyncio.wait_for(finish.wait(), 10)
        return LLMResponse(role="assistant", completion_text="Both handled")

    provider.respond = respond
    run_id = await start_chat(m, target, "start")
    await asyncio.wait_for(started.wait(), 10)
    read = ReadChatSessionTool()
    umo = build_webchat_unified_msg_origin(
        await m.db.get_platform_session_by_id(target)
    )
    try:
        receipts = [
            json.loads(await send(context, target, text, text))
            for text in ("first task", "second task")
        ]
        assert len({r["run_id"] for r in receipts} | {run_id}) == 3
        for receipt in receipts:
            assert receipt["processing_status"] == "queued"
            assert receipt["processing_run_id"] is None
        submit.set()
        await wait_until(lambda: registry.find_pending_by_umo(umo) is not None)
        pending = registry.find_pending_by_umo(umo)
        assert pending is not None
        raw = await ListChatSessionsTool().call(context)
        assert isinstance(raw, str)
        (row,) = json.loads(raw)["sessions"]
        assert row["session_status"] == "waiting_for_user"
        for item in receipts:
            raw = await read.call(
                context, session_id=target, message_id=item["message_id"]
            )
            assert isinstance(raw, str)
            page = json.loads(raw)
            current = page["receipt"]
            assert current["processing_status"] == "waiting_for_user"
            assert current["processing_run_id"] == run_id
            assert current["run_id"] == item["run_id"]
            assert current["inbox_status"] == "consumed"
            saved = next(
                r
                for r in page["messages"]
                if r["message_id"] == item["input_message_id"]
            )
            assert saved["agent_source"]["session_id"] == source
            assert saved["agent_source"]["message_id"] == item["message_id"]
            assert item["message_id"] in json.dumps(provider.calls[1]["contexts"])
        registry.resolve(pending.request_id, {"choice_id": "yes", "free_text": ""})
        await asyncio.wait_for(finishing.wait(), 10)
        raw = await read.call(
            context, session_id=target, message_id=receipts[0]["message_id"]
        )
        assert isinstance(raw, str)
        assert json.loads(raw)["receipt"]["processing_status"] == "running"
    finally:
        submit.set()
        finish.set()
        if pending := registry.find_pending_by_umo(umo):
            registry.remove(pending.request_id)
    await wait_until(lambda: not m.service.chat_runs_by_session)
    for item in receipts:
        raw = await read.call(context, session_id=target, message_id=item["message_id"])
        assert isinstance(raw, str)
        page = json.loads(raw)
        assert page["session_status"] == "idle"
        assert page["receipt"]["processing_status"] == "completed"
        assert page["receipt"]["processing_run_id"] == run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
async def test_terminal_outcome_requires_a_confirmed_delivery(creation, outcome):
    """A later provider fault or human stop ends only an acknowledged assignment.

    Args:
        creation: Sender and target without an attached target browser.
        outcome: Error response or stop during the second model request.
    """
    m, context, _ = creation
    source, target = m.ids
    entered = asyncio.Event()
    respond_first = asyncio.Event()
    next_request = asyncio.Event()
    respond_last = asyncio.Event()

    async def respond(kwargs):
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(respond_first.wait(), 10)
            return tool_call("list_chat_sessions", {})
        next_request.set()
        await asyncio.wait_for(respond_last.wait(), 10)
        return LLMResponse(role="err", completion_text="provider fault")

    m.providers["gpt-mini"].respond = respond
    read = ReadChatSessionTool()
    try:
        sent = json.loads(await send(context, target, "delegated", "outcome"))
        args = {"session_id": target, "message_id": sent["message_id"]}
        await asyncio.wait_for(entered.wait(), 10)
        raw = await read.call(context, **args)
        assert isinstance(raw, str)
        unknown = json.loads(raw)["receipt"]
        assert unknown["processing_status"] == "unknown"
        assert unknown["processing_run_id"] is None
        respond_first.set()
        await asyncio.wait_for(next_request.wait(), 10)
        if outcome == "cancelled":
            stopped = await m.client.post(
                f"/api/v1/chat/sessions/{target}/stop", headers=m.headers
            )
            assert stopped.status_code == 200
    finally:
        respond_first.set()
        respond_last.set()
    await wait_until(lambda: not m.service.chat_runs_by_session)
    raw = await read.call(context, **args)
    assert isinstance(raw, str)
    receipt = json.loads(raw)["receipt"]
    assert receipt["processing_status"] == outcome
    assert receipt["processing_run_id"] == sent["run_id"]
    other = await read.call(context, session_id=source, message_id=sent["message_id"])
    assert isinstance(other, str)
    assert json.loads(other)["receipt"] == {"processing_status": "unavailable"}
