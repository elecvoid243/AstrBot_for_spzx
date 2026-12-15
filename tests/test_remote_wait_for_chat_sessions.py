"""Observe directly bound ChatUI sessions through ordinary Agent tools."""

import json

import httpx
import pytest

from astrbot.builtin_stars.session_messages.tools import ListChatSessionsTool
from tests.test_chat_session_creation import (
    account_dashboard as account_dashboard,
)
from tests.test_chat_session_creation import (
    creation as creation,
)
from tests.test_chat_session_creation import (
    fake_core_lifecycle as fake_core_lifecycle,
)
from tests.test_chat_session_creation import (
    messaging as messaging,
)
from tests.test_chat_session_creation import (
    ordinary_chat as ordinary_chat,
)
from tests.test_remote_agent_messages import receiving_chat as receiving_chat
from tests.test_remote_chat_creation import (
    connected_instances as connected_instances,
)
from tests.test_remote_chat_creation import (
    remote_tools as remote_tools,
)


@pytest.mark.asyncio
async def test_legacy_peer_is_not_an_idle_assignment(
    remote_tools, creation, monkeypatch
):
    """An older peer may ignore a snapshot query and only return ordinary history.

    Args:
        creation: Registered ordinary tools on the observing ChatUI instance.
        remote_tools: Second ChatUI instance with a live direct binding.
        monkeypatch: Emulate a peer predating execution waiting at the HTTP boundary.
    """
    m, context, _ = creation
    (_, remote, _), _, _, _ = remote_tools
    await remote[3].create_platform_session(
        remote[4]["resource_owner"], session_id=m.ids[1], display_name="B"
    )
    listed = await ListChatSessionsTool().call(context)
    assert isinstance(listed, str) and listed.startswith("{"), listed
    refs = [
        {"target_id": row["target_id"]}
        for row in json.loads(listed)["sessions"]
        if row["session_id"] == m.ids[1]
    ]
    assert len(refs) == 3
    handle = httpx.ASGITransport.handle_async_request

    async def legacy(self, request):
        response = await handle(self, request)
        if request.url.path.endswith("/history"):
            await response.aread()
            page = response.json()
            page["data"].pop("supports_session_wait", None)
            return httpx.Response(200, json=page)
        return response

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", legacy)
    tool = m.context.get_llm_tool_manager().get_func("wait_for_chat_sessions")
    raw = await tool.call(context, targets=refs, timeout_seconds=0)
    assert isinstance(raw, str) and raw.startswith("{"), raw
    result = json.loads(raw)
    assert result["status"] == "snapshot"
    local, *others = result["targets"]
    assert local["status"] == "idle"
    assert len({item["cursor"] for item in result["targets"]}) == 3
    for item in others:
        assert item["status"] == "unavailable"
        assert item["reason"] == "remote_unsupported"
        assert "last_message_id" not in item


@pytest.mark.asyncio
async def test_mixed_wait_tracks_a_remote_question_and_completion(
    remote_tools, receiving_chat, monkeypatch, tmp_path
):
    """M19–M21 a human choice and a delivery completion each advance one cursor.

    Args:
        remote_tools: Authorized sender with two directly bound instances.
        receiving_chat: Ordinary tools and model on the receiving instance.
        monkeypatch: Isolate optional local model hooks.
        tmp_path: Temporary WebChat data.
    """
    import asyncio

    from astrbot.builtin_stars.ask_user_choice.ask_user_choice_tool import (
        AskUserChoiceTool,
    )
    from astrbot.builtin_stars.session_messages.tools import SendChatMessageTool
    from astrbot.core.provider.entities import LLMResponse
    from astrbot.core.tools.interactive_choice_registry import registry
    from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin
    from tests.test_chat_session_messages import (
        ControlledProvider,
        messaging_runtime,
        start_chat,
        tool_call,
        wait_until,
    )

    (local, remote, requests), context, bindings, _ = remote_tools
    recipient = receiving_chat
    target = recipient.ids[1]
    recipient.context.add_llm_tools(AskUserChoiceTool())
    umo = build_webchat_unified_msg_origin(
        await recipient.db.get_platform_session_by_id(target)
    )

    async def worker(kwargs):
        if not any(row["role"] == "tool" for row in kwargs["contexts"]):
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
        return LLMResponse(role="assistant", completion_text="private answer")

    recipient.providers["gpt-mini"] = ControlledProvider("gpt-mini", worker)
    recipient.core.provider_manager.inst_map.update(recipient.providers)
    refs = []
    results = []
    release = asyncio.Event()
    started = asyncio.Event()
    completed = asyncio.Event()

    async def commander(kwargs):
        rows = kwargs["contexts"]
        if "LOCAL_WORKER" in json.dumps(rows):
            started.set()
            await asyncio.wait_for(release.wait(), 30)
            return LLMResponse(role="assistant", completion_text="finished locally")
        replies = [row["content"] for row in rows if row["role"] == "tool"]
        if not replies:
            return tool_call("list_chat_sessions", {})
        response, _ = json.JSONDecoder().raw_decode(replies[-1])
        if len(replies) == 1:
            found = next(
                row
                for row in response["sessions"]
                if row["connection_id"] == bindings[0]["connection_id"]
                and row["session_id"] == target
            )
            refs.extend(
                [
                    {"target_id": found["target_id"], "run_id": receipt["run_id"]},
                    {"target_id": "local:" + m.ids[1]},
                ]
            )
        else:
            results.append(response)
            for ref, item in zip(refs, response["targets"], strict=True):
                ref["after_cursor"] = item["cursor"]
        if len(results) == 4:
            completed.set()
            return LLMResponse(role="assistant", completion_text="done")
        return tool_call(
            "wait_for_chat_sessions",
            {
                "targets": [dict(ref) for ref in refs],
                "wait_mode": "all" if len(results) == 2 else "any",
                "timeout_seconds": 1 if len(results) == 3 else 12,
            },
        )

    try:
        raw = await SendChatMessageTool().call(
            context,
            session_id=target,
            connection_id=bindings[0]["connection_id"],
            connection_revision=bindings[0]["revision"],
            text="private remote job",
        )
        assert isinstance(raw, str) and raw.startswith("{"), raw
        receipt = json.loads(raw)
        await wait_until(lambda: registry.find_pending_by_umo(umo) is not None)
        async with messaging_runtime(local, monkeypatch, tmp_path) as m:
            m.providers["gpt-mini"] = ControlledProvider("gpt-mini", commander)
            m.core.provider_manager.inst_map.update(m.providers)
            await start_chat(m, m.ids[1], "LOCAL_WORKER")
            await asyncio.wait_for(started.wait(), 10)
            await start_chat(m, m.ids[0], "OBSERVE")
            await wait_until(
                lambda: (
                    len(
                        [
                            req
                            for req in requests
                            if req.url.params.get("snapshot") == "true"
                        ]
                    )
                    >= 2
                    or m.ids[0] not in m.service.chat_runs_by_session
                )
            )
            assert results and results[0]["status"] == "attention", m.providers[
                "gpt-mini"
            ].calls[-1]["contexts"][-1]["content"]
            assert results[0]["targets"][0]["status"] == "waiting_for_user"
            pending = registry.find_pending_by_umo(umo)
            assert pending is not None
            registry.resolve(pending.request_id, {"choice_id": "yes"})
            await wait_until(lambda: len(results) >= 2)
            assert results[1]["status"] == "any"
            finished, running = results[1]["targets"]
            assert finished["status"] == "completed" and running["status"] == "running"
            assert finished["message_id"] == receipt["message_id"]
            assert finished["processing_run_id"] == receipt["run_id"]
            assert finished["last_message_id"] == finished["result_message_id"]
            assert finished["input_message_id"] == receipt["input_message_id"]
            release.set()
            await asyncio.wait_for(completed.wait(), 10)
            await wait_until(lambda: not m.service.chat_runs_by_session)
            assert [item["status"] for item in results] == [
                "attention",
                "any",
                "all",
                "timeout",
            ]
            assert results[2]["targets"] == results[3]["targets"]
            assert results[2]["targets"][0] == finished
            assert results[2]["targets"][1]["status"] == "idle"
            for private in ("private remote job", "private answer", remote[5]["key"]):
                assert private not in json.dumps(m.providers["gpt-mini"].calls)
    finally:
        release.set()
        if pending := registry.find_pending_by_umo(umo):
            registry.resolve(pending.request_id, {"choice_id": "yes"})
        tasks = list(local[1].asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_remote_snapshots_drop_stale_receipts_on_access_loss(
    remote_tools, creation, monkeypatch
):
    """Only current grants may reveal a remote delivery or history position.

    Args:
        remote_tools: Connected local and remote accounts.
        creation: Ordinary sender and registered tools.
        monkeypatch: Unplug the peer at the HTTP boundary.
    """
    import asyncio

    from astrbot.builtin_stars.session_messages.tools import SendChatMessageTool

    m, context, _ = creation
    (_, remote, _), _, bindings, _ = remote_tools
    client, _, _, db, admin, credential = remote
    headers = {"Authorization": "Bearer " + admin["token"]}
    target = await db.create_platform_session(admin["resource_owner"])
    binding = bindings[0]
    bound = binding["connection_id"]
    tool = m.context.get_llm_tool_manager().get_func("wait_for_chat_sessions")
    ref = {"target_id": f"remote:{bound}:{binding['revision']}:{target.session_id}"}

    async def offline(self, request):
        raise httpx.ConnectError("Unreachable", request=request)

    async def observe():
        raw = await tool.call(context, targets=[ref], timeout_seconds=0)
        assert isinstance(raw, str) and raw.startswith("{"), raw
        (item,) = json.loads(raw)["targets"]
        ref["after_cursor"] = item["cursor"]
        return item

    try:
        raw = await SendChatMessageTool().call(
            context,
            session_id=target.session_id,
            connection_id=bound,
            connection_revision=binding["revision"],
            text="private task",
            delivery_mode="queue",
        )
        assert isinstance(raw, str) and raw.startswith("{"), raw
        receipt = json.loads(raw)
        ref["message_id"] = receipt["message_id"]
        queued = await observe()
        assert queued["status"] == "queued"
        assert queued["last_message_id"] == receipt["input_message_id"]
        with monkeypatch.context() as patch:
            patch.setattr(httpx.ASGITransport, "handle_async_request", offline)
            lost = await observe()
        assert lost["reason"] == "remote_offline"
        assert await observe() == queued
        await client.put(
            "/api/v1/chat/remote-access/exposure",
            headers=headers,
            json={"mode": "selected", "session_ids": []},
        )
        hidden = await observe()
        assert hidden["reason"] == "remote_unavailable"
        await client.delete(
            f"/api/v1/chat/remote-access/credentials/{credential['credential_id']}",
            headers=headers,
        )
        revoked = await observe()
        assert revoked["reason"] == "remote_unauthorized"
        await m.client.delete(
            f"/api/v1/chat/remote-connections/{bound}", headers=m.headers
        )
        changed = await observe()
        assert changed["reason"] == "remote_binding_changed"
        for item in (lost, hidden, revoked, changed):
            assert item["status"] == "unavailable"
            assert set(item) == {"status", "scope", "cursor", "reason", "target_id"}
            assert item["cursor"] != queued["cursor"]
    finally:
        tasks = list(m.service.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_remote_inflight_observation_is_cancelled(
    remote_tools, creation, monkeypatch
):
    """A stalled peer cannot hold up a human correction, stop or tool deadline.

    Args:
        remote_tools: Two bound instances.
        creation: Ordinary user and controlled model in the local ChatUI.
        monkeypatch: Stall the HTTP request until its caller disconnects.
    """
    import asyncio

    from astrbot.core.provider.entities import LLMResponse
    from tests.test_chat_session_messages import start_chat, tool_call, wait_until

    m, context, _ = creation
    (_, remote, _), _, _, _ = remote_tools
    target = await remote[3].create_platform_session(remote[4]["resource_owner"])
    listed = await ListChatSessionsTool().call(context)
    assert isinstance(listed, str)
    ref = next(
        row["target_id"]
        for row in json.loads(listed)["sessions"]
        if row["session_id"] == target.session_id
    )
    handle = httpx.ASGITransport.handle_async_request
    entered = asyncio.Event()
    disconnected = asyncio.Event()
    calls = []
    answers = []

    async def stall(self, request):
        if request.url.params.get("snapshot") == "true":
            calls.append(request.url.path)
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                disconnected.set()
        return await handle(self, request)

    async def respond(kwargs):
        results = [
            row["content"] for row in kwargs["contexts"] if row["role"] == "tool"
        ]
        if not results:
            return tool_call(
                "wait_for_chat_sessions",
                {
                    "targets": [{"target_id": ref}],
                    "timeout_seconds": 1 if action == "timeout" else 30,
                },
            )
        answers.append(results[-1])
        return LLMResponse(role="assistant", completion_text="observed")

    monkeypatch.setattr(httpx.ASGITransport, "handle_async_request", stall)
    m.providers["gpt-mini"].respond = respond
    for action in ("timeout", "human", "stop"):
        entered.clear()
        disconnected.clear()
        sid = (await m.db.create_platform_session(m.user["resource_owner"])).session_id
        m.ids.append(sid)
        await start_chat(m, sid, "WAIT_ON_PEER")
        await asyncio.wait_for(entered.wait(), 8)
        if action == "human":
            await start_chat(m, sid, "human correction")
        if action == "stop":
            response = await m.client.post(
                f"/api/v1/chat/sessions/{sid}/stop", headers=m.headers
            )
            assert response.status_code == 200
        await asyncio.wait_for(disconnected.wait(), 5)
        await wait_until(lambda: sid not in m.service.chat_runs_by_session)
    assert len(calls) == 3
    timeout, human = answers
    assert json.loads(timeout)["status"] == "timeout"
    assert json.loads(timeout)["targets"][0]["reason"] == "remote_timeout"
    assert "user_input" in human and "human correction" in human
