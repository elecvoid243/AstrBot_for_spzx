"""Reliable delivery across directly bound ChatUI instances."""

import asyncio
import json

import pytest

from astrbot.builtin_stars.session_messages.tools import SendChatMessageTool
from astrbot.core.provider.entities import LLMResponse
from tests.test_chat_session_messages import ControlledProvider, start_chat, wait_until
from tests.test_remote_agent_messages import (
    account_dashboard as account_dashboard,
)
from tests.test_remote_agent_messages import (
    connected_instances as connected_instances,
)
from tests.test_remote_agent_messages import (
    fake_core_lifecycle as fake_core_lifecycle,
)
from tests.test_remote_agent_messages import (
    ordinary_chat as ordinary_chat,
)
from tests.test_remote_agent_messages import (
    receiving_chat as receiving_chat,
)
from tests.test_remote_agent_messages import (
    remote_tools as remote_tools,
)


@pytest.mark.asyncio
async def test_remote_queue_waits_for_a_real_turn(remote_tools, receiving_chat):
    """A negotiated silent report is saved once and reaches the next user turn.

    Args:
        remote_tools: Trusted caller and a direct binding.
        receiving_chat: Real ChatUI pipeline at the receiving instance.
    """
    (local, remote, _), context, bindings, _ = remote_tools
    m = receiving_chat
    target = m.ids[0]

    async def respond(kwargs):
        return LLMResponse(role="assistant", completion_text="read the report")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    try:
        result = await SendChatMessageTool().call(
            context,
            session_id=target,
            connection_id=bindings[0]["connection_id"],
            connection_revision=bindings[0]["revision"],
            text="silent remote report",
            delivery_mode="queue",
        )
        assert isinstance(result, str) and result.startswith("{"), result
        receipt = json.loads(result)
        assert receipt["status"] == "accepted"
        assert receipt["inbox_status"] == "pending"
        assert receipt["delivery_mode"] == "queue"
        assert not provider.calls
        snapshot = await remote[0].get(
            f"/api/v1/remote-chat/agent/sessions/{target}/history",
            headers={"Authorization": "RemoteSession " + remote[5]["key"]},
            params={"message_id": receipt["message_id"], "snapshot": True},
        )
        status = snapshot.json()["data"]
        assert status.get("supports_session_wait") is True
        assert status["receipt"]["processing_status"] == "queued"
        assert status["last_message_id"] == receipt["input_message_id"]
        assert status["session_status"] == "idle"
        assert "history" not in status and "silent remote report" not in snapshot.text
        await start_chat(m, target, "human follow-up")
        await wait_until(lambda: not m.service.chat_runs_by_session)
        (request,) = provider.calls
        text = json.dumps(request)
        assert text.count("silent remote report") == 1
        assert text.count(receipt["message_id"]) == 1
        assert remote[5]["key"] not in text + result
    finally:
        tasks = list(local[1].asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_request_reconciliation_after_both_instances_restart(
    remote_tools, monkeypatch
):
    """Losing the response and both processes must never cause a second write.

    Args:
        remote_tools: Two independent SQLite stores and authenticated bindings.
        monkeypatch: Drop the initial response and reconnect to the reopened peer.
    """
    from contextlib import AsyncExitStack
    from types import SimpleNamespace

    import httpx

    from astrbot.builtin_stars.session_messages.tools import ReadChatSessionTool
    from astrbot.core.agent.tool import current_tool_invocation
    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter
    from astrbot.dashboard.responses import ApiError
    from astrbot.dashboard.server import AstrBotDashboard
    from astrbot.dashboard.services import remote_chat_service

    (local, remote, _), context, bindings, _ = remote_tools
    _, _, _, db, admin, credential = remote
    session = await db.create_platform_session(creator=admin["resource_owner"])
    service = local[1].asgi_app.state.services.remote_chat
    original = service.read_connection
    sent = []
    selector = {
        "session_id": session.session_id,
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
    }
    args = {**selector, "text": "once across restarts", "delivery_mode": "queue"}

    async def lose_receipt(*args, **kwargs):
        data = await original(*args, **kwargs)
        if args[2].endswith("/messages"):
            sent.append(data)
            raise ApiError(
                "Lost response",
                status_code=502,
                data={"code": "remote_acceptance_unknown"},
            )
        return data

    monkeypatch.setattr(service, "read_connection", lose_receipt)
    token = current_tool_invocation.set("trusted-restart-invocation")
    try:
        raw = await SendChatMessageTool().call(context, **args)
        assert isinstance(raw, str) and raw.startswith("{"), raw
        first = json.loads(raw)
        assert first["status"] == "unknown"
        (saved,) = sent
        request_id = first["request_id"]
        tasks = list(service.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with AsyncExitStack() as stack:
            apps = []
            for instance in (local, remote):
                _, _, core, store, _, _ = instance
                await store.engine.dispose()
                await store.initialize()
                app = AstrBotDashboard(core, store, asyncio.Event()).asgi_app
                await stack.enter_async_context(app.router.lifespan_context(app))
                apps.append(app)
            context.context.context.session_message_service = apps[
                0
            ].state.services.chat
            methods = []
            transport = httpx.ASGITransport(app=apps[1])

            async def observe(request):
                methods.append(request.method)
                # Exercise a conflicting wire replay from a second source after
                # both peers have lost their in-memory admission state.
                if request.url.path.endswith("/messages"):
                    body = json.loads(request.content)
                    body["request_id"] = request_id
                    request = httpx.Request(
                        "POST",
                        request.url,
                        headers={"Authorization": request.headers["Authorization"]},
                        json=body,
                    )
                return await transport.handle_async_request(request)

            proxy = SimpleNamespace(**vars(httpx))
            proxy.AsyncClient = lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(observe), **kwargs
            )
            monkeypatch.setattr(remote_chat_service, "httpx", proxy)
            tool = ReadChatSessionTool()
            checked = await tool.call(context, request_id=request_id, **selector)
            assert isinstance(checked, str) and checked.startswith("{"), checked
            page = json.loads(checked)
            assert page["receipt"]["status"] == "accepted"
            assert page["receipt"]["message_id"] == saved["message_id"]
            assert page["receipt"]["input_message_id"] == saved["input_message_id"]
            assert page["receipt"]["inbox_status"] == "failed"
            assert checked.count("once across restarts") == 1
            replay = await SendChatMessageTool().call(context, **args)
            assert isinstance(replay, str) and replay.startswith("{"), replay
            assert json.loads(replay)["message_id"] == saved["message_id"]
            assert credential["key"] not in replay + checked
            for change in (
                {
                    "connection_id": bindings[1]["connection_id"],
                    "connection_revision": bindings[1]["revision"],
                },
                {"connection_revision": "stale"},
                {"session_id": "another-target"},
                {"message_id": saved["message_id"]},
            ):
                denied = await tool.call(
                    context, request_id=request_id, **{**selector, **change}
                )
                assert isinstance(denied, str) and denied.startswith("error:"), denied
            assert set(methods) == {"GET"}
            original_event = context.context.event
            principal = original_event.get_extra("_dashboard_account")
            source = await local[3].create_platform_session(
                creator=principal.resource_owner
            )
            adapter = WebChatAdapter({}, {}, asyncio.Queue())
            context.context.event = adapter.create_event(
                await adapter.convert_message(
                    (
                        principal.resource_owner,
                        source.session_id,
                        {
                            "message": [{"type": "plain", "text": "Send a report"}],
                            "message_id": "second-source",
                            "_dashboard_account": principal,
                        },
                    )
                )
            )
            fresh = current_tool_invocation.set("second-source-invocation")
            try:
                conflict = await SendChatMessageTool().call(context, **args)
                assert isinstance(conflict, str) and conflict.startswith("{"), conflict
                assert json.loads(conflict)["status"] == "rejected", conflict
                context.context.event = original_event
                checked = await tool.call(context, request_id=request_id, **selector)
                assert isinstance(checked, str), checked
                assert (
                    json.loads(checked)["receipt"]["message_id"] == saved["message_id"]
                )
                assert checked.count("once across restarts") == 1
            finally:
                context.context.event = original_event
                current_tool_invocation.reset(fresh)
                tasks = list(apps[0].state.services.remote_chat.control_tasks)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        current_tool_invocation.reset(token)


@pytest.mark.asyncio
async def test_legacy_history_cannot_prove_a_lost_admission(remote_tools, monkeypatch):
    """History containing the text is insufficient when request lookup is unsupported.

    Args:
        remote_tools: A direct binding with its own receiver database.
        monkeypatch: Emulate a legacy peer that ignores the request lookup field.
    """
    from astrbot.builtin_stars.session_messages.tools import ReadChatSessionTool
    from astrbot.dashboard.responses import ApiError

    (local, remote, _), context, bindings, _ = remote_tools
    service = local[1].asgi_app.state.services.remote_chat
    session = await remote[3].create_platform_session(remote[4]["resource_owner"])
    original = service.read_connection
    writes = 0

    async def legacy(*args, **kwargs):
        nonlocal writes
        result = await original(*args, **kwargs)
        if args[2] == "agent/channels":
            return {key: result[key] for key in ("channel_id", "limit")}
        if args[2].endswith("/messages"):
            writes += 1
            raise ApiError(
                "Lost response",
                status_code=502,
                data={"code": "remote_acceptance_unknown"},
            )
        if args[2].endswith("/history"):
            result.pop("receipt", None)
        return result

    monkeypatch.setattr(service, "read_connection", legacy)
    selector = {
        "session_id": session.session_id,
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
    }
    try:
        raw = await SendChatMessageTool().call(context, text="legacy text", **selector)
        assert isinstance(raw, str) and raw.startswith("{"), raw
        receipt = json.loads(raw)
        assert receipt["status"] == "unknown"
        assert receipt["request_receipts_supported"] is False
        raw = await ReadChatSessionTool().call(
            context, request_id=receipt["request_id"], **selector
        )
        assert isinstance(raw, str) and "legacy text" in raw, raw
        assert json.loads(raw)["receipt"]["status"] == "unknown"
        assert writes == 1
    finally:
        tasks = list(service.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_remote_agent_can_follow_completed_human_admissions(
    remote_tools, monkeypatch
):
    """Completed remote human requests cannot permanently block Agent delivery.

    Args:
        remote_tools: Ordinary tools with a working direct binding.
        monkeypatch: Exercise capacity with one completed admission.
    """
    from uuid import uuid4

    from astrbot.dashboard.api import remote_chat

    monkeypatch.setattr(remote_chat, "MAX_ADMISSION_RECEIPTS", 1)
    (local, remote, _), context, bindings, headers = remote_tools
    client = local[0]
    binding = bindings[0]
    session = await remote[3].create_platform_session(remote[4]["resource_owner"])
    path = f"/api/v1/chat/remote-connections/{binding['connection_id']}/sessions/{session.session_id}"
    response = await client.post(
        path + "/messages",
        headers=headers,
        json={
            "request_id": str(uuid4()),
            "revision": binding["revision"],
            "attachment_ids": ["missing-attachment"],
        },
    )
    assert response.json()["data"]["status"] == "rejected", response.text
    try:
        raw = await SendChatMessageTool().call(
            context,
            session_id=session.session_id,
            connection_id=binding["connection_id"],
            connection_revision=binding["revision"],
            text="after ordinary traffic",
            delivery_mode="queue",
        )
        assert isinstance(raw, str) and raw.startswith("{"), raw
        assert json.loads(raw)["status"] == "accepted", raw
        history = await client.get(path + "/history", headers=headers)
        assert history.text.count("after ordinary traffic") == 1
    finally:
        tasks = list(local[1].asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_human_traffic_cannot_evict_uncertain_agent_request(
    remote_tools, monkeypatch
):
    """A storage failure must not turn into a second delivery under cache pressure.

    Args:
        remote_tools: Two directly bound ChatUI instances with observed HTTP traffic.
        monkeypatch: Exercise mixed admission pressure with two receipt slots.
    """
    from uuid import uuid4

    from sqlalchemy import event

    from astrbot.dashboard.api import remote_chat

    monkeypatch.setattr(remote_chat, "MAX_ADMISSION_RECEIPTS", 2)
    (local, remote, observed), context, bindings, _ = remote_tools
    client, _, _, db, admin, credential = remote
    session = await db.create_platform_session(admin["resource_owner"])
    headers = {"Authorization": "RemoteSession " + credential["key"]}

    def interrupt_commit(connection):
        raise OSError("Interrupted storage commit")

    event.listen(db.engine.sync_engine, "commit", interrupt_commit, once=True)
    try:
        raw = await SendChatMessageTool().call(
            context,
            session_id=session.session_id,
            connection_id=bindings[0]["connection_id"],
            connection_revision=bindings[0]["revision"],
            text="uncertain update",
            delivery_mode="queue",
        )
        assert isinstance(raw, str) and raw.startswith("{"), raw
        assert json.loads(raw)["status"] == "unknown", raw
        (write,) = [
            request for request in observed if request.url.path.endswith("/messages")
        ]
        for _ in range(2):
            ordinary = await client.post(
                f"/api/v1/remote-chat/sessions/{session.session_id}/messages",
                headers=headers,
                json={
                    "request_id": str(uuid4()),
                    "attachment_ids": ["missing-attachment"],
                },
            )
            assert ordinary.json()["data"]["status"] == "rejected", ordinary.text
        replay = await client.post(
            write.url.path, headers=headers, json=json.loads(write.content)
        )
        assert replay.json()["data"]["status"] == "unknown", replay.text
    finally:
        event.remove(db.engine.sync_engine, "commit", interrupt_commit)
        tasks = list(local[1].asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
