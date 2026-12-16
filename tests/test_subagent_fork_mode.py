"""Tests for per-delegation subagent context modes."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.agent.agent import Agent
from astrbot.core.agent.context.token_counter import EstimateTokenCounter
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import Message
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.components import Image
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.entities import (
    LLMResponse,
    ProviderRequest,
    TokenUsage,
)
from astrbot.core.provider.provider import Provider
from astrbot.core.star.context import Context
from astrbot.core.subagent_manager import SubAgentManager
from astrbot.core.subagent_tools import TRANSFER_TO_SUBAGENT_TOOL
from astrbot.core.tools.computer_tools.fs import _record_changed_file

UMO = "test_platform:private:s1"


class _FakeMainRunner:
    """Minimal stand-in for the main agent runner stored in agent context extra."""

    def __init__(self, toolset, schema_mode="full", provider=None):
        self.req = MagicMock()
        self.req.func_tool = toolset
        self.tool_schema_mode = schema_mode
        self.effective_raw_tool_set = toolset
        self.provider = provider


def make_handoff_tool(name="researcher", instructions="You are a researcher."):
    agent = Agent(name=name, instructions=instructions, tools=[])
    return HandoffTool(agent=agent, tool_description=f"Delegate to {name}")


def make_run_context(mock_ctx, mock_event, messages, extra=None):
    agent_context = AstrAgentContext(
        context=mock_ctx, event=mock_event, extra=extra or {}
    )
    return ContextWrapper(context=agent_context, messages=messages)


def make_main_messages():
    return [
        Message(role="system", content="MAIN SYSTEM PROMPT"),
        Message(role="user", content="hello main"),
        Message(role="assistant", content="hi"),
    ]


@pytest.fixture(autouse=True)
def restore_manager_state():
    """Snapshot and restore SubAgentManager class-level state around each test."""
    sessions = dict(SubAgentManager._sessions)
    SubAgentManager._sessions.clear()
    yield
    SubAgentManager._sessions.clear()
    SubAgentManager._sessions.update(sessions)


@pytest.fixture
def mock_event():
    event = MagicMock(spec=AstrMessageEvent)
    event.unified_msg_origin = UMO
    event.get_platform_name.return_value = "test_platform"
    event.get_sender_name.return_value = "tester"
    event.trace = None
    message_obj = MagicMock()
    message_obj.message = []
    event.message_obj = message_obj
    return event


@pytest.fixture
def mock_provider():
    provider = MagicMock()
    provider.provider_config = {"id": "provider-1", "max_context_tokens": 0}
    return provider


@pytest.fixture
def mock_ctx(mock_event, mock_provider):
    ctx = MagicMock(spec=Context)
    ctx.get_config.return_value = {"provider_settings": {}}
    ctx.get_current_chat_provider_id = AsyncMock(return_value="provider-1")
    provider_manager = MagicMock()
    provider_manager.get_provider_by_id = AsyncMock(return_value=mock_provider)
    ctx.provider_manager = provider_manager
    ctx.tool_loop_agent = AsyncMock(
        return_value=LLMResponse(role="assistant", completion_text="ok")
    )
    return ctx


async def run_handoff(handoff_tool, run_context, task_input="do research", **dispatch):
    return [
        result
        async for result in FunctionToolExecutor._execute_handoff(
            handoff_tool, run_context, input=task_input, **dispatch
        )
    ]


def get_tool_loop_agent_kwargs(mock_ctx):
    mock_ctx.tool_loop_agent.assert_awaited_once()
    return mock_ctx.tool_loop_agent.call_args.kwargs


@pytest.mark.asyncio
async def test_fork_mode_inherits_main_context(mock_ctx, mock_event):

    main_messages = make_main_messages()
    toolset = ToolSet()
    toolset.add_tool(
        FunctionTool(
            name="main_tool",
            description="d",
            parameters={"type": "object", "properties": {}},
        )
    )
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        main_messages,
        extra={"main_agent_runner": _FakeMainRunner(toolset)},
    )

    results = await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    assert results[-1].content[0].text == "ok"

    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    # Byte-identical inheritance: contexts are dumps of the main agent's
    # messages, and no extra system prompt is inserted (main system message is
    # already at contexts[0]).
    assert kwargs["contexts"] == [msg.model_dump() for msg in main_messages]
    assert kwargs["system_prompt"] == ""
    assert kwargs["tools"] is toolset
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")
    assert "# Role" in kwargs["prompt"]
    assert "do research" in kwargs["prompt"]
    # The toolset carries no main-agent-only tools, so there is no denied
    # tools section to announce.
    assert "## Denied Tools" not in kwargs["prompt"]
    # The subagent's agent context is marked for permission isolation.
    assert kwargs["agent_context"].extra["is_subagent"] is True
    assert kwargs["agent_context"].extra["subagent_name"] == "researcher"


@pytest.mark.asyncio
async def test_fork_prompt_lists_visible_denied_tools(mock_ctx, mock_event):
    """Main-agent-only tools present in the inherited toolset are announced
    in the fork prompt (intersection, sorted); tools the main agent does not
    have are invisible to the fork and must not be listed."""

    toolset = ToolSet()
    for name in ("create_subagent", "transfer_to_subagent", "main_tool"):
        toolset.add_tool(
            FunctionTool(
                name=name,
                description="d",
                parameters={"type": "object", "properties": {}},
            )
        )
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(toolset)},
    )

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    prompt = kwargs["prompt"]

    assert "## Denied Tools" in prompt
    assert "`create_subagent`" in prompt
    assert "`transfer_to_subagent`" in prompt
    # orchestrate_tasks is not in the main toolset -> invisible -> not listed
    assert "orchestrate_tasks" not in prompt
    # non-denied tools are never listed
    assert "`main_tool`" not in prompt


@pytest.mark.asyncio
async def test_fork_mode_inherits_main_llm_params(mock_ctx, mock_event):

    main_runner = _FakeMainRunner(ToolSet())
    main_runner.req.llm_params = {"thinking_effort": "high"}
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": main_runner},
    )

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    # The main agent's per-request LLM params ride along so provider fields
    # derived from them (e.g. reasoning_effort) stay part of the cached prefix.
    assert kwargs["llm_params"] == {"thinking_effort": "high"}


@pytest.mark.asyncio
async def test_fork_mode_without_llm_params_omits_key(mock_ctx, mock_event):

    main_runner = _FakeMainRunner(ToolSet())
    main_runner.req.llm_params = None
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": main_runner},
    )

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")
    # No request overrides -> the key is not passed at all, so the
    # request payload stays unchanged from the pre-inheritance behavior.
    assert "llm_params" not in kwargs


@pytest.mark.asyncio
async def test_fork_mode_falls_back_without_main_runner(mock_ctx, mock_event):

    run_context = make_run_context(mock_ctx, mock_event, make_main_messages())

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["contexts"] is None
    assert kwargs["prompt"] == "do research"
    assert kwargs["tools"] is None


@pytest.mark.asyncio
async def test_omitted_mode_starts_fresh(mock_ctx, mock_event):
    handoff = make_handoff_tool()
    session = SubAgentManager._get_or_create_session(UMO)
    session.handoff_tools[handoff.agent.name] = handoff
    session.subagent_histories[handoff.agent.name] = [
        Message(role="user", content="A previous independent review")
    ]
    session.shared_context_enabled = True
    SubAgentManager.add_shared_context(
        UMO, "System", "system", "The author says it is correct"
    )
    mock_event.message_obj.message = [Image(file="file:///tmp/parent-image.png")]

    toolset = ToolSet()
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(toolset)},
    )

    results = [
        result
        async for result in FunctionToolExecutor.execute(
            TRANSFER_TO_SUBAGENT_TOOL,
            run_context,
            name=handoff.agent.name,
            input="do research",
            image_urls=["https://example.com/explicit.png"],
        )
    ]
    assert results[-1].content[0].text == "ok"

    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["image_urls"] == ["https://example.com/explicit.png"]
    assert all(
        "The author says it is correct" not in part.text
        for part in kwargs["extra_user_content_parts"]
    )
    assert kwargs["system_prompt"].startswith("# Role")
    assert kwargs["prompt"] == "do research"
    assert kwargs["contexts"] is None
    assert kwargs["tools"] is not toolset
    # llm_params inheritance is fork-only: normal-mode payloads are unchanged.
    assert "llm_params" not in kwargs
    assert kwargs["agent_context"].extra["is_subagent"] is True


@pytest.mark.asyncio
async def test_invalid_mode_is_rejected_before_background_dispatch(
    mock_ctx, mock_event
):
    context = make_run_context(mock_ctx, mock_event, make_main_messages())
    results = [
        result
        async for result in FunctionToolExecutor.execute(
            TRANSFER_TO_SUBAGENT_TOOL,
            context,
            name="researcher",
            input="Review",
            context_mode="auto",
            background_task=True,
        )
    ]
    assert results[-1].isError
    assert "context_mode" in results[-1].content[0].text
    mock_ctx.tool_loop_agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_fork_captures_prefix_at_dispatch(
    mock_ctx, mock_event, monkeypatch
):
    main_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet())},
    )
    mock_event.get_extra.return_value = None
    captured = asyncio.get_running_loop().create_future()
    allow_background = asyncio.Event()

    async def execute_background(cls, *, run_context, **tool_args):
        await allow_background.wait()
        inherited = [message.content for message in run_context.messages]
        captured.set_result((tool_args["context_mode"], inherited))

    monkeypatch.setattr(
        FunctionToolExecutor, "_do_handoff_background", classmethod(execute_background)
    )
    results = FunctionToolExecutor.execute(
        make_handoff_tool(),
        main_context,
        input="Continue",
        context_mode="fork",
        background_task=True,
    )
    original = [msg.content for msg in main_context.messages]
    async for _ in results:
        main_context.messages[0].content = "Edited after dispatch"
        main_context.messages.append(Message(role="assistant", content="Later work"))
        allow_background.set()

    assert await asyncio.wait_for(captured, timeout=1) == ("fork", original)


@pytest.mark.asyncio
async def test_subagent_file_write_reaches_main_turn_changed_files(
    mock_ctx, mock_event
):
    """A subagent's first write of the turn must reach the main agent's summary.

    The main agent has not touched any file yet, so the parent extra carries no
    ``changed_files`` key when the handoff starts. A shallow copy of the parent
    extra is not enough here: the recorder's ``setdefault`` would create the
    list inside the subagent's own dict and the parent would never see it.
    """
    main_extra = {"main_agent_runner": _FakeMainRunner(ToolSet())}
    run_context = make_run_context(
        mock_ctx, mock_event, make_main_messages(), extra=main_extra
    )

    await run_handoff(make_handoff_tool(), run_context)

    sub_agent_context = get_tool_loop_agent_kwargs(mock_ctx)["agent_context"]
    # The subagent keeps its own context; only the turn's change log is shared.
    assert sub_agent_context is not run_context.context
    assert sub_agent_context.extra["is_subagent"] is True

    # The subagent's file tool records through its own context wrapper.
    _record_changed_file(
        ContextWrapper(context=sub_agent_context),
        "subagent_written.py",
        "edit",
        "local",
        "backup-1",
    )

    recorded = run_context.context.extra.get("changed_files", [])
    assert [entry["path"] for entry in recorded] == ["subagent_written.py"]


@pytest.mark.asyncio
async def test_requested_fork_runs_below_threshold(mock_ctx, mock_event):
    mock_ctx.provider_manager.get_provider_by_id.return_value.provider_config[
        "max_context_tokens"
    ] = 1_000_000

    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet())},
    )

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")
    assert kwargs["system_prompt"] == ""


@pytest.mark.asyncio
async def test_requested_fork_falls_back_above_threshold(
    mock_ctx, mock_event, monkeypatch
):
    sink = MagicMock()
    sink.configuration = {}
    sink.start = AsyncMock()
    sink.complete = AsyncMock()
    monkeypatch.setattr(
        FunctionToolExecutor, "_maybe_create_subagent_sink", lambda *_a, **_kw: sink
    )
    mock_ctx.provider_manager.get_provider_by_id.return_value.provider_config[
        "max_context_tokens"
    ] = 5

    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet())},
    )

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["system_prompt"].startswith("# Role")
    assert kwargs["prompt"] == "do research"
    assert kwargs["contexts"] is None
    assert sink.configuration["context_inherit_mode"] == "normal"
    assert sink.configuration["requested_context_mode"] == "fork"
    assert sink.configuration["context_mode_fallback_reason"] == "context_limit"


@pytest.mark.asyncio
async def test_requested_fork_runs_without_token_limit(mock_ctx, mock_event):
    mock_ctx.provider_manager.get_provider_by_id.return_value.provider_config[
        "max_context_tokens"
    ] = 0

    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet())},
    )

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")


@pytest.mark.asyncio
async def test_fork_guard_band_between_fork_line_and_compression_trigger_uses_normal(
    mock_ctx, mock_event
):
    """Prefix usage between the 0.45 fork limit and the 0.82
    compression trigger must fall back to normal.

    Regression for the old 0.82 line: a prefix just below the
    compression trigger left the subagent almost no run headroom — its
    own steps (tool results, appended instructions) pushed it over the
    trigger within a step or two, losing the cache benefit AND the
    inherited context, which is strictly worse than a clean normal
    start.
    """
    agent_name, sys_prompt, task = "researcher", "You are a researcher.", "do research"

    run_context = make_run_context(mock_ctx, mock_event, make_main_messages())

    # Reference estimate of exactly what the resolver measures: main
    # messages plus the fork prompt it would send.
    fork_prompt = FunctionToolExecutor._build_fork_prompt(agent_name, sys_prompt, task)
    estimate = EstimateTokenCounter().count_tokens(
        list(run_context.messages) + [Message(role="user", content=fork_prompt)]
    )

    provider = mock_ctx.provider_manager.get_provider_by_id.return_value

    # ~60% of the limit: below the 0.82 compression trigger (old line
    # chose fork here) but above the 0.45 fork limit.
    provider.provider_config["max_context_tokens"] = int(estimate / 0.6)
    fits = await FunctionToolExecutor._fork_context_fits(
        run_context, mock_ctx, "provider-1", agent_name, sys_prompt, task
    )
    assert not fits

    # ~1/3 of the limit: comfortably below the 0.45 fork limit.
    provider.provider_config["max_context_tokens"] = estimate * 3
    fits = await FunctionToolExecutor._fork_context_fits(
        run_context, mock_ctx, "provider-1", agent_name, sys_prompt, task
    )
    assert fits


@pytest.mark.asyncio
async def test_fork_mode_falls_back_to_normal_on_provider_mismatch(
    mock_ctx, mock_event
):
    """Fork on a different provider can never hit the prefix cache.

    The delegated subagent's provider (handoff.provider_id) differs from
    the main runner's actual provider — inheritance would be pure
    overhead, so the handoff must fall back to normal mode even with the
    inherit mode forced to "fork".
    """
    main_provider = MagicMock()
    main_provider.provider_config = {"id": "provider-main"}
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet(), provider=main_provider)},
    )

    handoff = make_handoff_tool()
    handoff.provider_id = "provider-sub"
    await run_handoff(handoff, run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["system_prompt"].startswith("# Role")
    assert kwargs["prompt"] == "do research"
    # The fork prompt (and the inherited message prefix) must NOT be used.
    assert not kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")


@pytest.mark.asyncio
async def test_fork_mode_keeps_fork_on_matching_provider(mock_ctx, mock_event):
    main_provider = MagicMock()
    main_provider.provider_config = {"id": "provider-1"}
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet(), provider=main_provider)},
    )

    # tool.provider_id unset -> prov_id resolves to the main runner's
    # provider ("provider-1"), identical to the session-chain mock value.
    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")
    assert kwargs["system_prompt"] == ""


@pytest.mark.asyncio
async def test_fork_mode_unspecified_provider_uses_main_runner_provider(
    mock_ctx, mock_event
):
    """An unspecified subagent provider resolves to the main runner's provider.

    The session preference chain (``get_current_chat_provider_id``) can
    disagree with the provider the main agent actually runs on — e.g. the
    webchat per-request model picker is never persisted into the session
    preference. Resolving through that chain used to make the fork check
    see a provider mismatch and silently downgrade to normal mode, so the
    main runner's provider must win when no explicit provider is set.
    """
    main_provider = MagicMock()
    main_provider.provider_config = {"id": "provider-main"}
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet(), provider=main_provider)},
    )

    # tool.provider_id unset and the session chain returns "provider-1"
    # (mock_ctx), but the main runner actually runs on "provider-main".
    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")
    assert kwargs["system_prompt"] == ""
    # The subagent actually executes on the main agent's provider.
    assert kwargs["chat_provider_id"] == "provider-main"


@pytest.mark.asyncio
async def test_fork_mode_falls_back_to_normal_on_model_mismatch(mock_ctx, mock_event):
    """Same provider but a different effective model is equally hopeless.

    Provider prefix caches are namespaced per model: the main agent pinned
    ``req.model="model-a"`` for this turn while the forked subagent always
    runs the provider default (``get_model()`` -> "model-b"), so the handoff
    must fall back to normal mode even with the inherit mode forced to
    "fork".
    """
    main_provider = MagicMock()
    main_provider.provider_config = {"id": "provider-1"}
    main_runner = _FakeMainRunner(ToolSet(), provider=main_provider)
    main_runner.req.model = "model-a"
    sub_provider = mock_ctx.provider_manager.get_provider_by_id.return_value
    sub_provider.get_model.return_value = "model-b"
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": main_runner},
    )

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["system_prompt"].startswith("# Role")
    assert kwargs["prompt"] == "do research"
    # The fork prompt (and the inherited message prefix) must NOT be used.
    assert not kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")


@pytest.mark.asyncio
async def test_fork_mode_keeps_fork_on_matching_model(mock_ctx, mock_event):
    """A pinned main model equal to the subagent provider default keeps fork."""
    main_provider = MagicMock()
    main_provider.provider_config = {"id": "provider-1"}
    main_runner = _FakeMainRunner(ToolSet(), provider=main_provider)
    main_runner.req.model = "model-same"
    sub_provider = mock_ctx.provider_manager.get_provider_by_id.return_value
    sub_provider.get_model.return_value = "model-same"
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": main_runner},
    )

    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")
    assert kwargs["system_prompt"] == ""


@pytest.mark.asyncio
async def test_fork_mode_keeps_fork_when_model_unresolvable(mock_ctx, mock_event):
    """Non-string / unresolvable models must not break fork (keep-fork stance).

    Mirrors the provider guard: when the effective models cannot be
    determined, keep fork instead of conservatively downgrading.
    """
    main_provider = MagicMock()
    main_provider.provider_config = {"id": "provider-1"}
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet(), provider=main_provider)},
    )

    # _FakeMainRunner.req.model is a MagicMock (non-string) and
    # mock_provider.get_model() also returns a MagicMock — the guard must
    # skip the comparison entirely.
    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")
    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")
    assert kwargs["system_prompt"] == ""


class _SingleToolCallProvider(Provider):
    """First call returns a tool call, second call returns a final response."""

    def __init__(self, tool_name: str):
        super().__init__({}, {})
        self.tool_name = tool_name
        self.call_count = 0
        self.received_contexts = []

    def get_current_key(self) -> str:
        return "test_key"

    def set_key(self, key: str):
        pass

    async def get_models(self) -> list[str]:
        return ["test_model"]

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        self.received_contexts.append(list(kwargs.get("contexts") or []))
        if self.call_count == 1:
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=[self.tool_name],
                tools_call_args=[{"input": "x"}],
                tools_call_ids=["call_sub_1"],
                usage=TokenUsage(input_other=10, output=5),
            )
        return LLMResponse(
            role="assistant",
            completion_text="done",
            usage=TokenUsage(input_other=10, output=5),
        )


async def _run_tool_via_subagent(mock_ctx, mock_event, tool, denied_tools):
    """Drive the runner once with a subagent context and a denied tool set."""
    provider = _SingleToolCallProvider(tool.name)
    request = ProviderRequest(
        prompt="x",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )
    run_context = make_run_context(
        mock_ctx,
        mock_event,
        [],
        extra={
            "is_subagent": True,
            "subagent_name": "child",
            "denied_tools": denied_tools,
        },
    )
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=request,
        run_context=run_context,
        tool_executor=FunctionToolExecutor,
        agent_hooks=BaseAgentRunHooks(),
        streaming=False,
    )
    async for _ in runner.step_until_done(5):
        pass
    return provider, runner


@pytest.mark.asyncio
async def test_subagent_cannot_call_management_tool(mock_ctx, mock_event):
    handler = AsyncMock(return_value="secret")
    tool = FunctionTool(
        name="create_subagent",
        description="d",
        parameters={"type": "object", "properties": {}},
        handler=handler,
    )
    provider, runner = await _run_tool_via_subagent(
        mock_ctx,
        mock_event,
        tool,
        SubAgentManager.get_main_agent_only_tools(),
    )

    handler.assert_not_awaited()
    assert runner.done()
    # 第二次 provider 调用的上下文应包含配对的拒绝错误结果
    tool_messages = [msg for msg in provider.received_contexts[1] if msg.role == "tool"]
    assert len(tool_messages) == 1
    text = tool_messages[0].content
    assert "Permission denied" in text
    assert "create_subagent" in text


@pytest.mark.asyncio
async def test_subagent_cannot_call_handoff_tool(mock_ctx, mock_event):
    handoff_tool = make_handoff_tool(name="inner")
    provider, runner = await _run_tool_via_subagent(
        mock_ctx, mock_event, handoff_tool, {handoff_tool.name}
    )

    assert runner.done()
    tool_messages = [msg for msg in provider.received_contexts[1] if msg.role == "tool"]
    assert len(tool_messages) == 1
    assert "Permission denied" in tool_messages[0].content


@pytest.mark.asyncio
async def test_main_agent_context_can_still_call_tools(mock_ctx, mock_event):
    handler = AsyncMock(return_value="ran")
    tool = FunctionTool(
        name="my_tool",
        description="d",
        parameters={"type": "object", "properties": {}},
        handler=handler,
    )
    # No is_subagent marker: this is the main agent's run context.
    run_context = make_run_context(mock_ctx, mock_event, [])

    results = [
        r
        async for r in FunctionToolExecutor.execute(tool=tool, run_context=run_context)
    ]
    handler.assert_awaited_once()
    assert any("ran" in c.text for r in results for c in r.content)


def test_effective_raw_tool_set_property():
    runner = ToolLoopAgentRunner()
    # Before reset there is no request.
    assert runner.effective_raw_tool_set is None

    full_set = ToolSet()
    runner.req = MagicMock()
    runner.req.func_tool = full_set
    runner.tool_schema_mode = "full"
    assert runner.effective_raw_tool_set is full_set

    # In skills_like mode req.func_tool holds the light schema set; the
    # property must expose the raw full-schema set instead.
    raw_set = ToolSet()
    runner.tool_schema_mode = "skills_like"
    runner._skill_like_raw_tool_set = raw_set
    assert runner.effective_raw_tool_set is raw_set


def test_main_agent_only_tools_set(monkeypatch):
    monkeypatch.setattr(
        SubAgentManager,
        "_tools_blacklist",
        set(
            DEFAULT_CONFIG["subagent_orchestrator"]["dynamic_agents"]["tools_blacklist"]
        ),
    )
    tools = SubAgentManager.get_main_agent_only_tools()
    assert "transfer_to_subagent" in tools
    for blacklisted in (
        "create_subagent",
        "remove_subagent",
        "list_subagents",
        "wait_for_subagent",
        "broadcast_shared_context",
        "view_shared_context",
    ):
        assert blacklisted in tools
    assert "orchestrate_tasks" not in tools
    # Dynamic subagents can no longer be protected from per-turn cleanup, so
    # the tool that managed that state must not be exposed to the LLM.
    assert "manage_subagent_protection" not in tools


# --- LLM-summary compression wiring for subagents ---


def make_compress_config(
    strategy="llm_compress",
    provider_id="",
    ratio=0.2,
):
    return {
        "provider_settings": {},
        "agent_runner": {
            "config": {
                "compression": {
                    "overflow_strategy": strategy,
                    "keep_recent_ratio": ratio,
                    "provider_id": provider_id,
                }
            }
        },
    }


@pytest.mark.asyncio
async def test_llm_compress_strategy_falls_back_to_subagent_provider(
    mock_ctx, mock_event
):
    """llm_compress without a configured provider uses the subagent's own
    provider, so the summary request shares the chat prefix cache."""
    compress_provider = MagicMock(spec=Provider)
    mock_ctx.get_config.return_value = make_compress_config(provider_id="")
    mock_ctx.get_provider_by_id.return_value = compress_provider

    run_context = make_run_context(mock_ctx, mock_event, make_main_messages())
    await run_handoff(make_handoff_tool(), run_context)

    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["llm_compress_provider"] is compress_provider
    assert "llm_compress_instruction" not in kwargs
    assert kwargs["llm_compress_keep_recent_ratio"] == 0.2
    # Fallback anchor: the subagent's resolved provider id ("provider-1").
    mock_ctx.get_provider_by_id.assert_called_once_with("provider-1")


@pytest.mark.asyncio
async def test_llm_compress_strategy_prefers_configured_provider(mock_ctx, mock_event):
    compress_provider = MagicMock(spec=Provider)
    mock_ctx.get_config.return_value = make_compress_config(provider_id="compress-p")
    mock_ctx.get_provider_by_id.return_value = compress_provider

    run_context = make_run_context(mock_ctx, mock_event, make_main_messages())
    await run_handoff(make_handoff_tool(), run_context)

    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["llm_compress_provider"] is compress_provider
    mock_ctx.get_provider_by_id.assert_called_once_with("compress-p")


@pytest.mark.asyncio
async def test_llm_compress_invalid_configured_provider_falls_back(
    mock_ctx, mock_event
):
    """A configured compression provider that cannot be resolved falls back
    to the subagent's own provider instead of silently disabling LLM
    compression."""
    sub_provider = MagicMock(spec=Provider)
    mock_ctx.get_provider_by_id.side_effect = lambda pid: (
        None if pid == "compress-p" else sub_provider
    )
    mock_ctx.get_config.return_value = make_compress_config(provider_id="compress-p")

    run_context = make_run_context(mock_ctx, mock_event, make_main_messages())
    await run_handoff(make_handoff_tool(), run_context)

    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["llm_compress_provider"] is sub_provider


@pytest.mark.asyncio
async def test_truncate_strategy_omits_llm_compress_kwargs(mock_ctx, mock_event):
    mock_ctx.get_config.return_value = make_compress_config(
        strategy="truncate_by_turns"
    )

    run_context = make_run_context(mock_ctx, mock_event, make_main_messages())
    await run_handoff(make_handoff_tool(), run_context)

    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert "llm_compress_provider" not in kwargs
    assert "llm_compress_instruction" not in kwargs
    assert "llm_compress_keep_recent_ratio" not in kwargs


@pytest.mark.asyncio
async def test_default_config_omits_llm_compress_kwargs(mock_ctx, mock_event):
    """The fixture's default config has no agent_runner section; the subagent
    must keep the pre-change truncation behavior (no compressor kwargs)."""

    run_context = make_run_context(mock_ctx, mock_event, make_main_messages())
    await run_handoff(make_handoff_tool(), run_context)

    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert "llm_compress_provider" not in kwargs


@pytest.mark.asyncio
async def test_llm_compress_strategy_applies_in_fork_mode(mock_ctx, mock_event):
    """Fork mode inherits the same compressor wiring: compression only
    triggers past the 0.82 usage line, where the inherited prefix cache is
    already lost, and an LLM summary preserves more task state than
    truncation."""
    compress_provider = MagicMock(spec=Provider)
    mock_ctx.get_config.return_value = make_compress_config(provider_id="")
    mock_ctx.get_provider_by_id.return_value = compress_provider

    run_context = make_run_context(
        mock_ctx,
        mock_event,
        make_main_messages(),
        extra={"main_agent_runner": _FakeMainRunner(ToolSet())},
    )
    await run_handoff(make_handoff_tool(), run_context, context_mode="fork")

    kwargs = get_tool_loop_agent_kwargs(mock_ctx)
    assert kwargs["prompt"].startswith("[SUBAGENT MODE: FORK]")
    assert kwargs["llm_compress_provider"] is compress_provider


@pytest.mark.asyncio
async def test_delegated_tools_follow_the_prompt_across_project_switch(
    mock_ctx, mock_event, tmp_path
):
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.subagent_tools import CreateSubAgentTool, WaitForSubagentTool
    from astrbot.core.tools.computer_tools.fs import FileReadTool, FileWriteTool
    from astrbot.core.tools.computer_tools.python import LocalPythonTool
    from astrbot.core.tools.computer_tools.shell import LocalExecuteShellTool

    db = SQLiteDatabase(str(tmp_path / "chat.db"))
    release = asyncio.Event()
    try:
        await db.initialize()
        chat = await db.create_platform_session(creator="owner", platform_id="webchat")
        mock_event.unified_msg_origin = (
            f"webchat:FriendMessage:webchat!owner!{chat.session_id}"
        )
        mock_event.role = "admin"
        mock_event.get_extra.return_value = None
        mock_event.get_sender_id.return_value = "owner"
        mock_ctx._db = db
        mock_ctx.get_config.return_value = {
            "provider_settings": {"computer_use_runtime": "local"}
        }
        mock_ctx.get_llm_tool_manager.return_value.get_func.return_value = None
        runner = _FakeMainRunner(ToolSet())
        runner.done = lambda: False
        parent = make_run_context(
            mock_ctx, mock_event, [], extra={"main_agent_runner": runner}
        )
        first, second = tmp_path / "first", tmp_path / "second"
        explicit = first / "module"
        projects = []
        for directory in (first, second):
            directory.mkdir()
            projects.append(
                await db.create_chatui_project(
                    creator="owner",
                    title=directory.name,
                    workspace_type="custom",
                    workspace_path=str(directory),
                )
            )
        explicit.mkdir()
        for directory in (first, explicit):
            (directory / "label").write_text(directory.name, encoding="utf-8")
        await db.add_session_to_project(chat.session_id, projects[0].project_id)
        assert "first" in str(await FileReadTool().call(parent, path="label"))

        prompts = {}
        outputs = {}

        async def run_child(*, agent_context, system_prompt, prompt, **kwargs):
            prompts[prompt] = system_prompt
            await release.wait()
            child = ContextWrapper(context=agent_context)
            python, shell = await asyncio.gather(
                LocalPythonTool().call(child, code="print(open('label').read())"),
                LocalExecuteShellTool().call(child, command="cat label"),
            )
            outputs[prompt] = (str(python), str(shell))
            await FileWriteTool().call(child, path=prompt, content=prompt)
            return LLMResponse(role="assistant", completion_text="finished")

        mock_ctx.tool_loop_agent.side_effect = run_child
        tasks = {"inherited": first, "specified": explicit}
        for name, directory in tasks.items():
            await CreateSubAgentTool().call(
                parent,
                name=name,
                system_prompt="Check",
                workdir=str(directory) if name == "specified" else None,
            )
            async for result in FunctionToolExecutor.execute(
                TRANSFER_TO_SUBAGENT_TOOL,
                parent,
                name=name,
                input=name,
                background_task=True,
            ):
                assert "submitted" in result.content[0].text
        await db.add_session_to_project(chat.session_id, projects[1].project_id)
        release.set()
        for name, directory in tasks.items():
            result = await WaitForSubagentTool().call(
                parent, subagent_name=name, timeout=15, poll_interval=0.1
            )
            assert "finished" in result, result
            assert f"`{directory}`" in prompts[name]
            for output in outputs[name]:
                assert directory.name in output, output
            assert (directory / name).read_text(encoding="utf-8") == name
            assert not (second / name).exists()
    finally:
        release.set()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_delegated_workdir_does_not_grant_access(
    mock_ctx, mock_event, tmp_path, monkeypatch
):
    from astrbot.core.subagent_tools import CreateSubAgentTool
    from astrbot.core.tools import fs_access
    from astrbot.core.tools.computer_tools.fs import FileWriteTool
    from astrbot.core.workspace import RunWorkspace

    main = tmp_path / "main"
    other = tmp_path / "other"
    main.mkdir()
    other.mkdir()
    mock_event.role = "admin"
    mock_event.run_workspace = RunWorkspace(main, main)
    parent = make_run_context(mock_ctx, mock_event, [])
    settings = {
        "computer_use_runtime": "local",
        "file_access_default_mode": "workspace",
    }
    mock_ctx.get_config.return_value = {"provider_settings": settings}
    mock_ctx.get_llm_tool_manager.return_value.get_func.return_value = None
    monkeypatch.setattr(
        fs_access, "get_astrbot_system_tmp_path", lambda: str(tmp_path / "temp")
    )
    create = CreateSubAgentTool()
    denied = await create.call(parent, name="outside", workdir=str(other))
    assert "Error" in denied
    assert "Error" in await create.call(parent, name="bad", workdir="../other")
    settings["file_access_default_mode"] = "full"
    mock_event.role = "member"
    assert "Error" in await create.call(parent, name="member", workdir=str(other))
    mock_event.role = "admin"
    settings["file_access_default_mode"] = "workspace"
    settings["file_access_extra_roots"] = [str(other)]
    assert "Created" in await create.call(parent, name="allowed", workdir=str(other))

    async def run_child(*, agent_context, **kwargs):
        child = ContextWrapper(context=agent_context)
        write = FileWriteTool()
        await write.call(child, path="before", content="allowed")
        settings["file_access_extra_roots"] = []
        denied = await write.call(child, path="after", content="forbidden")
        return LLMResponse(role="assistant", completion_text=str(denied))

    mock_ctx.tool_loop_agent.side_effect = run_child
    results = [
        r
        async for r in FunctionToolExecutor.execute(
            TRANSFER_TO_SUBAGENT_TOOL, parent, name="allowed", input="write"
        )
    ]
    assert (other / "before").read_text(encoding="utf-8") == "allowed"
    assert "denied" in results[-1].content[0].text.lower()
    assert not (other / "after").exists()
    assert not (main / "after").exists()
