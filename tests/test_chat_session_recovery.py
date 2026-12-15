"""Ordinary Agent deliveries across Dashboard restarts on one SQLite database."""

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager, closing

import httpx
import pytest

from astrbot.builtin_stars.session_messages.tools import (
    ReadChatSessionTool,
    SendChatMessageTool,
)
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.utils.webchat_access import DashboardPrincipal
from astrbot.dashboard.server import AstrBotDashboard
from tests.test_chat_session_inbox import incoming_messages, send
from tests.test_chat_session_messages import (
    ControlledProvider,
    messaging_runtime,
    read_run_timeline,
    start_chat,
    tool_call,
    wait_until,
)
from tests.test_chat_session_messages import messaging as messaging
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat
from tests.test_remote_chat_connections import (
    connected_instances as connected_instances,
)
from tests.test_remote_chat_creation import remote_tools as remote_tools


@asynccontextmanager
async def reopen(ordinary_chat, monkeypatch, tmp_path, provider):
    """Reopen SQLite and the production ASGI app with a fresh chat runtime.

    Args:
        ordinary_chat: Isolated database, users and configuration.
        monkeypatch: Test-managed isolation for the pipeline.
        tmp_path: Adapter storage.
        provider: Controlled model for the new process.

    Yields:
        Reopened ordinary messaging runtime after startup.
    """
    _, _, core, db, admin, users = ordinary_chat
    await db.engine.dispose()
    await db.initialize()
    server = AstrBotDashboard(core, db, asyncio.Event())
    app = server.asgi_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        runtime = (client, server, core, db, admin, users)
        async with messaging_runtime(runtime, monkeypatch, tmp_path) as m:
            m.providers["gpt-mini"] = provider
            core.provider_manager.inst_map.update(m.providers)
            hub = m.service.unified_stream_hub
            connection = hub.connect(m.user["resource_owner"])
            m.stream = hub.stream(connection)
            try:
                async with app.router.lifespan_context(app):
                    yield m
            finally:
                hub.disconnect(connection)
                await m.stream.aclose()


async def delivery(m, a, b, index=0, *, message_id=None):
    """Send, retry or inspect an ordinary delivery by its original receipt.

    Args:
        m: ChatUI runtime.
        a: Source session.
        b: Target session.
        index: Original invocation identity.
        message_id: Read the original receipt instead of sending.

    Returns:
        Server-issued receipt.
    """
    account = DashboardPrincipal(
        m.user["account_id"], m.user["resource_owner"], "user", m.user["username"]
    )
    source = m.adapter.create_event(
        await m.adapter.convert_message(
            (
                account.resource_owner,
                a,
                {
                    "message": [{"type": "plain", "text": "source"}],
                    "message_id": "source",
                    "_dashboard_account": account,
                },
            )
        )
    )
    context = ContextWrapper(context=AstrAgentContext(context=m.context, event=source))
    if message_id is not None:
        result = await ReadChatSessionTool().call(
            context, session_id=b, message_id=message_id
        )
        assert isinstance(result, str)
        return json.loads(result)["receipt"]
    return json.loads(
        await send(context, b, f"resume item {index}", f"restart-{index}")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("before", "after"), [(1, 3), (3, 1)])
async def test_restart_before_dispatch_keeps_receipt_and_limit(
    ordinary_chat, monkeypatch, tmp_path, before, after
):
    """A claimed input wakes once with its original history and remaining budget.

    Args:
        ordinary_chat: Isolated ordinary accounts.
        monkeypatch: Test-managed isolation for the pipeline.
        tmp_path: Adapter storage.
        before: Chain limit at admission.
        after: Chain limit when reopening the application.
    """
    async with messaging_runtime(ordinary_chat, monkeypatch, tmp_path) as m:
        a, b = m.ids
        m.core.astrbot_config["session_messages"]["max_chain_sends"] = before
        await webchat_queue_mgr.clear_listener()
        receipt = await delivery(m, a, b)
        assert receipt["inbox_status"] == "claimed"
        collector = m.service.chat_runs[receipt["run_id"]].task
        collector.cancel()
        await asyncio.gather(collector, return_exceptions=True)
        m.core.astrbot_config["session_messages"]["max_chain_sends"] = after

    async def respond(kwargs):
        if len(provider.calls) == 1:
            return tool_call("send_chat_message", {"session_id": a, "text": "reply"})
        return LLMResponse(role="assistant", completion_text="finished")

    provider = ControlledProvider("gpt-mini", respond)
    for _ in range(2):
        async with reopen(ordinary_chat, monkeypatch, tmp_path, provider) as m:
            await wait_until(lambda: not m.service.chat_runs_by_session)
            assert len(provider.calls) == 2
            context = json.dumps(provider.calls[0]["contexts"])
            assert context.count("resume item 0") == 1
            assert receipt["message_id"] in context
            assert "limit reached (1 sends)" in json.dumps(
                provider.calls[1]["contexts"]
            )
            retry = await delivery(m, a, b)
            assert retry["message_id"] == receipt["message_id"]
            assert retry["inbox_status"] == "consumed"
            assert [r["id"] for r in await incoming_messages(m, b)] == [
                receipt["input_message_id"]
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["unknown", "consumed", "executing", "stopped"])
async def test_restart_does_not_replay_uncertain_consumed_or_stopped(
    ordinary_chat, monkeypatch, tmp_path, phase
):
    """Never retry a dispatched input or revive a chain stopped at its source.

    Args:
        ordinary_chat: Isolated ordinary accounts.
        monkeypatch: Test-managed isolation for the pipeline.
        tmp_path: Adapter storage.
        phase: Last externally observed stage before shutdown.
    """
    received = asyncio.Event()

    async def respond(kwargs):
        if phase == "executing" and len(provider.calls) == 1:
            return tool_call("list_chat_sessions", {})
        received.set()
        if phase in ("unknown", "executing"):
            await asyncio.Event().wait()
        return LLMResponse(role="assistant", completion_text="finished")

    provider = ControlledProvider("gpt-mini", respond)
    async with messaging_runtime(ordinary_chat, monkeypatch, tmp_path) as m:
        m.providers["gpt-mini"] = provider
        m.core.provider_manager.inst_map.update(m.providers)
        a, b = m.ids
        if phase == "stopped":
            await webchat_queue_mgr.clear_listener()
        receipt = await delivery(m, a, b)
        if phase == "stopped":
            stopped = await m.client.post(
                f"/api/v1/chat/sessions/{a}/stop", headers=m.headers
            )
            assert stopped.status_code == 200, stopped.text
        else:
            await asyncio.wait_for(received.wait(), 10)
        if phase == "consumed":
            await wait_until(lambda: not m.service.chat_runs_by_session)
        else:
            if phase == "executing":
                # Capture the durable state before graceful teardown can write
                # a terminal verdict that an abrupt process exit would lose.
                with (
                    closing(sqlite3.connect(m.db.db_path)) as source,
                    closing(sqlite3.connect(tmp_path / "interrupted.db")) as snapshot,
                ):
                    source.backup(snapshot)
            collector = m.service.chat_runs[receipt["run_id"]].task
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)

    if phase == "executing":
        await m.db.engine.dispose()
        with (
            closing(sqlite3.connect(tmp_path / "interrupted.db")) as snapshot,
            closing(sqlite3.connect(m.db.db_path)) as target,
        ):
            snapshot.backup(target)
    async with reopen(ordinary_chat, monkeypatch, tmp_path, provider) as m:
        observed = await delivery(m, a, b, message_id=receipt["message_id"])
        assert observed["message_id"] == receipt["message_id"]
        if phase == "executing":
            assert observed["inbox_status"] == "consumed"
            assert observed["processing_run_id"] == receipt["run_id"]
            assert observed["processing_status"] == "unknown"
            assert len(provider.calls) == 2
        else:
            expected = "cancelled" if phase == "stopped" else phase
            assert observed["inbox_status"] == expected
            assert observed["processing_status"] == (
                "completed" if phase == "consumed" else expected
            )
            assert len(provider.calls) == (0 if phase == "stopped" else 1)
        assert [r["id"] for r in await incoming_messages(m, b)] == [
            receipt["input_message_id"]
        ]
        if phase in ("executing", "unknown"):
            answers = []

            async def check(kwargs):
                results = [r for r in kwargs["contexts"] if r["role"] == "tool"]
                if not results:
                    return tool_call(
                        "wait_for_chat_sessions",
                        {
                            "targets": [
                                {
                                    "target_id": "local:" + b,
                                    "message_id": receipt["message_id"],
                                }
                            ],
                            "timeout_seconds": 30,
                        },
                    )
                answers.append(json.loads(results[-1]["content"]))
                return LLMResponse(
                    role="assistant", completion_text="Needs verification"
                )

            provider.respond = check
            await start_chat(m, a, "Inspect the interrupted assignment")
            await wait_until(lambda: not m.service.chat_runs_by_session)
            assert answers[0]["status"] == "attention"
            assert answers[0]["targets"][0]["status"] == "unknown"


@pytest.mark.asyncio
async def test_restart_keeps_remote_reservation_without_granting_local_authority(
    remote_tools, monkeypatch, tmp_path
):
    """A desynchronized peer cannot spend or refund the origin's reservations.

    Args:
        remote_tools: Ordinary tool context and two bound Dashboard instances.
        monkeypatch: Test-managed isolation for the pipeline.
        tmp_path: Adapter storage.
    """
    (local, remote, _), context, bindings, _ = remote_tools
    _, server, core, db, _, users = local
    _, peer, peer_core, peer_db, peer_admin, _ = remote
    peer_core.astrbot_config["session_messages"]["max_chain_sends"] = 2
    a = context.context.event.session_id.rsplit("!", 1)[-1]
    b = (await db.create_platform_session(users[0]["resource_owner"])).session_id
    c = (await peer_db.create_platform_session(peer_admin["resource_owner"])).session_id
    tool = SendChatMessageTool()
    first = await tool.call(context, session_id=b, text="local job")
    assert isinstance(first, str)
    first = json.loads(first)
    second = await tool.call(
        context,
        connection_id=bindings[0]["connection_id"],
        connection_revision=bindings[0]["revision"],
        session_id=c,
        text="remote job",
    )
    assert isinstance(second, str)
    second = json.loads(second)
    assert first["status"] == second["status"] == "accepted"
    tasks = [
        *server.asgi_app.state.services.remote_chat.control_tasks,
        server.asgi_app.state.services.chat.chat_runs[first["run_id"]].task,
        peer.asgi_app.state.services.chat.chat_runs[second["run_id"]].task,
    ]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for sid in (b, c):
        webchat_queue_mgr.remove_queues(sid)

    async def respond(kwargs):
        if len(provider.calls) == 1:
            return tool_call("send_chat_message", {"session_id": a, "text": "reply"})
        return LLMResponse(role="assistant", completion_text="finished")

    provider = ControlledProvider("gpt-mini", respond)
    recipient = (*remote[:5], [peer_admin, users[0]])
    async with reopen(recipient, monkeypatch, tmp_path, provider) as m:
        history = (
            await m.client.get(f"/api/v1/chat/sessions/{c}", headers=m.headers)
        ).json()["data"]["history"]
        assert history[0]["id"] == second["input_message_id"]
        assert "remote job" in json.dumps(history)
        assert not provider.calls
    async with reopen(local, monkeypatch, tmp_path, provider) as m:
        await wait_until(lambda: not m.service.chat_runs_by_session)
        assert len(provider.calls) == 2
        assert "limit reached (2 sends)" in json.dumps(provider.calls[1]["contexts"])


@pytest.mark.asyncio
async def test_restart_orders_claimed_and_pending_inputs_in_one_run(
    ordinary_chat, monkeypatch, tmp_path
):
    """Resume inputs accepted during startup in the same order as history.

    Args:
        ordinary_chat: Isolated ordinary accounts.
        monkeypatch: Test-managed isolation for the pipeline.
        tmp_path: Adapter storage.
    """
    async with messaging_runtime(ordinary_chat, monkeypatch, tmp_path) as m:
        a, b = m.ids
        await webchat_queue_mgr.clear_listener()
        receipts = [await delivery(m, a, b, index) for index in range(3)]
        assert [item["inbox_status"] for item in receipts] == [
            "claimed",
            "pending",
            "pending",
        ]
        collectors = [m.service.chat_runs[item["run_id"]].task for item in receipts]
        for collector in collectors:
            collector.cancel()
        await asyncio.gather(*collectors, return_exceptions=True)

    async def respond(kwargs):
        return LLMResponse(role="assistant", completion_text="all received")

    provider = ControlledProvider("gpt-mini", respond)
    async with reopen(ordinary_chat, monkeypatch, tmp_path, provider) as m:
        await wait_until(lambda: not m.service.chat_runs_by_session)
        (request,) = provider.calls
        context = json.dumps(request["contexts"])
        positions = []
        for index, receipt in enumerate(receipts):
            assert context.count(f"resume item {index}") == 1
            positions.append(context.index(receipt["message_id"]))
            observed = await delivery(m, a, b, message_id=receipt["message_id"])
            assert observed["inbox_status"] == "consumed"
            assert observed["processing_status"] == "completed"
            assert observed["processing_run_id"] == receipts[0]["run_id"]
        assert positions == sorted(positions)
        timeline = await read_run_timeline(m.stream, b, receipts[0]["run_id"])
        # WebChat also sends a typing signal with the same run ID. Only the
        # admission announcement carries the persisted input.
        starts = [f for f in timeline if f["type"] == "run_started"]
        assert {f["message_id"] for f in starts} == {receipts[0]["run_id"]}
        assert [
            f["data"]["input_message"]["id"]
            for f in starts
            if f["data"].get("input_message")
        ] == [receipts[0]["input_message_id"]]
        assert [r["id"] for r in await incoming_messages(m, b)] == [
            item["input_message_id"] for item in receipts
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["disable", "archive", "delete", "global"])
async def test_no_restart_after_access_revocation(
    ordinary_chat, monkeypatch, tmp_path, revocation
):
    """Restoring access after a restart cannot revive revoked work.

    Args:
        ordinary_chat: Isolated ordinary accounts.
        monkeypatch: Test-managed isolation for the pipeline.
        tmp_path: Adapter storage.
        revocation: Account or target state change before shutdown.
    """
    async with messaging_runtime(ordinary_chat, monkeypatch, tmp_path) as m:
        a, b = m.ids
        await webchat_queue_mgr.clear_listener()
        receipt = await delivery(m, a, b)
        collector = m.service.chat_runs[receipt["run_id"]].task
        admin = {"Authorization": f"Bearer {m.admin['token']}"}
        account = f"/api/v1/accounts/{m.user['account_id']}"
        session = f"/api/v1/chat/sessions/{b}"
        if revocation == "global":
            m.core.astrbot_config["session_messages"]["enable"] = False
        else:
            if revocation == "disable":
                result = await m.client.post(f"{account}/disable", headers=admin)
            elif revocation == "archive":
                result = await m.client.post(f"{session}/archive", headers=m.headers)
            else:
                result = await m.client.delete(session, headers=m.headers)
            assert result.status_code == 200, result.text
        collector.cancel()
        await asyncio.gather(collector, return_exceptions=True)

    async def respond(kwargs):
        return LLMResponse(role="assistant", completion_text="unexpected")

    provider = ControlledProvider("gpt-mini", respond)
    if revocation == "disable":
        # The administrator remains able to sign in after revoking the account.
        ordinary_chat = (*ordinary_chat[:5], [m.admin, m.foreign])
    async with reopen(ordinary_chat, monkeypatch, tmp_path, provider) as m:
        await wait_until(lambda: not m.service.chat_runs_by_session)
        assert not provider.calls
        if revocation == "global":
            m.core.astrbot_config["session_messages"]["enable"] = True
        elif revocation == "disable":
            result = await m.client.post(f"{account}/enable", headers=admin)
            assert result.status_code == 200, result.text
        elif revocation == "archive":
            result = await m.client.post(f"{session}/unarchive", headers=m.headers)
            assert result.status_code == 200, result.text
    async with reopen(ordinary_chat, monkeypatch, tmp_path, provider) as m:
        await wait_until(lambda: not m.service.chat_runs_by_session)
        assert not provider.calls


@pytest.mark.asyncio
async def test_upgrade_does_not_turn_historical_agent_text_into_work(
    ordinary_chat, monkeypatch, tmp_path
):
    """Upgrade a database containing only historical Agent provenance.

    Args:
        ordinary_chat: Isolated ordinary accounts.
        monkeypatch: Test-managed isolation for the pipeline.
        tmp_path: Adapter storage.
    """

    async def respond(kwargs):
        return LLMResponse(role="assistant", completion_text="historical reply")

    provider = ControlledProvider("gpt-mini", respond)
    async with messaging_runtime(ordinary_chat, monkeypatch, tmp_path) as m:
        m.providers["gpt-mini"] = provider
        m.core.provider_manager.inst_map.update(m.providers)
        a, b = m.ids
        receipt = await delivery(m, a, b)
        await wait_until(lambda: not m.service.chat_runs_by_session)
        assert len(provider.calls) == 1
        # Recreate the pre-inbox schema only in this throwaway SQLite fixture.
        async with m.db.engine.begin() as connection:
            await connection.exec_driver_sql("DROP TABLE chat_session_inbox")
            await connection.exec_driver_sql(
                "DROP TABLE chat_session_remote_reservations"
            )

    async with reopen(ordinary_chat, monkeypatch, tmp_path, provider) as m:
        await wait_until(lambda: not m.service.chat_runs_by_session)
        assert [r["id"] for r in await incoming_messages(m, b)] == [
            receipt["input_message_id"]
        ]
        assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_source_stop_excludes_claimed_input_before_next_model_call(messaging):
    """A stopped sender cannot reach the model alongside another sender's input.

    Args:
        messaging: Ordinary accounts and an isolated WebChat pipeline.
    """
    m = messaging
    a, b = m.ids
    c = (
        await m.db.create_platform_session(creator=m.user["resource_owner"])
    ).session_id
    m.ids.append(c)
    started = asyncio.Event()
    release = asyncio.Event()

    async def respond(kwargs):
        if len(provider.calls) == 1:
            started.set()
            await asyncio.wait_for(release.wait(), 20)
        if len(provider.calls) <= 2:
            return tool_call("list_chat_sessions", {})
        return LLMResponse(role="assistant", completion_text="received")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    run_id = await start_chat(m, b, "human starts B")
    await asyncio.wait_for(started.wait(), 10)
    try:
        stopped = await delivery(m, a, b)
        valid = await delivery(m, c, b, 1)
        assert stopped["inbox_status"] == valid["inbox_status"] == "claimed"
        response = await m.client.post(
            f"/api/v1/chat/sessions/{a}/stop", headers=m.headers
        )
        assert response.status_code == 200
    finally:
        release.set()
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert "resume item 0" not in json.dumps(provider.calls)
    assert "resume item 1" in json.dumps(provider.calls)
    cancelled = await delivery(m, a, b, message_id=stopped["message_id"])
    assert cancelled["inbox_status"] == "cancelled"
    assert cancelled["processing_run_id"] is None
    processed = await delivery(m, c, b, message_id=valid["message_id"])
    assert processed["inbox_status"] == "consumed"
    assert processed["processing_run_id"] == run_id


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["resume", "stop", "timeout"])
async def test_full_queue_when_resuming_releases_collector(
    messaging, monkeypatch, outcome
):
    """Keep a deferred delivery pending until a queue slot can be secured.

    Args:
        messaging: Ordinary accounts and an isolated WebChat pipeline.
        monkeypatch: Simulate adapter saturation while releasing a human choice.
        outcome: Reopen the queue, stop the source or time out.
    """
    from astrbot.core.tools.interactive_choice_registry import registry
    from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin

    m = messaging
    a, b = m.ids
    umo = build_webchat_unified_msg_origin(await m.db.get_platform_session_by_id(b))
    choice = asyncio.get_running_loop().create_future()
    registry.add("deferred-full", umo, choice, {"prompt": "Choose"}, 0, 99999999999)
    attempted = asyncio.Event()
    release = asyncio.Event()

    async def respond(kwargs):
        return LLMResponse(role="assistant", completion_text="received")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    queue = webchat_queue_mgr.get_or_create_queue(b)
    enqueue = queue.put_nowait

    def full(item):
        attempted.set()
        raise asyncio.QueueFull

    async def wait_for_space(item):
        attempted.set()
        await release.wait()
        if outcome == "timeout":
            raise asyncio.TimeoutError
        enqueue(item)

    try:
        receipt = await delivery(m, a, b)
        assert receipt["inbox_status"] == "pending"
        monkeypatch.setattr(queue, "put_nowait", full)
        monkeypatch.setattr(queue, "put", wait_for_space)
        registry.resolve("deferred-full", {"choice_id": "yes"})
        await asyncio.wait_for(attempted.wait(), 10)
        pending = await delivery(m, a, b, message_id=receipt["message_id"])
        assert pending["inbox_status"] == "pending"
        if outcome == "stop":
            response = await m.client.post(
                f"/api/v1/chat/sessions/{a}/stop", headers=m.headers
            )
            assert response.status_code == 200
        release.set()
        await wait_until(lambda: not m.service.chat_runs_by_session)
        observed = await delivery(m, a, b, message_id=receipt["message_id"])
        expected = {"resume": "completed", "stop": "cancelled", "timeout": "failed"}
        assert observed["processing_status"] == expected[outcome]
        assert len(provider.calls) == (1 if outcome == "resume" else 0)
        assert [row["id"] for row in await incoming_messages(m, b)] == [
            receipt["input_message_id"]
        ]
    finally:
        release.set()
        registry.remove("deferred-full")
