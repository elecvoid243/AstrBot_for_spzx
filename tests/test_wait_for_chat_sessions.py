"""Observe ordinary local ChatUI executions via the installed Agent tool."""

import asyncio
import json

import pytest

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
async def test_wait_snapshot_distinguishes_session_and_delivery(creation):
    """M21 an idle session and a finished assignment have separate meanings.

    Args:
        creation: Real SQLite and authenticated ChatUI agent tools.
    """
    m, context, _ = creation
    source, target = m.ids
    receipt = json.loads(await send(context, target, "assignment", "assignment"))
    await wait_until(lambda: not m.service.chat_runs_by_session)
    tool = (
        m.context.get_llm_tool_manager()
        .get_full_tool_set()
        .get_tool("wait_for_chat_sessions")
    )
    assert tool is not None
    ref = {"target_id": "local:" + target}
    for key in ("message_id", "run_id"):
        value = await tool.call(
            context, targets=[{**ref, key: receipt[key]}], timeout_seconds=0
        )
        assert isinstance(value, str) and value.startswith("{"), value
        observed = json.loads(value)
        assert observed["status"] == "snapshot"
        (item,) = observed["targets"]
        assert item["status"] == "completed" and item["scope"] == "delivery"
        assert item["processing_run_id"] == receipt["run_id"]
        assert item["message_id"] == receipt["message_id"]
        assert item["input_message_id"] == receipt["input_message_id"]
        assert item["last_message_id"] == item["result_message_id"]
        assert item["cursor"]
    snapshot = await tool.call(context, targets=[ref], timeout_seconds=0)
    assert isinstance(snapshot, str)
    (item,) = json.loads(snapshot)["targets"]
    assert item["scope"] == "session" and item["status"] == "idle"
    assert "processing_run_id" not in item
    runner = context.context.extra.pop("main_agent_runner")
    try:
        for timeout in (0, 1):
            denied = await tool.call(context, targets=[ref], timeout_seconds=timeout)
            assert isinstance(denied, str) and denied.startswith("error:")
    finally:
        context.context.extra["main_agent_runner"] = runner
    foreign = await m.db.create_platform_session(creator=m.foreign["resource_owner"])
    for invalid in (
        [],
        [ref, ref],
        [{"target_id": "local:" + source}],
        [{"target_id": "local:" + foreign.session_id}],
        [{"target_id": "local:" + str(i)} for i in range(9)],
        [{"target_id": "remote:unknown"}],
        [{**ref, "message_id": "x", "run_id": "y"}],
    ):
        value = await tool.call(context, targets=invalid, timeout_seconds=0)
        assert isinstance(value, str) and value.startswith("error:"), value


@pytest.mark.asyncio
async def test_agent_waits_any_then_all_without_repeating_a_cursor(creation):
    """M19–M21 observe separate completions in one real tool loop, including a failure.

    Args:
        creation: Trusted sender and controlled ordinary ChatUI model.
    """
    m, context, _ = creation
    source, first = m.ids
    second = (
        await m.db.create_platform_session(creator=m.user["resource_owner"])
    ).session_id
    m.ids.append(second)
    gates = [asyncio.Event(), asyncio.Event()]
    snapshots = []
    references = []
    calls = []

    async def respond(kwargs):
        rows = kwargs["contexts"]
        text = json.dumps(rows)
        results = [row["content"] for row in rows if row["role"] == "tool"]
        if "WAIT_ORIGIN" not in text:
            index = 0 if "WORKER_ZERO" in text else 1
            if not results:
                return tool_call("list_chat_sessions", {})
            await asyncio.wait_for(gates[index].wait(), 15)
            return LLMResponse(
                role="assistant" if index == 0 else "err", completion_text="finished"
            )
        calls.append(len(results))
        if results:
            data = json.loads(results[-1])
            snapshots.append(data)
            for selector, item in zip(references, data["targets"], strict=True):
                selector["after_cursor"] = item["cursor"]
        if len(results) >= 3:
            return LLMResponse(role="assistant", completion_text="observed both")
        return tool_call(
            "wait_for_chat_sessions",
            {
                "targets": [dict(item) for item in references],
                "wait_mode": "all" if len(results) == 1 else "any",
                "timeout_seconds": 1 if len(results) == 2 else 8,
            },
        )

    m.providers["gpt-mini"].respond = respond
    # Older profiles may omit the tool from timeout exclusions.
    m.core.astrbot_config["agent_runner"]["config"]["misc"].update(
        tool_call_timeout=0.2, tool_call_timeout_exclude=[]
    )
    hub = m.service.unified_stream_hub
    stream = hub.stream(hub.connect(m.user["resource_owner"]))
    try:
        for sid, label in zip(
            (first, second), ("WORKER_ZERO", "WORKER_ONE"), strict=True
        ):
            receipt = json.loads(await send(context, sid, label, label))
            references.append(
                {"target_id": "local:" + sid, "message_id": receipt["message_id"]}
            )
        await start_chat(m, source, "WAIT_ORIGIN")
        for gate in gates:
            while True:
                frame = json.loads((await asyncio.wait_for(anext(stream), 10))[6:])
                if (
                    frame.get("session_id") == source
                    and frame.get("chain_type") == "tool_call"
                ):
                    assert "wait_for_chat_sessions" in str(frame)
                    gate.set()
                    break
        await wait_until(lambda: not m.service.chat_runs_by_session)
    finally:
        for gate in gates:
            gate.set()
        await stream.aclose()
    assert calls == [0, 1, 2, 3]
    assert [result["status"] for result in snapshots] == ["any", "all", "timeout"]
    assert [item["status"] for item in snapshots[0]["targets"]] == [
        "completed",
        "running",
    ]
    assert [item["status"] for item in snapshots[1]["targets"]] == [
        "completed",
        "failed",
    ]
    assert snapshots[1]["targets"] == snapshots[2]["targets"]


@pytest.mark.asyncio
async def test_wait_visibility_follows_persona_tool_role_and_instance_policy(creation):
    """M23 explicit persona selection cannot bypass a disabled or admin-only wait.

    Args:
        creation: Registered tool manager and a real ordinary member.
    """
    from astrbot.core import sp

    m, _, _ = creation
    source = m.ids[0]
    name = "wait_for_chat_sessions"
    allowed = ["send_chat_message", name]
    schemas = []
    registered = m.context.get_llm_tool_manager().get_func(name)
    assert registered is not None

    async def persona(umo, **kwargs):
        return (
            "test",
            {"prompt": "Test", "tools": list(allowed), "_begin_dialogs_processed": []},
            None,
            False,
        )

    async def respond(kwargs):
        schemas.append({tool.name: tool.description for tool in kwargs["func_tool"]})
        return LLMResponse(role="assistant", completion_text="checked")

    m.context.persona_manager.resolve_selected_persona.side_effect = persona
    m.providers["gpt-mini"].respond = respond
    try:
        for policy in ("allowed", "persona", "admin", "inactive", "global"):
            allowed[:] = (
                ["send_chat_message"]
                if policy == "persona"
                else ["send_chat_message", name]
            )
            registered.active = policy != "inactive"
            m.core.astrbot_config["session_messages"]["enable"] = policy != "global"
            await sp.global_put(
                "tool_permissions",
                {"_default": {name: "admin" if policy == "admin" else "member"}},
            )
            await start_chat(m, source, "inspect tools")
            await wait_until(lambda: not m.service.chat_runs_by_session)
            assert (name in schemas[-1]) == (policy == "allowed"), policy
            assert (name in schemas[-1].get("send_chat_message", "")) == (
                policy == "allowed"
            ), policy
    finally:
        registered.active = True
        await sp.global_put("tool_permissions", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["human", "stop", "archive", "choice", "disable"])
async def test_wait_is_interruptible_and_leaves_the_target_alone(creation, action):
    """Input, revocation and a target's choice wake the real wait before its deadline.

    Args:
        creation: Running ordinary sessions and a trusted WebChat tool manager.
        action: Human correction, stop, archive, pending choice or disabled messaging.
    """
    from astrbot.builtin_stars.ask_user_choice.ask_user_choice_tool import (
        AskUserChoiceTool,
    )
    from astrbot.core.tools.interactive_choice_registry import registry
    from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin

    m, _, _ = creation
    source, target = m.ids
    umo = build_webchat_unified_msg_origin(
        await m.db.get_platform_session_by_id(target)
    )
    m.context.add_llm_tools(AskUserChoiceTool())
    started, proceed, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    answers = []

    async def respond(kwargs):
        rows = kwargs["contexts"]
        results = [r for r in rows if r["role"] == "tool"]
        text = json.dumps(rows)
        if "HOLD_TARGET" in text:
            started.set()
            if action == "choice" and not results:
                await asyncio.wait_for(proceed.wait(), 15)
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
            await asyncio.wait_for(release.wait(), 15)
            return LLMResponse(role="assistant", completion_text="target finished")
        if not results:
            return tool_call(
                "wait_for_chat_sessions",
                {"targets": [{"target_id": "local:" + target}], "timeout_seconds": 30},
            )
        answers.append(text)
        return LLMResponse(role="assistant", completion_text="resumed")

    m.providers["gpt-mini"].respond = respond
    hub = m.service.unified_stream_hub
    stream = hub.stream(hub.connect(m.user["resource_owner"]))
    try:
        await start_chat(m, target, "HOLD_TARGET")
        await asyncio.wait_for(started.wait(), 10)
        await start_chat(m, source, "observe")
        while True:
            frame = json.loads((await asyncio.wait_for(anext(stream), 10))[6:])
            if (
                frame.get("session_id") == source
                and frame.get("chain_type") == "tool_call"
            ):
                break
        if action == "human":
            await start_chat(m, source, "human correction")
        elif action == "choice":
            proceed.set()
        elif action == "disable":
            admin = {"Authorization": "Bearer " + m.admin["token"]}
            config = (
                await m.client.get("/api/v1/system-config", headers=admin)
            ).json()["data"]["config"]
            config["session_messages"]["enable"] = False
            response = await m.client.put(
                "/api/v1/system-config", headers=admin, json=config
            )
            assert response.json()["status"] == "ok"
        else:
            sid = target if action == "archive" else source
            response = await m.client.post(
                f"/api/v1/chat/sessions/{sid}/{action}", headers=m.headers
            )
            assert response.status_code == 200
        await wait_until(lambda: source not in m.service.chat_runs_by_session)
        assert target in m.service.chat_runs_by_session
        if action == "stop":
            assert not answers
        elif action == "human":
            assert "user_input" in answers[0] and "human correction" in answers[0]
        elif action == "choice":
            assert "waiting_for_user" in answers[0]
        elif action == "disable":
            assert "disabled" in answers[0]
        else:
            assert "unavailable" in answers[0] and "last_message_id" not in answers[0]
    finally:
        release.set()
        proceed.set()
        if pending := registry.find_pending_by_umo(umo):
            registry.resolve(pending.request_id, {"choice_id": "yes"})
        await stream.aclose()
    await wait_until(lambda: not m.service.chat_runs_by_session)


@pytest.mark.asyncio
async def test_wait_reports_human_blocking_a_queued_delivery(creation):
    """An unrelated open question can block a new assignment before consumption.

    Args:
        creation: Sender and target on the real ordinary tool pipeline.
    """
    from astrbot.builtin_stars.ask_user_choice.ask_user_choice_tool import (
        AskUserChoiceTool,
    )
    from astrbot.core.tools.interactive_choice_registry import registry
    from astrbot.dashboard.services.chat_service import build_webchat_unified_msg_origin

    m, context, _ = creation
    source, target = m.ids
    m.context.add_llm_tools(AskUserChoiceTool())
    umo = build_webchat_unified_msg_origin(
        await m.db.get_platform_session_by_id(target)
    )
    answers = []
    selector = {"target_id": "local:" + target}

    async def respond(kwargs):
        rows = kwargs["contexts"]
        results = [r for r in rows if r["role"] == "tool"]
        if "ASK_FIRST" in json.dumps(rows):
            if not results:
                return tool_call(
                    "ask_user_choice",
                    {
                        "prompt": "Continue?",
                        "options": [
                            {"id": "yes", "label": "Yes"},
                            {"id": "no", "label": "No"},
                        ],
                    },
                )
        elif not results:
            return tool_call(
                "wait_for_chat_sessions", {"targets": [selector], "timeout_seconds": 2}
            )
        else:
            answers.append(json.loads(results[-1]["content"]))
        return LLMResponse(role="assistant", completion_text="done")

    m.providers["gpt-mini"].respond = respond
    try:
        await start_chat(m, target, "ASK_FIRST")
        await wait_until(lambda: registry.find_pending_by_umo(umo) is not None)
        sent = json.loads(await send(context, target, "new assignment", "blocked"))
        selector["message_id"] = sent["message_id"]
        await start_chat(m, source, "observe blocked delivery")
        await wait_until(lambda: source not in m.service.chat_runs_by_session)
        assert answers[0]["status"] == "attention"
        (item,) = answers[0]["targets"]
        assert item["status"] == "queued"
        assert item["blocked_by"] == "waiting_for_user"
        assert item["processing_run_id"] is None
    finally:
        if pending := registry.find_pending_by_umo(umo):
            registry.resolve(pending.request_id, {"choice_id": "yes"})
    await wait_until(lambda: not m.service.chat_runs_by_session)


@pytest.mark.asyncio
async def test_deleted_target_requires_a_matching_continuation_cursor(creation):
    """A deleted recipient must not discard other authorized snapshots.

    Args:
        creation: Real sender and two owned targets.
    """
    m, context, _ = creation
    source, target = m.ids
    second = (
        await m.db.create_platform_session(creator=m.user["resource_owner"])
    ).session_id
    m.ids.append(second)
    tool = (
        m.context.get_llm_tool_manager()
        .get_full_tool_set()
        .get_tool("wait_for_chat_sessions")
    )
    assert tool is not None
    receipt = json.loads(await send(context, target, "original", "original"))
    await wait_until(lambda: not m.service.chat_runs_by_session)
    ref = {"target_id": "local:" + target, "message_id": receipt["message_id"]}
    other = {"target_id": "local:" + second}
    first = await tool.call(context, targets=[ref, other], timeout_seconds=0)
    assert isinstance(first, str)
    old, remaining = json.loads(first)["targets"]
    removed = await m.client.delete(
        f"/api/v1/chat/sessions/{target}", headers=m.headers
    )
    assert removed.status_code == 200
    for invalid in (
        ref,
        {**ref, "after_cursor": remaining["cursor"]},
        {**ref, "after_cursor": "forged"},
        {**ref, "after_cursor": old["cursor"] + "0"},
    ):
        denied = await tool.call(context, targets=[invalid, other], timeout_seconds=0)
        assert isinstance(denied, str) and denied.startswith("error:")
    result = await tool.call(
        context,
        targets=[{**ref, "after_cursor": old["cursor"]}, other],
        timeout_seconds=0,
    )
    assert isinstance(result, str) and result.startswith("{"), result
    gone, visible = json.loads(result)["targets"]
    assert visible == remaining
    assert gone["status"] == "unavailable"
    assert set(gone) == {"status", "target_id", "scope", "cursor"}
    assert old["message_id"] not in result
