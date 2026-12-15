"""ChatUI delivery retries through trusted tools, visible history and model input."""

import asyncio
import json

import pytest

from astrbot.builtin_stars.session_messages.tools import SendChatMessageTool
from astrbot.core.agent.tool import current_tool_invocation
from astrbot.core.provider.entities import LLMResponse
from tests.test_chat_session_creation import creation as creation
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
    read_run_timeline,
    start_chat,
    tool_call,
    wait_until,
)


async def send(context, target, text, identity):
    """Invoke a real local tool under a task-local, server-issued identity.

    Args:
        context: Authenticated sender execution.
        target: Owned ordinary ChatUI session.
        text: Message payload.
        identity: Stable trusted invocation ID across attempts.

    Returns:
        Raw tool response, including any explicit rejection.
    """
    token = current_tool_invocation.set(identity)
    try:
        result = await SendChatMessageTool().call(context, session_id=target, text=text)
        assert isinstance(result, str)
        return result
    finally:
        current_tool_invocation.reset(token)


async def incoming_messages(m, target):
    """Read only deliveries visible to the recipient through ordinary history.

    Args:
        m: Account-scoped ChatUI runtime.
        target: Session being inspected.

    Returns:
        Incoming Agent rows in display order.
    """
    response = await m.client.get(f"/api/v1/chat/sessions/{target}", headers=m.headers)
    history = response.json()["data"]["history"]
    return [row for row in history if row["content"].get("agent_source")]


@pytest.mark.asyncio
async def test_concurrent_retries_share_the_last_send_and_one_input(creation):
    """M17 retries receive the accepted identity even after the last send.

    Args:
        creation: Trusted sender, real ChatUI and controlled recipient.
    """
    m, context, _ = creation
    source, target = m.ids
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 1
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(m.user["resource_owner"]))
    try:
        responses = await asyncio.gather(
            *(send(context, target, "unique dispatch", "retry") for _ in range(3))
        )
        await wait_until(lambda: not m.service.chat_runs_by_session)
        assert all(not item.startswith("error:") for item in responses), responses
        receipts = [json.loads(item) for item in responses]
        first = receipts[0]
        frames = await read_run_timeline(live, target, first["run_id"])
    finally:
        await live.aclose()

    assert {item["message_id"] for item in receipts} == {first["message_id"]}
    assert {item["input_message_id"] for item in receipts} == {
        first["input_message_id"]
    }
    assert "limit reached" in await send(context, target, "over budget", "another")
    incoming = await incoming_messages(m, target)
    assert [row["id"] for row in incoming] == [first["input_message_id"]]
    provenance = incoming[0]["content"]["agent_source"]
    assert provenance["message_id"] == first["message_id"]
    assert provenance["session_id"] == source
    # Typing announcements carry only a run ID and do not render an input.
    assert [
        frame["data"]["input_message"]["id"]
        for frame in frames
        if frame["type"] == "run_started" and frame["data"].get("input_message")
    ] == [first["input_message_id"]]
    calls = m.providers["gpt-mini"].calls
    assert len(calls) == 1
    model_input = json.dumps(calls[0]["contexts"])
    assert model_input.count("unique dispatch") == 1
    assert source in model_input and first["message_id"] in model_input


@pytest.mark.asyncio
async def test_lost_receipt_replays_by_identity_and_not_by_body(creation):
    """M17 a retry finds the original history entry while a fresh send costs one slot.

    Args:
        creation: Trusted sender, real ChatUI and controlled recipient.
    """
    m, context, _ = creation
    target = m.ids[1]
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 2
    # Lose the receipt. The recipient's saved input is the independent witness.
    await send(context, target, "repeatable body", "first")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    (saved,) = await incoming_messages(m, target)
    replay = json.loads(await send(context, target, "repeatable body", "first"))
    assert replay["input_message_id"] == saved["id"]
    assert replay["message_id"] == saved["content"]["agent_source"]["message_id"]
    conflict = await send(context, target, "changed body", "first")
    assert conflict.startswith("error:"), conflict
    fresh = json.loads(await send(context, target, "repeatable body", "second"))
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert fresh["message_id"] != replay["message_id"]
    assert fresh["sequence"] > replay["sequence"]
    rows = await incoming_messages(m, target)
    assert [row["id"] for row in rows] == [saved["id"], fresh["input_message_id"]]
    assert all(
        row["content"]["message"] == [{"type": "plain", "text": "repeatable body"}]
        for row in rows
    )
    calls = m.providers["gpt-mini"].calls
    assert len(calls) == 2
    assert "changed body" not in json.dumps(calls)
    for call, receipt in zip(calls, (replay, fresh), strict=True):
        assert receipt["message_id"] in json.dumps(call["contexts"])


@pytest.mark.asyncio
async def test_first_message_retry_keeps_one_delivery_and_rejects_changes(creation):
    """A creation retry must identify the same inbox entry even after consumption.

    Args:
        creation: Trusted sender, real ChatUI and controlled recipient.
    """
    m, context, invoke = creation
    payload = {"title": "Review", "text": "initial assignment"}
    result = await invoke(payload, "create")
    target = result["session_id"]
    m.ids.append(target)
    await wait_until(lambda: not m.service.chat_runs_by_session)
    replay = await invoke(payload, "create")
    assert replay["session_id"] == target
    assert replay["send"]["message_id"] == result["send"]["message_id"]
    conflict = await invoke({**payload, "text": "replacement"}, "create")
    assert isinstance(conflict, str) and conflict.startswith("error:"), conflict
    (saved,) = await incoming_messages(m, target)
    assert saved["id"] == replay["send"]["input_message_id"]
    assert (
        saved["content"]["agent_source"]["message_id"] == replay["send"]["message_id"]
    )
    assert saved["content"]["message"] == [
        {"type": "plain", "text": "initial assignment"}
    ]
    (call,) = m.providers["gpt-mini"].calls
    assert "initial assignment" in json.dumps(call["contexts"])
    next_receipt = json.loads(await send(context, target, "continuation", "next"))
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert next_receipt["sequence"] > replay["send"]["sequence"]


@pytest.mark.asyncio
async def test_full_inbox_rejects_without_publication_or_charge(creation, monkeypatch):
    """M28 hold one pending delivery until the recipient's next input boundary.

    Args:
        creation: Trusted sender, real ChatUI and controlled recipient.
        monkeypatch: Shrink the inbox to exercise saturation with one message.
    """
    m, context, _ = creation
    target = m.ids[1]
    monkeypatch.setattr(
        "astrbot.dashboard.services.chat_service.SESSION_INBOX_CAPACITY", 1
    )
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 2
    entered = asyncio.Event()
    release = asyncio.Event()

    async def respond(kwargs):
        if not entered.is_set():
            entered.set()
            await asyncio.wait_for(release.wait(), 10)
            return tool_call("list_chat_sessions", {})
        return LLMResponse(role="assistant", completion_text="Processed")

    provider = m.providers["gpt-mini"]
    provider.respond = respond
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(m.user["resource_owner"]))
    try:
        run = await start_chat(m, target, "begin work")
        await asyncio.wait_for(entered.wait(), 10)
        first = json.loads(await send(context, target, "queued input", "pending"))
        assert first["status"] == "accepted_follow_up"
        rejected = await send(context, target, "overflow input", "overflow")
        assert rejected.startswith("error:") and "inbox is full" in rejected, rejected
        retry = json.loads(await send(context, target, "queued input", "pending"))
        assert retry["message_id"] == first["message_id"]
        release.set()
        frames = await read_run_timeline(live, target, run)
    finally:
        release.set()
        await live.aclose()

    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert "queued input" in json.dumps(provider.calls[-1]["contexts"])
    # Typing announcements carry only a run ID and do not render an input.
    assert [
        frame["data"]["input_message"]["id"]
        for frame in frames
        if frame["type"] == "run_started"
        and frame["data"].get("input_message")
        and frame["message_id"] != run
    ] == [first["input_message_id"]]
    # The consumed slot and the sender's final credit must both be available.
    after = json.loads(await send(context, target, "after drain", "new"))
    assert after["status"] == "accepted", after
    await wait_until(lambda: not m.service.chat_runs_by_session)
    rows = await incoming_messages(m, target)
    assert [row["id"] for row in rows] == [
        first["input_message_id"],
        after["input_message_id"],
    ]
    assert "after drain" in json.dumps(provider.calls[-1]["contexts"])
    assert "overflow input" not in json.dumps([rows, frames, provider.calls])
