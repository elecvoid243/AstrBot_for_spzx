"""Real ChatUI admission, main Agent tools, follow-ups and disconnected history."""

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from jsonschema import Draft202012Validator

from astrbot.builtin_stars.session_messages.tools import (
    CreateChatSessionTool,
    SendChatMessageTool,
    WaitForChatMessageTool,
)
from astrbot.core import astr_main_agent as ama
from astrbot.core import sp
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, current_tool_invocation
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.pipeline.context import PipelineContext
from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
    InternalAgentSubStage,
)
from astrbot.core.pipeline.respond.stage import RespondStage
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.platform.sources.webchat.webchat_adapter import WebChatAdapter
from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.func_tool_manager import FunctionToolManager
from astrbot.core.provider.provider import Provider
from astrbot.core.star.context import Context
from astrbot.core.tools.interactive_choice_registry import registry
from astrbot.core.utils.webchat_access import DashboardPrincipal
from astrbot.dashboard.services.chat_service import ChatServiceError
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat


class ControlledProvider(Provider):
    """Deterministic model operating through the production function tool loop."""

    def __init__(self, model, respond):
        super().__init__(
            {
                "id": model,
                "type": "openai_chat_completion",
                "modalities": ["text", "tool_use"],
                "max_context_tokens": 100000,
            },
            {},
        )
        self.set_model(model)
        self.respond = respond
        self.calls = []

    def get_current_key(self):
        return "test"

    def set_key(self, key):
        pass

    async def get_models(self):
        return [self.get_model()]

    async def text_chat(self, **kwargs):
        self.calls.append(
            json.loads(
                json.dumps(
                    {
                        key: kwargs.get(key)
                        for key in ("prompt", "model", "llm_params", "contexts")
                    },
                    default=str,
                )
            )
        )
        return await self.respond(kwargs)

    async def text_chat_stream(self, **kwargs):
        response = await self.text_chat(**kwargs)
        if not response.tools_call_name:
            response.is_chunk = True
            yield response
        response.is_chunk = False
        yield response

    def meta(self):
        return SimpleNamespace(type="controlled", id=self.get_model())


class MessagingContext(Context):
    def __init__(self, core, service, providers):
        self.core = core
        self.session_message_service = service
        self.conversation_manager = core.conversation_manager
        self.provider_manager = SimpleNamespace(llm_tools=FunctionToolManager())
        self.providers = providers
        self.subagent_orchestrator = None
        self.kb_manager = SimpleNamespace()

        async def persona(umo, **kwargs):
            return (
                "test",
                {
                    "prompt": self.get_config(umo).get(
                        "test_persona_prompt", "Use the supplied tools when requested."
                    ),
                    "_begin_dialogs_processed": [],
                    "tools": self.get_config(umo).get("test_persona_tools"),
                },
                None,
                False,
            )

        self.persona_manager = SimpleNamespace(
            resolve_selected_persona=AsyncMock(side_effect=persona)
        )

    def get_config(self, umo=None):
        key = self.core.umop_config_router.get_conf_id_for_umop(umo) if umo else None
        return self.core.astrbot_config_mgr.confs[key or "default"]

    def get_llm_tool_manager(self):
        return self.provider_manager.llm_tools

    def get_provider_by_id(self, provider_id):
        return self.providers.get(provider_id)

    async def get_using_provider_async(self, umo=None):
        return self.providers["gpt-mini"]


@asynccontextmanager
async def messaging_runtime(ordinary_chat, monkeypatch, tmp_path):
    """Run real admission, main Agent and response stages on isolated resources.

    Args:
        ordinary_chat: Production API and temporary account database.
        monkeypatch: Isolates optional metrics, skills and image storage.
        tmp_path: Storage for this test's adapter files.

    Yields:
        Production services, controlled models and owned session identities.
    """
    # A core restart can reload the built-in plugin after test collection.
    from astrbot.builtin_stars.session_messages.main import Main

    client, server, core, db, admin, users = ordinary_chat
    service = server.asgi_app.state.services.chat
    service.conv_mgr = core.conversation_manager
    monkeypatch.setattr(
        "astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal.db_helper",
        db,
    )
    monkeypatch.setattr("astrbot.core.utils.metrics.Metric.upload", AsyncMock())
    monkeypatch.setattr(
        "astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal._record_internal_agent_stats",
        AsyncMock(),
    )
    cfg = core.astrbot_config
    cfg["provider_settings"].update(
        streaming_response=False,
        computer_use_runtime="none",
        datetime_system_prompt=False,
        identifier=False,
        web_search=False,
    )
    cfg["provider_settings"]["proactive_capability"]["add_cron_tools"] = False
    cfg["subagent_orchestrator"]["main_enable"] = False
    monkeypatch.setattr(ama, "_handle_webchat", AsyncMock())
    monkeypatch.setattr(ama, "retrieve_knowledge_base", AsyncMock(return_value=None))
    skill_manager = MagicMock()
    skill_manager.list_skills.return_value = []
    skill_manager.list_workspace_skills.return_value = []
    monkeypatch.setattr(ama, "SkillManager", lambda: skill_manager)
    monkeypatch.setattr(
        "astrbot.core.platform.sources.webchat.webchat_adapter.get_astrbot_data_path",
        lambda: str(tmp_path),
    )
    providers = {}
    context = MessagingContext(core, service, providers)
    context._db = db
    core.plugin_manager.context = context
    await Main(context).initialize()
    adapter = WebChatAdapter({}, {}, asyncio.Queue())
    ctx = PipelineContext(cfg, core.plugin_manager, "default", db)
    waking = WakingCheckStage()
    await waking.initialize(ctx)

    respond = RespondStage()
    await respond.initialize(ctx)

    class ExecuteAgent:
        async def process(self, event):
            stage = InternalAgentSubStage()
            await stage.initialize(
                PipelineContext(
                    context.get_config(event.unified_msg_origin),
                    core.plugin_manager,
                    "default",
                    db,
                )
            )
            async for _ in stage.process(event, ""):
                yield

    pipeline = PipelineScheduler.__new__(PipelineScheduler)
    pipeline.ctx = ctx
    pipeline.stages = [waking, ExecuteAgent(), respond]
    tasks = []
    events = []

    async def deliver(item):
        event = adapter.create_event(await adapter.convert_message(item))
        events.append(event)
        tasks.append(asyncio.create_task(pipeline.execute(event)))

    webchat_queue_mgr.set_listener(deliver)
    headers = {"Authorization": f"Bearer {users[0]['token']}"}
    ids = []
    for label in ("A", "B"):
        sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
            "data"
        ]["session_id"]
        await db.update_platform_session(sid, display_name=label)
        ids.append(sid)
    data = SimpleNamespace(
        client=client,
        server=server,
        core=core,
        db=db,
        service=service,
        context=context,
        providers=providers,
        events=events,
        tasks=tasks,
        headers=headers,
        ids=ids,
        user=users[0],
        foreign=users[1],
        admin=admin,
    )
    data.adapter = adapter
    try:
        yield data
    finally:
        await webchat_queue_mgr.clear_listener()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for sid in ids:
            webchat_queue_mgr.remove_queues(sid)


@pytest_asyncio.fixture
async def messaging(ordinary_chat, monkeypatch, tmp_path):
    async with messaging_runtime(ordinary_chat, monkeypatch, tmp_path) as runtime:
        yield runtime


def tool_call(name, args):
    return LLMResponse(
        role="assistant",
        tools_call_name=[name],
        tools_call_args=[args],
        tools_call_ids=[f"call-{name}"],
    )


async def wait_until(predicate):
    # Windows may coalesce short sleeps, so measure the actual ten-second budget.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 10
    while loop.time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Timed out waiting for chat execution")


async def start_chat(messaging, sid, text):
    """Submit an ordinary user's message on the unified ChatUI route.

    Args:
        messaging: Isolated ChatUI fixture.
        sid: Owned session ID.
        text: Human request.

    Returns:
        Admitted run ID.
    """
    response = await messaging.client.post(
        "/api/v1/chat/send",
        headers=messaging.headers,
        json={"session_id": sid, "content": [{"type": "plain", "text": text}]},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]["run_id"]


async def read_run_timeline(stream, sid, run_id):
    """Read unified frames for one session including all overlapping inputs.

    Args:
        stream: Live or resumed unified event stream.
        sid: Session under observation.
        run_id: Main run whose end closes the observation window.

    Returns:
        Session frames up to and including the main run's end.
    """
    timeline = []
    while True:
        frame = json.loads((await asyncio.wait_for(anext(stream), 12))[6:])
        if frame.get("session_id") != sid:
            continue
        timeline.append(frame)
        if frame["type"] == "end" and frame["message_id"] == run_id:
            return timeline


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delegated", "names"),
    [(3, "BCD"), (0, "BCD"), (1, "BCD"), (0, "BCDEFGHIJK")],
    ids=["shared", "independent", "mixed", "ten"],
)
async def test_concurrent_worker_reports_to_waiting_commander(
    messaging, monkeypatch, delegated, names
):
    """Match simultaneous reports to real receipts, model input and saved messages.

    Args:
        messaging: Isolated ChatUI with real Agent tools and storage.
        monkeypatch: Observe the start of the real wait without changing its result.
        delegated: Number of workers started by A instead of the user.
        names: Worker labels, each on its own ordinary conversation.
    """
    m = messaging
    for label in names[1:]:
        sid = (
            await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)
        ).json()["data"]["session_id"]
        await m.db.update_platform_session(sid, display_name=label)
        m.ids.append(sid)
    a, *workers = m.ids
    helper = (
        await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)
    ).json()["data"]["session_id"]
    m.ids.append(helper)
    labels = dict(zip(workers, names, strict=True))
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 6 if delegated else 3
    extra_target = None
    if not delegated and len(workers) == 3:
        extra_target = (
            await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)
        ).json()["data"]["session_id"]
        m.ids.append(extra_target)
    ready = set()
    waiting = asyncio.Event()
    release = asyncio.Event()
    receipts = {}
    reported = asyncio.Event()
    final_inputs = []
    wait = WaitForChatMessageTool.call

    async def observe_wait(tool, context, **kwargs):
        waiting.set()
        return await wait(tool, context, **kwargs)

    monkeypatch.setattr(WaitForChatMessageTool, "call", observe_wait)
    preparing = asyncio.Event()
    resume = asyncio.Event()
    if delegated == 1:
        select_model = m.service.validate_chat_selection

        async def pause_forward(owner, sid, data, **kwargs):
            selection = await select_model(owner, sid, data, **kwargs)
            if sid == helper and data.get("message") == "ACK_STOPPED":
                preparing.set()
                await asyncio.wait_for(resume.wait(), 10)
            return selection

        monkeypatch.setattr(m.service, "validate_chat_selection", pause_forward)

    async def respond(kwargs):
        contexts = kwargs.get("contexts", [])
        text = json.dumps([kwargs.get("prompt"), contexts], ensure_ascii=False)
        results = [item["content"] for item in contexts if item["role"] == "tool"]
        if "COMMANDER_START" not in text and (
            "ACK_" in text
            or "OTHER_TASK" in text
            or ("C_EXTRA" in text and "TASK_C" not in text)
        ):
            return LLMResponse(role="assistant", completion_text="acknowledged")
        if "COMMANDER_START" in text:
            if len(results) < delegated:
                sid = workers[len(results)]
                return tool_call(
                    "send_chat_message",
                    {"session_id": sid, "text": "TASK_" + labels[sid]},
                )
            # A can have a fourth, unrelated budget before independent workers report.
            if not delegated and not results:
                return tool_call(
                    "send_chat_message", {"session_id": helper, "text": "OTHER_TASK"}
                )
            dispatches = delegated or 1
            if len(results) > dispatches:
                await asyncio.wait_for(reported.wait(), 10)
            if len(results) == dispatches or (
                text.count("REPORT_") < len(workers)
                and len(results) < dispatches + len(workers)
            ):
                return tool_call("wait_for_chat_message", {"timeout_seconds": 5})
            if len(workers) == 3 and "ambiguous forward" not in text:
                return tool_call(
                    "send_chat_message",
                    {"session_id": helper, "text": "ambiguous forward"},
                )
            if delegated == 3 and "over budget" not in text:
                return tool_call(
                    "send_chat_message",
                    {
                        "session_id": workers[0],
                        "text": "over budget",
                        "reply_to_message_id": json.loads(receipts[workers[0]])[
                            "message_id"
                        ],
                    },
                )
            if delegated == 1:
                for worker, marker in zip(
                    workers[:2], ("ACK_STOPPED", "ACK_LIVE"), strict=True
                ):
                    if marker in text:
                        continue
                    return tool_call(
                        "send_chat_message",
                        {
                            "session_id": helper,
                            "text": marker,
                            "reply_to_message_id": json.loads(receipts[worker])[
                                "message_id"
                            ],
                        },
                    )
            if not delegated and len(workers) == 3:
                for label in ("B1", "B2", "B3", "C1", "C2", "D1", "D2"):
                    if "ACK_" + label not in text:
                        worker = workers[names.index(label[0])]
                        # Keep startup and shutdown admission races out of the budget check.
                        await wait_until(
                            lambda: worker not in m.service.chat_runs_by_session
                        )
                        return tool_call(
                            "send_chat_message",
                            {"session_id": worker, "text": "ACK_" + label},
                        )
            final_inputs.append((text, results))
            return LLMResponse(role="assistant", completion_text="reports received")
        sid = next(sid for sid, label in labels.items() if "TASK_" + label in text)
        # C spends one extra send before reporting, so mixing up C and D is visible.
        extra = extra_target is not None and labels[sid] == "C"
        if extra and not results:
            return tool_call(
                "send_chat_message", {"session_id": extra_target, "text": "C_EXTRA"}
            )
        if len(results) == int(extra):
            if extra:
                assert json.loads(results[0])["session_id"] == extra_target
            ready.add(sid)
            if len(ready) == len(workers):
                release.set()
            await asyncio.wait_for(release.wait(), 10)
            await asyncio.wait_for(waiting.wait(), 10)
            return tool_call(
                "send_chat_message", {"session_id": a, "text": "REPORT_" + labels[sid]}
            )
        receipts[sid] = results[-1]
        if len(receipts) == len(workers):
            reported.set()
        return LLMResponse(role="assistant", completion_text="report attempted")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", respond)
    m.core.provider_manager.inst_map.update(m.providers)
    owner = m.user["resource_owner"]
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        commander = await start_chat(m, a, "COMMANDER_START")
        await asyncio.gather(
            *(start_chat(m, sid, "TASK_" + labels[sid]) for sid in workers[delegated:])
        )
        if delegated == 1:
            # A is forwarding B's report to a third party. Stop B during preparation.
            await asyncio.wait_for(preparing.wait(), 10)
            try:
                stopped = await m.client.post(
                    f"/api/v1/chat/sessions/{workers[0]}/stop", headers=m.headers
                )
                assert stopped.status_code == 200
            finally:
                resume.set()
        frames = await read_run_timeline(live, a, commander)
        await wait_until(lambda: not m.service.chat_runs_by_session)
    finally:
        await live.aclose()
    history = (
        await m.client.get(f"/api/v1/chat/sessions/{a}", headers=m.headers)
    ).json()["data"]["history"]
    assert receipts.keys() == labels.keys()
    assert not any(r.startswith("error:") for r in receipts.values()), receipts
    accepted = {sid: json.loads(r) for sid, r in receipts.items()}
    ((model_input, results),) = final_inputs
    for index in range(delegated):
        dispatch = json.loads(results[index])
        assert dispatch["status"] == "accepted"
        assert dispatch["session_id"] == workers[index]
    if delegated == 3:
        assert "reply_to_message_id" in results[-2]
        assert results[-1] == "error: Automatic message chain limit reached (6 sends)"
    if delegated == 1:
        assert "reply_to_message_id" in results[-3]
        assert "stopped by the user" in results[-2]
        assert json.loads(results[-1])["session_id"] == helper
        forwarded = (
            await m.client.get(f"/api/v1/chat/sessions/{helper}", headers=m.headers)
        ).json()["data"]["history"]
        assert "ACK_LIVE" in json.dumps(forwarded) and "ACK_STOPPED" not in json.dumps(
            forwarded
        )
        from astrbot.core.goal.goal_service import build_goal_turn_event

        continuation = build_goal_turn_event(m.events[0], "continue", "goal")
        stopped = await m.client.post(
            f"/api/v1/chat/sessions/{a}/stop", headers=m.headers
        )
        assert stopped.status_code == 200
        for worker in workers[1:]:
            with pytest.raises(ChatServiceError, match="stopped by the user"):
                await m.service.send_session_message(
                    continuation,
                    helper,
                    "after stop",
                    reply_to_message_id=accepted[worker]["message_id"],
                )
    if not delegated:
        assert json.loads(results[0])["session_id"] == helper
        if len(workers) == 3:
            ambiguous, b1, b2, b3, c1, c2, d1, d2 = results[-8:]
            assert "reply_to_message_id" in ambiguous
            assert "limit reached" in b3 and "limit reached" in c2
            for sid, replies in zip(workers, ((b1, b2), (c1,), (d1, d2)), strict=True):
                assert all(json.loads(reply)["session_id"] == sid for reply in replies)
                rows = (
                    await m.client.get(
                        f"/api/v1/chat/sessions/{sid}", headers=m.headers
                    )
                ).json()["data"]["history"]
                assert [
                    row["content"]["message"]
                    for row in rows
                    if row["content"].get("agent_source")
                ] == [
                    [{"type": "plain", "text": f"ACK_{labels[sid]}{i}"}]
                    for i in range(1, len(replies) + 1)
                ]
    assert model_input.count("REPORT_") == len(accepted)
    reports = "\n".join(results).split("[Agent message; server-verified source: ")[1:]
    assert len(reports) == len(accepted)
    model_order = []
    for report in reports:
        source, body = report.split("]\n", 1)
        identity = json.loads(source)
        assert identity["account_id"] == m.user["account_id"]
        sid = identity["session_id"]
        assert sid in accepted
        assert identity["message_id"] == accepted[sid]["message_id"]
        model_order.append(identity["message_id"])
        assert "REPORT_" + labels[sid] in body
    incoming = [row for row in history if row["content"].get("agent_source")]
    announced = [
        frame["data"]["input_message"]
        for frame in frames
        if frame["type"] == "run_started" and frame["message_id"] != commander
    ]
    for rows in (incoming, announced):
        assert [
            row["content"]["agent_source"]["message_id"] for row in rows
        ] == model_order
        assert len(rows) == len(accepted)
        assert {row["content"]["agent_source"]["session_id"] for row in rows} == set(
            accepted
        )
        for row in rows:
            sid = row["content"]["agent_source"]["session_id"]
            assert accepted[sid]["status"] == "accepted_follow_up"
            assert accepted[sid]["session_id"] == a
            assert (
                row["content"]["agent_source"]["message_id"]
                == accepted[sid]["message_id"]
            )
            assert accepted[sid]["input_message_id"] == row["id"]
            assert row["content"]["message"] == [
                {"type": "plain", "text": "REPORT_" + labels[sid]}
            ]
            assert model_input.count("REPORT_" + labels[sid]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("visible_reply", [False, True], ids=["work-only", "reply"])
@pytest.mark.parametrize(
    "failure_mode",
    [
        "provider",
        "full_queue",
        "queue_error",
        "overlapping_failure",
        "cancelled_history",
        "history_error",
        "boundary_queue_full",
    ],
)
async def test_failed_delivery_does_not_claim_a_running_recipient(
    messaging, monkeypatch, failure_mode, visible_reply
):
    """A failed A send must leave B available for an independent C chain.

    Args:
        messaging: Real SQLite, admission and main Agent execution fixture.
        monkeypatch: Injects an exception before queue acceptance.
        failure_mode: Configuration rejection, queue saturation, enqueue failure,
            or delayed rejection overlapping a different successful chain.
        visible_reply: Whether the tool sends a visible reply before the follow-up.
    """
    m = messaging
    a, b = m.ids
    c = (
        await m.db.create_platform_session(creator=m.user["resource_owner"])
    ).session_id
    m.ids.append(c)
    entered = asyncio.Event()
    release = asyncio.Event()
    expect_c = False

    class HoldRecipient(FunctionTool):
        async def call(self, context, **kwargs):
            if visible_reply:
                event = context.context.event
                await event.send(event.plain_result("Progress before C"))
            entered.set()
            await release.wait()
            return await WaitForChatMessageTool().call(context, timeout_seconds=3)

    m.context.add_llm_tools(
        HoldRecipient(
            name="hold_recipient",
            description="Hold the real recipient tool round.",
            parameters={"type": "object", "properties": {}},
        )
    )

    async def respond(kwargs):
        contexts = kwargs.get("contexts", [])
        if not any(item.get("role") == "tool" for item in contexts):
            return tool_call("hold_recipient", {})
        if expect_c:
            assert "independent C message" in json.dumps(contexts)
        return LLMResponse(role="assistant", completion_text="C message received")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map["gpt-mini"] = provider
    selected = await m.client.put(
        f"/api/v1/chat/sessions/{b}/selection",
        headers=m.headers,
        json={"selected_provider": "gpt-mini", "selected_model": "gpt-4o-mini"},
    )
    assert selected.json()["status"] == "ok"
    owner = m.user["resource_owner"]
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    human_run_id = await start_chat(m, b, "human starts B")
    try:
        await asyncio.wait_for(entered.wait(), 5)
        recipient = m.events[0]
        account = DashboardPrincipal(
            m.user["account_id"],
            m.user["resource_owner"],
            "user",
            m.user["username"],
        )
        contexts = []
        for sid in (a, c):
            event = m.adapter.create_event(
                await m.adapter.convert_message(
                    (
                        account.resource_owner,
                        sid,
                        {
                            "message": [{"type": "plain", "text": "source"}],
                            "message_id": "source-" + sid,
                            "_dashboard_account": account,
                        },
                    )
                )
            )
            contexts.append(
                SimpleNamespace(context=SimpleNamespace(context=m.context, event=event))
            )
        tool = SendChatMessageTool()
        accepted = None
        if failure_mode == "provider":
            m.core.provider_manager.inst_map.pop("gpt-mini")
            failed = await tool.call(contexts[0], session_id=b, text="failed A message")
            assert "Chat model is unavailable" in failed
        elif failure_mode == "full_queue":
            # Pause only the input listener; B's real model/tool run remains live.
            listener = webchat_queue_mgr._listener_tasks[b]
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
            queue = webchat_queue_mgr.get_or_create_queue(b)
            while not queue.full():
                queue.put_nowait(None)
            try:
                assert "queue is full" in await tool.call(
                    contexts[0], session_id=b, text="failed A message"
                )
            finally:
                while not queue.empty():
                    queue.get_nowait()
                webchat_queue_mgr._start_listener_if_needed(b)
        elif failure_mode == "queue_error":
            queue = webchat_queue_mgr.get_or_create_queue(b)

            def fail_enqueue(item):
                raise RuntimeError("injected enqueue failure")

            with monkeypatch.context() as scoped:
                scoped.setattr(queue, "put_nowait", fail_enqueue)
                with pytest.raises(RuntimeError, match="injected enqueue failure"):
                    await tool.call(contexts[0], session_id=b, text="failed A message")
        elif failure_mode == "overlapping_failure":
            preparing = asyncio.Event()
            finish_failure = asyncio.Event()
            original_selection = m.service.validate_chat_selection

            async def delayed_failure(owner, sid, data, **kwargs):
                result = await original_selection(owner, sid, data, **kwargs)
                if data.get("message") == "failed A message":
                    preparing.set()
                    await finish_failure.wait()
                    raise ChatServiceError("delayed settings rejection")
                return result

            with monkeypatch.context() as scoped:
                scoped.setattr(m.service, "validate_chat_selection", delayed_failure)
                pending = asyncio.create_task(
                    tool.call(contexts[0], session_id=b, text="failed A message")
                )
                try:
                    await asyncio.wait_for(preparing.wait(), 5)
                    accepted = json.loads(
                        await tool.call(
                            contexts[1], session_id=b, text="independent C message"
                        )
                    )
                finally:
                    finish_failure.set()
                    failed = await pending
                assert "delayed settings rejection" in failed
        elif failure_mode == "boundary_queue_full":
            queue = m.service.chat_runs[recipient.message_obj.message_id].back_queue
            original_put = queue.put_nowait

            def fail_boundary(item):
                if item.get("type") == "_user_message_boundary":
                    raise asyncio.QueueFull
                original_put(item)

            with monkeypatch.context() as scoped:
                scoped.setattr(queue, "put_nowait", fail_boundary)
                assert "collector is busy" in await asyncio.wait_for(
                    tool.call(contexts[0], session_id=b, text="failed A message"), 5
                )
        else:
            inserted = asyncio.Event()
            finish_insert = asyncio.Event()
            original_insert = m.service.platform_history_mgr.insert

            async def pause_insert(**kwargs):
                row = await original_insert(**kwargs)
                if kwargs["content"].get("agent_source"):
                    inserted.set()
                    if failure_mode == "history_error":
                        raise RuntimeError("injected history failure")
                    await finish_insert.wait()
                return row

            with monkeypatch.context() as scoped:
                scoped.setattr(m.service.platform_history_mgr, "insert", pause_insert)
                pending = asyncio.create_task(
                    tool.call(contexts[0], session_id=b, text="failed A message")
                )
                try:
                    await asyncio.wait_for(inserted.wait(), 5)
                    if failure_mode == "cancelled_history":
                        pending.cancel()
                finally:
                    finish_insert.set()
                if failure_mode == "history_error":
                    with pytest.raises(RuntimeError, match="injected history failure"):
                        await pending
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await pending
        failed_chain = contexts[0].context.event.get_extra("_session_message_chain")
        assert failed_chain.count == 0
        assert b not in failed_chain.sessions
        assert recipient.get_extra("_session_message_chain") is None
        history = (
            await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
        ).json()["data"]["history"]
        assert "failed A message" not in json.dumps(history)

        m.core.provider_manager.inst_map["gpt-mini"] = provider
        if accepted is None:
            accepted = json.loads(
                await tool.call(
                    contexts[1],
                    session_id=b,
                    text="independent C message",
                )
            )
        assert accepted["status"] == "accepted_follow_up"
        expect_c = True
        committed = contexts[1].context.event.get_extra("_session_message_chain")
        assert committed.count == 1
        assert recipient.get_extra("_session_message_chain") is None
        # A later failure in the same chain cannot undo the accepted C send.
        m.core.provider_manager.inst_map.pop("gpt-mini")
        assert "Chat model is unavailable" in await tool.call(
            contexts[1],
            session_id=b,
            text="second C send fails",
        )
        assert committed.count == 1
        assert recipient.get_extra("_session_message_chain") is None
        release.set()
        frames = await read_run_timeline(live, b, human_run_id)
        history = (
            await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
        ).json()["data"]["history"]
        incoming = [row for row in history if row["content"].get("agent_source")]
        assert len(incoming) == 1
        assert incoming[0]["content"]["agent_source"]["session_id"] == c
        assert incoming[0]["id"] == accepted["input_message_id"]
        assert [row["content"]["type"] for row in history] == (
            ["user", "bot", "user", "bot"] if visible_reply else ["user", "user", "bot"]
        )
        assert "C message received" in json.dumps(history[-1])
        assert "hold_recipient" in json.dumps(history[-1])
        assert "independent C message" in json.dumps(provider.calls[-1])
        cursor = next(
            frame["seq"] for frame in frames if frame["type"] == "run_started"
        )
        replay = hub.stream(hub.connect(owner, hub.epoch, {b: cursor}))
        try:
            replayed = await read_run_timeline(replay, b, human_run_id)
        finally:
            await replay.aclose()
        for timeline in (frames, replayed):
            for rejected in ("failed A message", "second C send fails"):
                assert rejected not in json.dumps([timeline, history, provider.calls])
            inputs = [
                frame["data"]["input_message"]
                for frame in timeline
                if frame["type"] == "run_started"
                and frame["message_id"] != human_run_id
            ]
            assert [item["id"] for item in inputs] == [incoming[0]["id"]]
            assert inputs[0]["content"]["agent_source"]["session_id"] == c
            segments = [
                frame["data"]
                for frame in timeline
                if frame["type"] == "message_segment"
            ]
            assert len(segments) == int(visible_reply)
            if visible_reply:
                assert segments[0]["user"]["id"] == incoming[0]["id"]
                assert segments[0]["previous"]["id"] == history[1]["id"]
                assert "Progress before C" in json.dumps(history[1])
    finally:
        m.core.provider_manager.inst_map["gpt-mini"] = provider
        release.set()
        await live.aclose()
        await asyncio.gather(*m.tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_idle_history_write_is_reclaimed(messaging, monkeypatch):
    """A provisional input must stay invisible through cancellation and retry.

    Args:
        messaging: Real SQLite, input admission and main Agent execution fixture.
        monkeypatch: Pauses admission after the database assigns the history ID.
    """
    m = messaging
    a, b = m.ids

    async def receive(kwargs):
        return LLMResponse(role="assistant", completion_text="idle output saved")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", receive)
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
    await m.service.send_session_message(source, b, "previous accepted input")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    previous = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    assert "idle output saved" in json.dumps(previous)
    previous_ids = {row["id"] for row in previous}
    assert len(m.events) == 1
    staged = asyncio.Event()
    release = asyncio.Event()
    inserted_ids = []
    original_insert = m.service.platform_history_mgr.insert

    async def pause_after_insert(**kwargs):
        row = await original_insert(**kwargs)
        if kwargs["content"].get("agent_source"):
            inserted_ids.append(row.id)
            staged.set()
            await release.wait()
        return row

    with monkeypatch.context() as scoped:
        scoped.setattr(m.service.platform_history_mgr, "insert", pause_after_insert)
        sender = asyncio.create_task(
            m.service.send_session_message(source, b, "cancelled idle input")
        )
        try:
            await asyncio.wait_for(staged.wait(), 5)
            detail = await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
            assert detail.json()["data"]["history"] == previous
            sender.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await sender

    history = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    assert "cancelled idle input" not in json.dumps(history)
    assert {row["id"] for row in history} == previous_ids
    assert await m.db.get_platform_message_history_by_id(inserted_ids[0]) is None
    assert source.get_extra("_session_message_chain").count == 1
    assert not m.service.chat_runs_by_session
    assert webchat_queue_mgr.get_or_create_queue(b).empty()
    assert len(m.events) == 1

    await m.service.send_session_message(source, b, "valid retry after cancellation")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    history = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    assert "valid retry after cancellation" in json.dumps(history)
    assert "cancelled idle input" not in json.dumps(history)
    assert previous_ids <= {row["id"] for row in history}
    assert source.get_extra("_session_message_chain").count == 2


@pytest.mark.asyncio
async def test_accepted_chain_survives_announcement_failure(messaging, monkeypatch):
    """An exception after enqueue cannot turn an accepted delivery into a rollback.

    Args:
        messaging: Real SQLite and main Agent execution fixture.
        monkeypatch: Fails the announcement after its normal publication.
    """
    m = messaging
    a, b = m.ids

    async def receive(kwargs):
        return LLMResponse(role="assistant", completion_text="accepted output saved")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", receive)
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
    original = webchat_queue_mgr.put_system_event

    async def fail_announcement(cid, payload):
        result = await original(cid, payload)
        if payload.get("synthetic") and payload.get("type") == "run_started":
            raise RuntimeError("injected post-acceptance failure")
        return result

    monkeypatch.setattr(webchat_queue_mgr, "put_system_event", fail_announcement)
    accepted = await m.service.send_session_message(
        source, b, "accepted despite announcement failure"
    )
    assert accepted["status"] == "accepted"
    chain = source.get_extra("_session_message_chain")
    assert chain.count == 1 and b in chain.sessions
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert m.events[0].get_extra("_session_message_chain") is chain
    history = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    assert "accepted output saved" in json.dumps(history)
    await m.service.stop_session(account.resource_owner, b)
    with pytest.raises(ChatServiceError, match="stopped by the user"):
        await m.service.send_session_message(source, b, "same chain cannot restart")
    assert chain.count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("admission_change", ["limit", "stop", "choice"])
async def test_concurrent_admissions_recheck_limit_and_stop(
    messaging, monkeypatch, admission_change
):
    """Overlapping validations still commit one final slot and respect user stop.

    Args:
        messaging: Real SQLite and main Agent execution fixture.
        monkeypatch: Pauses both sends inside the ordinary settings resolver.
        admission_change: Change the message budget, user-stop or waiting-choice gate.
    """
    from astrbot.builtin_stars.session_messages.tools import SessionMessageChain

    m = messaging
    a, b = m.ids
    c = (
        await m.db.create_platform_session(creator=m.user["resource_owner"])
    ).session_id
    m.ids.append(c)

    async def receive(kwargs):
        return LLMResponse(role="assistant", completion_text="concurrent input saved")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", receive)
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
    chain = SessionMessageChain(count=14, sessions={a})
    source.set_extra("_session_message_chain", chain)
    callback = webchat_queue_mgr._listener_callback
    await webchat_queue_mgr.clear_listener()
    prepared = []
    release = asyncio.Event()
    original = m.service.validate_chat_selection

    async def pause_selection(owner, sid, data, **kwargs):
        result = await original(owner, sid, data, **kwargs)
        prepared.append(sid)
        await release.wait()
        if admission_change == "choice" and sid == c:
            # Exercise the pending winner every time, even on a fast host.
            await asyncio.shield(tasks[0])
        return result

    monkeypatch.setattr(m.service, "validate_chat_selection", pause_selection)
    tasks = [
        asyncio.create_task(
            m.service.send_session_message(source, sid, "concurrent input")
        )
        for sid in (b, c)
    ]
    pending_choice = asyncio.get_running_loop().create_future()
    try:
        await wait_until(lambda: len(prepared) == 2)
        if admission_change == "stop":
            await m.service.stop_session(account.resource_owner, b)
        elif admission_change == "choice":
            from astrbot.dashboard.services.chat_service import (
                build_webchat_unified_msg_origin,
            )

            target = await m.db.get_platform_session_by_id(b)
            registry.add(
                "admission-choice",
                build_webchat_unified_msg_origin(target),
                pending_choice,
                {"prompt": "Human only"},
                0,
                99999999999,
            )
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        accepted = [result for result in results if isinstance(result, dict)]
        rejected = [
            result for result in results if isinstance(result, ChatServiceError)
        ]
        assert len(accepted) == len(rejected) == 1, results
        assert chain.count == 15
        if admission_change == "stop":
            assert "stopped by the user" in str(rejected[0])
        elif admission_change == "choice":
            assert "limit reached" in str(rejected[0])
            assert not pending_choice.done()
            if accepted[0]["session_id"] == b:
                assert accepted[0]["inbox_status"] == "pending"
                assert webchat_queue_mgr.get_or_create_queue(b).empty()
            registry.resolve("admission-choice", {"choice_id": "confirmed"})
            await wait_until(
                lambda: (
                    not webchat_queue_mgr.get_or_create_queue(
                        accepted[0]["session_id"]
                    ).empty()
                )
            )
        else:
            assert "limit reached" in str(rejected[0])
        assert chain.sessions == {a, accepted[0]["session_id"]}
        rejected_id = next(sid for sid in (b, c) if sid != accepted[0]["session_id"])
        rejected_history = (
            await m.client.get(
                f"/api/v1/chat/sessions/{rejected_id}", headers=m.headers
            )
        ).json()["data"]["history"]
        assert not any(row["content"].get("agent_source") for row in rejected_history)
        if admission_change == "stop":
            assert b in chain.stopped
            with pytest.raises(ChatServiceError, match="stopped by the user"):
                await m.service.send_session_message(source, b, "same chain retry")
        assert (
            sum(webchat_queue_mgr.get_or_create_queue(sid).qsize() for sid in (b, c))
            == 1
        )
        webchat_queue_mgr.set_listener(callback)
        await wait_until(lambda: not m.service.chat_runs_by_session)
        history = (
            await m.client.get(
                f"/api/v1/chat/sessions/{accepted[0]['session_id']}", headers=m.headers
            )
        ).json()["data"]["history"]
        assert "concurrent input saved" in json.dumps(history)
    finally:
        registry.remove("admission-choice")
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        webchat_queue_mgr.set_listener(callback)


@pytest.mark.asyncio
async def test_wait_tool_requires_persona_permission_and_owned_sources(messaging):
    """Limit both the model schema and the source information visible to it.

    Args:
        messaging: Real ChatUI with two ordinary sessions and a second account.
    """
    m = messaging
    a, b = m.ids
    foreign = await m.db.create_platform_session(creator=m.foreign["resource_owner"])
    schemas = []
    responses = []
    invalid = [
        ["local:" + foreign.session_id],
        ["local:missing"],
        [],
        ["local:" + a, "local:missing"],
    ]

    async def respond(kwargs):
        schemas.append(kwargs["func_tool"].openai_schema())
        if "CHECK_SOURCES" in json.dumps(kwargs["contexts"]):
            results = [
                row["content"] for row in kwargs["contexts"] if row["role"] == "tool"
            ]
            if len(results) < len(invalid):
                return tool_call(
                    "wait_for_chat_message",
                    {"from_target_ids": invalid[len(results)], "timeout_seconds": 1},
                )
            responses.extend(results)
        return LLMResponse(role="assistant", completion_text="done")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", respond)
    m.core.provider_manager.inst_map.update(m.providers)
    m.core.astrbot_config["test_persona_tools"] = ["send_chat_message"]
    await start_chat(m, a, "SEND_ONLY")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert "send_chat_message" in json.dumps(schemas[0])
    assert "wait_for_chat_message" not in json.dumps(schemas[0])
    m.core.astrbot_config["test_persona_tools"] = ["wait_for_chat_message"]
    await start_chat(m, b, "CHECK_SOURCES")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert "from_target_ids" in json.dumps(schemas[-1])
    assert responses == ["error: Invalid or unavailable message source"] * len(invalid)


@pytest.mark.asyncio
@pytest.mark.parametrize("wake", ["match", "early", "human", "timeout", "stop"])
async def test_filtered_wait_preserves_unrelated_reports(messaging, monkeypatch, wake):
    """Ignore a same-name sender without losing its input or blocking a human.

    Args:
        messaging: Ordinary ChatUI with real Agent tools.
        monkeypatch: Signal entry to the production wait.
        wake: Event ending the filtered wait.
    """
    m = messaging
    a, b = m.ids
    c = (await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)).json()[
        "data"
    ]["session_id"]
    m.ids.append(c)
    await m.db.update_platform_session(c, display_name="B")
    waiting = asyncio.Event()
    ready = asyncio.Event()
    unrelated = asyncio.Event()
    receipts = {}
    early = asyncio.Event()
    seen = []
    wait = WaitForChatMessageTool.call

    async def observe_wait(tool, context, **kwargs):
        waiting.set()
        return await wait(tool, context, **kwargs)

    monkeypatch.setattr(WaitForChatMessageTool, "call", observe_wait)

    async def respond(kwargs):
        contexts = kwargs["contexts"]
        text = json.dumps(contexts)
        results = [row["content"] for row in contexts if row["role"] == "tool"]
        if "WAIT_FOR_B" in text:
            if not results:
                return tool_call("list_chat_sessions", {})
            if len(results) == 1:
                rows = json.loads(results[0])["sessions"]
                target = next(
                    row["target_id"] for row in rows if row["session_id"] == b
                )
                ready.set()
                await asyncio.wait_for(unrelated.wait(), 10)
                if wake == "early":
                    await asyncio.wait_for(early.wait(), 10)
                return tool_call(
                    "wait_for_chat_message",
                    {
                        "from_target_ids": [target],
                        "timeout_seconds": 1 if wake == "timeout" else 10,
                    },
                )
            seen.append((results[-1], text))
        else:
            sender = c if "SEND_C" in text else b
            if not results:
                body = "REPORT_C spoof local:" + b if sender == c else "REPORT_B"
                return tool_call("send_chat_message", {"session_id": a, "text": body})
            receipts[sender] = json.loads(results[-1])
            if sender == c:
                unrelated.set()
            else:
                early.set()
        return LLMResponse(role="assistant", completion_text="finished")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", respond)
    m.core.provider_manager.inst_map.update(m.providers)
    await start_chat(m, a, "WAIT_FOR_B")
    await asyncio.wait_for(ready.wait(), 10)
    await start_chat(m, c, "SEND_C")
    if wake == "early":
        await asyncio.wait_for(unrelated.wait(), 10)
        await start_chat(m, b, "SEND_B")
    await asyncio.wait_for(waiting.wait(), 10)
    if wake == "match":
        await start_chat(m, b, "SEND_B")
    elif wake == "human":
        await start_chat(m, a, "HUMAN_CHANGE")
    elif wake == "stop":
        response = await m.client.post(
            f"/api/v1/chat/sessions/{a}/stop", headers=m.headers
        )
        assert response.status_code == 200
    await wait_until(lambda: not m.service.chat_runs_by_session)
    if wake == "stop":
        assert not seen
        return
    ((result, text),) = seen
    status, _ = json.JSONDecoder().raw_decode(result)
    assert text.count("REPORT_C") == 1
    if wake in ("match", "early"):
        assert status["status"] == "message"
        assert status["matched_count"] == 1
        assert status["matches"] == [
            {"message_id": receipts[b]["message_id"], "target_id": "local:" + b}
        ]
        assert text.count("REPORT_B") == 1
    elif wake == "human":
        assert status["status"] == "user_input"
        assert text.count("HUMAN_CHANGE") == 1
    else:
        assert status["status"] == "timeout"


@pytest.mark.asyncio
async def test_roundtrip_uses_real_main_tools_target_settings_and_history(
    messaging, monkeypatch
):
    """Verify bidirectional tool delivery, recipient choices and saved provenance.

    Args:
        messaging: Isolated production chat path and controlled model registry.
        monkeypatch: Observes when the real waiting tool starts.
    """
    m = messaging
    a, b = m.ids
    waiting = asyncio.Event()
    results = []
    original_wait = WaitForChatMessageTool.call

    async def observe_wait(tool, context, **kwargs):
        waiting.set()
        return await original_wait(tool, context, **kwargs)

    monkeypatch.setattr(WaitForChatMessageTool, "call", observe_wait)

    async def respond_a(kwargs):
        contexts = kwargs.get("contexts", [])
        text = json.dumps(contexts, ensure_ascii=False)
        tools = [item for item in contexts if item.get("role") == "tool"]
        if len(tools) == 0:
            return tool_call("list_chat_sessions", {})
        if len(tools) == 1:
            assert b in text
            return tool_call(
                "send_chat_message",
                {"session_id": b, "text": "/stop Please reply to A"},
            )
        if len(tools) == 2:
            assert "accepted" in text
            return tool_call("wait_for_chat_message", {"timeout_seconds": 5})
        assert "reply from B" in text
        assert "server-verified source" in text
        assert "Incoming Agent messages" in text
        results.append("A received B")
        return LLMResponse(role="assistant", completion_text="A received B")

    async def respond_b(kwargs):
        text = json.dumps(kwargs.get("contexts", []), ensure_ascii=False)
        assert "Agent message; server-verified source" in text
        assert "Please reply to A" in text
        assert kwargs["model"] == "recipient-model"
        assert kwargs["llm_params"]["thinking_effort"] == "xhigh"
        assert "Recipient profile only" in text
        if not any(item.get("role") == "tool" for item in kwargs.get("contexts", [])):
            await asyncio.wait_for(waiting.wait(), 5)
            return tool_call(
                "send_chat_message", {"session_id": a, "text": "reply from B"}
            )
        assert "accepted_follow_up" in text
        return LLMResponse(role="assistant", completion_text="B complete")

    m.providers.update(
        {
            "gpt-mini": ControlledProvider("gpt-mini", respond_a),
            "recipient": ControlledProvider("recipient", respond_b),
        }
    )
    m.core.provider_manager.inst_map.update(m.providers)
    m.core.provider_manager.providers_config.append(
        {
            "id": "recipient",
            "enable": True,
            "provider_source_id": "openai-source",
            "model": "recipient-model",
        }
    )
    recipient_profile = deepcopy(dict(m.core.astrbot_config))
    recipient_profile["test_persona_prompt"] = "Recipient profile only"
    m.core.astrbot_config_mgr.confs["recipient-profile"] = recipient_profile
    config_result = await m.client.put(
        f"/api/v1/chat/sessions/{b}/config",
        headers=m.headers,
        json={"config_id": "recipient-profile"},
    )
    assert config_result.json()["status"] == "ok", config_result.text
    project = await m.server.asgi_app.state.services.chat_projects.create_project(
        m.user["resource_owner"], {"title": "Recipient project"}
    )
    await m.db.add_session_to_project(b, project["project_id"], 0)
    response = await m.client.put(
        f"/api/v1/chat/sessions/{b}/selection",
        headers=m.headers,
        json={
            "selected_provider": "recipient",
            "selected_model": "recipient-model",
            "thinking_effort": "xhigh",
        },
    )
    assert response.json()["status"] == "ok", response.text
    response = await asyncio.wait_for(
        m.client.post(
            "/api/v1/chat",
            headers=m.headers,
            json={"session_id": a, "message": "start roundtrip"},
        ),
        15,
    )
    assert response.status_code == 200
    assert m.providers["gpt-mini"].calls, response.text
    await wait_until(lambda: bool(results))
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert all(task.exception() is None for task in m.tasks if task.done())
    for sid, source in ((b, a), (a, b)):
        history = (
            await m.client.get(f"/api/v1/chat/sessions/{sid}", headers=m.headers)
        ).json()["data"]["history"]
        incoming = [row for row in history if row["content"].get("agent_source")]
        assert len(incoming) == 1
        assert incoming[0]["content"]["agent_source"]["session_id"] == source
        assert (
            incoming[0]["content"]["agent_source"]["account_id"] == m.user["account_id"]
        )
        assert any(row["content"]["type"] == "bot" for row in history)
    assert (
        len([event for event in m.events if event.get_extra("_agent_message_source")])
        == 2
    )
    assert m.events[0].get_extra("_session_message_chain").count == 2
    assert (
        await m.db.get_project_by_session(b, m.user["resource_owner"])
    ).project_id == project["project_id"]


@pytest.mark.asyncio
async def test_receipt_is_not_reply_authority_until_follow_up_is_consumed(messaging):
    """A known delivery ID only becomes usable after the model receives its text.

    Args:
        messaging: Real ChatUI execution with a paused receiving model.
    """
    from astrbot.core.goal.goal_service import build_goal_turn_event

    m = messaging
    a, b = m.ids
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 1
    ready = asyncio.Event()
    sent = asyncio.Event()
    receipt = {}
    outcomes = []
    snapshots = []

    async def respond(kwargs):
        contexts = kwargs["contexts"]
        results = [row["content"] for row in contexts if row["role"] == "tool"]
        if "RECEIVER_START" in json.dumps(contexts):
            ready.set()
            await asyncio.wait_for(sent.wait(), 10)
            if not results:
                snapshots.append(build_goal_turn_event(m.events[0], "continue", "goal"))
            if len(results) < 2:
                return tool_call(
                    "send_chat_message",
                    {
                        "session_id": a,
                        "text": "attempt reply",
                        "reply_to_message_id": receipt["message_id"],
                    },
                )
            outcomes.extend(results)
        elif not results:
            return tool_call(
                "send_chat_message", {"session_id": b, "text": "RECEIVER_INPUT"}
            )
        else:
            receipt.update(json.loads(results[0]))
            sent.set()
        return LLMResponse(role="assistant", completion_text="finished")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", respond)
    m.core.provider_manager.inst_map.update(m.providers)
    await start_chat(m, b, "RECEIVER_START")
    await asyncio.wait_for(ready.wait(), 10)
    await start_chat(m, a, "SEND_NOW")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert receipt["status"] == "accepted_follow_up"
    before, after = outcomes
    assert before.startswith("error: reply_to_message_id")
    assert "RECEIVER_INPUT" in before and receipt["message_id"] in before
    assert "limit reached" in after
    # A goal snapshot taken before consumption cannot borrow a later arrival.
    with pytest.raises(ChatServiceError, match="reply_to_message_id"):
        await m.service.send_session_message(
            snapshots[0], a, "too early", reply_to_message_id=receipt["message_id"]
        )
    with pytest.raises(ChatServiceError, match="automatic turn"):
        await m.service.send_session_message(snapshots[0], a, "no new budget")
    continuation = build_goal_turn_event(m.events[0], "continue", "goal")
    for reference in (None, receipt["message_id"]):
        with pytest.raises(ChatServiceError, match="limit reached"):
            await m.service.send_session_message(
                continuation, a, "still exhausted", reply_to_message_id=reference
            )


@pytest.mark.asyncio
async def test_forward_only_from_consumed_input_and_keep_its_limit(messaging):
    """Reject made-up and historical references while charging a creation's first send.

    Args:
        messaging: Ordinary ChatUI API and controlled model.
    """
    m = messaging
    a, b = m.ids
    m.core.astrbot_config["session_messages"]["max_chain_sends"] = 2
    outcomes = []
    deliveries = []

    async def respond(kwargs):
        contexts = kwargs["contexts"]
        contexts = contexts[
            max(i for i, row in enumerate(contexts) if row["role"] == "user") :
        ]
        results = [item["content"] for item in contexts if item["role"] == "tool"]
        text = "\n".join(str(item["content"]) for item in contexts)
        if "START_WORK" in text:
            if not results:
                return tool_call(
                    "send_chat_message", {"session_id": b, "text": "DO_WORK"}
                )
            deliveries.append(json.loads(results[0]))
        elif "NEW_TASK" in text:
            if not results:
                return tool_call(
                    "send_chat_message",
                    {
                        "session_id": a,
                        "text": "STALE",
                        "reply_to_message_id": deliveries[0]["message_id"],
                    },
                )
            outcomes.append(results[-1])
        elif "DO_WORK" in text:
            source, _ = json.JSONDecoder().raw_decode(
                text.split("[Agent message; server-verified source: ")[1]
            )
            if not results:
                return tool_call(
                    "send_chat_message",
                    {
                        "session_id": a,
                        "text": "FORGED",
                        "reply_to_message_id": "made-up",
                    },
                )
            if len(results) == 1:
                return tool_call(
                    "create_chat_session",
                    {
                        "title": "Helper",
                        "text": "FORWARDED",
                        "reply_to_message_id": source["message_id"],
                    },
                )
            if len(results) == 2:
                return tool_call(
                    "send_chat_message",
                    {
                        "session_id": a,
                        "text": "OVER_LIMIT",
                        "reply_to_message_id": source["message_id"],
                    },
                )
            outcomes.extend(results)
        return LLMResponse(role="assistant", completion_text="finished")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", respond)
    m.core.provider_manager.inst_map.update(m.providers)
    for config in m.core.provider_manager.providers_config:
        if config["id"] == "gpt-mini":
            config["model"] = "gpt-mini"
    await start_chat(m, a, "START_WORK")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert len(outcomes) == 3, outcomes
    assert "reply_to_message_id" in outcomes[0] and outcomes[0].startswith("error:")
    assert not outcomes[1].startswith("error:"), outcomes
    created = json.loads(outcomes[1])
    m.ids.append(created["session_id"])
    assert created["send"]["status"] == "accepted"
    assert "limit reached" in outcomes[2]
    rows = (
        await m.client.get(
            f"/api/v1/chat/sessions/{created['session_id']}", headers=m.headers
        )
    ).json()["data"]["history"]
    assert (
        rows[0]["content"]["agent_source"]["message_id"]
        == created["send"]["message_id"]
    )
    assert any(
        "FORWARDED" in json.dumps(call) for call in m.providers["gpt-mini"].calls
    )
    await start_chat(m, b, "NEW_TASK")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert len(outcomes) == 4 and "reply_to_message_id" in outcomes[-1]
    history = (
        await m.client.get(f"/api/v1/chat/sessions/{a}", headers=m.headers)
    ).json()["data"]["history"]
    assert not any(row["content"].get("agent_source") for row in history)


@pytest.mark.asyncio
async def test_rejections_stop_limit_and_human_restart(messaging, monkeypatch):
    """Verify access, human-choice admission, deletion races and stop boundaries.

    Args:
        messaging: Isolated production chat path.
        monkeypatch: Schedules deletion immediately before shared admission.
    """
    m = messaging
    a, b = m.ids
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
    context = SimpleNamespace(context=SimpleNamespace(context=m.context, event=source))
    tool = SendChatMessageTool()
    foreign = await m.db.create_platform_session(creator=m.foreign["resource_owner"])
    archived = await m.db.create_platform_session(creator=account.resource_owner)
    await m.db.update_platform_session(archived.session_id, archived=1)
    self_send = await tool.call(context, session_id=a, text="test")
    assert "own session" in self_send, self_send
    with pytest.raises(ChatServiceError, match="own session"):
        await m.service.send_session_message(source, a, "test")
    for sid in (foreign.session_id, archived.session_id, "deleted", "side-thread"):
        result = await tool.call(context, session_id=sid, text="test")
        assert result.startswith("error:"), result
    assert "Only session_id and text" in await tool.call(
        context, session_id=b, text="test", sender_id="forged"
    )
    source.set_extra("_dashboard_account", {"account_id": account.account_id})
    assert "trusted" in await tool.call(context, session_id=b, text="test")
    source.set_extra("_dashboard_account", account)
    await sp.global_put(
        "tool_permissions", {"_default": {"send_chat_message": "admin"}}
    )
    guarded = (
        m.context.get_llm_tool_manager()
        .get_full_tool_set()
        .get_tool("send_chat_message")
    )
    assert "requires admin" in await guarded.call(
        context, session_id=b, text="not authorized"
    )
    await sp.global_put("tool_permissions", {})
    target = await m.db.get_platform_session_by_id(b)
    from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin

    umo = build_webchat_unified_msg_origin(target)
    future = asyncio.get_running_loop().create_future()
    registry.add("waiting", umo, future, {"prompt": "Human only"}, 0, 99999999999)
    waiting = await m.service.send_session_message(
        m.adapter.create_event(source.message_obj), b, "yes"
    )
    assert waiting["inbox_status"] == "pending"
    assert not future.done()
    await m.service.stop_session(account.resource_owner, b)
    registry.remove("waiting")
    await wait_until(lambda: not m.service.chat_runs_by_session)
    m.service.chat_runs_by_session[b] = {"preparing"}
    preparing = await m.service.send_session_message(
        m.adapter.create_event(source.message_obj), b, "test"
    )
    assert preparing["inbox_status"] == "pending"
    await m.service.stop_session(account.resource_owner, b)
    m.service.chat_runs_by_session[b].discard("preparing")
    await wait_until(lambda: not m.service.chat_runs_by_session)

    async def reply(kwargs):
        return LLMResponse(role="assistant", completion_text="background complete")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", reply)
    accepted = json.loads(
        await tool.call(context, session_id=b, text="background text")
    )
    assert accepted["status"] == "accepted"
    await wait_until(lambda: not m.service.chat_runs_by_session)
    assert m.providers["gpt-mini"].calls
    initial_history = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    assert "background complete" in json.dumps(initial_history)
    # Delete after discovery, immediately before the shared admission entry.
    disappearing = await m.db.create_platform_session(creator=account.resource_owner)
    original_build = m.service.build_chat_stream

    async def delete_before_admission(*args, **kwargs):
        await m.db.delete_platform_session(disappearing.session_id)
        return await original_build(*args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(m.service, "build_chat_stream", delete_before_admission)
        assert "unavailable" in await tool.call(
            context, session_id=disappearing.session_id, text="racing deletion"
        )
    assert await m.db.get_platform_session_by_id(disappearing.session_id) is None
    chain = source.get_extra("_session_message_chain")
    await m.service.stop_session(account.resource_owner, b)
    assert "stopped by the user" in await tool.call(
        context, session_id=b, text="restart attempt"
    )
    # A real human starts a fresh turn even while the old chain remains stopped.
    response = await m.client.post(
        "/api/v1/chat",
        headers=m.headers,
        json={"session_id": b, "message": "human restart"},
    )
    assert "background complete" in response.text
    assert b in chain.stopped
    chain.stopped.clear()
    chain.count = 15
    assert "limit reached" in await tool.call(context, session_id=b, text="over limit")
    assert chain.count == 15
    from astrbot.core.goal.goal_service import build_goal_turn_event

    continuation = build_goal_turn_event(source, "goal continuation", "goal-test")
    assert continuation.get_extra("_session_message_chain") is chain
    history = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    agent = next(row for row in history if row["content"].get("agent_source"))
    with pytest.raises(ChatServiceError, match="provenance"):
        await m.service.update_message(
            account.resource_owner,
            {"session_id": b, "message_id": agent["id"], "content": agent["content"]},
        )


@pytest.mark.asyncio
async def test_stop_between_acceptance_and_execution_keeps_input_but_does_not_run(
    messaging,
):
    m = messaging
    a, b = m.ids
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
    await webchat_queue_mgr.clear_listener()
    accepted = await m.service.send_session_message(source, b, "do not run after stop")
    await m.service.stop_session(account.resource_owner, b)
    item = await webchat_queue_mgr.get_or_create_queue(b).get()
    event = m.adapter.create_event(await m.adapter.convert_message(item))
    stage = InternalAgentSubStage()
    stage._send_llm_error_message = AsyncMock(wraps=stage._send_llm_error_message)
    async for _ in stage.process(event, ""):
        pass
    await event.send(None)
    await m.service.chat_runs[accepted["run_id"]].task
    stage._send_llm_error_message.assert_awaited_once()
    history = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    assert any(row["content"].get("agent_source") for row in history)
    assert "chain stopped" in json.dumps(history)


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_limit", [None, 3, 20])
async def test_real_tool_loop_hits_finite_chain_limit(messaging, configured_limit):
    """Exercise the default message limit through actual model tool calls.

    Args:
        messaging: Isolated production chat path.
        configured_limit: Optional instance override; None exercises the default.
    """
    m = messaging
    limit = 15 if configured_limit is None else configured_limit
    if configured_limit is not None:
        m.core.astrbot_config["session_messages"]["max_chain_sends"] = configured_limit
    a, b = m.ids
    limit_seen = asyncio.Event()

    async def bounce(kwargs):
        text = json.dumps(kwargs.get("contexts", []), ensure_ascii=False)
        if "limit reached" in text:
            limit_seen.set()
            return LLMResponse(
                role="assistant", completion_text="automatic chain ended"
            )
        return tool_call(
            "send_chat_message", {"session_id": b, "text": "bounded automatic message"}
        )

    async def receive(kwargs):
        return LLMResponse(role="assistant", completion_text="recipient processed text")

    # Repeated model calls are real sends; no test edits the server counter.
    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", bounce)
    m.providers["recipient"] = ControlledProvider("recipient", receive)
    m.core.provider_manager.inst_map.update(m.providers)
    m.core.provider_manager.providers_config.append(
        {
            "id": "recipient",
            "enable": True,
            "provider_source_id": "openai-source",
            "model": "recipient",
        }
    )
    selected = await m.client.put(
        f"/api/v1/chat/sessions/{b}/selection",
        headers=m.headers,
        json={"selected_provider": "recipient", "selected_model": "recipient"},
    )
    assert selected.json()["status"] == "ok"
    response = await asyncio.wait_for(
        m.client.post(
            "/api/v1/chat",
            headers=m.headers,
            json={"session_id": a, "message": "bounded chain"},
        ),
        15,
    )
    assert limit_seen.is_set(), response.text
    assert m.events[0].get_extra("_session_message_chain").count == limit
    await wait_until(lambda: not m.service.chat_runs_by_session)
    history = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    assert len([row for row in history if row["content"].get("agent_source")]) == limit


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_after_choice", [False, True])
async def test_real_waiting_choice_defers_agent_and_preserves_human_answer(
    messaging, wait_after_choice
):
    """Keep a real blocking choice pending until its human answer arrives.

    Args:
        messaging: Isolated production chat path.
        wait_after_choice: Request a source wait in the same tool batch.
    """
    from astrbot.builtin_stars.ask_user_choice.ask_user_choice_tool import (
        AskUserChoiceTool,
    )
    from astrbot.builtin_stars.ask_user_choice.main import Main as ChoiceMain
    from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin

    m = messaging
    a, b = m.ids
    m.context.add_llm_tools(AskUserChoiceTool())

    async def choose(kwargs):
        if not any(item.get("role") == "tool" for item in kwargs.get("contexts", [])):
            response = tool_call(
                "ask_user_choice",
                {
                    "prompt": "Human decision",
                    "options": [
                        {"id": "yes", "label": "Yes"},
                        {"id": "no", "label": "No"},
                    ],
                },
            )
            if wait_after_choice:
                response.tools_call_name.append("wait_for_chat_message")
                response.tools_call_ids.append("call-wait")
                response.tools_call_args.append(
                    {"timeout_seconds": 1, "from_target_ids": ["local:" + a]}
                )
            return response
        return LLMResponse(role="assistant", completion_text="human answer received")

    m.providers["gpt-mini"] = ControlledProvider("gpt-mini", choose)
    request = asyncio.create_task(
        m.client.post(
            "/api/v1/chat",
            headers=m.headers,
            json={"session_id": b, "message": "ask human"},
        )
    )
    umo = build_webchat_unified_msg_origin(await m.db.get_platform_session_by_id(b))
    await wait_until(lambda: registry.find_pending_by_umo(umo) is not None)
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
    receipt = await SendChatMessageTool().call(context, session_id=b, text="yes")
    assert isinstance(receipt, str) and not receipt.startswith("error:"), receipt
    accepted = json.loads(receipt)
    assert accepted["inbox_status"] == "pending"
    assert accepted["processing_run_id"] is None
    assert len(m.providers["gpt-mini"].calls) == 1
    pending = registry.find_pending_by_umo(umo)
    assert pending is not None and not pending.future.done()
    # Defense in depth for an Agent input already accepted before the question.
    from astrbot.builtin_stars.session_messages.tools import (
        AgentMessageSource,
        SessionMessageChain,
    )

    late = m.adapter.create_event(
        await m.adapter.convert_message(
            (
                account.resource_owner,
                b,
                {
                    "message": [{"type": "plain", "text": "yes"}],
                    "message_id": "late",
                    "_agent_message_source": AgentMessageSource(
                        account, a, "A", SessionMessageChain()
                    ),
                },
            )
        )
    )
    await ChoiceMain(m.context).on_message(late)
    assert not pending.future.done()
    registry.resolve(
        pending.request_id, {"choice_id": "yes", "free_text": "human approved"}
    )
    response = await asyncio.wait_for(request, 5)
    assert "human answer received" in response.text
    await wait_until(lambda: not m.service.chat_runs_by_session)
    first, second = m.providers["gpt-mini"].calls
    assert accepted["message_id"] not in json.dumps(first)
    if wait_after_choice:
        status = next(
            item["content"]
            for item in second["contexts"]
            if item.get("tool_call_id") == "call-wait"
        )
        assert json.loads(status)["matches"] == [
            {"message_id": accepted["message_id"], "target_id": "local:" + a}
        ]
    inputs = [item for item in second["contexts"] if item["role"] == "user"]
    assert json.dumps(inputs).count(accepted["message_id"]) == 1
    assert "human approved" in json.dumps(second)
    history = (
        await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)
    ).json()["data"]["history"]
    assert [row["id"] for row in history if row["content"].get("agent_source")] == [
        accepted["input_message_id"]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["idle", "follow_up", "mixed"])
async def test_delivery_links_only_to_the_model_input_that_consumes_it(messaging, mode):
    """A delivery retry observes consumption by the actual main execution.

    Args:
        messaging: Production ChatUI tools, SQLite history and controlled model.
        mode: Start a run, append Agent inputs, or interleave a human correction.
    """
    m = messaging
    a, b = m.ids
    follow_up = mode != "idle"
    ready = asyncio.Event()
    release = asyncio.Event()

    async def respond(kwargs):
        if "ordered input" not in json.dumps(kwargs["contexts"]):
            ready.set()
            await asyncio.wait_for(release.wait(), 10)
            return tool_call("list_chat_sessions", {})
        return LLMResponse(role="assistant", completion_text="received")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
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
    run_id = None
    if follow_up:
        run_id = await start_chat(m, b, "human starts B")
        await asyncio.wait_for(ready.wait(), 10)
    receipts = []
    for index in range(2 if follow_up else 1):
        if index == 1 and mode == "mixed":
            await start_chat(m, b, "human correction")
        token = current_tool_invocation.set(f"dispatch-{index}")
        try:
            result = await SendChatMessageTool().call(
                context, session_id=b, text=f"ordered input {index}"
            )
            assert isinstance(result, str)
            receipts.append(json.loads(result))
        finally:
            current_tool_invocation.reset(token)
    if follow_up:
        assert all(item["inbox_status"] == "claimed" for item in receipts)
        assert all(item["processing_run_id"] is None for item in receipts)
    release.set()
    await wait_until(lambda: not m.service.chat_runs_by_session)
    contexts = json.dumps(provider.calls[-1]["contexts"])
    positions = []
    for index, item in enumerate(receipts):
        token = current_tool_invocation.set(f"dispatch-{index}")
        try:
            result = await SendChatMessageTool().call(
                context, session_id=b, text=f"ordered input {index}"
            )
            assert isinstance(result, str)
            replay = json.loads(result)
        finally:
            current_tool_invocation.reset(token)
        assert replay["inbox_status"] == "consumed"
        assert replay["processing_run_id"] == (run_id or item["run_id"])
        assert replay["run_id"] == item["run_id"]
        assert replay["sequence"] == index + 1
        assert contexts.count(f"ordered input {index}") == 1
        positions.append(contexts.index(item["message_id"]))
    assert positions == sorted(positions)
    if mode == "mixed":
        assert positions[0] < contexts.index("human correction") < positions[1]
    assert len(provider.calls) == (2 if follow_up else 1)


@pytest.mark.asyncio
async def test_send_receipt_reports_the_saved_input_baseline(messaging):
    """A trusted admission reports the history row that later reads compare.

    Args:
        messaging: Real SQLite admission without a model round-trip.
    """
    m = messaging
    a, b = m.ids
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
    accepted = await m.service.send_session_message(source, b, "baseline input")
    rows = (await m.client.get(f"/api/v1/chat/sessions/{b}", headers=m.headers)).json()[
        "data"
    ]["history"]
    saved = next(row for row in rows if row["content"].get("agent_source"))
    assert accepted["input_message_id"] == saved["id"]


def test_send_simulated_receipt_contract_supports_local_and_remote_ids():
    """Apply the installed tool's receipt contract to local and older remote receipts."""
    send_schema = SendChatMessageTool().debug_output_contract
    create_schema = CreateChatSessionTool().debug_output_contract
    assert send_schema and create_schema
    receipt = Draft202012Validator(send_schema)
    acceptance = {"status": "accepted", "session_id": "recipient"}
    receipt.validate({**acceptance, "message_id": "message", "input_message_id": 12})
    receipt.validate({**acceptance, "input_message_id": None})
    receipt.validate({**acceptance, "connection_id": "peer"})
    for status in ("unknown", "processing"):
        receipt.validate({**acceptance, "status": status, "connection_id": "peer"})
    creation = Draft202012Validator(create_schema)
    created = {"status": "created", "session_id": "recipient"}
    creation.validate({**created, "send": {**acceptance, "message_id": "delivery"}})
    assert not creation.is_valid({**created, "send": {**acceptance, "message_id": 1}})
    (issue,) = receipt.iter_errors({**acceptance, "input_message_id": "invalid"})
    assert list(issue.path) == ["input_message_id"]
