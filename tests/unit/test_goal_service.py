"""Tests for the kernel GoalService: blocking-tool guard, synthetic-turn
contract, permission gate, and the on_turn_done injection path (ported from
the astrbot_plugin_goal plugin tests)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from astrbot.core.goal.goal_manager import GoalManager
from astrbot.core.goal.goal_service import (
    DEFAULT_BLOCKED_TOOLS_DURING_GOAL,
    GOAL_ID_EXTRA,
    INTERNAL_TURN_EXTRA,
    GoalService,
    build_goal_turn_event,
)
from astrbot.core.goal.goal_state import DEFAULT_MAX_TURNS

# ---------------------------------------------------------------------------
# test doubles
# ---------------------------------------------------------------------------


class InMemoryKV:
    """Async dict implementing the KVStorage protocol."""

    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


class _StubConfig:
    """Minimal stand-in for AstrBotConfig — only .get() matters here."""

    def __init__(self, data: dict | None = None) -> None:
        self._data = dict(data or {})

    def get(self, key, default=None):
        return self._data.get(key, default)


class _StubContext:
    """Minimal core-Context stand-in: goal config + injectable event queue."""

    def __init__(self, goal_cfg: dict | None = None):
        self._cfg = {"goal": dict(goal_cfg or {})}
        self.event_queue = asyncio.Queue()
        self.sent: list[tuple[str, str]] = []

    def get_config(self, umo=None):
        return self._cfg

    def get_event_queue(self):
        return self.event_queue

    async def send_message(self, umo, chain):
        self.sent.append((umo, chain.get_plain_text()))


class _StubTool:
    def __init__(self, name: str) -> None:
        self.name = name


class _StubToolSet:
    def __init__(self, tools: list[_StubTool] | None = None) -> None:
        self.tools = list(tools or [])

    def remove_tool(self, name: str) -> None:
        self.tools = [t for t in self.tools if t.name != name]

    def add_tool(self, tool) -> None:
        self.tools = [t for t in self.tools if t.name != tool.name]
        self.tools.append(tool)

    def get_tool(self, name: str):
        for t in self.tools:
            if t.name == name:
                return t
        return None


class _StubRequest:
    def __init__(self, tool_set) -> None:
        self.func_tool = tool_set


class _StubEvent:
    """Event double with the surface the service reads/mutates."""

    def __init__(self, umo: str = "umo1", **extras) -> None:
        self.message_str = ""
        self.message_obj = SimpleNamespace(message_id="orig-1")
        self.unified_msg_origin = umo
        self.role = "admin"
        self._extras = dict(extras)
        self._stopped = False
        self.trace = SimpleNamespace(name="OldSpan")
        self.span = self.trace
        self.created_at = 1.0
        self._temporary_local_files = ["leftover"]

    def get_sender_name(self):
        return "tester"

    def set_extra(self, key, value) -> None:
        self._extras[key] = value

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def stop_event(self) -> None:
        self._stopped = True

    def clear_result(self) -> None:
        pass


class BareToolSet:
    """ToolSet double WITHOUT remove_tool — exercises the fallback path."""

    def __init__(self, tools):
        self.tools = list(tools)


def _make_service(config_data: dict | None = None) -> GoalService:
    """GoalService with a stub context and in-memory goal storage."""
    service = GoalService()
    service._context = _StubContext(config_data)
    service.goals = GoalManager(InMemoryKV())
    return service


# ---------------------------------------------------------------------------
# check_permission
# ---------------------------------------------------------------------------


def test_check_permission_admin_only_blocks_non_admin():
    service = _make_service({"admin_only": True})
    event = _StubEvent()
    event.role = "member"
    assert service.check_permission(event) is not None


def test_check_permission_admin_only_allows_admin():
    service = _make_service({"admin_only": True})
    event = _StubEvent()
    event.role = "admin"
    assert service.check_permission(event) is None


# ---------------------------------------------------------------------------
# set_goal config wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_goal_applies_configured_turn_budget():
    service = _make_service({"max_turns": 5})
    state = await service.set_goal("umo1", "write the report")
    assert state.max_turns == 5


@pytest.mark.asyncio
async def test_set_goal_falls_back_to_default_budget_without_config():
    service = _make_service()
    state = await service.set_goal("umo1", "write the report")
    assert state.max_turns == DEFAULT_MAX_TURNS


@pytest.mark.asyncio
async def test_on_turn_done_applies_configured_parse_failure_limit():
    """The ``goal.max_parse_failures`` config must reach evaluate_after_turn:
    with a limit of 1 the goal pauses after a single unparseable judge round
    and no continuation turn is injected."""
    service = _make_service({"max_parse_failures": 1})

    async def _garbage_judge_caller(umo, system_prompt, user_prompt):
        return "sorry, here is my opinion but definitely not the expected JSON"

    service._judge_llm_caller = _garbage_judge_caller
    await service.goals.set("umo1", "g")

    event = _StubEvent(umo="umo1")
    event.message_obj.message_id = "m1"
    response = SimpleNamespace(completion_text="did work")

    await service.guard_goal_turn(event, _StubRequest(None))
    await service.on_turn_done(event, response)

    state = await service.goals.get("umo1")
    assert state.status == "paused"
    assert service._context.event_queue.qsize() == 0


# ---------------------------------------------------------------------------
# _get_blocked_tools
# ---------------------------------------------------------------------------


def test_get_blocked_tools_default_when_config_missing():
    service = _make_service()
    assert service._get_blocked_tools() == DEFAULT_BLOCKED_TOOLS_DURING_GOAL


def test_get_blocked_tools_default_when_config_empty_list():
    service = _make_service({"block_tools_during_goal": []})
    assert service._get_blocked_tools() == DEFAULT_BLOCKED_TOOLS_DURING_GOAL


def test_get_blocked_tools_default_when_config_wrong_type():
    service = _make_service({"block_tools_during_goal": "ask_user_choice"})
    assert service._get_blocked_tools() == DEFAULT_BLOCKED_TOOLS_DURING_GOAL
    service2 = _make_service({"block_tools_during_goal": {"name": "x"}})
    assert service2._get_blocked_tools() == DEFAULT_BLOCKED_TOOLS_DURING_GOAL


def test_get_blocked_tools_unions_user_extras_with_default():
    service = _make_service({"block_tools_during_goal": ["my_custom_blocker"]})
    blocked = service._get_blocked_tools()
    assert "my_custom_blocker" in blocked
    assert "ask_user_choice" in blocked
    assert blocked == DEFAULT_BLOCKED_TOOLS_DURING_GOAL | frozenset(
        {"my_custom_blocker"}
    )


def test_get_blocked_tools_strips_blank_entries():
    service = _make_service(
        {"block_tools_during_goal": ["valid_tool", "  ", "", "  another  "]}
    )
    blocked = service._get_blocked_tools()
    assert "valid_tool" in blocked
    assert "another" in blocked
    assert "" not in blocked
    assert "  " not in blocked


# ---------------------------------------------------------------------------
# _strip_blocked_tools
# ---------------------------------------------------------------------------


def test_strip_blocked_tools_removes_blocked_from_request():
    tool_set = _StubToolSet(
        [
            _StubTool("ask_user_choice"),
            _StubTool("web_search"),
            _StubTool("request_human"),
            _StubTool("code_exec"),
        ]
    )
    req = _StubRequest(tool_set)
    service = _make_service()
    removed = service._strip_blocked_tools(req)
    remaining = {t.name for t in req.func_tool.tools}
    assert removed == 2
    assert remaining == {"web_search", "code_exec"}


def test_strip_blocked_tools_handles_missing_func_tool():
    service = _make_service()
    assert service._strip_blocked_tools(_StubRequest(None)) == 0


def test_strip_blocked_tools_handles_none_request():
    service = _make_service()
    assert service._strip_blocked_tools(None) == 0


def test_strip_blocked_tools_handles_empty_tool_list():
    service = _make_service()
    assert service._strip_blocked_tools(_StubRequest(_StubToolSet([]))) == 0


def test_strip_blocked_tools_handles_no_match():
    service = _make_service()
    req = _StubRequest(_StubToolSet([_StubTool("web_search"), _StubTool("code_exec")]))
    assert service._strip_blocked_tools(req) == 0
    assert {t.name for t in req.func_tool.tools} == {"web_search", "code_exec"}


def test_strip_blocked_tools_falls_back_when_remove_tool_missing():
    tool_set = BareToolSet([_StubTool("ask_user_choice"), _StubTool("web_search")])
    req = _StubRequest(tool_set)
    service = _make_service()
    removed = service._strip_blocked_tools(req)
    assert removed == 1
    assert {t.name for t in req.func_tool.tools} == {"web_search"}


def test_strip_blocked_tools_respects_user_extras():
    service = _make_service({"block_tools_during_goal": ["my_custom_blocker"]})
    req = _StubRequest(
        _StubToolSet(
            [
                _StubTool("ask_user_choice"),
                _StubTool("my_custom_blocker"),
                _StubTool("web_search"),
            ]
        )
    )
    service._strip_blocked_tools(req)
    assert {t.name for t in req.func_tool.tools} == {"web_search"}


def test_strip_blocked_tools_fallback_tolerates_tool_without_name_attr():
    class BareToolSet:
        def __init__(self, tools):
            self.tools = list(tools)

    class NamelessTool:
        pass

    tool_set = BareToolSet([NamelessTool(), _StubTool("ask_user_choice")])
    req = _StubRequest(tool_set)
    service = _make_service()
    service._strip_blocked_tools(req)
    assert len(req.func_tool.tools) == 1
    assert isinstance(req.func_tool.tools[0], NamelessTool)


# ---------------------------------------------------------------------------
# guard_goal_turn integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guard_strips_tools_on_active_goal():
    service = _make_service()
    service.goals = GoalManager(InMemoryKV())
    await service.goals.set("umo1", "ship the feature")

    tool_set = _StubToolSet([_StubTool("ask_user_choice"), _StubTool("web_search")])
    req = _StubRequest(tool_set)
    state = await service.goals.get("umo1")
    event = _StubEvent(
        umo="umo1",
        **{INTERNAL_TURN_EXTRA: "goal", GOAL_ID_EXTRA: state.goal_id},
    )

    await service.guard_goal_turn(event, req)

    assert {t.name for t in req.func_tool.tools} == {
        "web_search",
        "goal_done",
        "goal_blocked",
    }
    assert event._stopped is False


@pytest.mark.asyncio
async def test_guard_drops_inactive_goal_without_stripping():
    service = _make_service()
    service.goals = GoalManager(InMemoryKV())
    # No goal set for umo1 → guard must stop the event and leave req alone.

    req = _StubRequest(_StubToolSet([_StubTool("ask_user_choice")]))
    event = _StubEvent(
        umo="umo1",
        **{INTERNAL_TURN_EXTRA: "goal", GOAL_ID_EXTRA: "any"},
    )

    await service.guard_goal_turn(event, req)

    assert {t.name for t in req.func_tool.tools} == {"ask_user_choice"}
    assert event._stopped is True


@pytest.mark.asyncio
async def test_guard_passes_through_non_continuation_events():
    service = _make_service()
    service.goals = GoalManager(InMemoryKV())
    await service.goals.set("umo1", "ship the feature")

    req = _StubRequest(_StubToolSet([_StubTool("ask_user_choice")]))
    event = _StubEvent(umo="umo1")  # NOT an internal goal turn

    await service.guard_goal_turn(event, req)

    assert {t.name for t in req.func_tool.tools} == {"ask_user_choice"}
    assert event._stopped is False


# ---------------------------------------------------------------------------
# build_goal_turn_event contract
# ---------------------------------------------------------------------------


def test_goal_turn_event_is_fresh():
    """Internal goal turns get fresh identity, extras, trace and temp state."""

    class _EventSrc:
        def __init__(self):
            self.message_str = "/goal set foo"
            self.message_obj = SimpleNamespace(message_id="orig-1")
            self._extras: dict = {}
            self.trace = SimpleNamespace(name="OldSpan")
            self.span = self.trace
            self.created_at = 1.0
            self._temporary_local_files = ["leftover"]
            self.unified_msg_origin = "umo1"

        def set_extra(self, key, value) -> None:
            self._extras[key] = value

        def get_extra(self, key, default=None):
            return self._extras.get(key, default)

        def get_sender_name(self):
            return "tester"

        def clear_result(self) -> None:
            pass

    src = _EventSrc()
    new_event = build_goal_turn_event(src, "请继续完成目标", "g1")
    assert new_event.get_extra(INTERNAL_TURN_EXTRA) == "goal"
    assert new_event.get_extra(GOAL_ID_EXTRA) == "g1"
    assert new_event.message_str == "请继续完成目标"
    # nothing observability/lifecycle-related is inherited
    assert new_event.trace is not src.trace
    assert new_event.trace.name == "GoalTurn"
    assert new_event.created_at != 1.0
    assert new_event._temporary_local_files == []


# ---------------------------------------------------------------------------
# on_turn_done injection path
# ---------------------------------------------------------------------------


async def _judge_done(goal, response, subgoals):
    return "done", "finished", False


async def _judge_continue(goal, response, subgoals):
    return "continue", "keep going", False


@pytest.mark.asyncio
async def test_on_turn_done_registers_webchat_run_and_injects():
    """A continuing goal turn on a webchat session must register the next
    synthetic turn as a first-class chat run (registrar) and queue it."""
    service = _make_service()
    context = _StubContext()
    service._context = context
    service.goals = GoalManager(InMemoryKV())
    await service.goals.set("webchat:FriendMessage:webchat!u!cid1", "g")

    registered: list[tuple[str, str, str]] = []

    async def registrar(umo, message_id, checkpoint):
        registered.append((umo, message_id, checkpoint))

    service.set_run_registrar(registrar)

    event = _StubEvent(umo="webchat:FriendMessage:webchat!u!cid1")
    event.message_obj.message_id = "finished-turn"
    response = SimpleNamespace(completion_text="did some work")

    await service.guard_goal_turn(event, _StubRequest(None))
    await service.on_turn_done(event, response)
    assert context.event_queue.qsize() == 1
    queued = context.event_queue.get_nowait()
    assert queued.get_extra("internal_turn") == "goal"
    assert registered and registered[0][0] == "webchat:FriendMessage:webchat!u!cid1"
    assert registered[0][1] == queued.message_obj.message_id


@pytest.mark.asyncio
async def test_on_turn_done_calls_registrar_for_every_platform():
    """GoalService calls the registrar for every injected turn — the
    platform filter (webchat-only run registration) lives in the registrar
    bridge the dashboard wires at startup, not in the service."""
    service = _make_service()
    context = _StubContext()
    service._context = context
    service.goals = GoalManager(InMemoryKV())
    await service.goals.set("aiocqhttp:GroupMessage:xxx", "g")

    registered: list[tuple] = []

    async def registrar(umo, message_id, checkpoint):
        registered.append((umo, message_id, checkpoint))

    service.set_run_registrar(registrar)

    event = _StubEvent(umo="aiocqhttp:GroupMessage:xxx")
    event.message_obj.message_id = "m1"
    response = SimpleNamespace(completion_text="done work")

    await service.guard_goal_turn(event, _StubRequest(None))
    await service.on_turn_done(event, response)
    # The registrar receives the NEXT synthetic turn's identity: the queued
    # event's own message_id (not the finished turn's "m1").
    assert len(registered) == 1
    assert registered[0][0] == "aiocqhttp:GroupMessage:xxx"
    queued = context.event_queue.get_nowait()
    assert registered[0][1] == str(queued.message_obj.message_id)
    assert registered[0][2]
    assert context.event_queue.qsize() == 0


@pytest.mark.asyncio
async def test_on_turn_done_interrupted_goal_auto_pauses():
    service = _make_service()
    service.goals = GoalManager(InMemoryKV())
    await service.goals.set("umo1", "g")

    event = _StubEvent(umo="umo1", agent_stop_requested=True)
    event.message_obj.message_id = "m1"
    response = SimpleNamespace(completion_text="partial")

    await service.guard_goal_turn(event, _StubRequest(None))
    await service.on_turn_done(event, response)
    state = await service.goals.get("umo1")
    assert state.status == "paused"
    assert (
        any("已暂停" in text for _, text in context.sent)
        if (context := service._context)
        else True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["webchat", "qq"])
@pytest.mark.parametrize(
    "verdict,max_turns,status",
    [
        ("continue", 20, "active"),
        ("done", 20, "done"),
        ("blocked", 20, "blocked"),
        ("continue", 1, "paused"),
    ],
)
async def test_goal_verdicts_update_webchat_state_without_chat_messages(
    platform, verdict, max_turns, status
):
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata
    from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent

    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "bot"
    message.sender = MessageMember("alice", "Alice")
    message.session_id = "webchat!alice!cid1" if platform == "webchat" else "alice"
    message.message_id = "finished-goal-turn"
    message.message_str = "work on the goal"
    event_class = WebChatMessageEvent if platform == "webchat" else AstrMessageEvent
    event = event_class(
        message.message_str,
        message,
        PlatformMetadata(platform, platform, platform),
        message.session_id,
    )
    service = _make_service()
    service.goals = GoalManager(InMemoryKV(), on_change=service._emit_goal_change)
    changes = []

    async def listener(umo, state):
        changes.append((umo, state.status, state.turns_used))

    async def judge(umo, system_prompt, user_prompt):
        return f'{{"status":"{verdict}","reason":"private judge reason"}}'

    service.set_state_change_listener(listener)
    service._judge_llm_caller = judge
    await service.goals.set(event.unified_msg_origin, "g", max_turns=max_turns)
    changes.clear()

    await service.guard_goal_turn(event, _StubRequest(None))
    await service.on_turn_done(event, SimpleNamespace(completion_text="agent output"))

    assert changes[-1] == (event.unified_msg_origin, status, 1)
    assert (await service.goals.get(event.unified_msg_origin)).status == status
    assert bool(service._context.sent) is (platform != "webchat")
    assert service._context.event_queue.qsize() == int(status == "active")


# ---------------------------------------------------------------------------
# restart sweep
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sweep_pauses_active_and_cleans_old_done():
    import time as _time

    service = _make_service()
    await service.goals.set("umo-active", "g1")
    await service.goals.set("umo-done-old", "g2")
    await service.goals.set("umo-done-recent", "g3")
    # Force states: one stale done (31d old), one recent done.
    old = await service.goals.get("umo-done-old")
    old.status = "done"
    old.created_at = _time.time() - 31 * 86400
    await service.goals._save("umo-done-old", old)
    recent = await service.goals.get("umo-done-recent")
    recent.status = "done"
    recent.created_at = _time.time()
    await service.goals._save("umo-done-recent", recent)

    result = await service.sweep_stale_states()
    assert result == {"paused": 1, "cleaned": 1}

    swept = await service.goals.get("umo-active")
    assert swept.status == "paused"
    assert swept.paused_reason == "interrupted by restart"
    assert await service.goals.get("umo-done-old") is None
    assert (await service.goals.get("umo-done-recent")).status == "done"

    # Idempotent
    assert await service.sweep_stale_states() == {"paused": 0, "cleaned": 0}


# ---------------------------------------------------------------------------
# stale goal_id guard + instant cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_guard_drops_stale_goal_id():
    service = _make_service()
    service.goals = GoalManager(InMemoryKV())
    await service.goals.set("umo1", "g")
    req = _StubRequest(_StubToolSet([_StubTool("ask_user_choice")]))
    event = _StubEvent(
        umo="umo1",
        **{INTERNAL_TURN_EXTRA: "goal", GOAL_ID_EXTRA: "replaced-goal-id"},
    )
    await service.guard_goal_turn(event, req)
    assert event._stopped is True
    assert {t.name for t in req.func_tool.tools} == {"ask_user_choice"}


@pytest.mark.asyncio
async def test_pause_and_clear_request_agent_stop(monkeypatch):
    import importlib

    svc_mod = importlib.import_module("astrbot.core.goal.goal_service")
    calls = []

    def fake_stop(umo, exclude=None, *, goal_id=None):
        calls.append((umo, goal_id))
        return 1

    monkeypatch.setattr(
        svc_mod.active_event_registry, "request_agent_stop_all", fake_stop
    )
    service = _make_service()
    service.goals = GoalManager(InMemoryKV())
    created = await service.goals.set("umo1", "g")
    state = await service.pause_goal("umo1")
    assert state.status == "paused"
    assert calls == [("umo1", created.goal_id)]
    had = await service.clear_goal("umo1")
    assert had is True
    # Only turns carrying this goal's id are targeted; ordinary user turns
    # (no goal_id extra) keep running.
    assert calls == [("umo1", created.goal_id), ("umo1", created.goal_id)]


# ---------------------------------------------------------------------------
# goal_done / goal_blocked control tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_control_tools_injected_on_goal_turn():
    service = _make_service()
    service.goals = GoalManager(InMemoryKV())
    state = await service.goals.set("umo1", "g")
    req = _StubRequest(_StubToolSet([_StubTool("web_search")]))
    event = _StubEvent(
        umo="umo1", **{INTERNAL_TURN_EXTRA: "goal", GOAL_ID_EXTRA: state.goal_id}
    )
    await service.guard_goal_turn(event, req)
    assert req.func_tool.get_tool("goal_done") is not None
    assert req.func_tool.get_tool("goal_blocked") is not None
    assert req.func_tool.get_tool("web_search") is not None


@pytest.mark.asyncio
async def test_goal_done_tool_records_verdict():
    service = _make_service()
    req = _StubRequest(_StubToolSet([]))
    assert service._inject_control_tools(req) is True
    tool = req.func_tool.get_tool("goal_done")
    event = _StubEvent(umo="umo1")
    result = await tool.handler(event, reason="report written to file")
    assert result == "Recorded."
    assert event.get_extra("goal_verdict") == {
        "status": "done",
        "reason": "report written to file",
    }
    # empty reason must not record
    event2 = _StubEvent(umo="umo1")
    assert "error" in await tool.handler(event2, reason="  ")
    assert event2.get_extra("goal_verdict") is None


@pytest.mark.asyncio
async def test_on_turn_done_uses_tool_verdict_without_judge():
    service = _make_service()
    service.goals = GoalManager(InMemoryKV())
    await service.goals.set("umo1", "g")

    async def _exploding_judge(umo, system_prompt, user_prompt):
        raise AssertionError("judge must not be called when a tool verdict exists")

    service._judge_llm_caller = _exploding_judge
    event = _StubEvent(umo="umo1", goal_verdict={"status": "done", "reason": "shipped"})
    event.message_obj.message_id = "m1"
    response = SimpleNamespace(completion_text="done work")
    await service.guard_goal_turn(event, _StubRequest(None))
    await service.on_turn_done(event, response)
    state = await service.goals.get("umo1")
    assert state.status == "done"
    assert state.last_reason == "shipped"


@pytest.mark.asyncio
async def test_no_toolset_falls_back_to_judge():
    service = _make_service()
    assert service._inject_control_tools(_StubRequest(None)) is False

    service.goals = GoalManager(InMemoryKV())
    await service.goals.set("umo1", "g")
    called = []

    async def _judge(umo, system_prompt, user_prompt):
        called.append(umo)
        return '{"done": false, "reason": "not yet"}'

    service._judge_llm_caller = _judge
    event = _StubEvent(umo="umo1")
    event.message_obj.message_id = "m1"
    response = SimpleNamespace(completion_text="partial")
    await service.guard_goal_turn(event, _StubRequest(None))
    await service.on_turn_done(event, response)
    assert called == ["umo1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["replace", "resume"])
@pytest.mark.parametrize("outcome", ["done", "judge", "interrupt"])
async def test_late_goal_callback_cannot_change_new_run(change, outcome):
    service = _make_service()
    original = await service.set_goal("umo1", "original")
    event = _StubEvent(internal_turn="goal", goal_id=original.goal_id)
    request = _StubRequest(_StubToolSet())
    await service.guard_goal_turn(event, request)
    if outcome == "done":
        await request.func_tool.get_tool("goal_done").handler(
            event, reason="old result"
        )
    elif outcome == "interrupt":
        event.set_extra("agent_stop_requested", True)

    if change == "replace":
        current = await service.set_goal("umo1", "replacement")
    else:
        await service.goals.pause("umo1")
        current = await service.goals.resume("umo1")
    await service.on_turn_done(event, SimpleNamespace(completion_text="old result"))
    assert await service.goals.get("umo1") == current
    assert service._context.event_queue.empty()
    assert not service._context.sent


@pytest.mark.asyncio
async def test_queued_continuation_is_dropped_after_resume():
    service = _make_service()
    goal = await service.set_goal("umo1", "write report")
    await service.inject_continuation(_StubEvent(), goal.goal, goal.goal_id, goal.epoch)
    event = service._context.event_queue.get_nowait()
    await service.goals.pause("umo1")
    resumed = await service.goals.resume("umo1")
    await service.guard_goal_turn(event, _StubRequest(None))
    assert event._stopped
    await service.on_turn_done(event, SimpleNamespace(completion_text="stale"))
    assert await service.goals.get("umo1") == resumed


@pytest.mark.asyncio
@pytest.mark.parametrize("had_goal", [True, False])
async def test_ordinary_turn_cannot_judge_a_later_goal(had_goal):
    service = _make_service()
    if had_goal:
        await service.set_goal("umo1", "original goal")
    event = _StubEvent()
    await service.guard_goal_turn(event, _StubRequest(None))
    current = await service.set_goal("umo1", "new goal")
    await service.on_turn_done(event, SimpleNamespace(completion_text="old reply"))
    assert await service.goals.get("umo1") == current
    assert service._context.event_queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["goal", "subgoal"])
async def test_edit_during_execution_continues_with_new_criteria(edit):
    service = _make_service()
    goal = await service.set_goal("umo1", "draft")
    event = _StubEvent(internal_turn="goal", goal_id=goal.goal_id)
    request = _StubRequest(_StubToolSet())
    await service.guard_goal_turn(event, request)
    await request.func_tool.get_tool("goal_done").handler(event, reason="first draft")
    if edit == "goal":
        await service.update_goal("umo1", "add citations")
    else:
        await service.goals.add_subgoal("umo1", "add citations")
    await service.on_turn_done(event, SimpleNamespace(completion_text="finished"))
    state = await service.goals.get("umo1")
    assert (state.status, state.turns_used) == ("active", 1)
    next_turn = service._context.event_queue.get_nowait()
    assert "add citations" in next_turn.message_str
    assert next_turn.get_extra("goal_epoch") == state.epoch
    await service.guard_goal_turn(next_turn, request)
    await request.func_tool.get_tool("goal_done").handler(next_turn, reason="cited")
    await service.on_turn_done(next_turn, SimpleNamespace(completion_text=""))
    assert (await service.goals.get("umo1")).status == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["done", "blocked"])
async def test_blank_final_text_honors_goal_tool_once(status):
    service = _make_service()
    goal = await service.set_goal("umo1", "write report")
    event = _StubEvent(internal_turn="goal", goal_id=goal.goal_id)
    request = _StubRequest(_StubToolSet())
    await service.guard_goal_turn(event, request)
    await request.func_tool.get_tool(f"goal_{status}").handler(event, reason="receipt")
    for _ in range(2):
        await service.on_turn_done(event, SimpleNamespace(completion_text="  "))
    state = await service.goals.get("umo1")
    assert (state.status, state.last_reason, state.turns_used) == (status, "receipt", 1)
    assert service._context.event_queue.empty()


@pytest.mark.asyncio
async def test_empty_turn_without_verdict_retries_within_goal_budget():
    service = _make_service()
    goal = await service.set_goal("umo1", "write report", max_turns=2)
    event = _StubEvent(internal_turn="goal", goal_id=goal.goal_id)
    for turn in range(2):
        await service.guard_goal_turn(event, _StubRequest(None))
        await service.on_turn_done(event, SimpleNamespace(completion_text=""))
        if turn == 0:
            event = service._context.event_queue.get_nowait()
    state = await service.goals.get("umo1")
    assert (state.status, state.turns_used) == ("paused", 2)
    assert service._context.event_queue.empty()


# ---------------------------------------------------------------------------
# state change push
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_service_state_change_listener_fires_on_control_ops():
    events = []
    service = _make_service()
    service.set_state_change_listener(lambda umo, state: events.append((umo, state)))
    service.goals = GoalManager(InMemoryKV(), on_change=service._emit_goal_change)
    await service.set_goal("umo1", "g")
    await service.pause_goal("umo1")
    await service.goals.resume("umo1")
    await service.clear_goal("umo1")
    statuses = [s.status if s else None for _, s in events]
    assert statuses == ["active", "paused", "active", None]


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_admin", [False, True])
async def test_other_platform_goal_clones_keep_platform_roles(configured_admin):
    """QQ continuations retain the original platform's sender-role behavior."""
    from astrbot.core.message.components import Plain
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.scheduler import PipelineScheduler
    from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.platform.platform_metadata import PlatformMetadata

    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.self_id = "bot"
    message.sender = MessageMember("qq-sender", "QQ sender")
    message.session_id = "qq-sender"
    message.message_id = "initial-platform-turn"
    message.message = [Plain("continue the goal")]
    message.message_str = "continue the goal"
    event = AstrMessageEvent(
        message.message_str,
        message,
        PlatformMetadata("qq", "QQ", "qq"),
        message.session_id,
    )
    context = PipelineContext(
        {
            "platform_settings": {},
            "admins_id": ["qq-sender"] if configured_admin else [],
            "wake_prefix": [],
            "plugin_set": ["*"],
        },
        SimpleNamespace(),
        "default",
    )
    waking = WakingCheckStage()
    await waking.initialize(context)
    pipeline = PipelineScheduler(context)
    pipeline.stages = [waking]
    for _ in range(4):
        await pipeline.execute(event)
        assert event.is_admin() is configured_admin
        event = build_goal_turn_event(event, "next automatic turn", "platform-goal")
