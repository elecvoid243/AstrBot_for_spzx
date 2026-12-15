"""Silent delivery through the ordinary ChatUI tools and provider pipeline."""

import asyncio
import json

import pytest
from jsonschema import Draft202012Validator

from astrbot.builtin_stars.ask_user_choice.ask_user_choice_tool import AskUserChoiceTool
from astrbot.builtin_stars.session_messages.tools import (
    ReadChatSessionTool,
    SendChatMessageTool,
    WaitForChatMessageTool,
)
from astrbot.core.agent.tool import current_tool_invocation
from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.tools.interactive_choice_registry import registry
from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin
from tests.test_chat_session_creation import creation as creation
from tests.test_chat_session_inbox import incoming_messages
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
from tests.test_chat_session_recovery import delivery, reopen
from tests.test_remote_chat_connections import (
    connected_instances as connected_instances,
)
from tests.test_remote_chat_creation import remote_tools as remote_tools


@pytest.mark.asyncio
async def test_silent_progress_is_idle_until_the_next_human_turn(creation):
    """M09 two progress notes are visible immediately and cost no model calls.

    Args:
        creation: Trusted source, isolated history and ordinary recipient.
    """
    m, context, _ = creation
    target = m.ids[1]
    tool = SendChatMessageTool()
    read = ReadChatSessionTool()
    receipts = []
    for text in ("first progress", "second progress"):
        sent = await tool.call(
            context, session_id=target, text=text, delivery_mode="queue"
        )
        assert isinstance(sent, str) and sent.startswith("{"), sent
        receipt = json.loads(sent)
        assert receipt["status"] == "accepted"
        assert receipt["delivery_mode"] == "queue"
        assert receipt["inbox_status"] == "pending"
        assert receipt["processing_status"] == "queued"
        assert receipt["processing_run_id"] is None
        assert tool.debug_output_contract
        Draft202012Validator(tool.debug_output_contract).validate(receipt)
        receipts.append(receipt)
    rows = await incoming_messages(m, target)
    assert [row["id"] for row in rows] == [r["input_message_id"] for r in receipts]
    assert [row["content"]["delivery_mode"] for row in rows] == ["queue", "queue"]
    result = await read.call(
        context, session_id=target, message_id=receipts[0]["message_id"]
    )
    assert isinstance(result, str)
    page = json.loads(result)
    assert not page["is_running"] and not page["active_run_ids"]
    assert page["receipt"] == receipts[0]
    wait = (
        m.context.get_llm_tool_manager()
        .get_full_tool_set()
        .get_tool("wait_for_chat_sessions")
    )
    assert wait is not None
    for note in receipts:
        result = await wait.call(
            context,
            targets=[
                {"target_id": "local:" + target, "message_id": note["message_id"]}
            ],
            timeout_seconds=0,
        )
        assert isinstance(result, str)
        assert json.loads(result)["targets"][0]["status"] == "queued"
    assert not m.providers["gpt-mini"].calls

    run_id = await start_chat(m, target, "read progress")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    (call,) = m.providers["gpt-mini"].calls
    body = json.dumps(call["contexts"])
    assert (
        body.index("first progress")
        < body.index("second progress")
        < body.index("read progress")
    )
    for receipt in receipts:
        assert body.count(receipt["message_id"]) == 1
        raw = await read.call(
            context, session_id=target, message_id=receipt["message_id"]
        )
        assert isinstance(raw, str)
        observed = json.loads(raw)["receipt"]
        assert observed["processing_status"] == "completed"
        assert observed["processing_run_id"] == run_id
        result = await wait.call(
            context,
            targets=[
                {"target_id": "local:" + target, "message_id": receipt["message_id"]}
            ],
            timeout_seconds=0,
        )
        assert isinstance(result, str)
        (tracked,) = json.loads(result)["targets"]
        assert tracked["status"] == "completed"
        assert tracked["processing_run_id"] == run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("multiple_sources", [False, True])
async def test_human_turn_keeps_queued_reply_budgets_separate(
    creation, multiple_sources
):
    """Earlier progress can fund explicit replies but cannot own a new human task.

    Args:
        creation: Ordinary ChatUI sender, recipient and controlled provider.
        multiple_sources: Deliver another independent report before the new turn.
    """
    m, context, _ = creation
    source, recipient = m.ids
    for _ in range(2):
        session = await m.db.create_platform_session(creator=m.user["resource_owner"])
        m.ids.append(session.session_id)
    worker, destination = m.ids[2:]
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 2
    sent = await SendChatMessageTool().call(
        context, session_id=recipient, text="earlier progress", delivery_mode="queue"
    )
    assert isinstance(sent, str)
    reference = json.loads(sent)["message_id"]
    outcomes = []
    requests = [
        {"session_id": destination, "text": "new task"},
        {
            "session_id": source,
            "text": "explicit reply",
            "reply_to_message_id": reference,
        },
        {
            "session_id": source,
            "text": "old overflow",
            "reply_to_message_id": reference,
        },
        {"session_id": destination, "text": "second task"},
        {"session_id": destination, "text": "new overflow"},
    ]

    async def respond(kwargs):
        messages = kwargs["contexts"]
        results = [row["content"] for row in messages if row["role"] == "tool"]
        if "independent worker" in json.dumps(messages):
            if not results:
                return tool_call(
                    "send_chat_message",
                    {
                        "session_id": recipient,
                        "text": "another report",
                        "delivery_mode": "queue",
                    },
                )
        elif len(results) < len(requests):
            return tool_call(
                "send_chat_message",
                {**requests[len(results)], "delivery_mode": "queue"},
            )
        else:
            outcomes.extend(results)
        return LLMResponse(role="assistant", completion_text="done")

    m.providers["gpt-mini"].respond = respond
    if multiple_sources:
        await start_chat(m, worker, "independent worker")
        await wait_until(lambda: not m.service.chat_runs_by_session)
    assert len(await incoming_messages(m, recipient)) == (2 if multiple_sources else 1)
    await start_chat(m, recipient, "begin a new human task")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert len(outcomes) == 5
    for index in (0, 1, 3):
        assert outcomes[index].startswith("{"), outcomes
        assert json.loads(outcomes[index])["status"] == "accepted"
    for index in (2, 4):
        assert "limit reached (2 sends)" in outcomes[index]
    assert [
        row["content"]["message"][0]["text"]
        for row in await incoming_messages(m, destination)
    ] == ["new task", "second task"]
    (reply,) = await incoming_messages(m, source)
    assert reply["content"]["message"][0]["text"] == "explicit reply"


@pytest.mark.asyncio
async def test_queued_progress_survives_restart_and_precedes_auto(
    creation, ordinary_chat, monkeypatch, tmp_path
):
    """The next auto request opens one run, keeping the original inbox order.

    Args:
        creation: Original trusted sender and selected provider.
        ordinary_chat: Account and SQLite database reused across restarts.
        monkeypatch: Production pipeline isolation.
        tmp_path: Adapter storage.
    """
    m, context, _ = creation
    sender, target = m.ids
    provider = m.providers["gpt-mini"]
    sent = await SendChatMessageTool().call(
        context, session_id=target, text="quiet before restart", delivery_mode="queue"
    )
    assert isinstance(sent, str)
    note = json.loads(sent)
    async with reopen(ordinary_chat, monkeypatch, tmp_path, provider) as reopened:
        restored = await delivery(
            reopened, sender, target, message_id=note["message_id"]
        )
        assert restored == note
        assert not provider.calls
        trigger = await delivery(reopened, sender, target)
        assert trigger["delivery_mode"] == "auto"
        await wait_until(lambda: not reopened.service.chat_runs_by_session)
        (call,) = provider.calls
        body = json.dumps(call["contexts"])
        assert body.index("quiet before restart") < body.index("resume item 0")
        for receipt in (note, trigger):
            assert body.count(receipt["message_id"]) == 1
            tracked = await delivery(
                reopened, sender, target, message_id=receipt["message_id"]
            )
            assert tracked["processing_run_id"] == trigger["run_id"]
            assert tracked["processing_status"] == "completed"
        assert [row["id"] for row in await incoming_messages(reopened, target)] == [
            note["input_message_id"],
            trigger["input_message_id"],
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("human", [False, True])
async def test_silent_update_wakes_only_agent_waits(creation, monkeypatch, human):
    """M10 a real Agent wait wakes, but only a person can resolve a choice.

    Args:
        creation: Ordinary sender, provider, and recipient.
        monkeypatch: Observe entry to the production wait tool.
        human: Wait for a person or for another Agent's message.
    """
    m, context, _ = creation
    target = m.ids[1]
    m.context.add_llm_tools(AskUserChoiceTool())
    provider = m.providers["gpt-mini"]
    waiting = asyncio.Event()
    original = WaitForChatMessageTool.call

    async def observe(tool, caller, **kwargs):
        waiting.set()
        return await original(tool, caller, **kwargs)

    monkeypatch.setattr(WaitForChatMessageTool, "call", observe)

    async def respond(kwargs):
        if len(provider.calls) == 1:
            if human:
                return tool_call(
                    "ask_user_choice",
                    {
                        "prompt": "Approve?",
                        "options": [
                            {"id": "yes", "label": "Yes"},
                            {"id": "no", "label": "No"},
                        ],
                    },
                )
            return tool_call(
                "wait_for_chat_message",
                {"timeout_seconds": 30, "from_target_ids": ["local:" + m.ids[0]]},
            )
        return LLMResponse(role="assistant", completion_text="acknowledged")

    provider.respond = respond
    run_id = await start_chat(m, target, "wait for an update")
    umo = build_webchat_unified_msg_origin(
        await m.db.get_platform_session_by_id(target)
    )
    if human:
        await wait_until(lambda: registry.find_pending_by_umo(umo) is not None)
    else:
        await asyncio.wait_for(waiting.wait(), 10)
    sent = await SendChatMessageTool().call(
        context, session_id=target, text="yes from worker", delivery_mode="queue"
    )
    assert isinstance(sent, str) and sent.startswith("{"), sent
    note = json.loads(sent)
    assert note["status"] == "accepted_follow_up"
    if human:
        choice = registry.find_pending_by_umo(umo)
        assert choice is not None and not choice.future.done()
        assert note["inbox_status"] == "pending"
        assert len(provider.calls) == 1
        registry.resolve(
            choice.request_id, {"choice_id": "no", "free_text": "human veto"}
        )
    await wait_until(lambda: not m.service.chat_runs_by_session)
    first, second = provider.calls
    assert "yes from worker" not in json.dumps(first["contexts"])
    content = json.dumps(second["contexts"])
    assert content.count("yes from worker") == 1
    assert ("human veto" if human else "agent_message") in content
    if not human:
        answer = next(
            row["content"] for row in second["contexts"] if row["role"] == "tool"
        )
        status, _ = json.JSONDecoder().raw_decode(answer)
        assert status["status"] == "message"
        assert status["matches"] == [
            {"message_id": note["message_id"], "target_id": "local:" + m.ids[0]}
        ]
    raw = await ReadChatSessionTool().call(
        context, session_id=target, message_id=note["message_id"]
    )
    assert isinstance(raw, str)
    assert json.loads(raw)["receipt"]["processing_run_id"] == run_id


@pytest.mark.asyncio
async def test_idle_queue_respects_capacity_and_releases_on_consumption(
    creation, monkeypatch
):
    """Silent progress uses inbox space and refuses overflow without charging it.

    Args:
        creation: Trusted execution and real ChatUI with a two-send allowance.
        monkeypatch: Limit the inbox to one pending note.
    """
    m, context, _ = creation
    target = m.ids[1]
    monkeypatch.setattr(
        "astrbot.dashboard.services.chat_service.SESSION_INBOX_CAPACITY", 1
    )
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 2
    tool = SendChatMessageTool()
    # A silent admission needs durable capacity only. Saturating the live
    # transport must not reject it or consume a slot from that transport.
    listener = webchat_queue_mgr._listener_callback
    assert listener is not None
    await webchat_queue_mgr.clear_listener()
    queue = webchat_queue_mgr.get_or_create_queue(target)
    try:
        while not queue.full():
            queue.put_nowait(None)
        first = await tool.call(
            context, session_id=target, text="one", delivery_mode="queue"
        )
        assert isinstance(first, str) and first.startswith("{"), first
        assert json.loads(first)["inbox_status"] == "pending"
    finally:
        while not queue.empty():
            queue.get_nowait()
        webchat_queue_mgr.set_listener(listener)
    rejected = await tool.call(
        context, session_id=target, text="overflow", delivery_mode="queue"
    )
    assert isinstance(rejected, str) and "inbox is full" in rejected
    assert not m.providers["gpt-mini"].calls
    await start_chat(m, target, "check notes")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    next_note = await tool.call(
        context, session_id=target, text="two", delivery_mode="queue"
    )
    assert (
        isinstance(next_note, str)
        and json.loads(next_note)["inbox_status"] == "pending"
    )
    assert [row["id"] for row in await incoming_messages(m, target)] == [
        json.loads(first)["input_message_id"],
        json.loads(next_note)["input_message_id"],
    ]
    assert len(m.providers["gpt-mini"].calls) == 1


@pytest.mark.asyncio
async def test_queue_contract_rejects_invalid_modes_and_conflicting_retries(creation):
    """Defaults remain idempotent and a retry cannot change delivery mode.

    Args:
        creation: Trusted ordinary execution with an unused send budget.
    """
    m, context, _ = creation
    tool = SendChatMessageTool()
    args = {"session_id": m.ids[1], "text": "ordinary input"}
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 1
    for invalid in ("later", "", None, True, []):
        rejected = await tool.call(context, delivery_mode=invalid, **args)
        assert isinstance(rejected, str) and rejected.startswith("error: delivery_mode")
    token = current_tool_invocation.set("ordinary")
    try:
        default = await tool.call(context, **args)
        explicit = await tool.call(context, delivery_mode="auto", **args)
        conflict = await tool.call(context, delivery_mode="queue", **args)
    finally:
        current_tool_invocation.reset(token)
    assert isinstance(default, str) and isinstance(explicit, str)
    assert json.loads(default)["message_id"] == json.loads(explicit)["message_id"]
    assert json.loads(default)["delivery_mode"] == "auto"
    assert isinstance(conflict, str) and conflict.startswith("error:")
    assert tool.debug_output_contract
    validator = Draft202012Validator(tool.debug_output_contract)
    assert not validator.is_valid({**json.loads(default), "delivery_mode": "later"})
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert len(m.providers["gpt-mini"].calls) == 1


@pytest.mark.asyncio
async def test_unnegotiated_remote_queue_never_falls_back_to_auto(
    remote_tools, monkeypatch
):
    """An existing binding without a queue capability receives no write.

    Args:
        remote_tools: Two ordinary dashboards connected with a real credential.
        monkeypatch: Emulate a peer advertising only the legacy channel fields.
    """
    (local, remote, _), context, bindings, _ = remote_tools
    service = local[1].asgi_app.state.services.remote_chat
    original = service.read_connection

    async def legacy(*args, **kwargs):
        result = await original(*args, **kwargs)
        if args[2] == "agent/channels":
            return {key: result[key] for key in ("channel_id", "limit")}
        return result

    monkeypatch.setattr(service, "read_connection", legacy)
    _, _, _, db, admin, _ = remote
    target = await db.create_platform_session(creator=admin["resource_owner"])
    raw = await SendChatMessageTool().call(
        context,
        session_id=target.session_id,
        text="silent remote",
        connection_id=bindings[0]["connection_id"],
        connection_revision=bindings[0]["revision"],
        delivery_mode="queue",
    )
    tasks = list(service.control_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(raw, str) and "does not support queue" in raw
    assert await db.get_platform_message_history("webchat", target.session_id) == []


@pytest.mark.asyncio
async def test_quiet_delivery_arriving_after_runner_exit_stays_queued(creation):
    """A busy recipient can finish between admission and WebChat dispatch.

    Args:
        creation: Isolated WebChat listener and real input collector.
    """
    m, context, _ = creation
    target = m.ids[1]
    provider = m.providers["gpt-mini"]
    entered, finish = asyncio.Event(), asyncio.Event()

    async def respond(kwargs):
        entered.set()
        await finish.wait()
        return LLMResponse(role="assistant", completion_text="finished")

    provider.respond = respond
    current = await start_chat(m, target, "first human turn")
    await asyncio.wait_for(entered.wait(), 10)
    listener = webchat_queue_mgr._listener_callback
    assert listener is not None
    ready, release = asyncio.Event(), asyncio.Event()

    async def delayed(item):
        ready.set()
        await release.wait()
        await listener(item)

    webchat_queue_mgr.set_listener(delayed)
    try:
        sent = await SendChatMessageTool().call(
            context, session_id=target, text="late progress", delivery_mode="queue"
        )
        assert isinstance(sent, str)
        assert json.loads(sent)["status"] == "accepted_follow_up"
        await asyncio.wait_for(ready.wait(), 10)
        finish.set()
        await wait_until(lambda: current not in m.service.chat_runs)
    finally:
        finish.set()
        release.set()
        webchat_queue_mgr.set_listener(listener)
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert len(provider.calls) == 1
    await start_chat(m, target, "read late progress")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert len(provider.calls) == 2
    assert json.loads(sent)["message_id"] in json.dumps(provider.calls[1]["contexts"])


@pytest.mark.asyncio
async def test_reenabling_account_keeps_silent_messages_cancelled(creation):
    """Restoring access cannot revive queued input with no running collector.

    Args:
        creation: Isolated ordinary user and administrator.
    """
    m, context, _ = creation
    target = m.ids[1]
    raw = await SendChatMessageTool().call(
        context,
        session_id=target,
        text="quiet before revocation",
        delivery_mode="queue",
    )
    assert isinstance(raw, str)
    account = f"/api/v1/accounts/{m.user['account_id']}"
    admin = {"Authorization": f"Bearer {m.admin['token']}"}
    for action in ("disable", "enable"):
        response = await m.client.post(f"{account}/{action}", headers=admin)
        assert response.status_code == 200
    observed = await ReadChatSessionTool().call(
        context, session_id=target, message_id=json.loads(raw)["message_id"]
    )
    assert isinstance(observed, str)
    assert json.loads(observed)["receipt"]["inbox_status"] == "cancelled"
    assert not m.providers["gpt-mini"].calls
