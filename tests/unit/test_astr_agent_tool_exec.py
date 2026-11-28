import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import mcp
import pytest

from astrbot.core.agent.agent import Agent
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.message.components import Image
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.provider.func_tool_manager import (
    FunctionToolManager,
    _PermissionGuardedTool,
)
from astrbot.core.provider.provider import Provider
from astrbot.core.star.context import Context
from astrbot.core.subagent_manager import (
    SubAgentConfig,
    SubAgentManager,
    SubAgentSession,
    SubAgentStatus,
)
from astrbot.core.tools.computer_tools.shell import ShellSessionTool
from astrbot.core.utils.active_event_registry import ActiveEventRegistry
from astrbot.core.utils.webchat_access import DashboardPrincipal


class _DummyEvent:
    def __init__(self, message_components: list[object] | None = None) -> None:
        self.unified_msg_origin = "webchat:FriendMessage:webchat!user!session"
        self.message_obj = SimpleNamespace(message=message_components or [])
        self.role = "member"
        self.extras: dict[str, object] = {}

    def get_extra(self, key: str):
        return self.extras.get(key)

    def set_extra(self, key: str, value: object) -> None:
        self.extras[key] = value

    def get_platform_name(self):
        # Non-webchat: the subagent progress sink is never created in
        # handoff tests, keeping them on the pre-feature code path.
        return "test"


class _DummyTool:
    def __init__(self) -> None:
        self.name = "transfer_to_subagent"
        self.agent = SimpleNamespace(name="subagent")


def _build_run_context(message_components: list[object] | None = None):
    event = _DummyEvent(message_components=message_components)
    ctx = SimpleNamespace(event=event, context=SimpleNamespace())
    return ContextWrapper(context=ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["poll", "write", "write_line", "interrupt"])
@pytest.mark.parametrize("excluded", [False, True])
@pytest.mark.parametrize(
    ("yield_time_ms", "configured_timeout", "expected_timeout"),
    [(300_000, 120, 305), (5_000, 120, 120), (300_000, 600, 600)],
)
async def test_shell_session_wait_fits_inside_tool_timeout(
    monkeypatch, action, excluded, yield_time_ms, configured_timeout, expected_timeout
):
    from astrbot.core import astr_agent_tool_exec as tool_exec

    tool = ShellSessionTool()
    monkeypatch.setattr(tool, "call", AsyncMock(return_value="output"))
    run_context = _build_run_context()
    run_context.tool_call_timeout = configured_timeout
    run_context.tool_call_timeout_exclude = [tool.name] if excluded else []
    wait_for = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr(tool_exec.asyncio, "wait_for", wait_for)

    results = [
        result
        async for result in FunctionToolExecutor._execute_local(
            tool,
            run_context,
            action=action,
            session_id="sh_test",
            yield_time_ms=yield_time_ms,
        )
    ]

    assert results[0].content[0].text == "output"
    if excluded:
        wait_for.assert_not_awaited()
    else:
        assert wait_for.await_count > 0
    assert all(
        call.kwargs["timeout"] == expected_timeout for call in wait_for.await_args_list
    )


class _DoneRunner:
    async def step_until_done(self, _max_step):
        for item in ():
            yield item

    def get_final_llm_resp(self):
        return SimpleNamespace(role="assistant", completion_text="done")


@pytest.mark.parametrize("runtime", ["none", "local", "sandbox", None])
def test_build_handoff_toolset_keeps_permission_guards_for_default_tools(runtime):
    mgr = FunctionToolManager()
    plugin_tool = FunctionTool(
        name="admin_only_mcp",
        description="admin tool",
        parameters={"type": "object", "properties": {}},
    )
    handoff = HandoffTool(Agent(name="child"))
    mgr.func_list = [plugin_tool, handoff]

    event = _DummyEvent()
    provider_settings = {} if runtime is None else {"computer_use_runtime": runtime}
    context = SimpleNamespace(
        get_config=lambda **_kwargs: {"provider_settings": provider_settings},
        get_llm_tool_manager=lambda: mgr,
    )
    run_context = ContextWrapper(context=SimpleNamespace(event=event, context=context))

    toolset = FunctionToolExecutor._build_handoff_toolset(run_context, tools=None)

    assert toolset is not None
    assert isinstance(toolset.get_tool("admin_only_mcp"), _PermissionGuardedTool)
    assert toolset.get_tool("transfer_to_child") is None
    assert (toolset.get_tool("astrbot_execute_python") is not None) == (
        runtime == "local"
    )
    assert (toolset.get_tool("astrbot_execute_ipython") is not None) == (
        runtime == "sandbox"
    )
    assert (toolset.get_tool("astrbot_execute_shell") is not None) == (
        runtime in {"local", "sandbox"}
    )


@pytest.mark.parametrize("selected", [None, [], ["blocked_tool"]])
def test_handoff_mcp_policy_applies_to_active_tools_and_blacklist(
    monkeypatch, selected
):
    mgr = FunctionToolManager()
    monkeypatch.setattr(mgr, "load_mcp_config", lambda: {"mcpServers": {}})
    mgr.func_list = [
        MCPTool(
            mcp.Tool(name=name, description="test", inputSchema={}), MagicMock(), server
        )
        for name, server in [
            ("inherent_tool", "inherent"),
            ("blocked_tool", "blocked"),
            ("denied_name", "inherent"),
        ]
    ]
    monkeypatch.setattr(
        SubAgentManager, "_mcp_inherent", {"runtime:inherent", "runtime:blocked"}
    )
    monkeypatch.setattr(SubAgentManager, "_mcp_blacklist", {"runtime:blocked"})
    monkeypatch.setattr(SubAgentManager, "_tools_blacklist", {"denied_name"})
    event = _DummyEvent()
    context = SimpleNamespace(
        get_config=lambda **_kwargs: {"provider_settings": {}},
        get_llm_tool_manager=lambda: mgr,
    )
    run_context = ContextWrapper(context=SimpleNamespace(event=event, context=context))

    toolset = FunctionToolExecutor._build_handoff_toolset(
        run_context, selected, mcp_policy=True
    )

    assert toolset is not None
    assert isinstance(toolset.get_tool("inherent_tool"), _PermissionGuardedTool)
    assert toolset.get_tool("blocked_tool") is None
    assert toolset.get_tool("denied_name") is None


def test_fork_fallback_applies_dynamic_mcp_policy(monkeypatch):
    mgr = FunctionToolManager()
    monkeypatch.setattr(mgr, "load_mcp_config", lambda: {"mcpServers": {}})
    mgr.func_list = [
        MCPTool(mcp.Tool(name="one", inputSchema={}), MagicMock(), "server")
    ]
    monkeypatch.setattr(SubAgentManager, "_mcp_inherent", {"runtime:server"})
    monkeypatch.setattr(SubAgentManager, "_mcp_blacklist", set())
    monkeypatch.setattr(SubAgentManager, "_tools_blacklist", set())
    context = SimpleNamespace(
        get_config=lambda **_kwargs: {"provider_settings": {}},
        get_llm_tool_manager=lambda: mgr,
    )
    run_context = ContextWrapper(
        context=SimpleNamespace(event=_DummyEvent(), context=context, extra={})
    )
    tool = SimpleNamespace(agent=SimpleNamespace(tools=[]))

    dynamic, _ = FunctionToolExecutor._build_fork_toolset(
        run_context, tool, mcp_policy=True
    )
    static, _ = FunctionToolExecutor._build_fork_toolset(run_context, tool)

    assert dynamic is not None and dynamic.get_tool("one") is not None
    assert static is None


def test_mcp_policy_preserves_unambiguous_legacy_names():
    spec = mcp.Tool(name="one", inputSchema={})
    plugin_tool = MCPTool(spec, SimpleNamespace(), "server")
    config_tool = MCPTool(spec, SimpleNamespace(_astrbot_mcp_source="config"), "server")
    manager = SimpleNamespace(load_mcp_config=lambda: {"mcpServers": {}})

    assert FunctionToolExecutor._matches_mcp_policy(plugin_tool, {"server"}, manager)
    assert FunctionToolExecutor._matches_mcp_policy(config_tool, {"server"}, manager)
    manager.load_mcp_config = lambda: {"mcpServers": {"server": {}}}
    assert not FunctionToolExecutor._matches_mcp_policy(
        plugin_tool, {"server"}, manager
    )
    assert FunctionToolExecutor._matches_mcp_policy(config_tool, {"server"}, manager)
    assert FunctionToolExecutor._matches_mcp_policy(
        plugin_tool, {"runtime:server"}, manager
    )
    config_collision = MCPTool(
        spec, SimpleNamespace(_astrbot_mcp_source="config"), "runtime:server"
    )
    manager.func_list = [plugin_tool, config_collision]
    manager.load_mcp_config = lambda: {"mcpServers": {"runtime:server": {}}}
    assert not FunctionToolExecutor._matches_mcp_policy(
        plugin_tool, {"runtime:server"}, manager, inherent=True
    )
    assert FunctionToolExecutor._matches_mcp_policy(
        plugin_tool, {"runtime:server"}, manager
    )
    assert not FunctionToolExecutor._matches_mcp_policy(
        config_collision, {"runtime:server"}, manager, inherent=True
    )
    assert FunctionToolExecutor._matches_mcp_policy(
        config_collision, {"runtime:server"}, manager
    )


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_normalizes_filters_and_appends_event_image(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        return "/tmp/event_image.png"

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)

    run_context = _build_run_context([Image(file="file:///tmp/original.png")])
    image_urls_input = (
        " https://example.com/a.png ",
        "/tmp/not_an_image.txt",
        "/tmp/local.webp",
        123,
    )

    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        image_urls_input,
    )

    assert image_urls == [
        "https://example.com/a.png",
        "/tmp/local.webp",
        "/tmp/event_image.png",
    ]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_skips_failed_event_image_conversion(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)

    run_context = _build_run_context([Image(file="file:///tmp/original.png")])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        ["https://example.com/a.png"],
    )

    assert image_urls == ["https://example.com/a.png"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_refs", "expected_supported_refs"),
    [
        pytest.param(
            (
                "https://example.com/valid.png",
                "base64://iVBORw0KGgoAAAANSUhEUgAAAAUA",
                "file:///tmp/photo.heic",
                "file://localhost/tmp/vector.svg",
                "file://fileserver/share/image.webp",
                "file:///tmp/not-image.txt",
                "mailto:user@example.com",
                "random-string-without-scheme-or-extension",
            ),
            {
                "https://example.com/valid.png",
                "base64://iVBORw0KGgoAAAANSUhEUgAAAAUA",
                "file:///tmp/photo.heic",
                "file://localhost/tmp/vector.svg",
                "file://fileserver/share/image.webp",
            },
            id="mixed_supported_and_unsupported_refs",
        ),
    ],
)
async def test_collect_handoff_image_urls_filters_supported_schemes_and_extensions(
    image_refs: tuple[str, ...],
    expected_supported_refs: set[str],
):
    run_context = _build_run_context([])
    result = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context, image_refs
    )
    assert set(result) == expected_supported_refs


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_collects_event_image_when_args_is_none(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        return "/tmp/event_only.png"

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)

    run_context = _build_run_context([Image(file="file:///tmp/original.png")])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        None,
    )

    assert image_urls == ["/tmp/event_only.png"]


@pytest.mark.asyncio
async def test_do_handoff_background_reports_prepared_image_urls(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_execute_handoff(
        cls, tool, run_context, image_urls_prepared=False, **tool_args
    ):
        assert image_urls_prepared is True
        yield mcp.types.CallToolResult(
            content=[mcp.types.TextContent(type="text", text="ok")]
        )

    async def _fake_wake(cls, run_context, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_handoff",
        classmethod(_fake_execute_handoff),
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_wake_main_agent_for_background_result",
        classmethod(_fake_wake),
    )

    run_context = _build_run_context()
    await FunctionToolExecutor._do_handoff_background(
        tool=_DummyTool(),
        run_context=run_context,
        task_id="task-id",
        input="hello",
        image_urls="https://example.com/raw.png",
    )

    assert captured["tool_args"]["image_urls"] == ["https://example.com/raw.png"]


@pytest.mark.asyncio
async def test_execute_handoff_skips_renormalize_when_image_urls_prepared(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    def _boom(_items):
        raise RuntimeError("normalize should not be called")

    async def _fake_tool_loop_agent(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(completion_text="ok")

    # AstrAgentContext built inside _execute_handoff validates context/event
    # via isinstance, so spec'd MagicMocks are required over SimpleNamespace.
    context = MagicMock(spec=Context)
    context.get_current_chat_provider_id = AsyncMock(return_value="provider-id")
    context.tool_loop_agent = _fake_tool_loop_agent
    context.get_config = lambda **_kwargs: {"provider_settings": {}}
    event = MagicMock(spec=AstrMessageEvent)
    event.unified_msg_origin = "webchat:FriendMessage:webchat!user!session"
    event.get_platform_name.return_value = "test_platform"
    event.get_sender_name.return_value = "tester"
    event.trace = None
    event.message_obj = SimpleNamespace(message=[])
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context, extra={})
    )
    tool = SimpleNamespace(
        name="transfer_to_subagent",
        provider_id=None,
        agent=SimpleNamespace(
            name="subagent",
            tools=[],
            instructions="subagent-instructions",
            begin_dialogs=[],
            run_hooks=None,
        ),
    )

    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.normalize_and_dedupe_strings", _boom
    )

    results = []
    async for result in FunctionToolExecutor._execute_handoff(
        tool,
        run_context,
        image_urls_prepared=True,
        input="hello",
        image_urls=["https://example.com/raw.png"],
    ):
        results.append(result)

    assert len(results) == 1
    assert captured["image_urls"] == ["https://example.com/raw.png"]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_keeps_extensionless_existing_event_file(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        return "/tmp/astrbot-handoff-image"

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.get_astrbot_temp_path", lambda: "/tmp"
    )
    monkeypatch.setattr(
        "astrbot.core.utils.image_ref_utils.os.path.exists", lambda _: True
    )

    run_context = _build_run_context([Image(file="file:///tmp/original.png")])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == ["/tmp/astrbot-handoff-image"]


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_filters_extensionless_missing_event_file(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        return "/tmp/astrbot-handoff-missing-image"

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.get_astrbot_temp_path", lambda: "/tmp"
    )
    monkeypatch.setattr(
        "astrbot.core.utils.image_ref_utils.os.path.exists", lambda _: False
    )

    run_context = _build_run_context([Image(file="file:///tmp/original.png")])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []


@pytest.mark.asyncio
async def test_execute_handoff_passes_tool_call_timeout_to_tool_loop_agent(
    monkeypatch: pytest.MonkeyPatch,
):
    captured: dict = {}

    async def _fake_tool_loop_agent(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(completion_text="ok")

    context = MagicMock(spec=Context)
    context.get_current_chat_provider_id = AsyncMock(return_value="provider-id")
    context.tool_loop_agent = _fake_tool_loop_agent
    context.get_config = lambda **_kwargs: {"provider_settings": {}}
    event = MagicMock(spec=AstrMessageEvent)
    event.unified_msg_origin = "webchat:FriendMessage:webchat!user!session"
    event.get_platform_name.return_value = "test_platform"
    event.get_sender_name.return_value = "tester"
    event.trace = None
    event.message_obj = SimpleNamespace(message=[])
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context, extra={}),
        tool_call_timeout=120,
    )
    tool = SimpleNamespace(
        name="transfer_to_subagent",
        provider_id=None,
        agent=SimpleNamespace(
            name="subagent",
            tools=[],
            instructions="subagent-instructions",
            begin_dialogs=[],
            run_hooks=None,
        ),
    )

    results = []
    async for result in FunctionToolExecutor._execute_handoff(
        tool,
        run_context,
        image_urls_prepared=True,
        input="hello",
        image_urls=[],
    ):
        results.append(result)

    assert len(results) == 1
    assert captured["tool_call_timeout"] == 120


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_phase", [None, "before", "history", "build"])
async def test_background_wakeup_passes_history_and_provider_settings_to_main_agent(
    monkeypatch: pytest.MonkeyPatch,
    stop_phase,
):
    """Test background wakeup keeps structured history and provider settings."""
    provider_settings = {
        "fallback_chat_models": ["fallback-provider"],
        "request_max_retries": 3,
        "stream": True,
    }
    history = [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
    ]
    captured: dict = {}

    async def _fake_get_session_conv(**_kwargs):
        if stop_phase == "history":
            stop_signal.set()
        return SimpleNamespace(history=json.dumps(history))

    async def _fake_build_main_agent(**kwargs):
        captured.update(kwargs)
        if stop_phase == "build":
            stop_signal.set()
        return SimpleNamespace(agent_runner=_DoneRunner())

    monkeypatch.setattr(
        "astrbot.core.astr_main_agent._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_main_agent.build_main_agent",
        _fake_build_main_agent,
    )
    persist = AsyncMock()
    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.persist_agent_history",
        persist,
    )

    send_tool = FunctionTool(
        name="send_message_to_user",
        description="send",
        parameters={"type": "object", "properties": {}},
    )
    context = SimpleNamespace(
        get_config=lambda **_kwargs: {"provider_settings": provider_settings},
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
    )
    run_context = ContextWrapper(
        context=SimpleNamespace(event=_DummyEvent([]), context=context),
        tool_call_timeout=456,
    )
    stop_signal = asyncio.Event()
    run_context.context.event.set_extra("_background_stop_signal", stop_signal)
    if stop_phase == "before":
        stop_signal.set()

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    if stop_phase in ("before", "history"):
        assert not captured
        persist.assert_not_awaited()
        return
    config = captured["config"]
    assert config.tool_call_timeout == 456
    assert config.streaming_response == provider_settings["stream"]
    assert config.provider_settings == provider_settings
    assert config.provider_settings["fallback_chat_models"] == ["fallback-provider"]
    request = captured["req"]
    assert "old question" not in request.system_prompt
    assert "old answer" not in request.system_prompt
    assert request.contexts == history
    assert captured["event"].get_extra("_background_stop_signal") is stop_signal
    assert "_background_stop_signal" not in request.system_prompt
    assert persist.await_count == (0 if stop_phase == "build" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider_settings", "expected_max_step"),
    [
        pytest.param({"max_agent_step": 50}, 50, id="configured"),
        pytest.param({}, 128, id="missing_falls_back_to_default"),
        pytest.param({"max_agent_step": True}, 128, id="boolean_falls_back_to_default"),
        pytest.param({"max_agent_step": "50"}, 50, id="numeric_string_coerced"),
        pytest.param({"max_agent_step": 0}, 1, id="zero_clamped_to_min"),
    ],
)
async def test_background_wakeup_applies_max_agent_step(
    monkeypatch: pytest.MonkeyPatch,
    provider_settings: dict,
    expected_max_step: int,
):
    class _StepCapturingRunner:
        def __init__(self):
            self.captured_max_step = None

        async def step_until_done(self, max_step):
            self.captured_max_step = max_step
            if False:
                yield

        def get_final_llm_resp(self):
            return SimpleNamespace(role="assistant", completion_text="done")

    runner = _StepCapturingRunner()

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history="[]")

    async def _fake_build_main_agent(**_kwargs):
        return SimpleNamespace(agent_runner=runner)

    monkeypatch.setattr(
        "astrbot.core.astr_main_agent._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_main_agent.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.persist_agent_history",
        AsyncMock(),
    )

    send_tool = FunctionTool(
        name="send_message_to_user",
        description="send",
        parameters={"type": "object", "properties": {}},
    )
    context = SimpleNamespace(
        get_config=lambda **_kwargs: {
            "provider_settings": {},
            "agent_runner": {
                "runner_type": "local",
                "config": {
                    "misc": {"max_steps": provider_settings.get("max_agent_step", 128)}
                },
            },
        },
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
    )
    run_context = ContextWrapper(
        context=SimpleNamespace(event=_DummyEvent([]), context=context),
        tool_call_timeout=120,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    assert runner.captured_max_step == expected_max_step


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [False, True])
@pytest.mark.parametrize("platform", ["webchat", "other"])
async def test_background_wakeup_warns_when_result_is_not_sent_to_user(
    monkeypatch: pytest.MonkeyPatch,
    delivered: bool,
    platform: str,
):
    """The user only sees the result if the main agent sends it to them."""
    from astrbot.core.tools.message_tools import SendMessageToUserTool

    send_tool = SendMessageToUserTool()
    send_message = AsyncMock(return_value=True)
    context = SimpleNamespace(
        get_config=lambda **_kwargs: {},
        get_llm_tool_manager=lambda: SimpleNamespace(
            get_builtin_tool=lambda _tool_cls: send_tool
        ),
        conversation_manager=SimpleNamespace(),
        send_message=send_message,
    )

    class _Runner:
        def __init__(self, event):
            self.event = event

        async def step_until_done(self, _max_step):
            if delivered:
                await send_tool.call(
                    ContextWrapper(
                        context=SimpleNamespace(event=self.event, context=context)
                    ),
                    messages=[{"type": "plain", "text": "the report is ready"}],
                )
            if False:
                yield

        def get_final_llm_resp(self):
            return SimpleNamespace(role="assistant", completion_text="done")

    async def _fake_get_session_conv(**_kwargs):
        return SimpleNamespace(history="[]")

    async def _fake_build_main_agent(**kwargs):
        return SimpleNamespace(agent_runner=_Runner(kwargs["event"]))

    monkeypatch.setattr(
        "astrbot.core.astr_main_agent._get_session_conv",
        _fake_get_session_conv,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_main_agent.build_main_agent",
        _fake_build_main_agent,
    )
    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.persist_agent_history",
        AsyncMock(),
    )
    logger = MagicMock()
    monkeypatch.setattr("astrbot.core.astr_agent_tool_exec.logger", logger)
    event = _DummyEvent([])
    event.get_platform_name = lambda: platform
    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context),
        tool_call_timeout=120,
    )

    await FunctionToolExecutor._wake_main_agent_for_background_result(
        run_context,
        task_id="task-id",
        tool_name="long_tool",
        result_text="ok",
        tool_args={},
        note="task finished",
        summary_name="BackgroundTask",
    )

    visible = delivered or platform == "webchat"
    assert send_message.await_count == int(visible)
    warned = any(
        "long_tool" in call.args[0] and "task_id=task-id" in call.args[0]
        for call in logger.warning.call_args_list
    )
    assert warned is not visible


@pytest.mark.asyncio
async def test_collect_handoff_image_urls_filters_extensionless_file_outside_temp_root(
    monkeypatch: pytest.MonkeyPatch,
):
    async def _fake_convert_to_file_path(self):
        return "/var/tmp/astrbot-handoff-image"

    monkeypatch.setattr(Image, "convert_to_file_path", _fake_convert_to_file_path)
    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.get_astrbot_temp_path", lambda: "/tmp"
    )
    monkeypatch.setattr(
        "astrbot.core.utils.image_ref_utils.os.path.exists", lambda _: True
    )

    run_context = _build_run_context([Image(file="file:///tmp/original.png")])
    image_urls = await FunctionToolExecutor._collect_handoff_image_urls(
        run_context,
        [],
    )

    assert image_urls == []


class TestMaybeCreateSubagentSink:
    """Gating tests for FunctionToolExecutor._maybe_create_subagent_sink.

    Author: elecvoid243, 2026-07-26
    Plan: docs/superpowers/plans/2026-07-26-subagent-chatui-progress.md (Task 3)
    """

    def _event(self, platform_name="webchat"):
        class _Msg:
            message_id = "msg-42"

        class _Event:
            message_obj = _Msg()

            def get_platform_name(self):
                return platform_name

        return _Event()

    def test_returns_sink_for_webchat_when_enabled(self):
        sink = FunctionToolExecutor._maybe_create_subagent_sink(
            self._event(), {"show_subagent_progress": True}, "researcher", "do it"
        )
        assert sink is not None
        assert sink._message_id == "msg-42"
        assert sink._agent_name == "researcher"
        assert sink._input_preview == "do it"

    def test_returns_none_for_non_webchat(self):
        assert (
            FunctionToolExecutor._maybe_create_subagent_sink(
                self._event("aiocqhttp"), {}, "researcher", "do it"
            )
            is None
        )

    def test_returns_none_when_disabled(self):
        assert (
            FunctionToolExecutor._maybe_create_subagent_sink(
                self._event(), {"show_subagent_progress": False}, "researcher", "do it"
            )
            is None
        )

    def test_defaults_to_enabled(self):
        assert (
            FunctionToolExecutor._maybe_create_subagent_sink(
                self._event(), {}, "researcher", "do it"
            )
            is not None
        )

    def test_returns_none_without_message_id(self):
        class _Event:
            message_obj = SimpleNamespace(message_id=None)

            def get_platform_name(self):
                return "webchat"

        assert (
            FunctionToolExecutor._maybe_create_subagent_sink(
                _Event(), {}, "researcher", "do it"
            )
            is None
        )


class _SleepTool(FunctionTool):
    async def call(self, context, seconds: float = 0.0) -> str:
        await asyncio.sleep(seconds)
        return "done"


def _make_sleep_tool() -> _SleepTool:
    return _SleepTool(
        name="slow_tool",
        description="sleeps for the given seconds",
        parameters={
            "type": "object",
            "properties": {"seconds": {"type": "number"}},
        },
    )


def _tool_run_context(exclude: list[str]) -> ContextWrapper:
    event = _DummyEvent()
    return ContextWrapper(
        context=SimpleNamespace(event=event),
        tool_call_timeout=1,
        tool_call_timeout_exclude=exclude,
    )


@pytest.mark.asyncio
async def test_execute_local_excluded_tool_ignores_tool_call_timeout():
    tool = _make_sleep_tool()
    run_context = _tool_run_context(exclude=["slow_tool"])

    results = []
    async for r in FunctionToolExecutor._execute_local(tool, run_context, seconds=1.5):
        results.append(r)

    # The tool slept 1.5s > tool_call_timeout=1s; exclusion means no outer
    # timeout fired and the result still came through.
    assert results[0].content[0].text == "done"


@pytest.mark.asyncio
async def test_execute_local_unexcluded_tool_times_out():
    tool = _make_sleep_tool()
    run_context = _tool_run_context(exclude=[])

    with pytest.raises(Exception, match="timeout after 1 seconds"):
        async for _ in FunctionToolExecutor._execute_local(
            tool, run_context, seconds=3
        ):
            pass


@pytest.mark.asyncio
async def test_execute_local_fractional_tool_timeout_preserves_duration():
    """Keep the fractional duration visible when a local tool actually times out.

    Returns:
        None after checking the timeout diagnostic from the executor.
    """
    tool = _make_sleep_tool()
    run_context = _tool_run_context(exclude=[])
    run_context.tool_call_timeout = 0.05

    with pytest.raises(Exception, match="timeout after 0[.]05 seconds"):
        async for _ in FunctionToolExecutor._execute_local(
            tool, run_context, seconds=3
        ):
            pass


class _FinalAnswerProvider(Provider):
    """Provider that immediately returns a final answer with no tool calls."""

    def __init__(self) -> None:
        super().__init__({}, {})

    def get_current_key(self) -> str:
        return "test_key"

    def set_key(self, key) -> None:
        pass

    async def get_models(self) -> list[str]:
        return ["test_model"]

    async def text_chat(self, **kwargs) -> LLMResponse:
        return LLMResponse(role="assistant", completion_text="final answer")

    async def text_chat_stream(self, **kwargs):
        yield await self.text_chat(**kwargs)


class _ToolLoopEvent(AstrMessageEvent):
    """Minimal real AstrMessageEvent for driving Context.tool_loop_agent."""

    def __init__(self) -> None:
        self.unified_msg_origin = "webchat:FriendMessage:webchat!user!session"
        self._extras = {}

    def get_platform_name(self):
        return "test"


@pytest.mark.asyncio
async def test_tool_loop_agent_invokes_on_runner_ready_after_reset():
    seen = []

    def _cb(runner):
        # Fires only after reset(): request and run context already exist.
        seen.append((runner.req is not None, runner.run_context is not None))

    ctx = object.__new__(Context)
    ctx.provider_manager = SimpleNamespace(
        get_provider_by_id=AsyncMock(return_value=_FinalAnswerProvider())
    )
    ctx.get_config = lambda **_kw: {"provider_settings": {}}

    resp = await ctx.tool_loop_agent(
        event=_ToolLoopEvent(),
        chat_provider_id="p1",
        prompt="hi",
        on_runner_ready=_cb,
    )

    assert resp.completion_text == "final answer"
    assert seen == [(True, True)]


# -- Live runner registry + follow-up relay in _execute_handoff ----------

from astrbot.core.agent.message import Message  # noqa: E402
from astrbot.core.agent.tool import ToolSet  # noqa: E402

_HANDOFF_UMO = "webchat:FriendMessage:webchat!user!session"


class _RecordingQueueStub:
    """Captures payloads the subagent sink writes to the back queue."""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    async def put_back_queue(self, request_id, payload):
        self.payloads.append(payload)
        return True


@pytest.fixture
def handoff_env(monkeypatch):
    """SubAgentManager isolation + sink queue capture for live-handoff tests."""
    sessions = dict(SubAgentManager._sessions)
    SubAgentManager._sessions.clear()
    mode = SubAgentManager._context_inherit_mode
    timeout = SubAgentManager._execution_timeout
    prev_workdir_prompt = SubAgentManager._build_workdir_prompt
    SubAgentManager._build_workdir_prompt = classmethod(
        lambda cls, session_id, agent_name=None: ""
    )
    queue_stub = _RecordingQueueStub()
    queue_stub.progress_events = []
    monkeypatch.setattr(
        "astrbot.core.subagent_progress.subagent_progress.record",
        AsyncMock(
            side_effect=lambda _umo, _instance, _background, data: (
                queue_stub.progress_events.append(data)
            )
        ),
    )
    monkeypatch.setattr(
        "astrbot.core.subagent_event_sink.webchat_queue_mgr", queue_stub
    )
    yield queue_stub
    SubAgentManager._sessions.clear()
    SubAgentManager._sessions.update(sessions)
    SubAgentManager._context_inherit_mode = mode
    SubAgentManager._execution_timeout = timeout
    SubAgentManager._build_workdir_prompt = prev_workdir_prompt


def _first_live_handle():
    session = SubAgentManager.get_session(_HANDOFF_UMO)
    if not session or not session.subagent_runners:
        return None
    return next(iter(session.subagent_runners.values()))


@pytest.mark.asyncio
async def test_cancel_during_progress_admission_emits_a_terminal_event(
    handoff_env, monkeypatch
):
    admitted = asyncio.Event()
    kinds = []

    async def record(_umo, _instance, _background, data):
        kinds.append(data["kind"])
        if data["kind"] == "started":
            admitted.set()
            await asyncio.Event().wait()

    monkeypatch.setattr(
        "astrbot.core.subagent_progress.subagent_progress.record", record
    )
    tool, context = _live_handoff_args(_FinalAnswerProvider())
    results = FunctionToolExecutor._execute_handoff(tool, context, input="task")
    task = asyncio.create_task(anext(results))
    await asyncio.wait_for(admitted.wait(), timeout=5)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await results.aclose()
    assert task.cancelled()
    assert kinds == ["started", "failed"]


def _live_handoff_args(provider, *, extra=None, messages=None):
    """Build (tool, run_context) driving the REAL Context.tool_loop_agent."""
    context = MagicMock(spec=Context)
    context.get_current_chat_provider_id = AsyncMock(return_value="provider-id")
    context.get_config = lambda **_kw: {"provider_settings": {}}
    provider_manager = MagicMock()
    provider_manager.get_provider_by_id = AsyncMock(return_value=provider)
    provider_manager.llm_tools = SimpleNamespace(
        func_list=[], get_full_tool_set=lambda: []
    )
    context.provider_manager = provider_manager

    real_tool_loop_agent = Context.tool_loop_agent

    async def _tool_loop_agent(**kwargs):
        return await real_tool_loop_agent(context, **kwargs)

    context.tool_loop_agent = _tool_loop_agent

    event = MagicMock(spec=AstrMessageEvent)
    event.unified_msg_origin = _HANDOFF_UMO
    event.get_platform_name.return_value = "webchat"
    event.get_sender_name.return_value = "tester"
    event.trace = None
    event.message_obj = SimpleNamespace(message=[], message_id="msg-1")

    run_context = ContextWrapper(
        context=SimpleNamespace(event=event, context=context, extra=extra or {}),
        messages=messages or [],
    )
    tool = SimpleNamespace(
        name="transfer_to_subagent",
        provider_id=None,
        agent=SimpleNamespace(
            name="subagent",
            tools=[],
            instructions="subagent-instructions",
            begin_dialogs=[],
            run_hooks=None,
        ),
    )
    return tool, run_context


class _HookedFinalProvider(_FinalAnswerProvider):
    """Final-answer provider that runs a hook inside the first model call."""

    def __init__(self, on_call=None) -> None:
        super().__init__()
        self.on_call = on_call
        self.call_count = 0

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        if self.call_count == 1 and self.on_call:
            self.on_call()
        return await super().text_chat(**kwargs)


class _ToolThenFinalProvider(Provider):
    """First model call requests a tool; subsequent calls answer final."""

    def __init__(self, tool_name: str, on_call=None) -> None:
        super().__init__({}, {})
        self.tool_name = tool_name
        self.on_call = on_call
        self.call_count = 0

    def get_current_key(self) -> str:
        return "test_key"

    def set_key(self, key) -> None:
        pass

    async def get_models(self) -> list[str]:
        return ["test_model"]

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        if self.call_count == 1:
            if self.on_call:
                self.on_call()
            return LLMResponse(
                role="assistant",
                completion_text="calling a tool",
                tools_call_name=[self.tool_name],
                tools_call_args=[{}],
                tools_call_ids=["call-1"],
            )
        return LLMResponse(role="assistant", completion_text="final answer")

    async def text_chat_stream(self, **kwargs):
        yield await self.text_chat(**kwargs)


class _HangingProvider(_FinalAnswerProvider):
    """Provider whose model call never completes (for timeout tests)."""

    def __init__(self, on_call=None) -> None:
        super().__init__()
        self.on_call = on_call

    async def text_chat(self, **kwargs) -> LLMResponse:
        if self.on_call:
            self.on_call()
        await asyncio.Future()
        raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_handoff_registers_runner_while_running_and_unregisters_after(
    handoff_env,
):
    seen = {}

    def _on_call():
        seen["handle"] = _first_live_handle()

    provider = _HookedFinalProvider(on_call=_on_call)
    tool, run_context = _live_handoff_args(provider)

    async for _ in FunctionToolExecutor._execute_handoff(
        tool, run_context, input="do it"
    ):
        pass

    handle = seen.get("handle")
    assert handle is not None, "runner must be registered while the run is live"
    assert handle.sink is not None
    assert handle.agent_name == "subagent"
    assert _first_live_handle() is None, "runner must be unregistered after"


@pytest.mark.asyncio
async def test_retained_handoff_runs_next_user_turn_with_previous_model_context(
    handoff_env,
):
    provider = _FinalAnswerProvider()
    provider.text_chat = AsyncMock(wraps=provider.text_chat)
    tool, run_context = _live_handoff_args(provider)
    runtime = SubAgentManager._get_or_create_session(_HANDOFF_UMO)
    config = SubAgentConfig(name="subagent")
    runtime.subagents[config.name] = config
    runtime.retained_instances.add(config.instance_id)
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE
    message.message_id = "parent-request"
    message.sender = MessageMember("user", "User")
    message.session_id = "webchat!user!session"
    message.message = []
    run_context.context.event = WebChatMessageEvent(
        "",
        message,
        PlatformMetadata(name="webchat", description="", id="webchat"),
        message.session_id,
    )
    async for _ in FunctionToolExecutor._execute_handoff(
        tool, run_context, input="original task"
    ):
        pass
    conversation = next(iter(runtime.conversations.values()))
    assert conversation.ready.is_set()
    await conversation.resume(
        "continue here", DashboardPrincipal("user", "user", "user", "User"), []
    )

    payload = provider.text_chat.await_args.kwargs["contexts"]
    serialized = [
        item.model_dump() if hasattr(item, "model_dump") else item for item in payload
    ]
    assert sum(item["role"] == "system" for item in serialized) == 1
    assert "original task" in str(serialized)
    assert any(
        item["role"] == "assistant" and "final answer" in str(item["content"])
        for item in serialized
    )
    assert serialized[-1]["role"] == "user" and "continue here" in str(
        serialized[-1]["content"]
    )
    assert [
        event["kind"]
        for event in handoff_env.progress_events
        if event["kind"] in {"started", "continued", "completed"}
    ] == ["started", "completed", "continued", "completed"]


@pytest.mark.asyncio
async def test_handoff_cancel_finishes_progress_and_unregisters_runner(handoff_env):
    """Cancelled local subagents emit a terminal progress event and release handles."""
    started = asyncio.Event()
    provider = _HangingProvider(on_call=started.set)
    SubAgentManager._execution_timeout = -1
    tool, run_context = _live_handoff_args(provider)
    results = FunctionToolExecutor._execute_handoff(tool, run_context, input="do it")
    pending = asyncio.create_task(anext(results))
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert _first_live_handle() is not None
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 1)
        assert _first_live_handle() is None
        kinds = [p["data"]["kind"] for p in handoff_env.payloads]
        assert kinds[-1] == "failed"
        assert "completed" not in kinds
        assert handoff_env.payloads[-1]["data"]["payload"]["error"] == (
            "Subagent execution cancelled."
        )
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await results.aclose()


@pytest.mark.asyncio
async def test_handoff_relays_unconsumed_follow_up_to_main_agent(handoff_env):
    def _on_call():
        handle = _first_live_handle()
        if handle is not None:
            handle.runner.follow_up(message_text="too late note")

    provider = _HookedFinalProvider(on_call=_on_call)
    tool, run_context = _live_handoff_args(provider)

    results = [
        r
        async for r in FunctionToolExecutor._execute_handoff(
            tool, run_context, input="do it"
        )
    ]

    text = results[-1].content[0].text
    assert "[SYSTEM NOTICE]" in text
    assert "too late note" in text
    kinds = [p["kind"] for p in handoff_env.progress_events]
    assert "user_message_relayed" in kinds


@pytest.mark.asyncio
async def test_handoff_relays_follow_up_on_timeout(handoff_env):
    SubAgentManager._execution_timeout = 0.3

    def _on_call():
        handle = _first_live_handle()
        if handle is not None:
            handle.runner.follow_up(message_text="timeout note")

    provider = _HangingProvider(on_call=_on_call)
    tool, run_context = _live_handoff_args(provider)

    results = [
        r
        async for r in FunctionToolExecutor._execute_handoff(
            tool, run_context, input="do it"
        )
    ]

    text = results[-1].content[0].text
    assert "timeout note" in text


@pytest.mark.asyncio
async def test_handoff_follow_up_injected_in_fork_mode(handoff_env):
    SubAgentManager._context_inherit_mode = "fork"
    captured = {}

    def _on_call():
        handle = _first_live_handle()
        if handle is not None:
            captured["handle"] = handle
            handle.runner.follow_up(message_text="fork note")

    toolset = ToolSet()
    toolset.add_tool(
        FunctionTool(
            name="echo_tool",
            description="d",
            parameters={"type": "object", "properties": {}},
        )
    )
    main_runner = SimpleNamespace(
        provider=SimpleNamespace(provider_config={"id": "provider-id"}),
        req=SimpleNamespace(model=None, llm_params={}),
        tool_schema_mode="full",
        effective_raw_tool_set=toolset,
    )
    provider = _ToolThenFinalProvider("echo_tool", on_call=_on_call)
    tool, run_context = _live_handoff_args(
        provider,
        extra={"main_agent_runner": main_runner},
        messages=[Message(role="user", content="original request")],
    )

    results = [
        r
        async for r in FunctionToolExecutor._execute_handoff(
            tool, run_context, input="fork task"
        )
    ]
    assert results[-1].content[0].text.startswith("final answer")
    # The consumed follow-up is reported to the main agent as delivered.
    assert "[delivered] fork note" in results[-1].content[0].text

    handle = captured.get("handle")
    assert handle is not None, "runner must be registered in fork mode too"
    messages = handle.runner.run_context.messages
    tool_msgs = [m for m in messages if m.role == "tool"]
    assert any("fork note" in str(m.content) for m in tool_msgs)
    # The inherited prefix is not mutated by the injection.
    assert "original request" in str(messages[0].content)
    assert "fork note" not in str(messages[0].content)


@pytest.mark.asyncio
@pytest.mark.parametrize("static", [False, True])
async def test_fork_mcp_blacklist_rejects_only_dynamic_agents(
    handoff_env, monkeypatch, static
):
    SubAgentManager._context_inherit_mode = "fork"
    monkeypatch.setattr(SubAgentManager, "_mcp_inherent", set())
    monkeypatch.setattr(SubAgentManager, "_mcp_blacklist", {"runtime:server"})
    mcp_tool = MCPTool(mcp.Tool(name="one", inputSchema={}), MagicMock(), "server")
    toolset = ToolSet()
    toolset.add_tool(mcp_tool)
    main_runner = SimpleNamespace(
        provider=SimpleNamespace(provider_config={"id": "provider-id"}),
        req=SimpleNamespace(model=None, llm_params={}),
        tool_schema_mode="full",
        effective_raw_tool_set=toolset,
    )
    seen = {}

    def on_call():
        seen["handle"] = _first_live_handle()

    tool, run_context = _live_handoff_args(
        _HookedFinalProvider(on_call=on_call),
        extra={"main_agent_runner": main_runner},
        messages=[Message(role="user", content="original request")],
    )
    session = SubAgentManager._get_or_create_session(_HANDOFF_UMO)
    if static:
        session.protected_agents.add("subagent")

    async for _ in FunctionToolExecutor._execute_handoff(
        tool, run_context, input="task"
    ):
        pass

    denied = seen["handle"].runner.run_context.context.extra["denied_tools"]
    assert ("one" in denied) is not static


@pytest.mark.asyncio
async def test_handoff_result_marks_delivered_follow_up(handoff_env):
    """A follow-up consumed by the subagent is reported to the main agent."""
    SubAgentManager._context_inherit_mode = "fork"

    def _on_call():
        handle = _first_live_handle()
        if handle is not None:
            handle.runner.follow_up(message_text="steer it")

    toolset = ToolSet()
    toolset.add_tool(
        FunctionTool(
            name="echo_tool",
            description="d",
            parameters={"type": "object", "properties": {}},
        )
    )
    main_runner = SimpleNamespace(
        provider=SimpleNamespace(provider_config={"id": "provider-id"}),
        req=SimpleNamespace(model=None, llm_params={}),
        tool_schema_mode="full",
        effective_raw_tool_set=toolset,
    )
    provider = _ToolThenFinalProvider("echo_tool", on_call=_on_call)
    tool, run_context = _live_handoff_args(
        provider,
        extra={"main_agent_runner": main_runner},
        messages=[Message(role="user", content="original request")],
    )

    results = [
        r
        async for r in FunctionToolExecutor._execute_handoff(
            tool, run_context, input="fork task"
        )
    ]
    text = results[-1].content[0].text
    assert "[SYSTEM NOTICE]" in text
    assert "[delivered] steer it" in text


@pytest.mark.asyncio
async def test_handoff_result_marks_not_delivered_follow_up(handoff_env):
    """A follow-up the subagent never consumed is marked accordingly."""

    def _on_call():
        handle = _first_live_handle()
        if handle is not None:
            handle.runner.follow_up(message_text="too late note")

    provider = _HookedFinalProvider(on_call=_on_call)
    tool, run_context = _live_handoff_args(provider)

    results = [
        r
        async for r in FunctionToolExecutor._execute_handoff(
            tool, run_context, input="do it"
        )
    ]
    text = results[-1].content[0].text
    assert "[not delivered] too late note" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["tool", "handoff"])
@pytest.mark.parametrize("foreground_done", [False, True])
@pytest.mark.parametrize("phase", ["tool", "wakeup", "complete", "failure"])
async def test_background_execution_lifecycle(
    monkeypatch, kind, foreground_done, phase
):
    registry = ActiveEventRegistry()
    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.active_event_registry", registry
    )
    run_context = _build_run_context()
    event = run_context.context.event
    started, release, delivered = (asyncio.Event() for _ in range(3))

    async def execute(cls, *args, **kwargs):
        if phase == "failure":
            raise RuntimeError("tool failed")
        if phase == "tool":
            started.set()
            await release.wait()
        yield mcp.types.CallToolResult(
            content=[mcp.types.TextContent(type="text", text="done")]
        )

    async def wake(**kwargs):
        started.set()
        await release.wait()
        delivered.set()

    wakeup = AsyncMock(side_effect=wake)
    monkeypatch.setattr(
        FunctionToolExecutor, "_wake_main_agent_for_background_result", wakeup
    )
    monkeypatch.setattr(
        FunctionToolExecutor,
        "_execute_local" if kind == "tool" else "_execute_handoff",
        classmethod(execute),
    )
    tool = (
        FunctionTool(
            name="slow",
            description="slow tool",
            parameters={"type": "object", "properties": {}},
            is_background_task=True,
        )
        if kind == "tool"
        else HandoffTool(Agent(name="worker"))
    )
    arguments = {} if kind == "tool" else {"background_task": True}
    registry.register(event)
    results = [
        r async for r in FunctionToolExecutor.execute(tool, run_context, **arguments)
    ]
    task = next(iter(registry._background_tasks[event.unified_msg_origin]))
    try:
        assert "task_id=" in results[0].content[0].text
        await asyncio.wait_for(started.wait(), timeout=1)
        if foreground_done:
            registry.unregister(event)
        cancelled = phase in ("tool", "wakeup")
        if cancelled:
            assert registry.request_agent_stop_all(event.unified_msg_origin) == 1
        release.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=1)
        assert task.cancelled() == cancelled
        assert delivered.is_set() != cancelled
        assert wakeup.await_count == (0 if phase == "tool" else 1)
        if phase == "failure":
            assert "tool failed" in wakeup.call_args.kwargs["result_text"]
        assert not registry._background_tasks
        if cancelled:
            assert [
                r
                async for r in FunctionToolExecutor.execute(
                    tool, run_context, **arguments
                )
            ] == []
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        registry.unregister(event)


@pytest.mark.asyncio
@pytest.mark.parametrize("started_first", [False, True])
async def test_stopped_managed_background_handoff_finishes_pending_record(
    monkeypatch, started_first
):
    """Cancellation releases managed tasks even before their coroutine starts."""
    registry = ActiveEventRegistry()
    monkeypatch.setattr(
        "astrbot.core.astr_agent_tool_exec.active_event_registry", registry
    )
    run_context = _build_run_context()
    event = run_context.context.event
    umo = event.unified_msg_origin
    session = SubAgentSession(
        session_id=umo,
        subagents={"worker": SubAgentConfig(name="worker")},
        subagent_status={"worker": SubAgentStatus.IDLE},
    )
    monkeypatch.setattr(SubAgentManager, "_sessions", {umo: session})
    started, release = asyncio.Event(), asyncio.Event()

    async def execute(cls, *args, **kwargs):
        started.set()
        await release.wait()
        yield mcp.types.CallToolResult(content=[])

    monkeypatch.setattr(FunctionToolExecutor, "_execute_handoff", classmethod(execute))
    wakeup = AsyncMock()
    monkeypatch.setattr(
        FunctionToolExecutor, "_wake_main_agent_for_background_result", wakeup
    )
    results = FunctionToolExecutor._execute_handoff_background(
        HandoffTool(Agent(name="worker")), run_context
    )
    await anext(results)
    task = next(iter(registry._background_tasks[umo]))
    try:
        if started_first:
            await asyncio.wait_for(started.wait(), timeout=1)
        assert SubAgentManager.get_pending_subagent_tasks(umo, "worker") == ["1"]
        assert registry.request_agent_stop_all(umo) == 1
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=1)
        assert task.cancelled()
        assert not registry._background_tasks
        assert not SubAgentManager.get_pending_subagent_tasks(umo, "worker")
        assert session.subagent_status["worker"] == SubAgentStatus.FAILED
        result = session.subagent_background_results["worker"]["1"]
        assert result.error == "Subagent execution cancelled."
        assert result.completed_at > 0
        assert SubAgentManager.create_pending_subagent_task(umo, "worker") == "2"
        wakeup.assert_not_awaited()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await results.aclose()


@pytest.mark.asyncio
async def test_external_runner_cancel_closes_pending_tool_executor():
    runner = ToolLoopAgentRunner()
    runner._abort_signal = asyncio.Event()
    runner._manual_pause = None
    started, release, closed, side_effect = (asyncio.Event() for _ in range(4))

    async def execute():
        started.set()
        try:
            await release.wait()
            side_effect.set()
            yield "done"
        finally:
            closed.set()

    results = runner._iter_tool_executor_results(execute())
    task = asyncio.create_task(anext(results))
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        task.cancel()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=1)
        assert task.cancelled() and closed.is_set()
        assert not side_effect.is_set()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await results.aclose()
