"""Real ordinary ChatUI calls across mutually authorized direct bindings."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

from astrbot.builtin_stars.session_messages.tools import SendChatMessageTool
from astrbot.core.provider.entities import LLMResponse
from astrbot.dashboard.services import remote_chat_service
from tests.test_chat_session_messages import (
    ControlledProvider,
    read_run_timeline,
    start_chat,
    tool_call,
    wait_until,
)
from tests.test_remote_agent_messages import (  # noqa: F401
    account_dashboard,
    connected_instances,
    fake_core_lifecycle,
    ordinary_chat,
)
from tests.test_remote_agent_messages import (
    receiving_chat as receiving_chat,
)
from tests.test_remote_agent_messages import (
    remote_tools as remote_tools,
)


@pytest_asyncio.fixture
async def reciprocal(remote_tools, monkeypatch):
    """Bind the receiving account directly back to the sending account.

    Args:
        remote_tools: Real sender with two aliases for its forward binding.
        monkeypatch: Route outbound HTTP to independent dashboard ASGI apps.

    Yields:
        Original fixture, return binding, credential and a wire observation list.
    """
    (local, remote, _), _, _, headers = remote_tools
    credential = (
        await local[0].post(
            "/api/v1/chat/remote-access/credentials",
            headers=headers,
            json={"name": "Worker"},
        )
    ).json()["data"]
    await local[0].put(
        "/api/v1/chat/remote-access/exposure", headers=headers, json={"mode": "all"}
    )
    owner = {"Authorization": "Bearer " + remote[4]["token"]}
    path = "/api/v1/chat/remote-connections"
    await remote[0].post(
        path,
        headers=owner,
        json={
            "name": "Coordinator",
            "base_url": "http://coordinator",
            "key": credential["key"],
        },
    )
    (binding,) = (await remote[0].get(path, headers=owner)).json()["data"][
        "connections"
    ]
    transports = {
        "remote": httpx.ASGITransport(app=remote[1].asgi_app),
        "coordinator": httpx.ASGITransport(app=local[1].asgi_app),
    }
    writes = []

    async def forward(request):
        response = await transports[request.url.host].handle_async_request(request)
        if request.url.path.endswith("/messages"):
            writes.append(request)
        if (
            request.url.path.endswith("/return")
            and json.loads(request.content)["notify"]
        ):
            writes.append(request)
            if sum(row.url.path.endswith("/return") for row in writes) == 1:
                raise httpx.ReadError(
                    "Lost notification acknowledgement", request=request
                )
        return response

    proxy = SimpleNamespace(**vars(httpx))
    proxy.AsyncClient = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(forward), **kwargs
    )
    monkeypatch.setattr(remote_chat_service, "httpx", proxy)
    try:
        yield remote_tools, binding, credential, writes, transports
    finally:
        tasks = [
            task
            for instance in (local, remote)
            for task in instance[1].asgi_app.state.services.remote_chat.control_tasks
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_remote_source_matches_exact_reverse_binding(reciprocal, receiving_chat):
    """Filter live inputs by a discovered reverse binding, including a local source.

    Args:
        reciprocal: Mutually authorized dashboards.
        receiving_chat: Main Agent execution on the target.
    """
    (_, context, bindings, _), binding, _, _, _ = reciprocal
    m = receiving_chat
    target, other = m.ids
    sender = context.context.event.session_id.rsplit("!", 1)[-1]
    expected = f"remote:{binding['connection_id']}:{binding['revision']}:{sender}"
    ready = asyncio.Event()
    seen = []
    wait_descriptions = []

    async def respond(kwargs):
        results = [
            row["content"] for row in kwargs["contexts"] if row["role"] == "tool"
        ]
        if not results:
            return tool_call("list_chat_sessions", {})
        if len(results) == 1:
            assert expected in results[0]
            wait_descriptions.extend(
                tool.description
                for tool in kwargs["func_tool"]
                if tool.name == "wait_for_chat_message"
            )
            ready.set()
            return tool_call(
                "wait_for_chat_message",
                {
                    "from_target_ids": ["local:" + other, expected],
                    "timeout_seconds": 20,
                },
            )
        seen.append(results[-1])
        return LLMResponse(role="assistant", completion_text="got the report")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", respond)
    m.core.provider_manager.inst_map.update(m.providers)
    await start_chat(m, target, "WAIT_FOR_REMOTE")
    await asyncio.wait_for(ready.wait(), 20)
    result = await SendChatMessageTool().call(
        context,
        session_id=target,
        connection_id=bindings[0]["connection_id"],
        connection_revision=bindings[0]["revision"],
        text="verified report",
    )
    assert isinstance(result, str) and result.startswith("{"), result
    await wait_until(lambda: not m.service.chat_runs_by_session)
    (raw,) = seen
    matched, _ = json.JSONDecoder().raw_decode(raw)
    assert matched["matches"] == [
        {"target_id": expected, "message_id": json.loads(result)["message_id"]}
    ]
    assert raw.count("verified report") == 1
    (description,) = wait_descriptions
    assert "from_target_ids" in description
    assert "local sessions or mutually bound remote instances" in description.lower()


@pytest.mark.asyncio
async def test_remote_completion_reconciles_lost_ack_once(
    reciprocal, receiving_chat, monkeypatch, tmp_path
):
    """Only the requested result position crosses the return binding.

    Args:
        reciprocal: Two-way direct grant dropping the first notification response.
        receiving_chat: Worker with ordinary WebChat processing and history.
        monkeypatch: Isolate the restarted WebChat hooks.
        tmp_path: Isolated storage for the restarted sender.
    """
    ((local, remote, _), context, bindings, headers), _, credential, writes, _ = (
        reciprocal
    )
    m = receiving_chat
    sender = context.context.event.session_id.rsplit("!", 1)[-1]
    target = m.ids[0]

    async def respond(kwargs):
        return LLMResponse(role="assistant", completion_text="private worker answer")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    result = await SendChatMessageTool().call(
        context,
        session_id=target,
        connection_id=bindings[0]["connection_id"],
        connection_revision=bindings[0]["revision"],
        text="return the outcome",
        notify_on_completion=True,
    )
    assert isinstance(result, str) and result.startswith("{"), result
    receipt = json.loads(result)
    assert receipt["status"] == "accepted" and receipt["notify_on_completion"] is True
    await wait_until(lambda: len(writes) == 3)
    await wait_until(lambda: not m.service.chat_runs_by_session)
    history = await local[0].get(f"/api/v1/chat/sessions/{sender}", headers=headers)
    (notification,) = history.json()["data"]["history"]
    content = notification["content"]
    source = content["agent_source"]
    assert source["kind"] == "completion" and source["remote"]
    assert (
        source["target_id"]
        == f"remote:{bindings[0]['connection_id']}:{bindings[0]['revision']}:{target}"
    )
    assert content["delivery_mode"] == "queue"
    assert source["completion"]["message_id"] == receipt["message_id"]
    assert source["completion"]["processing_run_id"] == receipt["message_id"]
    assert source["completion"]["processing_status"] == "completed"
    assert source["completion"]["result_message_id"] > 0
    assert len(provider.calls) == 1
    assert sum(row.url.path.endswith("/messages") for row in writes) == 1
    for secret in (
        "private worker answer",
        credential["key"],
        remote[5]["key"],
        "return_proofs",
        "chain_id",
        "token",
    ):
        assert secret not in history.text + result

    from tests.test_chat_session_recovery import reopen

    tasks = list(local[1].asgi_app.state.services.remote_chat.control_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    reopened_provider = ControlledProvider("gpt-mini", respond)
    async with reopen(local, monkeypatch, tmp_path, reopened_provider) as restarted:
        assert not reopened_provider.calls
        await start_chat(restarted, sender, "Check completed work")
        await wait_until(lambda: not restarted.service.chat_runs_by_session)
        (request,) = reopened_provider.calls
        assert json.dumps(request).count("Server-generated execution notification") == 1
        assert json.dumps(request).count(source["message_id"]) == 1


@pytest.mark.asyncio
async def test_third_peer_same_session_identity_and_authorized_reply(
    reciprocal, receiving_chat, tmp_path
):
    """Two same-name sources can report while only the selected binding wakes a wait.

    Args:
        reciprocal: First worker and the coordinator with both directions enabled.
        receiving_chat: Coordinator running real tools.
        tmp_path: Separate database and credential store for the third peer.
    """
    import copy
    from inspect import unwrap

    from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter
    from astrbot.core.utils.webchat_access import DashboardPrincipal
    from tests.fixtures.dashboard_accounts import PASSWORD
    from tests.fixtures.dashboard_accounts import account_dashboard as dashboard_fixture
    from tests.test_multi_user_chat import login

    ((local, remote, _), context, bindings, headers), binding, _, _, transports = (
        reciprocal
    )
    m = receiving_chat
    target = m.ids[0]
    sid = context.context.event.session_id.rsplit("!", 1)[-1]
    await local[3].update_platform_session(sid, display_name="Reporter")
    path = tmp_path / "third"
    path.mkdir()
    third_core = copy.copy(local[2])
    third_core.plugin_manager = copy.copy(local[2].plugin_manager)
    third_core.plugin_manager.context = copy.copy(local[2].plugin_manager.context)
    fixture = unwrap(dashboard_fixture)(third_core, path)
    third, core, db = await anext(fixture)
    transports["third"] = httpx.ASGITransport(app=third.asgi_app)
    core.astrbot_config["chatui"]["remote_sessions_enabled"] = True
    remote_headers = {"Authorization": "Bearer " + remote[4]["token"]}
    connections = "/api/v1/chat/remote-connections"
    async with httpx.AsyncClient(
        transport=transports["third"], base_url="http://third"
    ) as client:
        owner = await login(client, "original-admin", PASSWORD)
        third_headers = {"Authorization": "Bearer " + owner["token"]}
        await db.create_platform_session(
            owner["resource_owner"], session_id=sid, display_name="Reporter"
        )
        key = (
            await client.post(
                "/api/v1/chat/remote-access/credentials",
                headers=third_headers,
                json={"name": "Coordinator"},
            )
        ).json()["data"]["key"]
        await client.put(
            "/api/v1/chat/remote-access/exposure",
            headers=third_headers,
            json={"mode": "all"},
        )
        await remote[0].post(
            connections,
            headers=remote_headers,
            json={"name": "Coordinator", "base_url": "http://third", "key": key},
        )
        await client.post(
            connections,
            headers=third_headers,
            json={
                "name": "Coordinator",
                "base_url": "http://remote",
                "key": remote[5]["key"],
            },
        )
        (outbound,) = (await client.get(connections, headers=third_headers)).json()[
            "data"
        ]["connections"]
    adapter = WebChatAdapter({}, {}, asyncio.Queue())
    event = adapter.create_event(
        await adapter.convert_message(
            (
                owner["resource_owner"],
                sid,
                {
                    "message": [{"type": "plain", "text": "independent turn"}],
                    "message_id": "third-source",
                    "_dashboard_account": DashboardPrincipal(
                        owner["account_id"],
                        owner["resource_owner"],
                        "admin",
                        owner["username"],
                    ),
                },
            )
        )
    )
    third_context = copy.copy(context)
    third_context.context = copy.copy(context.context)
    third_context.context.context = copy.copy(context.context.context)
    third_context.context.context.session_message_service = (
        third.asgi_app.state.services.chat
    )
    third_context.context.event = event
    expected = f"remote:{binding['connection_id']}:{binding['revision']}:{sid}"
    ready = asyncio.Event()
    matches = []
    both = asyncio.Event()
    replies = []

    async def respond(kwargs):
        results = [
            row["content"] for row in kwargs["contexts"] if row["role"] == "tool"
        ]
        if "VERIFY_TEARDOWN" in json.dumps(kwargs["contexts"]):
            return LLMResponse(role="assistant", completion_text="next turn saved")
        if not results:
            ready.set()
            return tool_call(
                "wait_for_chat_message",
                {"from_target_ids": [expected], "timeout_seconds": 30},
            )
        if len(results) == 1:
            result, _ = json.JSONDecoder().raw_decode(results[0])
            matches.extend(result["matches"])
            await asyncio.wait_for(both.wait(), 20)
            return tool_call(
                "send_chat_message",
                {
                    "connection_id": binding["connection_id"],
                    "connection_revision": binding["revision"],
                    "session_id": sid,
                    "text": "authorized acknowledgement",
                    "delivery_mode": "queue",
                    "reply_to_message_id": matches[0]["message_id"],
                },
            )
        replies.append(results[-1])
        return LLMResponse(role="assistant", completion_text="done")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", respond)
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    subscription = hub.connect(m.user["resource_owner"])
    stream = hub.stream(subscription)
    try:
        run_id = await start_chat(m, target, "WAIT_FOR_FIRST_WORKER")
        await asyncio.wait_for(ready.wait(), 20)
        third_result, first_result = await asyncio.gather(
            *(
                SendChatMessageTool().call(
                    source,
                    connection_id=connection["connection_id"],
                    connection_revision=connection["revision"],
                    session_id=target,
                    text=text,
                )
                for source, connection, text in (
                    (third_context, outbound, "third report"),
                    (context, bindings[0], "first report"),
                )
            )
        )
        both.set()
        assert isinstance(first_result, str) and isinstance(third_result, str)
        assert json.loads(third_result)["status"] == "accepted"
        await read_run_timeline(stream, target, run_id)
        await wait_until(lambda: not m.service.chat_runs_by_session)
        assert matches == [
            {
                "message_id": json.loads(first_result)["message_id"],
                "target_id": expected,
            }
        ]
        history = await m.client.get(
            f"/api/v1/chat/sessions/{target}", headers=m.headers
        )
        # A tool activity can quote the report. Check saved user inputs
        # and the provider's actual context independently.
        incoming = [
            row["content"]
            for row in history.json()["data"]["history"]
            if row["content"].get("agent_source") and row["content"]["type"] == "user"
        ]
        assert len(incoming) == 2
        assert len({row["agent_source"]["target_id"] for row in incoming}) == 2
        model_input = json.dumps(m.providers["gpt-mini"].calls[-1]["contexts"])
        for text in ("third report", "first report"):
            assert json.dumps(incoming).count(text) == model_input.count(text) == 1
        assert (
            replies
            and json.JSONDecoder().raw_decode(replies[0])[0]["status"] == "accepted"
        ), replies
        response = await local[0].get(f"/api/v1/chat/sessions/{sid}", headers=headers)
        assert response.text.count("authorized acknowledgement") == 1
        assert not history.json()["data"]["is_running"]
        assert not history.json()["data"]["active_runs"]
        # An end frame can precede the collector's last write. Exercise the
        # same session again, then verify a new persisted turn and no live run.
        next_run = await start_chat(m, target, "VERIFY_TEARDOWN")
        await read_run_timeline(stream, target, next_run)
        await wait_until(lambda: not m.service.chat_runs_by_session)
        after = await m.client.get(f"/api/v1/chat/sessions/{target}", headers=m.headers)
        assert not after.json()["data"]["is_running"]
        assert not after.json()["data"]["active_runs"]
        assert after.text.count("next turn saved") == 1
    finally:
        both.set()
        hub.disconnect(subscription)
        await stream.aclose()
        tasks = list(third.asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await fixture.aclose()


@pytest.mark.asyncio
async def test_reverse_revocation_blocks_notification_and_future_assignment(
    reciprocal, receiving_chat
):
    """Revoking only the return credential prevents any new outcome disclosure.

    Args:
        reciprocal: Both accounts have configured their own direct grants.
        receiving_chat: Ordinary worker whose terminal output is held until revocation.
    """
    ((local, _, _), context, bindings, headers), _, credential, writes, _ = reciprocal
    m = receiving_chat
    sender = context.context.event.session_id.rsplit("!", 1)[-1]
    started, release = asyncio.Event(), asyncio.Event()

    async def respond(kwargs):
        started.set()
        await asyncio.wait_for(release.wait(), 20)
        return LLMResponse(role="assistant", completion_text="after revocation")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    args = {
        "session_id": m.ids[0],
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
        "notify_on_completion": True,
    }
    try:
        result = await SendChatMessageTool().call(
            context, text="authorized request", **args
        )
        assert isinstance(result, str) and json.loads(result)["status"] == "accepted"
        await asyncio.wait_for(started.wait(), 20)
        revoked = await local[0].delete(
            "/api/v1/chat/remote-access/credentials/" + credential["credential_id"],
            headers=headers,
        )
        assert revoked.status_code == 200
    finally:
        release.set()
    await wait_until(lambda: not m.service.chat_runs_by_session)
    await wait_until(lambda: len(writes) >= 3)
    history = await local[0].get(f"/api/v1/chat/sessions/{sender}", headers=headers)
    assert not history.json()["data"]["history"]
    blocked = await SendChatMessageTool().call(context, text="blocked task", **args)
    assert (
        isinstance(blocked, str) and "does not support notify_on_completion" in blocked
    )
    assert sum(request.url.path.endswith("/messages") for request in writes) == 1
    assert len(provider.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outage", ["offline", "silent", "full"])
async def test_reconnect_retries_only_pending_notification(
    reciprocal, receiving_chat, monkeypatch, outage
):
    """A returning requester recovers a pending report without restarting either peer.

    Args:
        reciprocal: Direct credentials and independent HTTP transports.
        receiving_chat: Ordinary worker executing the one original message.
        monkeypatch: Close the inbox capacity gate only after dispatch.
        outage: Failed connection, idle requester or no available inbox slot.
    """
    from astrbot.builtin_stars.session_messages.tools import ReadChatSessionTool
    from astrbot.dashboard.services import chat_service

    ((local, _, _), context, bindings, headers), _, _, writes, transports = reciprocal
    m = receiving_chat
    sender = context.context.event.session_id.rsplit("!", 1)[-1]
    target = m.ids[0]
    requester = transports["coordinator"]
    offline = asyncio.Event()
    attempts = 0

    async def unavailable(request):
        nonlocal attempts
        if (
            request.url.path.endswith("/return")
            and json.loads(request.content)["notify"]
        ):
            attempts += 1
            if attempts >= 2:
                offline.set()
            if outage != "full":
                raise httpx.ConnectError("Requester still starting", request=request)
        return await requester.handle_async_request(request)

    transports["coordinator"] = httpx.MockTransport(unavailable)

    async def respond(kwargs):
        if outage == "full":
            monkeypatch.setattr(chat_service, "SESSION_INBOX_CAPACITY", 0)
        return LLMResponse(role="assistant", completion_text="ready while offline")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    selector = {
        "session_id": target,
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
    }
    raw = await SendChatMessageTool().call(
        context, text="one offline task", notify_on_completion=True, **selector
    )
    assert isinstance(raw, str) and json.loads(raw)["status"] == "accepted", raw
    receipt = json.loads(raw)
    await asyncio.wait_for(offline.wait(), 20)
    before = await local[0].get(f"/api/v1/chat/sessions/{sender}", headers=headers)
    assert not before.json()["data"]["history"]
    transports["coordinator"] = requester
    if outage == "full":
        await wait_until(lambda: len(writes) == 3)
        monkeypatch.setattr(chat_service, "SESSION_INBOX_CAPACITY", 1)
    for _ in range(3 if outage == "offline" else 0):
        page = await ReadChatSessionTool().call(
            context, request_id=receipt["request_id"], **selector
        )
        assert (
            isinstance(page, str)
            and json.loads(page)["receipt"]["status"] == "accepted"
        )
    expected = 4 if outage == "full" else 3
    await wait_until(lambda: len(writes) >= expected)
    after = await local[0].get(f"/api/v1/chat/sessions/{sender}", headers=headers)
    (report,) = after.json()["data"]["history"]
    assert (
        report["content"]["agent_source"]["completion"]["message_id"]
        == receipt["message_id"]
    )
    assert len(provider.calls) == 1
    assert sum(row.url.path.endswith("/messages") for row in writes) == 1
    assert len(writes) == expected
