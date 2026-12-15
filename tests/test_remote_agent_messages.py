"""Agent admissions share one authority across independent dashboard databases."""

import asyncio
import json
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from astrbot.builtin_stars.session_messages.tools import (
    ListChatSessionsTool,
    ReadChatSessionTool,
    SendChatMessageTool,
)
from astrbot.core.agent.tool import current_tool_invocation
from astrbot.core.agent_team_execution import (
    NodeExecutionBinding,
    current_team_execution,
)
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.db.po import DashboardAccount
from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter
from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.utils.webchat_access import DashboardPrincipal
from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services import remote_chat_service
from astrbot.dashboard.services.chat_service import RemoteChatAcceptanceUnknown
from tests.test_chat_session_messages import (
    ControlledProvider,
    messaging_runtime,
    start_chat,
    tool_call,
    wait_until,
)
from tests.test_remote_chat_connections import (  # noqa: F401
    account_dashboard,
    connected_instances,
    fake_core_lifecycle,
)
from tests.test_remote_chat_connections import (
    ordinary_chat as ordinary_chat,
)
from tests.test_remote_chat_creation import remote_tools as remote_tools  # noqa: F401


@pytest_asyncio.fixture
async def receiving_chat(remote_tools, monkeypatch, tmp_path):
    """Run ordinary Agent processing on the directly bound recipient.

    Args:
        remote_tools: Authenticated direct binding and its two isolated instances.
        monkeypatch: Isolate model hooks on the receiver.
        tmp_path: Temporary WebChat attachment storage.

    Yields:
        The receiving ChatUI runtime with its own conversation storage.
    """
    (local, target, _), _, _, _ = remote_tools
    client, server, core, db, admin, _ = target
    core.conversation_manager = ConversationManager(db)
    async with messaging_runtime(
        (client, server, core, db, admin, [admin, local[5][0]]), monkeypatch, tmp_path
    ) as receiver:
        yield receiver


@pytest.mark.asyncio
async def test_local_and_bound_remote_inputs_share_a_running_recipient(
    remote_tools, receiving_chat
):
    """Consume a local and authenticated remote report during one inference.

    Args:
        remote_tools: Two independent ChatUI apps and an authorized direct binding.
        receiving_chat: Ordinary model and tools on the recipient instance.
    """
    (local, target, _), context, bindings, _ = remote_tools
    credential = target[5]
    m = receiving_chat
    a, b = m.ids
    source_id = context.context.event.session_id.rsplit("!", 1)[-1]
    await local[3].update_platform_session(source_id, display_name="B")
    started = asyncio.Event()
    local_sent = asyncio.Event()
    remote_sent = asyncio.Event()
    local_receipts = []
    received = []

    async def respond(kwargs):
        contexts = kwargs["contexts"]
        text = json.dumps(contexts)
        results = [row["content"] for row in contexts if row["role"] == "tool"]
        if "MIXED_RECEIVER" in text:
            started.set()
            await asyncio.wait_for(remote_sent.wait(), 10)
            if ("LOCAL_REPORT" not in text or "REMOTE_REPORT" not in text) and len(
                results
            ) < 2:
                return tool_call(
                    "wait_for_chat_message",
                    {"timeout_seconds": 3, "from_target_ids": ["local:" + b]}
                    if not results
                    else {"timeout_seconds": 3},
                )
            received.append(results)
        elif not results:
            return tool_call(
                "send_chat_message", {"session_id": a, "text": "LOCAL_REPORT"}
            )
        else:
            local_receipts.append(json.loads(results[-1]))
            local_sent.set()
        return LLMResponse(role="assistant", completion_text="finished")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", respond)
    m.core.provider_manager.inst_map.update(m.providers)
    try:
        main_run = await start_chat(m, a, "MIXED_RECEIVER")
        await asyncio.wait_for(started.wait(), 10)
        await start_chat(m, b, "SEND_LOCAL")
        await asyncio.wait_for(local_sent.wait(), 10)
        result = await SendChatMessageTool().call(
            context,
            connection_id=bindings[0]["connection_id"],
            connection_revision=bindings[0]["revision"],
            session_id=a,
            text="REMOTE_REPORT",
        )
        remote_sent.set()
        assert isinstance(result, str)
        receipt = json.loads(result)
        assert receipt["status"] == "accepted", receipt
        await wait_until(lambda: not m.service.chat_runs_by_session)
        (results,) = received
        assert credential["key"] not in json.dumps(results)
        # Wait metadata can mention the same ID as the normal input. Check
        # readiness separately from the once-only provenance and message text.
        statuses = []
        model_input = ""
        for result in results:
            status, end = json.JSONDecoder().raw_decode(result)
            statuses.append(status)
            model_input += result[end:]
        assert statuses[0]["matched_count"] == 1
        assert statuses[0]["matches"] == [
            {"message_id": local_receipts[0]["message_id"], "target_id": "local:" + b}
        ]
        assert receipt["processing_run_id"] is None
        assert receipt["processing_status"] == "queued"
        query = {
            "connection_id": bindings[0]["connection_id"],
            "connection_revision": bindings[0]["revision"],
            "session_id": a,
            "message_id": receipt["message_id"],
        }
        history = await ReadChatSessionTool().call(context, **query)
        assert isinstance(history, str) and credential["key"] not in history
        tracked = json.loads(history)["receipt"]
        assert tracked["processing_run_id"] == main_run
        assert tracked["processing_status"] == "completed"
        assert tracked["input_message_id"] == receipt["input_message_id"]
        assert tracked["run_id"] == receipt["run_id"] != main_run
        listed = await ListChatSessionsTool().call(context)
        assert isinstance(listed, str)
        assert any(
            row["session_id"] == a and row["session_status"] == "idle"
            for row in json.loads(listed)["sessions"]
        )
        wrong = await ReadChatSessionTool().call(context, **{**query, "session_id": b})
        assert isinstance(wrong, str)
        assert json.loads(wrong)["receipt"] == {"processing_status": "unavailable"}
        rows = (
            await m.client.get(f"/api/v1/chat/sessions/{a}", headers=m.headers)
        ).json()["data"]["history"]
        sources = [
            row["content"]["agent_source"]
            for row in rows
            if row["content"].get("agent_source")
        ]
        assert [source["message_id"] for source in sources] == [
            local_receipts[0]["message_id"],
            receipt["message_id"],
        ]
        assert sources[0]["session_id"] == b and not sources[0].get("remote")
        assert sources[1]["remote"] and sources[1]["connection_name"] == "Local binding"
        assert [source["display_name"] for source in sources] == ["B", "B"]
        for marker in (
            "LOCAL_REPORT",
            "REMOTE_REPORT",
            *(item["message_id"] for item in sources),
        ):
            assert model_input.count(marker) == 1
    finally:
        remote_sent.set()
        tasks = list(local[1].asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_remote_agent_admission_provenance_and_atomic_budget(remote_tools):
    instances, context, bindings, _ = remote_tools
    local, target, _ = instances
    _, server, _, db, _, users = local
    remote, remote_server, _, remote_db, remote_admin, credential = target
    target_session = await remote_db.create_platform_session(
        creator=remote_admin["resource_owner"]
    )
    tool = SendChatMessageTool()
    selector = {
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
    }
    result = json.loads(
        await tool.call(
            context,
            session_id=target_session.session_id,
            text="Agent remote message",
            **selector,
        )
    )
    assert result["status"] == "accepted", result
    assert type(result["input_message_id"]) is int
    saved_input = await remote_db.get_platform_message_history_by_id(
        result["input_message_id"]
    )
    assert saved_input is not None
    assert saved_input.user_id == target_session.session_id
    item = await webchat_queue_mgr.get_or_create_queue(target_session.session_id).get()
    adapter = WebChatAdapter({}, {}, asyncio.Queue())
    remote_event = adapter.create_event(await adapter.convert_message(item))
    assert (
        remote_event.get_extra("_agent_message_source").public_data()["remote"] is True
    )
    assert "Local binding" in remote_event.message_str
    assert result["message_id"] in remote_event.message_str
    assert saved_input.content["agent_source"]["message_id"] == result["message_id"]
    assert credential["key"] not in remote_event.message_str + json.dumps(result)
    chain = context.context.event.get_extra("_session_message_chain")
    assert chain.count == 1
    # The remote accepted execution survives the tool return and requests its
    # next local send through the still-live origin-initiated polling channel.
    chain.count = 14
    local_target = await db.create_platform_session(creator=users[0]["resource_owner"])
    remote_target = await remote_db.create_platform_session(
        creator=remote_admin["resource_owner"]
    )
    results = await asyncio.gather(
        server.asgi_app.state.services.chat.send_session_message(
            context.context.event, local_target.session_id, "A branch"
        ),
        remote_server.asgi_app.state.services.chat.send_session_message(
            remote_event,
            remote_target.session_id,
            "B branch",
            reply_to_message_id=result["message_id"],
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(row, dict) for row in results) == 1, results
    assert chain.count == 15
    assert "limit reached" in str(results)
    # Human message endpoints never accept a claimed Agent identity.
    forged = await remote.post(
        f"/api/v1/remote-chat/sessions/{target_session.session_id}/messages",
        headers={"Authorization": "RemoteSession " + credential["key"]},
        json={
            "text": "forged",
            "request_id": "10000000-0000-0000-0000-000000000000",
            "agent_source": {"kind": "agent"},
        },
    )
    assert forged.status_code == 422
    for service in (
        server.asgi_app.state.services.remote_chat,
        remote_server.asgi_app.state.services.remote_chat,
    ):
        for task in service.control_tasks:
            task.cancel()
        await asyncio.gather(*service.control_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_live_origin_limit_and_cached_policy(remote_tools):
    """Tighten at origin even for remote local branches and revalidate cached sends.

    Args:
        remote_tools: Two authenticated production dashboard applications.
    """
    instances, context, bindings, _ = remote_tools
    local, target, _ = instances
    _, server, core, _, _, _ = local
    _, remote_server, _, remote_db, remote_admin, _ = target
    tool = SendChatMessageTool()
    selector = {
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
    }
    recipient = await remote_db.create_platform_session(
        creator=remote_admin["resource_owner"]
    )
    token = current_tool_invocation.set(("run", "same-send"))
    try:
        assert (
            json.loads(
                await tool.call(
                    context, session_id=recipient.session_id, text="First", **selector
                )
            )["status"]
            == "accepted"
        )
        item = await webchat_queue_mgr.get_or_create_queue(recipient.session_id).get()
        adapter = WebChatAdapter({}, {}, asyncio.Queue())
        event = adapter.create_event(await adapter.convert_message(item))
        core.astrbot_config["session_messages"]["max_chain_sends"] = 2
        targets = [
            await remote_db.create_platform_session(
                creator=remote_admin["resource_owner"]
            )
            for _ in range(2)
        ]
        results = await asyncio.gather(
            *(
                remote_server.asgi_app.state.services.chat.send_session_message(
                    event, row.session_id, "Branch"
                )
                for row in targets
            ),
            return_exceptions=True,
        )
        assert sum(isinstance(row, dict) for row in results) == 1, results
        chain = context.context.event.get_extra("_session_message_chain")
        assert chain.count == 2 and chain.max_sends == 2
        core.astrbot_config["session_messages"]["enable"] = False
        assert (
            await tool.call(
                context, session_id=recipient.session_id, text="First", **selector
            )
        ).startswith("error:")
    finally:
        current_tool_invocation.reset(token)
        tasks = list(server.asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_final_limit_lowered_while_waiting_for_authority(
    remote_tools, monkeypatch
):
    """Do not enqueue an old reservation after the receiving host lowers its limit.

    Args:
        remote_tools: Independent production source and target instances.
        monkeypatch: Lowers target policy immediately after the authority responds.
    """
    instances, context, bindings, _ = remote_tools
    local, target, _ = instances
    recipient = await target[3].create_platform_session(
        creator=target[4]["resource_owner"]
    )
    selector = {
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
    }
    first = await SendChatMessageTool().call(
        context, session_id=recipient.session_id, text="First", **selector
    )
    assert json.loads(first)["status"] == "accepted"
    item = await webchat_queue_mgr.get_or_create_queue(recipient.session_id).get()
    chain = item[2]["_agent_message_source"].chain
    original = chain.control.reserve

    async def lower_after_response(limit, request_id, consume=True):
        """Lower the target between its successful reservation and final gate."""
        result = await original(limit, request_id, consume)
        target[2].astrbot_config["session_messages"]["max_chain_sends"] = 1
        return result

    monkeypatch.setattr(chain.control, "reserve", lower_after_response)
    adapter = WebChatAdapter({}, {}, asyncio.Queue())
    event = adapter.create_event(await adapter.convert_message(item))
    destination = await target[3].create_platform_session(
        creator=target[4]["resource_owner"]
    )
    try:
        from astrbot.dashboard.services.chat_service import ChatServiceError

        with pytest.raises(ChatServiceError, match="limit reached"):
            await target[1].asgi_app.state.services.chat.send_session_message(
                event, destination.session_id, "Old limit cannot admit this"
            )
        root = context.context.event.get_extra("_session_message_chain")
        assert root.max_sends == 1
        assert webchat_queue_mgr.get_or_create_queue(destination.session_id).empty()
    finally:
        tasks = list(local[1].asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_both_policies_exposure_choice_and_account_boundaries(remote_tools):
    """Reject each new automatic send at its live authorization boundary.

    Args:
        remote_tools: Account-isolated ordinary source and target applications.
    """
    from astrbot.core.tools.interactive_choice_registry import registry
    from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin

    instances, context, bindings, _ = remote_tools
    local, target, _ = instances
    recipient = await target[3].create_platform_session(
        creator=target[4]["resource_owner"]
    )
    principal = context.context.event.get_extra("_dashboard_account")
    adapter = WebChatAdapter({}, {}, asyncio.Queue())
    selector = {
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
    }
    future = asyncio.get_running_loop().create_future()
    try:
        for gate in (
            "source_agent",
            "target_agent",
            "source_remote",
            "target_remote",
            "exposure",
            "choice",
        ):
            source = await local[3].create_platform_session(
                creator=principal.resource_owner
            )
            context.context.event = adapter.create_event(
                await adapter.convert_message(
                    (
                        principal.resource_owner,
                        source.session_id,
                        {
                            "message": [
                                {"type": "plain", "text": "Independent human turn"}
                            ],
                            "message_id": source.session_id,
                            "_dashboard_account": principal,
                        },
                    )
                )
            )
            for instance in (local, target):
                instance[2].astrbot_config["session_messages"]["enable"] = True
                instance[2].astrbot_config["chatui"]["remote_sessions_enabled"] = True
            await target[1].asgi_app.state.services.remote_chat.set_exposure(
                await target[1].asgi_app.state.services.remote_chat.authenticate(
                    target[5]["key"]
                ),
                "all",
                [],
            )
            if gate.endswith("agent"):
                (local if gate.startswith("source") else target)[2].astrbot_config[
                    "session_messages"
                ]["enable"] = False
            elif gate.endswith("remote"):
                (local if gate.startswith("source") else target)[2].astrbot_config[
                    "chatui"
                ]["remote_sessions_enabled"] = False
            elif gate == "exposure":
                service = target[1].asgi_app.state.services.remote_chat
                await service.set_exposure(
                    await service.authenticate(target[5]["key"]), "selected", []
                )
            else:
                registry.add(
                    "remote-agent-choice",
                    build_webchat_unified_msg_origin(recipient),
                    future,
                    {"prompt": "Human only"},
                    0,
                    99999999999,
                )
            result = await SendChatMessageTool().call(
                context, session_id=recipient.session_id, text="Must reject", **selector
            )
            assert isinstance(result, str)
            if gate == "choice":
                assert json.loads(result)["status"] == "accepted"
                await target[1].asgi_app.state.services.chat.stop_session(
                    target[4]["resource_owner"], recipient.session_id
                )
            else:
                assert (
                    result.startswith("error:")
                    or json.loads(result)["status"] == "rejected"
                ), (gate, result)
            assert webchat_queue_mgr.get_or_create_queue(recipient.session_id).empty()
            controls = local[1].asgi_app.state.services.remote_chat.outbound_controls
            assert not any(
                task.done() and task.exception() is not None
                for task in controls.values()
            )
        assert not future.done()
    finally:
        registry.remove("remote-agent-choice")
        tasks = list(local[1].asgi_app.state.services.remote_chat.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_unknown_acceptance_is_never_refunded_or_retried(
    remote_tools, monkeypatch
):
    """A lost response preserves its reservation and invocation's delivery identity.

    Args:
        remote_tools: Independent source and target databases and dashboard APIs.
        monkeypatch: Drops only the already-accepted delivery response.
    """
    instances, context, bindings, _ = remote_tools
    local, target, _ = instances
    service = local[1].asgi_app.state.services.remote_chat
    recipient = await target[3].create_platform_session(
        creator=target[4]["resource_owner"]
    )
    original = service.read_connection
    sends = 0

    async def drop_response(*args, **kwargs):
        """Drop an accepted response while allowing ordinary control requests."""
        nonlocal sends
        result = await original(*args, **kwargs)
        if args[2].endswith("/messages"):
            sends += 1
            raise ApiError(
                "Acceptance unknown",
                status_code=502,
                data={"code": "remote_acceptance_unknown"},
            )
        return result

    monkeypatch.setattr(service, "read_connection", drop_response)
    token = current_tool_invocation.set(("run", "uncertain-send"))
    selector = {
        "connection_id": bindings[0]["connection_id"],
        "connection_revision": bindings[0]["revision"],
    }
    try:
        args = dict(session_id=recipient.session_id, text="Do not retry", **selector)
        first = await SendChatMessageTool().call(context, **args)
        assert isinstance(first, str) and first.startswith("{"), first
        uncertain = json.loads(first)
        assert uncertain["status"] == "unknown"
        assert "message_id" not in uncertain
        raw = await ReadChatSessionTool().call(
            context,
            session_id=recipient.session_id,
            request_id=uncertain["request_id"],
            **selector,
        )
        assert isinstance(raw, str) and raw.startswith("{"), raw
        verified = json.loads(raw)["receipt"]
        assert verified["status"] == "accepted"
        assert verified["request_id"] == uncertain["request_id"]
        assert verified["request_id"] != verified["message_id"]
        assert verified["input_message_id"] == json.loads(raw)["last_message_id"]
        replay = await SendChatMessageTool().call(context, **args)
        assert isinstance(replay, str) and replay.startswith("{"), replay
        assert json.loads(replay)["message_id"] == verified["message_id"]
        conflict = await SendChatMessageTool().call(
            context, **{**args, "text": "changed"}
        )
        assert isinstance(conflict, str) and conflict.startswith("error:")
        assert target[5]["key"] not in raw + replay
        assert sends == 1
        assert context.context.event.get_extra("_session_message_chain").count == 1
        target[2].astrbot_config["session_messages"]["enable"] = False
        revoked = await SendChatMessageTool().call(
            context, session_id=recipient.session_id, text="Do not retry", **selector
        )
        assert (
            revoked.startswith("error:") and "remote_acceptance_unknown" not in revoked
        )
        assert sends == 1
        queue = webchat_queue_mgr.get_or_create_queue(recipient.session_id)
        await queue.get()
        assert queue.empty()
    finally:
        current_tool_invocation.reset(token)
        tasks = list(service.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary",
    [
        "unknown",
        "processing",
        "history",
        "history-revoked",
        "local-switch",
        "source-revoked",
        "rejected",
        "disabled-before-send",
        "channel-failed",
        "legacy-run-only",
        "wrong-target",
        "wrong-message",
        "invalid-input",
        "accepted",
    ],
)
async def test_debug_remote_agent_write_needs_verified_receipt(
    ordinary_chat, monkeypatch, boundary
):
    """Exercise post-send failures at the controlled remote HTTP boundary.

    Args:
        ordinary_chat: Local Dashboard and independent account database.
        monkeypatch: Installs the controlled remote HTTP endpoint.
        boundary: Remote reply or permission check that ends this invocation.
    """
    _, server, core, db, _, users = ordinary_chat
    user = users[0]
    principal = DashboardPrincipal(
        user["account_id"], user["resource_owner"], "user", user["username"]
    )
    source = await db.create_platform_session(creator=principal.resource_owner)
    adapter = WebChatAdapter({}, {}, asyncio.Queue())
    event = adapter.create_event(
        await adapter.convert_message(
            (
                principal.resource_owner,
                source.session_id,
                {
                    "message": [{"type": "plain", "text": "Send a report"}],
                    "message_id": "source",
                    "_dashboard_account": principal,
                },
            )
        )
    )
    chat = server.asgi_app.state.services.chat
    service = chat.remote_chat
    core.astrbot_config["chatui"]["remote_sessions_enabled"] = True
    async with db.get_db() as session:
        account = await session.get(DashboardAccount, principal.account_id)
    connection_id = await service.save_connection(
        account, "Controlled target", "http://remote", "arc_controlled"
    )
    (connection,) = (await service.connections(account))["connections"]
    sends = []
    history = []

    async def remote(request):
        """Return controlled protocol responses and record the actual write.

        Args:
            request: HTTP request sent by the installed remote ChatUI adapter.

        Returns:
            Response from the controlled remote instance.
        """
        path = request.url.path
        if path.endswith("/channels"):
            if boundary == "channel-failed":
                raise httpx.ReadError("Control response lost", request=request)
            data = {"channel_id": "target-channel", "limit": 5}
        elif path.endswith("/poll"):
            await asyncio.Future()
        elif path.endswith("/messages"):
            sends.append(json.loads(request.content))
            if boundary == "rejected":
                return httpx.Response(403)
            if boundary == "local-switch":
                core.astrbot_config["chatui"]["remote_sessions_enabled"] = False
            elif boundary == "source-revoked":
                await db.update_platform_session(source.session_id, archived=1)
            data = {
                "status": boundary
                if boundary in {"unknown", "processing"}
                else "accepted",
                "run_id": "private-remote-run",
            }
            if boundary != "legacy-run-only":
                data.update(
                    session_id="other"
                    if boundary == "wrong-target"
                    else "remote-recipient",
                    message_id="other"
                    if boundary == "wrong-message"
                    else "private-remote-run",
                    input_message_id=True if boundary == "invalid-input" else 1,
                    sequence=1,
                    inbox_status="pending",
                    processing_run_id=None,
                    processing_status="queued",
                    result_message_id=None,
                )
        else:
            assert path.endswith("/history"), path
            history.append(path)
            if boundary == "history-revoked":
                return httpx.Response(403)
            if boundary == "history":
                raise httpx.ReadError("private history details", request=request)
            data = []
        return httpx.Response(200, json={"status": "ok", "data": data})

    remote_httpx = SimpleNamespace(**vars(httpx))
    remote_httpx.AsyncClient = lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(remote), **kwargs
    )
    monkeypatch.setattr(remote_chat_service, "httpx", remote_httpx)
    context = SimpleNamespace(
        context=SimpleNamespace(
            context=SimpleNamespace(session_message_service=chat),
            event=event,
            extra={"main_agent_runner": SimpleNamespace(provider=None, req=None)},
        )
    )
    token = current_team_execution.set(
        NodeExecutionBinding(
            run_id="debug-run",
            team_id="team",
            member_id="sender",
            node_id="send",
            umo=event.unified_msg_origin,
            owner_username=principal.resource_owner,
            config_id=None,
            preview_tool_write=AsyncMock(),
        )
    )
    try:
        tool = SendChatMessageTool()
        args = {
            "connection_id": connection_id,
            "connection_revision": connection["revision"],
            "session_id": "remote-recipient",
            "text": "Reviewed report",
        }
        if boundary == "disabled-before-send":
            core.astrbot_config["chatui"]["remote_sessions_enabled"] = False
            assert (
                await tool.call(context, **args)
                == "error: Remote session connections are disabled"
            )
            assert not sends and not history
            return
        if boundary == "channel-failed":
            assert (
                await tool.call(context, **args) == "error: remote_acceptance_unknown"
            )
            assert not sends and not history
            return
        if boundary == "rejected":
            assert await tool.call(context, **args) == "error: remote_disabled"
        elif boundary == "accepted":
            result = json.loads(await tool.call(context, **args))
            assert result["status"] == "accepted"
            assert result["run_id"] == "private-remote-run"
        else:
            with pytest.raises(
                RemoteChatAcceptanceUnknown,
                match="^Remote message acceptance needs verification$",
            ) as uncertain:
                await tool.call(context, **args)
            diagnostic = "".join(traceback.format_exception(uncertain.value))
            assert "private-remote-run" not in diagnostic
            assert "private history details" not in diagnostic
        (delivery,) = sends
        assert delivery["session_id"] == "remote-recipient"
        assert delivery["text"] == "Reviewed report"
        assert len(history) == int(
            boundary in {"history", "history-revoked", "accepted"}
        )
    finally:
        current_team_execution.reset(token)
        tasks = list(service.control_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
