import asyncio
import copy
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

# 将项目根目录添加到 sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from astrbot.core.agent.agent import Agent
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.message import ImageURLPart, Message, TextPart, ThinkPart
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.astr_agent_run_util import run_agent
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.exceptions import EmptyModelOutputError, ToolProtocolIntegrityError
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.entities import LLMResponse, ProviderRequest, TokenUsage
from astrbot.core.provider.provider import Provider
from astrbot.core.star.context import Context


class MockProvider(Provider):
    """模拟Provider用于测试"""

    def __init__(self):
        super().__init__({}, {})
        self.call_count = 0
        self.should_call_tools = True
        self.max_calls_before_normal_response = 10

    def get_current_key(self) -> str:
        return "test_key"

    def set_key(self, key: str):
        pass

    async def get_models(self) -> list[str]:
        return ["test_model"]

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1

        # 检查工具是否被禁用
        func_tool = kwargs.get("func_tool")

        # 如果工具被禁用或超过最大调用次数，返回正常响应
        if func_tool is None or self.call_count > self.max_calls_before_normal_response:
            return LLMResponse(
                role="assistant",
                completion_text="这是我的最终回答",
                usage=TokenUsage(input_other=10, output=5),
            )

        # 模拟工具调用响应
        if self.should_call_tools:
            return LLMResponse(
                role="assistant",
                completion_text="我需要使用工具来帮助您",
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "test"}],
                tools_call_ids=["call_123"],
                usage=TokenUsage(input_other=10, output=5),
            )

        # 默认返回正常响应
        return LLMResponse(
            role="assistant",
            completion_text="这是我的最终回答",
            usage=TokenUsage(input_other=10, output=5),
        )

    async def text_chat_stream(self, **kwargs):
        response = await self.text_chat(**kwargs)
        response.is_chunk = True
        yield response
        response.is_chunk = False
        yield response


class MockToolExecutor:
    """模拟工具执行器"""

    @classmethod
    def execute(cls, tool, run_context, **tool_args):
        async def generator():
            # 模拟工具返回结果，使用正确的类型
            from mcp.types import CallToolResult, TextContent

            result = CallToolResult(
                content=[TextContent(type="text", text="工具执行结果")]
            )
            yield result

        return generator()


class LargeTextToolExecutor:
    """模拟返回超长文本的工具执行器"""

    def __init__(self, text: str):
        self.text = text

    @classmethod
    def from_text(cls, text: str) -> "LargeTextToolExecutor":
        return cls(text)

    def execute(self, tool, run_context, **tool_args):
        async def generator():
            from mcp.types import CallToolResult, TextContent

            result = CallToolResult(content=[TextContent(type="text", text=self.text)])
            yield result

        return generator()


class MockMixedContentToolExecutor:
    """模拟返回图片 + 文本的工具执行器"""

    @classmethod
    def execute(cls, tool, run_context, **tool_args):
        async def generator():
            from mcp.types import CallToolResult, ImageContent, TextContent

            result = CallToolResult(
                content=[
                    ImageContent(
                        type="image",
                        data="dGVzdA==",
                        mimeType="image/png",
                    ),
                    TextContent(type="text", text="直播间标题：新游首发：零~红蝶~"),
                ]
            )
            yield result

        return generator()


class VaryingUsageProvider(MockProvider):
    """Return distinct token usage values for each tool-loop request."""

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        usage = TokenUsage(
            input_other=self.call_count * 100,
            input_cached=self.call_count * 10,
            output=self.call_count,
        )
        if self.call_count == 1:
            return LLMResponse(
                role="assistant",
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "test"}],
                tools_call_ids=["call_varying_usage"],
                usage=usage,
            )
        return LLMResponse(
            role="assistant",
            completion_text="final",
            usage=usage,
        )


class MissingFinalUsageProvider(VaryingUsageProvider):
    """Omit usage from the final response after reporting an earlier request."""

    async def text_chat(self, **kwargs) -> LLMResponse:
        response = await super().text_chat(**kwargs)
        if self.call_count == 2:
            response.usage = None
        return response


class MockFailingProvider(MockProvider):
    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        raise RuntimeError("primary provider failed")


class MockErrProvider(MockProvider):
    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        return LLMResponse(
            role="err",
            completion_text="primary provider returned error",
        )


class CapturingProvider(MockProvider):
    def __init__(self, modalities: list[str]):
        super().__init__()
        self.provider_config["modalities"] = modalities
        self.received_contexts = []
        self.received_func_tools = []
        self.should_call_tools = False

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        self.received_contexts.append(kwargs.get("contexts"))
        self.received_func_tools.append(kwargs.get("func_tool"))
        return LLMResponse(
            role="assistant",
            completion_text="final",
            usage=TokenUsage(input_other=10, output=5),
        )


class MockEmptyOutputThenSuccessProvider(MockProvider):
    def __init__(self, failures_before_success: int = 1):
        super().__init__()
        self.failures_before_success = failures_before_success

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        if self.call_count <= self.failures_before_success:
            raise EmptyModelOutputError("model returned no usable output")
        return LLMResponse(
            role="assistant",
            completion_text="这是重试后的最终回答",
            usage=TokenUsage(input_other=10, output=5),
        )


class MockAbortableStreamProvider(MockProvider):
    async def text_chat_stream(self, **kwargs):
        abort_signal = kwargs.get("abort_signal")
        yield LLMResponse(
            role="assistant",
            completion_text="partial ",
            is_chunk=True,
        )
        if abort_signal and abort_signal.is_set():
            yield LLMResponse(
                role="assistant",
                completion_text="partial ",
                is_chunk=False,
            )
            return
        yield LLMResponse(
            role="assistant",
            completion_text="partial final",
            is_chunk=False,
        )


class MockBlockingProvider(MockProvider):
    """Provider that records cancellation while waiting for its first response."""

    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise

    async def text_chat_stream(self, **kwargs):
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        if False:
            yield LLMResponse(role="assistant")


class MockToolCallProvider(MockProvider):
    def __init__(self, tool_name: str, tool_args: dict[str, str] | None = None):
        super().__init__()
        self.tool_name = tool_name
        self.tool_args = tool_args or {}
        self.abort_signal = None

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        self.abort_signal = kwargs.get("abort_signal")
        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=[self.tool_name],
            tools_call_args=[self.tool_args],
            tools_call_ids=[f"call_{self.tool_name}"],
            usage=TokenUsage(input_other=10, output=5),
        )


class SingleToolThenFinalProvider(MockProvider):
    def __init__(self, tool_name: str, tool_args: dict[str, str] | None = None):
        super().__init__()
        self.tool_name = tool_name
        self.tool_args = tool_args or {}

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        func_tool = kwargs.get("func_tool")
        if func_tool is None or self.call_count > 1:
            return LLMResponse(
                role="assistant",
                completion_text="最终回复",
                usage=TokenUsage(input_other=10, output=5),
            )

        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=[self.tool_name],
            tools_call_args=[self.tool_args],
            tools_call_ids=["call_large_result"],
            usage=TokenUsage(input_other=10, output=5),
        )


class CapturingToolLoopProvider(MockProvider):
    def __init__(self, tool_name: str):
        super().__init__()
        self.tool_name = tool_name
        self.received_contexts = []

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        self.received_contexts.append(list(kwargs.get("contexts") or []))
        func_tool = kwargs.get("func_tool")
        if func_tool is None or self.call_count > 1:
            return LLMResponse(
                role="assistant",
                completion_text="最终回复",
                usage=TokenUsage(input_other=10, output=5),
            )

        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=[self.tool_name],
            tools_call_args=[{"query": "test"}],
            tools_call_ids=["call_context_refresh"],
            usage=TokenUsage(input_other=10, output=5),
        )


class SequentialToolProvider(MockProvider):
    def __init__(
        self,
        tool_sequence: list[str],
        tool_args_sequence: list[dict[str, Any]] | None = None,
    ):
        super().__init__()
        self.tool_sequence = tool_sequence
        self.tool_args_sequence = tool_args_sequence

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        func_tool = kwargs.get("func_tool")
        if func_tool is None or self.call_count > len(self.tool_sequence):
            return LLMResponse(
                role="assistant",
                completion_text="这是我的最终回答",
                usage=TokenUsage(input_other=10, output=5),
            )

        tool_name = self.tool_sequence[self.call_count - 1]
        tool_args = (
            self.tool_args_sequence[self.call_count - 1]
            if self.tool_args_sequence is not None
            else {"query": f"step-{self.call_count}"}
        )
        return LLMResponse(
            role="assistant",
            completion_text="",
            tools_call_name=[tool_name],
            tools_call_args=[tool_args],
            tools_call_ids=[f"call_{self.call_count}"],
            usage=TokenUsage(input_other=10, output=5),
        )


class MockHandoffProvider(MockToolCallProvider):
    def __init__(self, handoff_tool_name: str):
        super().__init__(handoff_tool_name, {"input": "delegate this task"})


class MockHooks(BaseAgentRunHooks):
    """模拟钩子函数"""

    def __init__(self):
        self.agent_begin_called = False
        self.agent_done_called = False
        self.tool_start_called = False
        self.tool_end_called = False

    async def on_agent_begin(self, run_context):
        self.agent_begin_called = True

    async def on_tool_start(self, run_context, tool, tool_args):
        self.tool_start_called = True

    async def on_tool_end(self, run_context, tool, tool_args, tool_result):
        self.tool_end_called = True

    async def on_agent_done(self, run_context, llm_response):
        self.agent_done_called = True


class ClearingAgentBeginHooks(MockHooks):
    async def on_agent_begin(self, run_context):
        self.agent_begin_called = True
        run_context.messages.clear()


class MockEvent:
    def __init__(self, umo: str, sender_id: str):
        self.unified_msg_origin = umo
        self._sender_id = sender_id

    def get_sender_id(self):
        return self._sender_id

    def get_platform_name(self):
        # Non-webchat: keeps the subagent progress sink disabled in tests.
        return "test"


class HandoffMockEvent(AstrMessageEvent):
    """AstrMessageEvent-compatible event for subagent handoff tests.

    `_execute_handoff` builds a pydantic-validated `AstrAgentContext`, so the
    event must be a real AstrMessageEvent instance. The base `__init__` is
    bypassed; the umo used here is a valid 3-part origin, so the
    `unified_msg_origin` property setter parses it cleanly.
    """

    def __init__(self, umo: str, sender_id: str):
        self._extras = {}
        self.unified_msg_origin = umo
        self._sender_id = sender_id

    def get_sender_id(self):
        return self._sender_id

    def get_platform_name(self):
        # Non-webchat: keeps the subagent progress sink disabled in tests.
        return "test"

    def get_sender_name(self):
        return self._sender_id


class MockAgentContext:
    def __init__(self, event):
        self.event = event


class BlockingSubagentContext(Context):
    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = False
        # Subclassing Context makes `get_llm_tool_manager` reachable, so the
        # handoff toolset builder needs a minimal provider_manager stub.
        self.provider_manager = SimpleNamespace(
            llm_tools=SimpleNamespace(func_list=[], get_full_tool_set=lambda: []),
            inst_map={},
        )

    async def get_current_chat_provider_id(self, _umo: str) -> str:
        return "provider-id"

    def get_config(self, **_kwargs):
        return {"provider_settings": {}}

    async def tool_loop_agent(self, **_kwargs):
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class BlockingToolState:
    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = False

    async def handler(self, event, query: str = ""):
        del event, query
        self.started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
def mock_provider():
    return MockProvider()


@pytest.fixture
def mock_tool_executor():
    return MockToolExecutor()


@pytest.fixture
def mock_hooks():
    return MockHooks()


@pytest.fixture
def tool_set():
    """创建测试用的工具集"""
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    return ToolSet(tools=[tool])


@pytest.fixture
def provider_request(tool_set):
    """创建测试用的ProviderRequest"""
    return ProviderRequest(prompt="请帮我查询信息", func_tool=tool_set, contexts=[])


@pytest.fixture
def runner():
    """创建ToolLoopAgentRunner实例"""
    return ToolLoopAgentRunner()


def _make_large_tool_result_text() -> str:
    return "x" * 100000


@pytest.mark.asyncio
async def test_team_progress_batches_deltas_without_delaying_provider_chunks(
    runner, mock_provider, mock_hooks, mock_tool_executor
):
    """Keep the first delta live and save the tail before the delivery ends."""
    records = []
    flushed = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def record(identity, kind, data):
        records.append((identity, kind, data, loop.time()))
        if len(records) == 2:
            flushed.set()

    async def stream():
        yield LLMResponse(role="assistant", is_chunk=True, completion_text="first")
        for _ in range(4):
            yield LLMResponse(
                role="assistant",
                is_chunk=True,
                completion_text="x" * 1024,
                reasoning_content="thought",
            )
        await asyncio.wait_for(flushed.wait(), timeout=5)
        yield LLMResponse(role="assistant", is_chunk=True, completion_text="tail")
        yield LLMResponse(
            role="assistant", completion_text="first" + "x" * 4096 + "tail"
        )

    mock_provider.text_chat_stream = stream
    await runner.reset(
        provider=mock_provider,
        request=ProviderRequest(prompt="test"),
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
    )
    start = loop.time()
    chunks = []
    async for response in runner._iter_provider_stream(
        {},
        invocation_id="invocation",
        receipt={"receipt_id": "delivery"},
        output_token_budget=None,
        process_sink=record,
    ):
        if response.is_chunk:
            chunks.append(response.completion_text)
            if len(chunks) == 1:
                assert records[0][2]["text"] == "first"

    assert chunks == ["first", *(["x" * 1024] * 4), "tail"]
    assert [kind for _, kind, _, _ in records] == ["model_delta"] * 3 + [
        "model_delivery"
    ]
    assert records[1][3] - start >= 0.9
    assert records[1][2]["reasoning_content"] == "thought" * 4
    assert [r[2]["sequence"] for r in records[:-1]] == [0, 1, 2]
    assert "".join(r[2]["text"] for r in records[:-1]) == records[-1][2]["text"]


@pytest.mark.asyncio
async def test_team_progress_saves_oversized_chunks_and_pending_tail_on_close(
    runner, mock_provider, mock_hooks, mock_tool_executor
):
    """Keep every fragment when a consumer stops before the final response."""
    limit = runner.TEAM_DELTA_MAX_CHARS
    chunk = "x" * (limit * 2 + 1)

    async def stream():
        for text in ("first", chunk, "tail"):
            yield LLMResponse(role="assistant", is_chunk=True, completion_text=text)

    mock_provider.text_chat_stream = stream
    await runner.reset(
        provider=mock_provider,
        request=ProviderRequest(prompt="test"),
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
    )
    sink = AsyncMock()
    responses = runner._iter_provider_stream(
        {},
        invocation_id="invocation",
        receipt={"receipt_id": "delivery"},
        output_token_budget=None,
        process_sink=sink,
    )
    try:
        for text in ("first", chunk, "tail"):
            assert (await anext(responses)).completion_text == text
        assert sink.await_count == 4
    finally:
        await responses.aclose()
    assert [call.args[2]["text"] for call in sink.await_args_list] == [
        "first",
        "x" * limit,
        "x" * limit,
        "x",
        "tail",
    ]


@pytest.mark.asyncio
async def test_max_step_limit_functionality(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """测试最大步数限制功能"""

    # 设置模拟provider，让它总是返回工具调用
    mock_provider.should_call_tools = True
    # 前 3 次调用返回工具调用，第 4 次（强制收尾轮）返回正常响应
    mock_provider.max_calls_before_normal_response = 3

    # 初始化runner
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # 设置较小的最大步数来测试限制功能
    max_steps = 3

    # 收集所有响应
    responses = []
    async for response in runner.step_until_done(max_steps):
        responses.append(response)

    # 验证结果
    assert runner.done(), "代理应该在达到最大步数后完成"

    # 验证工具 schema 保留但执行被禁（前缀缓存友好的收尾方式）
    assert runner.req.func_tool is not None, "达到最大步数后工具 schema 应保留"
    assert runner.req.denied_tools == {t.name for t in runner.req.func_tool.tools}, (
        "达到最大步数后所有工具应被禁止执行"
    )

    # 验证有最终响应
    final_responses = [r for r in responses if r.type == "llm_result"]
    assert len(final_responses) > 0, "应该有最终的LLM响应"

    # 验证最后一条消息是assistant的最终回答
    last_message = runner.run_context.messages[-1]
    assert last_message.role == "assistant", "最后一条消息应该是assistant的最终回答"


@pytest.mark.asyncio
async def test_max_step_final_request_includes_limit_prompt(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """The forced final step must use contexts recomputed after max-step prompt."""
    provider = CapturingToolLoopProvider("test_tool")

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def snapshot_context_manager(
        messages, trusted_token_usage=0, func_tool=None, **kwargs
    ):
        return list(messages)

    runner.request_context_manager.process = snapshot_context_manager

    async for _ in runner.step_until_done(1):
        pass

    assert provider.call_count == 2
    final_contexts = provider.received_contexts[-1]
    assert final_contexts[-1].role == "user"
    assert final_contexts[-1].content == runner.MAX_STEPS_REACHED_PROMPT


@pytest.mark.asyncio
async def test_denied_tool_call_returns_error_without_execution(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """被禁工具的 schema 仍对 LLM 可见，但调用返回 Permission denied 且不执行。"""
    provider = CapturingToolLoopProvider("test_tool")
    provider_request.denied_tools = {"test_tool"}

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def snapshot_context_manager(
        messages, trusted_token_usage=0, func_tool=None, **kwargs
    ):
        return list(messages)

    runner.request_context_manager.process = snapshot_context_manager

    async for _ in runner.step_until_done(5):
        pass

    assert runner.done(), "拒绝结果反馈给模型后应正常完成"
    # 第二次 provider 调用的上下文应包含配对的拒绝错误结果
    tool_messages = [msg for msg in provider.received_contexts[1] if msg.role == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "call_context_refresh"
    assert "Permission denied" in tool_messages[0].content
    assert "test_tool" in tool_messages[0].content
    # 工具未被真正执行，on_tool_start 也未触发
    assert not mock_hooks.tool_start_called


@pytest.mark.asyncio
async def test_context_scoped_denied_tools_are_enforced(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """代理级禁用集合（context.extra）与请求级合并生效。"""
    provider = CapturingToolLoopProvider("test_tool")
    # Runner 只从 context 读取 extra，SimpleNamespace 足以模拟。
    agent_context = SimpleNamespace(extra={"denied_tools": {"test_tool"}})

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=agent_context),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def snapshot_context_manager(
        messages, trusted_token_usage=0, func_tool=None, **kwargs
    ):
        return list(messages)

    runner.request_context_manager.process = snapshot_context_manager

    async for _ in runner.step_until_done(5):
        pass

    assert runner.done()
    tool_messages = [msg for msg in provider.received_contexts[1] if msg.role == "tool"]
    assert len(tool_messages) == 1
    assert "Permission denied" in tool_messages[0].content
    assert not mock_hooks.tool_start_called


@pytest.mark.asyncio
async def test_tool_loop_next_request_includes_tool_result(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """Tool-loop provider contexts must be recomputed after tool results append."""
    provider = CapturingToolLoopProvider("test_tool")

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async def snapshot_context_manager(
        messages, trusted_token_usage=0, func_tool=None, **kwargs
    ):
        return list(messages)

    runner.request_context_manager.process = snapshot_context_manager

    async for _ in runner.step_until_done(3):
        pass

    assert provider.call_count == 2
    second_contexts = provider.received_contexts[1]
    tool_messages = [msg for msg in second_contexts if msg.role == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "call_context_refresh"
    assert "工具执行结果" in tool_messages[0].content


@pytest.mark.asyncio
async def test_normal_completion_without_max_step(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """测试正常完成（不触发最大步数限制）"""

    # 设置模拟provider，让它在第2次调用时返回正常响应
    mock_provider.should_call_tools = True
    mock_provider.max_calls_before_normal_response = 2

    # 初始化runner
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # 设置足够大的最大步数
    max_steps = 10

    # 收集所有响应
    responses = []
    async for response in runner.step_until_done(max_steps):
        responses.append(response)

    # 验证结果
    assert runner.done(), "代理应该正常完成"

    # 验证没有触发最大步数限制 - 通过检查provider调用次数
    # mock_provider在第2次调用后返回正常响应，所以不应该达到max_steps(10)
    assert mock_provider.call_count < max_steps, (
        f"正常完成时调用次数({mock_provider.call_count})应该小于最大步数({max_steps})"
    )

    # 验证没有最大步数警告消息（注意：实际注入的是user角色的消息）
    user_messages = [m for m in runner.run_context.messages if m.role == "user"]
    max_step_messages = [
        m for m in user_messages if "工具调用次数已达到上限" in m.content
    ]
    assert len(max_step_messages) == 0, "正常完成时不应该有步数限制消息"

    # 验证工具仍然可用（没有被禁用）
    assert runner.req.func_tool is not None, "正常完成时工具不应该被禁用"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_stats_separate_latest_context_from_cumulative_usage(
    runner, provider_request, mock_tool_executor, mock_hooks, streaming
):
    """Context occupancy uses the latest input while usage remains cumulative."""
    provider = VaryingUsageProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    async for _ in runner.step_until_done(3):
        pass

    assert provider.call_count == 2
    assert runner.stats.token_usage == TokenUsage(
        input_other=300,
        input_cached=30,
        output=3,
    )
    assert runner.stats.current_context_tokens == 220
    assert runner.stats.to_dict()["current_context_tokens"] == 220


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_stats_emit_update_after_each_completed_llm_request(
    runner, provider_request, mock_tool_executor, mock_hooks, streaming
):
    """Emit one stats update for every completed LLM request."""
    provider = VaryingUsageProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    responses = [response async for response in runner.step_until_done(3)]
    stats_responses = [
        response for response in responses if response.type == "agent_stats"
    ]

    assert provider.call_count == 2
    assert len(stats_responses) == 2
    assert [response.data["chain"].type for response in stats_responses] == [
        "agent_stats",
        "agent_stats",
    ]
    stats_snapshots = [
        response.data["chain"].chain[0].data for response in stats_responses
    ]
    assert [snapshot["current_context_tokens"] for snapshot in stats_snapshots] == [
        110,
        220,
    ]
    assert stats_snapshots[0]["token_usage"]["input_other"] == 100
    assert stats_snapshots[0]["token_usage"]["input_cached"] == 10
    assert stats_snapshots[1]["token_usage"]["input_other"] == 300
    assert stats_snapshots[1]["token_usage"]["input_cached"] == 30

    # Emitted events keep their own snapshots even if live stats mutate later.
    runner.stats.token_usage.input_other = 999
    assert stats_snapshots[0]["token_usage"]["input_other"] == 100
    assert stats_snapshots[1]["token_usage"]["input_other"] == 300

    assert responses.index(stats_responses[0]) < next(
        index
        for index, response in enumerate(responses)
        if response.type == "tool_call"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_stats_clear_current_context_when_latest_usage_is_missing(
    runner, provider_request, mock_tool_executor, mock_hooks, streaming
):
    """Do not expose stale context occupancy when the latest usage is unknown."""
    provider = MissingFinalUsageProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    async for _ in runner.step_until_done(3):
        pass

    assert runner.stats.token_usage == TokenUsage(
        input_other=100,
        input_cached=10,
        output=1,
    )
    assert runner.stats.current_context_tokens == 0
    assert runner.stats.to_dict()["current_context_tokens"] == 0


@pytest.mark.asyncio
async def test_max_step_with_streaming(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """测试流式响应下的最大步数限制"""

    # 设置模拟provider
    mock_provider.should_call_tools = True
    # 前 2 次调用返回工具调用，第 3 次（强制收尾轮）返回正常响应
    mock_provider.max_calls_before_normal_response = 2

    # 初始化runner，启用流式响应
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
    )

    # 设置较小的最大步数
    max_steps = 2

    # 收集所有响应
    responses = []
    async for response in runner.step_until_done(max_steps):
        responses.append(response)

    # 验证结果
    assert runner.done(), "代理应该在达到最大步数后完成"

    # 验证有流式响应
    streaming_responses = [r for r in responses if r.type == "streaming_delta"]
    assert len(streaming_responses) > 0, "应该有流式响应"

    # 验证工具 schema 保留但执行被禁（前缀缓存友好的收尾方式）
    assert runner.req.func_tool is not None, "达到最大步数后工具 schema 应保留"
    assert runner.req.denied_tools == {t.name for t in runner.req.func_tool.tools}, (
        "达到最大步数后所有工具应被禁止执行"
    )

    # 验证最后一条消息是assistant的最终回答
    last_message = runner.run_context.messages[-1]
    assert last_message.role == "assistant", "最后一条消息应该是assistant的最终回答"


@pytest.mark.asyncio
async def test_empty_messages_after_on_agent_begin_skip_provider(
    runner, mock_provider, provider_request, mock_tool_executor
):
    """An agent hook clearing the context must terminate before provider dispatch."""
    hooks = ClearingAgentBeginHooks()

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=hooks,
        streaming=False,
    )

    responses = [response async for response in runner.step_until_done(2)]

    assert mock_provider.call_count == 0
    assert runner.done()
    assert not runner.was_aborted()
    assert runner.run_context.messages == []
    assert responses[-1].type == "err"
    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "err"
    assert final_response.completion_text == "No messages remain for the LLM request."
    assert (
        responses[-1].data["chain"].get_plain_text()
        == "LLM 响应错误: No messages remain for the LLM request."
    )


@pytest.mark.asyncio
async def test_empty_request_after_on_llm_request_skip_provider(
    runner, mock_provider, mock_tool_executor, mock_hooks
):
    """An empty request left by on_llm_request uses the same dispatch guard."""
    await runner.reset(
        provider=mock_provider,
        request=ProviderRequest(),
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    responses = [response async for response in runner.step_until_done(2)]

    assert mock_provider.call_count == 0
    assert runner.done()
    assert not runner.was_aborted()
    assert runner.run_context.messages == []
    assert responses[-1].type == "err"
    final_response = runner.get_final_llm_resp()
    assert final_response is not None
    assert final_response.role == "err"
    assert final_response.completion_text == "No messages remain for the LLM request."


@pytest.mark.asyncio
async def test_hooks_called_with_max_step(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """测试达到最大步数时钩子函数是否被正确调用"""

    # 设置模拟provider
    mock_provider.should_call_tools = True
    # 前 2 次调用返回工具调用，第 3 次（强制收尾轮）返回正常响应
    mock_provider.max_calls_before_normal_response = 2

    # 初始化runner
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # 设置较小的最大步数
    max_steps = 2

    # 执行步骤
    async for response in runner.step_until_done(max_steps):
        pass

    # 验证钩子函数被调用
    assert mock_hooks.agent_begin_called, "on_agent_begin应该被调用"
    assert mock_hooks.agent_done_called, "on_agent_done应该被调用"
    assert mock_hooks.tool_start_called, "on_tool_start应该被调用"
    assert mock_hooks.tool_end_called, "on_tool_end应该被调用"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["test_tool", "astrbot_file_read_tool"])
async def test_tool_result_includes_all_calltoolresult_content(
    runner, provider_request, mock_hooks, monkeypatch, tool_name
):
    """工具返回多个 content 项时，tool result 应包含全部内容。"""

    from astrbot.core.agent.tool_image_cache import tool_image_cache

    provider = SingleToolThenFinalProvider(tool_name)
    provider_request.func_tool = ToolSet(
        [FunctionTool(name=tool_name, description="Read a file.", parameters={})]
    )
    save_attachment = AsyncMock(return_value="viewed-image-id")
    monkeypatch.setattr(
        "astrbot.core.agent.runners.tool_loop_agent_runner.save_tool_image_attachment",
        save_attachment,
    )

    saved_images = []

    def fake_save_image(
        base64_data, tool_call_id, tool_name, index=0, mime_type="image/png"
    ):
        saved_images.append(
            {
                "base64_data": base64_data,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "index": index,
                "mime_type": mime_type,
            }
        )
        return SimpleNamespace(
            file_path=f"/tmp/{tool_call_id}_{index}.png", mime_type=mime_type
        )

    monkeypatch.setattr(tool_image_cache, "save_image", fake_save_image)

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=MockMixedContentToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    tool_result = None
    async for response in runner.step_until_done(3):
        if response.type == "tool_call_result":
            tool_result = response.data["chain"].chain[0].data
    assert tool_result is not None
    if tool_name == "astrbot_file_read_tool":
        assert tool_result["image_attachment_ids"] == ["viewed-image-id"]
        save_attachment.assert_awaited_once_with("dGVzdA==", "image/png")
    else:
        assert "image_attachment_ids" not in tool_result
        save_attachment.assert_not_awaited()

    tool_messages = [
        m for m in runner.run_context.messages if getattr(m, "role", None) == "tool"
    ]
    assert len(tool_messages) == 1

    content = str(tool_messages[0].content)
    call_id = "call_large_result"
    assert f"Image returned and cached at path='/tmp/{call_id}_0.png'." in content
    assert "viewed-image-id" not in content
    assert "直播间标题：新游首发：零~红蝶~" in content
    assert saved_images == [
        {
            "base64_data": "dGVzdA==",
            "tool_call_id": call_id,
            "tool_name": tool_name,
            "index": 0,
            "mime_type": "image/png",
        }
    ]


@pytest.mark.asyncio
async def test_runner_replaces_runtime_image_context_before_provider_call(
    runner, provider_request, mock_hooks
):
    provider = CapturingProvider(modalities=["tool_use"])

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=MockToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    runner.run_context.messages.append(
        Message(
            role="user",
            content=[
                TextPart(text="Review this image"),
                ImageURLPart(
                    image_url=ImageURLPart.ImageURL(
                        url="data:image/png;base64,dGVzdA=="
                    )
                ),
            ],
        )
    )

    async for _ in runner.step_until_done(1):
        pass

    assert provider.received_contexts
    sent_context = provider.received_contexts[0]
    assert sent_context[-1]["content"] == [
        {"type": "text", "text": "Review this image"},
        {"type": "text", "text": "[Image]"},
    ]
    assert len(runner.run_context.messages[-2].content) == 2


@pytest.mark.asyncio
async def test_runner_builds_placeholder_for_unsupported_request_image(
    runner, mock_hooks, tool_set
):
    provider = CapturingProvider(modalities=["tool_use"])
    request = ProviderRequest(
        prompt="Describe it",
        image_urls=["/path/that/should/not/be/read.jpg"],
        func_tool=tool_set,
        contexts=[],
    )

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=MockToolExecutor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(1):
        pass

    sent_context = provider.received_contexts[0]
    assert sent_context[-1]["content"] == [
        {"type": "text", "text": "Describe it"},
        {"type": "text", "text": "[Image]"},
    ]


@pytest.mark.asyncio
async def test_runner_clears_tools_for_provider_without_tool_use(
    runner, provider_request, mock_hooks, mock_tool_executor
):
    provider = CapturingProvider(modalities=["text"])

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(1):
        pass

    assert provider.received_func_tools == [None]


@pytest.mark.asyncio
async def test_same_tool_consecutive_results_include_escalating_guidance(
    runner, mock_tool_executor, mock_hooks
):
    """默认配置下，连续调用同一工具应依次注入 L1/L2/L3 三档 SYSTEM NOTICE。

    阈值来自 runner.repeated_tool_notice_threshold（默认 3）。
    """
    runner_cls = type(runner)
    # 显式 reset 之前无法读取实例属性，这里手动传入预期阈值
    expected_threshold = runner_cls.REPEATED_TOOL_NOTICE_DEFAULT_THRESHOLD
    total_calls = expected_threshold + 2  # 覆盖 L1 / L2 / L3 三档
    provider = SequentialToolProvider(
        ["test_tool"] * total_calls,
        [{"query": "same"}] * total_calls,
    )
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    request = ProviderRequest(
        prompt="请连续执行工具",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # reset() 后实例属性已规范化，可以从中读取
    threshold = runner.repeated_tool_notice_threshold
    assert runner.repeated_tool_notice_enabled is True
    assert threshold == expected_threshold

    async for _ in runner.step_until_done(total_calls + 1):
        pass

    tool_messages = [
        m for m in runner.run_context.messages if getattr(m, "role", None) == "tool"
    ]
    assert len(tool_messages) == total_calls

    tool_contents = [str(message.content) for message in tool_messages]
    level_1_notice = runner_cls.REPEATED_TOOL_NOTICE_L1_TEMPLATE.format(
        tool_name="test_tool",
        streak=threshold,
    )
    level_2_notice = runner_cls.REPEATED_TOOL_NOTICE_L2_TEMPLATE.format(
        tool_name="test_tool",
        streak=threshold + 1,
    )
    level_3_notice = runner_cls.REPEATED_TOOL_NOTICE_L3_TEMPLATE.format(
        tool_name="test_tool",
        streak=threshold + 2,
    )

    for streak, content in enumerate(tool_contents, start=1):
        if streak < threshold:
            assert level_1_notice not in content
            assert level_2_notice not in content
            assert level_3_notice not in content
        elif streak < threshold + 1:
            assert level_1_notice in content
            assert level_2_notice not in content
            assert level_3_notice not in content
        elif streak < threshold + 2:
            assert level_1_notice not in content
            assert level_2_notice in content
            assert level_3_notice not in content
        else:
            assert level_1_notice not in content
            assert level_2_notice not in content
            assert level_3_notice in content


@pytest.mark.asyncio
async def test_same_tool_with_different_args_does_not_include_repeated_guidance(
    runner, mock_tool_executor, mock_hooks
):
    runner_cls = type(runner)
    total_calls = runner_cls.REPEATED_TOOL_NOTICE_DEFAULT_THRESHOLD + 2
    provider = SequentialToolProvider(["test_tool"] * total_calls)
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    request = ProviderRequest(
        prompt="使用不同参数连续执行工具",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(total_calls + 1):
        pass

    tool_messages = [
        m for m in runner.run_context.messages if getattr(m, "role", None) == "tool"
    ]
    assert len(tool_messages) == total_calls
    assert all(
        "[SYSTEM NOTICE]" not in str(message.content) for message in tool_messages
    )


@pytest.mark.asyncio
async def test_same_tool_streak_resets_after_switching_tools(
    runner, mock_tool_executor, mock_hooks
):
    """切换工具后，连续调用计数应被重置；阈值由 runner.repeated_tool_notice_threshold 决定。"""
    runner_cls = type(runner)
    expected_threshold = runner_cls.REPEATED_TOOL_NOTICE_DEFAULT_THRESHOLD
    repeated_after_reset = expected_threshold + 1  # 覆盖 L1 + L2 两档
    provider = SequentialToolProvider(
        ["test_tool", "other_tool", *(["test_tool"] * repeated_after_reset)],
        [{"query": "same"}] * (repeated_after_reset + 2),
    )
    tool_a = FunctionTool(
        name="test_tool",
        description="测试工具 A",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    tool_b = FunctionTool(
        name="other_tool",
        description="测试工具 B",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    request = ProviderRequest(
        prompt="切换工具后再重复",
        func_tool=ToolSet(tools=[tool_a, tool_b]),
        contexts=[],
    )

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    threshold = runner.repeated_tool_notice_threshold
    assert threshold == expected_threshold

    async for _ in runner.step_until_done(repeated_after_reset + 3):
        pass

    tool_messages = [
        m for m in runner.run_context.messages if getattr(m, "role", None) == "tool"
    ]
    assert len(tool_messages) == repeated_after_reset + 2

    tool_contents = [str(message.content) for message in tool_messages]
    level_1_notice = runner_cls.REPEATED_TOOL_NOTICE_L1_TEMPLATE.format(
        tool_name="test_tool",
        streak=threshold,
    )
    level_2_notice = runner_cls.REPEATED_TOOL_NOTICE_L2_TEMPLATE.format(
        tool_name="test_tool",
        streak=threshold + 1,
    )

    assert level_1_notice not in tool_contents[0]
    assert level_1_notice not in tool_contents[1]
    assert level_2_notice not in tool_contents[0]
    assert level_2_notice not in tool_contents[1]

    repeated_contents = tool_contents[2:]
    for streak_after_reset, content in enumerate(repeated_contents, start=1):
        if streak_after_reset < threshold:
            assert level_1_notice not in content
            assert level_2_notice not in content
        elif streak_after_reset < threshold + 1:
            assert level_1_notice in content
            assert level_2_notice not in content
        else:
            assert level_1_notice not in content
            assert level_2_notice in content


@pytest.mark.asyncio
async def test_repeated_tool_notice_disabled(runner, mock_tool_executor, mock_hooks):
    """enable=False 时，_build_repeated_tool_call_guidance 应始终返回空字符串。"""
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    request = ProviderRequest(
        prompt="禁用提醒后连续执行",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )

    await runner.reset(
        provider=MockProvider(),
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        repeated_tool_notice_enabled=False,
    )

    assert runner.repeated_tool_notice_enabled is False
    for streak in range(1, 10):
        assert runner._build_repeated_tool_call_guidance("test_tool", streak) == ""


@pytest.mark.asyncio
async def test_repeated_tool_notice_custom_threshold(
    runner, mock_tool_executor, mock_hooks
):
    """自定义 threshold=2 时，第二次连续调用即应触发 L1 提示。"""
    runner_cls = type(runner)
    custom_threshold = 2
    total_calls = custom_threshold + 2  # 覆盖 L1 / L2 / L3
    provider = SequentialToolProvider(
        ["test_tool"] * total_calls,
        [{"query": "same"}] * total_calls,
    )
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    request = ProviderRequest(
        prompt="自定义阈值测试",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        repeated_tool_notice_threshold=custom_threshold,
    )

    assert runner.repeated_tool_notice_enabled is True
    assert runner.repeated_tool_notice_threshold == custom_threshold

    async for _ in runner.step_until_done(total_calls + 1):
        pass

    tool_messages = [
        m for m in runner.run_context.messages if getattr(m, "role", None) == "tool"
    ]
    assert len(tool_messages) == total_calls

    tool_contents = [str(message.content) for message in tool_messages]
    level_1_notice = runner_cls.REPEATED_TOOL_NOTICE_L1_TEMPLATE.format(
        tool_name="test_tool",
        streak=custom_threshold,
    )
    level_2_notice = runner_cls.REPEATED_TOOL_NOTICE_L2_TEMPLATE.format(
        tool_name="test_tool",
        streak=custom_threshold + 1,
    )
    level_3_notice = runner_cls.REPEATED_TOOL_NOTICE_L3_TEMPLATE.format(
        tool_name="test_tool",
        streak=custom_threshold + 2,
    )

    # 第 1 次：未达阈值，不注入
    assert level_1_notice not in tool_contents[0]
    # 第 2 次：达到阈值，注入 L1
    assert level_1_notice in tool_contents[1]
    assert level_2_notice not in tool_contents[1]
    # 第 3 次：升级为 L2
    assert level_2_notice in tool_contents[2]
    assert level_3_notice not in tool_contents[2]
    # 第 4 次：升级为 L3
    assert level_3_notice in tool_contents[3]


def test_normalize_repeated_tool_notice_threshold():
    """_normalize_repeated_tool_notice_threshold 应正确处理各种边界输入。"""
    runner_cls = ToolLoopAgentRunner
    default = runner_cls.REPEATED_TOOL_NOTICE_DEFAULT_THRESHOLD

    # 正常正整数
    assert runner_cls._normalize_repeated_tool_notice_threshold(5) == 5
    # 数字字符串
    assert runner_cls._normalize_repeated_tool_notice_threshold("7") == 7
    # 浮点数（截断为整数）
    assert runner_cls._normalize_repeated_tool_notice_threshold(4.9) == 4
    # 0 / 负数：兜底为 1
    assert runner_cls._normalize_repeated_tool_notice_threshold(0) == 1
    assert runner_cls._normalize_repeated_tool_notice_threshold(-3) == 1
    # 布尔值：视为非法，回退到默认值
    assert runner_cls._normalize_repeated_tool_notice_threshold(True) == default
    assert runner_cls._normalize_repeated_tool_notice_threshold(False) == default
    # None / 非数字字符串 / 容器：回退到默认值
    assert runner_cls._normalize_repeated_tool_notice_threshold(None) == default
    assert runner_cls._normalize_repeated_tool_notice_threshold("abc") == default
    assert runner_cls._normalize_repeated_tool_notice_threshold([1, 2]) == default


@pytest.mark.asyncio
async def test_repeated_tool_notice_persists_across_reset(
    runner, mock_tool_executor, mock_hooks
):
    """reset() 显式传入的参数应被保留，跨多次 reset 不丢失。"""
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    request = ProviderRequest(
        prompt="reset 参数持久化",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )

    await runner.reset(
        provider=MockProvider(),
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        repeated_tool_notice_enabled=False,
        repeated_tool_notice_threshold=7,
    )
    assert runner.repeated_tool_notice_enabled is False
    assert runner.repeated_tool_notice_threshold == 7

    # 再次 reset 时不传参，应沿用默认（与首次 reset 的参数无关）
    await runner.reset(
        provider=MockProvider(),
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )
    assert runner.repeated_tool_notice_enabled is True
    assert runner.repeated_tool_notice_threshold == 3


@pytest.mark.asyncio
async def test_fallback_provider_used_when_primary_raises(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    primary_provider = MockFailingProvider()
    fallback_provider = MockProvider()
    fallback_provider.should_call_tools = False

    await runner.reset(
        provider=primary_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback_provider],
    )

    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "这是我的最终回答"
    assert primary_provider.call_count == 1
    assert fallback_provider.call_count == 1


@pytest.mark.asyncio
async def test_fallback_provider_used_when_primary_returns_err(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    primary_provider = MockErrProvider()
    fallback_provider = MockProvider()
    fallback_provider.should_call_tools = False

    await runner.reset(
        provider=primary_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback_provider],
    )

    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "这是我的最终回答"
    assert primary_provider.call_count == 1
    assert fallback_provider.call_count == 1


@pytest.mark.asyncio
async def test_empty_output_is_retried_before_succeeding(
    runner, provider_request, mock_tool_executor, mock_hooks, monkeypatch
):
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MAX_S", 0)

    provider = MockEmptyOutputThenSuccessProvider(failures_before_success=1)
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "这是重试后的最终回答"
    assert provider.call_count == 2


@pytest.mark.asyncio
async def test_empty_output_retries_exhausted_then_uses_fallback_provider(
    runner, provider_request, mock_tool_executor, mock_hooks, monkeypatch
):
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MIN_S", 0)
    monkeypatch.setattr(runner, "EMPTY_OUTPUT_RETRY_WAIT_MAX_S", 0)

    primary_provider = MockEmptyOutputThenSuccessProvider(
        failures_before_success=runner.EMPTY_OUTPUT_RETRY_ATTEMPTS
    )
    fallback_provider = MockProvider()
    fallback_provider.should_call_tools = False

    await runner.reset(
        provider=primary_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
        fallback_providers=[fallback_provider],
    )

    async for _ in runner.step_until_done(5):
        pass

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == "这是我的最终回答"
    assert primary_provider.call_count == runner.EMPTY_OUTPUT_RETRY_ATTEMPTS
    assert fallback_provider.call_count == 1


@pytest.mark.asyncio
async def test_stop_signal_returns_aborted_and_discards_partial_message(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    provider = MockAbortableStreamProvider()

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
    )

    step_iter = runner.step()
    first_resp = await step_iter.__anext__()
    assert first_resp.type == "streaming_delta"

    runner.request_stop()

    rest_responses = []
    async for response in step_iter:
        rest_responses.append(response)

    assert any(resp.type == "aborted" for resp in rest_responses)
    assert runner.was_aborted() is True

    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.role == "assistant"
    assert final_resp.completion_text == runner.USER_INTERRUPTION_MESSAGE
    assert [message.role for message in runner.run_context.messages[-2:]] == [
        "user",
        "assistant",
    ]
    assert runner.run_context.messages[-2].content == [
        TextPart(text=runner.USER_INTERRUPTION_REQUEST)
    ]
    assert runner.run_context.messages[-1].content == [
        TextPart(text=runner.USER_INTERRUPTION_MESSAGE)
    ]
    assert all(
        message.content != [TextPart(text="partial ")]
        for message in runner.run_context.messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_stop_cancels_provider_before_first_response(
    streaming,
    runner,
    provider_request,
    mock_tool_executor,
    mock_hooks,
):
    """Stop must cancel blocked streaming and non-streaming Provider requests."""
    provider = MockBlockingProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    step_iter = runner.step()
    pending_response = asyncio.create_task(anext(step_iter))
    await asyncio.wait_for(provider.started.wait(), timeout=1)

    runner.request_stop()

    response = await asyncio.wait_for(pending_response, timeout=1)
    assert response.type == "aborted"
    await asyncio.wait_for(provider.cancelled.wait(), timeout=1)
    assert runner.was_aborted() is True
    assert runner.done() is True
    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.completion_text == runner.USER_INTERRUPTION_MESSAGE
    assert [message.role for message in runner.run_context.messages[-2:]] == [
        "user",
        "assistant",
    ]
    assert runner.run_context.messages[-2].content == [
        TextPart(text=runner.USER_INTERRUPTION_REQUEST)
    ]
    assert runner.run_context.messages[-1].content == [
        TextPart(text=runner.USER_INTERRUPTION_MESSAGE)
    ]

    with pytest.raises(StopAsyncIteration):
        await step_iter.__anext__()


@pytest.mark.asyncio
async def test_stop_interrupts_pending_subagent_handoff(mock_hooks):
    subagent_context = BlockingSubagentContext()
    event = HandoffMockEvent("webchat:FriendMessage:webchat!user!session", "user")
    handoff_tool = HandoffTool(
        Agent(name="subagent", instructions="subagent-instructions", tools=[]),
        tool_description="Delegate tasks to the subagent.",
    )
    provider = MockHandoffProvider(handoff_tool.name)
    request = ProviderRequest(
        prompt="delegate",
        func_tool=ToolSet(tools=[handoff_tool]),
        contexts=[],
    )
    runner = ToolLoopAgentRunner()

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(
            context=SimpleNamespace(event=event, context=subagent_context, extra={})
        ),
        tool_executor=FunctionToolExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
    )

    step_iter = runner.step()
    first_resp = await step_iter.__anext__()
    if first_resp.type == "agent_stats":
        first_resp = await step_iter.__anext__()
    assert first_resp.type == "tool_call"
    assert provider.abort_signal is not None
    assert provider.abort_signal.is_set() is False

    pending_resp = asyncio.create_task(step_iter.__anext__())
    await asyncio.wait_for(subagent_context.started.wait(), timeout=5)

    runner.request_stop()
    assert provider.abort_signal.is_set() is True

    aborted_resp = await asyncio.wait_for(pending_resp, timeout=1)
    assert aborted_resp.type == "aborted"
    assert runner.was_aborted() is True
    assert subagent_context.cancelled is True
    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.completion_text == runner.USER_INTERRUPTION_MESSAGE
    assert [message.role for message in runner.run_context.messages[-2:]] == [
        "user",
        "assistant",
    ]

    with pytest.raises(StopAsyncIteration):
        await step_iter.__anext__()


@pytest.mark.asyncio
async def test_stop_interrupts_pending_regular_tool(mock_hooks):
    tool_state = BlockingToolState()
    event = MockEvent("webchat:FriendMessage:webchat!user!session", "user")
    tool = FunctionTool(
        name="long_tool",
        description="A long-running test tool",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=tool_state.handler,
    )
    provider = MockToolCallProvider(tool.name, {"query": "slow"})
    request = ProviderRequest(
        prompt="run a slow tool",
        func_tool=ToolSet(tools=[tool]),
        contexts=[],
    )
    runner = ToolLoopAgentRunner()

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(
            context=SimpleNamespace(event=event, context=SimpleNamespace())
        ),
        tool_executor=FunctionToolExecutor(),
        agent_hooks=mock_hooks,
        streaming=False,
    )

    step_iter = runner.step()
    first_resp = await step_iter.__anext__()
    if first_resp.type == "agent_stats":
        first_resp = await step_iter.__anext__()
    assert first_resp.type == "tool_call"
    assert provider.abort_signal is not None
    assert provider.abort_signal.is_set() is False

    pending_resp = asyncio.create_task(step_iter.__anext__())
    await asyncio.wait_for(tool_state.started.wait(), timeout=5)

    runner.request_stop()
    assert provider.abort_signal.is_set() is True

    aborted_resp = await asyncio.wait_for(pending_resp, timeout=5)
    assert aborted_resp.type == "aborted"
    assert runner.was_aborted() is True
    assert tool_state.cancelled is True
    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.completion_text == runner.USER_INTERRUPTION_MESSAGE
    assert [message.role for message in runner.run_context.messages[-2:]] == [
        "user",
        "assistant",
    ]

    with pytest.raises(StopAsyncIteration):
        await step_iter.__anext__()


@pytest.mark.asyncio
async def test_tool_result_injects_follow_up_notice(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    mock_event = MockEvent("test:FriendMessage:follow_up", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    ticket1 = runner.follow_up(
        message_text="follow up 1",
    )
    ticket2 = runner.follow_up(
        message_text="follow up 2",
    )
    assert ticket1 is not None
    assert ticket2 is not None

    async for _ in runner.step():
        pass

    assert provider_request.tool_calls_result is not None
    assert isinstance(provider_request.tool_calls_result, list)
    assert provider_request.tool_calls_result
    tool_result = str(
        provider_request.tool_calls_result[0].tool_calls_result[0].content
    )
    assert "SYSTEM NOTICE" in tool_result
    assert "1. follow up 1" in tool_result
    assert "2. follow up 2" in tool_result
    assert ticket1.resolved.is_set() is True
    assert ticket2.resolved.is_set() is True
    assert ticket1.consumed is True
    assert ticket2.consumed is True


@pytest.mark.asyncio
async def test_follow_up_ticket_not_consumed_when_no_next_tool_call(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    mock_provider.should_call_tools = False
    mock_event = MockEvent("test:FriendMessage:follow_up_no_tool", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    ticket = runner.follow_up(message_text="follow up without tool")
    assert ticket is not None

    async for _ in runner.step():
        pass

    assert ticket.resolved.is_set() is True
    assert ticket.consumed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_skills_like_requery_passes_extra_user_content_parts(streaming):
    """skills-like 模式 re-query 时应传递 extra_user_content_parts（如 image_caption）"""
    from astrbot.core.agent.message import TextPart

    captured_kwargs = {}

    class SkillsLikeProvider(MockProvider):
        async def text_chat(self, **kwargs) -> LLMResponse:
            self.call_count += 1
            if self.call_count == 1:
                # 第一次调用：返回工具选择（light schema）
                return LLMResponse(
                    role="assistant",
                    completion_text="选择工具",
                    tools_call_name=["test_tool"],
                    tools_call_args=[{"query": "test"}],
                    tools_call_ids=["call_1"],
                    usage=TokenUsage(input_other=10, output=5),
                )
            if self.call_count == 2:
                # 第二次调用：re-query with param schema
                captured_kwargs.update(kwargs)
                return LLMResponse(
                    role="assistant",
                    completion_text="调用工具",
                    tools_call_name=["test_tool"],
                    tools_call_args=[{"query": "actual"}],
                    tools_call_ids=["call_2"],
                    usage=TokenUsage(input_other=10, output=5),
                )
            # 后续调用：正常回复
            return LLMResponse(
                role="assistant",
                completion_text="最终回复",
                usage=TokenUsage(input_other=10, output=5),
            )

    provider = SkillsLikeProvider()
    tool = FunctionTool(
        name="test_tool",
        description="测试",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    tool_set = ToolSet(tools=[tool])

    caption_part = TextPart(text="<image_caption>一张猫的照片</image_caption>")
    req = ProviderRequest(
        prompt="看看这张图",
        func_tool=tool_set,
        contexts=[],
        extra_user_content_parts=[caption_part],
    )

    event = MockEvent(umo="test_umo", sender_id="test_sender")
    ctx = MockAgentContext(event)
    run_context = ContextWrapper(context=ctx)
    runner = ToolLoopAgentRunner()

    await runner.reset(
        provider=provider,
        request=req,
        run_context=run_context,
        tool_executor=cast(Any, MockToolExecutor()),
        agent_hooks=MockHooks(),
        tool_schema_mode="skills_like",
        streaming=streaming,
    )

    async for _ in runner.step():
        pass

    # 验证 re-query 调用包含了 extra_user_content_parts
    assert "extra_user_content_parts" in captured_kwargs, (
        "re-query 应该传递 extra_user_content_parts"
    )
    parts = captured_kwargs["extra_user_content_parts"]
    assert len(parts) == 1
    assert parts[0].text == "<image_caption>一张猫的照片</image_caption>"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("streaming", "stream_to_general", "show_reasoning"),
    [
        (True, False, False),
        (True, False, True),
        (True, True, True),
        (False, False, True),
    ],
)
@pytest.mark.parametrize("use_result_chain", [False, True])
async def test_skills_like_requery_reply_reaches_stream_bridge_once(
    runner,
    provider_request,
    mock_tool_executor,
    mock_hooks,
    streaming,
    stream_to_general,
    show_reasoning,
    use_result_chain,
):
    """Deliver a non-streaming re-query reply through the real runner and bridge."""
    final_text = "The search is complete: two pushes."
    reasoning = "The existing tool result is sufficient."

    class RequeryReplyProvider(MockProvider):
        async def text_chat(self, **kwargs) -> LLMResponse:
            self.call_count += 1
            if self.call_count == 1:
                return LLMResponse(
                    role="assistant",
                    completion_text="Let me check.",
                    tools_call_name=["test_tool"],
                    tools_call_args=[{}],
                    tools_call_ids=["select_tool"],
                )
            assert self.call_count == 2
            return LLMResponse(
                role="assistant",
                completion_text=None if use_result_chain else final_text,
                result_chain=MessageChain().message(final_text)
                if use_result_chain
                else None,
                reasoning_content=reasoning,
            )

    provider = RequeryReplyProvider()
    event = MagicMock()
    event.is_stopped.return_value = False
    event.get_extra.return_value = None
    event.get_platform_name.return_value = "lark"
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=MockAgentContext(event)),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
        tool_schema_mode="skills_like",
    )
    original_step = runner.step
    final_events = []
    hooks_at_emission = []

    async def recorded_step():
        async for response in original_step():
            chain = response.data["chain"]
            if chain.get_plain_text() in (final_text, reasoning):
                final_events.append((response.type, chain.type))
                hooks_at_emission.append(mock_hooks.agent_done_called)
            yield response

    runner.step = recorded_step
    chains = [
        chain
        async for chain in run_agent(
            runner,
            stream_to_general=stream_to_general,
            show_reasoning=show_reasoning,
        )
    ]
    assert sum(chain.get_plain_text() == final_text for chain in chains) == 1
    assert sum(chain.get_plain_text() == "Let me check." for chain in chains) == 1
    assert sum(chain.get_plain_text() == reasoning for chain in chains) == int(
        streaming and not stream_to_general and show_reasoning
    )
    expected_types = ["llm_result", "streaming_delta"] if streaming else ["llm_result"]
    assert final_events == [
        (response_type, chain_type)
        for response_type in expected_types
        for chain_type in ("reasoning", None)
    ]
    # Preserve existing llm_result ordering; only new deltas follow the hooks.
    assert hooks_at_emission == [False, False] + ([True, True] if streaming else [])
    assert runner.done()
    assert runner.get_final_llm_resp().completion_text == final_text
    assert runner.run_context.messages[-1].content[-1].text == final_text
    assert not mock_hooks.tool_start_called
    assert provider.call_count == 2


@pytest.mark.asyncio
async def test_normal_streaming_reply_is_not_duplicated_by_stream_bridge(
    runner,
    mock_provider,
    provider_request,
    mock_tool_executor,
    mock_hooks,
):
    mock_provider.should_call_tools = False
    event = MagicMock()
    event.is_stopped.return_value = False
    event.get_extra.return_value = None
    event.get_platform_name.return_value = "lark"
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=MockAgentContext(event)),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
        tool_schema_mode="skills_like",
    )

    chains = [chain async for chain in run_agent(runner)]

    assert [chain.get_plain_text() for chain in chains] == ["这是我的最终回答"]
    assert mock_provider.call_count == 1
    assert runner.done()


def test_skills_like_requery_preserves_existing_context_prefix():
    messages = [
        Message(role="system", content="stable system prompt"),
        Message(role="user", content="earlier user message"),
        Message(role="assistant", content="earlier assistant message"),
        Message(role="user", content="current request"),
    ]
    runner = ToolLoopAgentRunner()
    runner.run_context = ContextWrapper(context=None, messages=messages)
    original_contexts = [message.model_dump() for message in messages]

    contexts = runner._build_tool_requery_context(["test_tool"])

    assert contexts[:-1] == original_contexts
    assert contexts[-1]["role"] == "user"
    assert "test_tool" in contexts[-1]["content"]
    assert [message.model_dump() for message in messages] == original_contexts


@pytest.mark.asyncio
async def test_follow_up_accepted_when_active_and_not_stopping(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-up is accepted when runner is active and stop is not requested."""

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )


@pytest.mark.asyncio
async def test_large_tool_result_is_spilled_to_file_and_replaced_with_read_notice(
    tmp_path,
):
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    read_tool = FunctionTool(
        name="astrbot_file_read_tool",
        description="read file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=AsyncMock(),
    )
    tool_set = ToolSet(tools=[tool, read_tool])
    provider = SingleToolThenFinalProvider(tool.name, {"query": "large"})
    request = ProviderRequest(prompt="run tool", func_tool=tool_set, contexts=[])
    runner = ToolLoopAgentRunner()

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=cast(
            Any,
            LargeTextToolExecutor.from_text(_make_large_tool_result_text()),
        ),
        agent_hooks=MockHooks(),
        streaming=False,
        tool_result_overflow_dir=str(tmp_path),
        read_tool=read_tool,
    )

    responses = []
    async for response in runner.step_until_done(3):
        responses.append(response)

    tool_messages = [m for m in runner.run_context.messages if m.role == "tool"]
    assert len(tool_messages) == 1
    tool_message_content = str(tool_messages[0].content)
    assert "xxxxxxxxxx" in tool_message_content
    assert "Truncated tool output preview shown above." in tool_message_content
    assert "The tool output was too large to include directly" in tool_message_content
    assert "`astrbot_file_read_tool`" in tool_message_content
    assert "Use `astrbot_file_read_tool` to inspect it." in tool_message_content

    overflow_files = list(Path(tmp_path).glob("call_large_result_*.txt"))
    assert len(overflow_files) == 1
    assert (
        overflow_files[0].read_text(encoding="utf-8") == _make_large_tool_result_text()
    )
    assert str(overflow_files[0]) in tool_message_content

    llm_results = [resp for resp in responses if resp.type == "llm_result"]
    assert llm_results


@pytest.mark.asyncio
async def test_large_tool_result_keeps_preview_when_spill_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    tool = FunctionTool(
        name="test_tool",
        description="测试工具",
        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
        handler=AsyncMock(),
    )
    read_tool = FunctionTool(
        name="astrbot_file_read_tool",
        description="read file",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        handler=AsyncMock(),
    )
    tool_set = ToolSet(tools=[tool, read_tool])
    provider = SingleToolThenFinalProvider(tool.name, {"query": "large"})
    request = ProviderRequest(prompt="run tool", func_tool=tool_set, contexts=[])
    runner = ToolLoopAgentRunner()

    async def _raise_spill_error(*, tool_call_id: str, content: str) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(runner, "_write_tool_result_overflow_file", _raise_spill_error)

    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=cast(
            Any,
            LargeTextToolExecutor.from_text(_make_large_tool_result_text()),
        ),
        agent_hooks=MockHooks(),
        streaming=False,
        tool_result_overflow_dir=str(tmp_path),
        read_tool=read_tool,
    )

    async for _ in runner.step_until_done(3):
        pass

    tool_messages = [m for m in runner.run_context.messages if m.role == "tool"]
    assert len(tool_messages) == 1
    tool_message_content = str(tool_messages[0].content)
    assert "xxxxxxxxxx" in tool_message_content
    assert "Tool output exceeded the inline result limit" in tool_message_content
    assert "disk full" in tool_message_content


@pytest.mark.asyncio
async def test_follow_up_rejected_when_stop_requested(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-up is rejected when stop has been requested."""

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Request stop
    runner.request_stop()
    assert runner._is_stop_requested() is True

    ticket = runner.follow_up(message_text="follow-up after stop")

    assert ticket is None, "Follow-up should be rejected after stop is requested"
    assert len(runner._pending_follow_ups) == 0


@pytest.mark.asyncio
async def test_follow_up_rejected_when_runner_done(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-up is rejected when runner is done."""

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Run to completion
    async for _ in runner.step_until_done(10):
        pass

    # Runner should be done
    assert runner.done()

    ticket = runner.follow_up(message_text="follow-up after done")

    assert ticket is None, "Follow-up should be rejected when runner is done"


@pytest.mark.asyncio
async def test_follow_up_rejected_after_stop_before_tool_call(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-ups submitted after stop are not merged into tool results."""

    mock_event = MockEvent("test:FriendMessage:stop_race", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Add a follow-up before stop
    ticket_before_stop = runner.follow_up(message_text="before stop")
    assert ticket_before_stop is not None

    # Request stop
    runner.request_stop()

    # Try to add a follow-up after stop
    ticket_after_stop = runner.follow_up(message_text="after stop")
    assert ticket_after_stop is None, "Follow-up after stop should be rejected"

    # Verify only the pre-stop follow-up is in the queue
    assert len(runner._pending_follow_ups) == 1
    assert runner._pending_follow_ups[0].text == "before stop"


@pytest.mark.asyncio
async def test_follow_up_merged_into_tool_result_before_stop(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that follow-ups queued before stop are merged into tool results."""

    mock_event = MockEvent("test:FriendMessage:merge_before_stop", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Queue follow-ups before stop
    ticket1 = runner.follow_up(message_text="follow up 1 before stop")
    ticket2 = runner.follow_up(message_text="follow up 2 before stop")
    assert ticket1 is not None
    assert ticket2 is not None

    # Run the agent step (should execute tool and merge follow-ups)
    async for _ in runner.step():
        pass

    # Verify follow-ups were merged into tool result
    assert provider_request.tool_calls_result is not None
    assert isinstance(provider_request.tool_calls_result, list)
    assert provider_request.tool_calls_result
    tool_result = str(
        provider_request.tool_calls_result[0].tool_calls_result[0].content
    )

    # Should contain the follow-up notice
    assert "SYSTEM NOTICE" in tool_result
    assert "follow up 1 before stop" in tool_result
    assert "follow up 2 before stop" in tool_result

    # Tickets should be marked as consumed
    assert ticket1.consumed is True
    assert ticket2.consumed is True


@pytest.mark.asyncio
async def test_follow_up_rejected_and_runner_stops_without_execution(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Test that when stop is requested before execution, follow-ups are rejected and runner stops gracefully."""

    mock_event = MockEvent("test:FriendMessage:stop_before_execution", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Request stop before any execution (simulates /stop command received at start)
    runner.request_stop()
    assert runner._is_stop_requested() is True

    # Try to add follow-up after stop (should be rejected)
    ticket_after = runner.follow_up(message_text="follow-up after stop")
    assert ticket_after is None, "Post-stop follow-up should be rejected"

    # Verify queue is empty
    assert len(runner._pending_follow_ups) == 0

    # Run the agent step - should stop immediately without executing tools
    async for response in runner.step():
        # Should yield an aborted response
        if response.type == "aborted":
            break

    # Verify runner stopped gracefully
    assert runner.done()
    assert runner.was_aborted()
    final_resp = runner.get_final_llm_resp()
    assert final_resp is not None
    assert final_resp.completion_text == runner.USER_INTERRUPTION_MESSAGE
    assert [message.role for message in runner.run_context.messages[-2:]] == [
        "user",
        "assistant",
    ]

    # No tool execution should have occurred
    assert provider_request.tool_calls_result is None


@pytest.mark.asyncio
async def test_follow_up_after_stop_not_merged_into_tool_result(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """Regression test for issue #6626: verify post-stop follow-ups are not injected into tool results.

    This test simulates the race condition where:
    1. Runner is active and executing tools
    2. A follow-up is queued (should be included in tool result)
    3. Stop is requested
    4. Another follow-up is attempted (should be rejected)
    5. Tool execution completes and merges follow-ups into result

    The key assertion is that only pre-stop follow-ups are merged into the tool result.
    """

    mock_event = MockEvent("test:FriendMessage:regression_6626", "u1")
    run_context = ContextWrapper(context=MockAgentContext(mock_event))

    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=run_context,
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Add a follow-up before stop (should be included in tool result)
    ticket_before = runner.follow_up(message_text="valid before stop")
    assert ticket_before is not None
    assert ticket_before in runner._pending_follow_ups

    # Request stop (simulates /stop command during active execution)
    runner.request_stop()
    assert runner._is_stop_requested() is True

    # Try to add follow-up after stop (should be rejected)
    ticket_after = runner.follow_up(message_text="invalid after stop")
    assert ticket_after is None, "Post-stop follow-up should be rejected"

    # Verify queue only contains pre-stop follow-up
    assert len(runner._pending_follow_ups) == 1
    assert runner._pending_follow_ups[0].text == "valid before stop"

    # Run the agent step - this will execute tool and merge follow-ups into result
    async for response in runner.step():
        # The runner should execute tools and then stop
        pass

    # Verify tool result was created with follow-up merged
    # Note: When stop is requested, the tool may or may not execute depending on timing.
    # The key assertion is that IF tool_calls_result exists, it only contains pre-stop follow-ups.
    if provider_request.tool_calls_result is not None:
        assert isinstance(provider_request.tool_calls_result, list)
        assert provider_request.tool_calls_result
        tool_result = str(
            provider_request.tool_calls_result[0].tool_calls_result[0].content
        )

        # Should contain the pre-stop follow-up
        assert "valid before stop" in tool_result

        # Should NOT contain the post-stop follow-up
        assert "invalid after stop" not in tool_result
        assert "after stop" not in tool_result or "after stop" in "valid before stop"

        # Ticket should be marked as consumed (merged into tool result)
        assert ticket_before.consumed is True
    else:
        # If tool execution was aborted by stop, the ticket should still be resolved
        # but not consumed (since there was no tool call to merge into)
        assert ticket_before.resolved.is_set()


if __name__ == "__main__":
    # 运行测试
    pytest.main([__file__, "-v"])


@pytest.mark.asyncio
async def test_unconsumed_follow_up_texts_lists_pending_tickets(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """unconsumed_follow_up_texts returns (seq, text) for pending tickets only."""
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    t1 = runner.follow_up(message_text="add a constraint")
    t2 = runner.follow_up(message_text="also check edge cases")
    assert t1 is not None and t2 is not None
    assert runner.unconsumed_follow_up_texts() == [
        (t1.seq, "add a constraint"),
        (t2.seq, "also check edge cases"),
    ]
    runner._consume_follow_up_notice()
    assert runner.unconsumed_follow_up_texts() == []


@pytest.mark.asyncio
async def test_all_follow_up_texts_includes_consumed_and_pending(
    runner, mock_provider, provider_request, mock_tool_executor, mock_hooks
):
    """all_follow_up_texts reports every accepted follow-up, consumed or not."""
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    t1 = runner.follow_up(message_text="first")
    runner._consume_follow_up_notice()  # t1 now consumed
    t2 = runner.follow_up(message_text="second")  # still pending
    assert t1 is not None and t2 is not None
    assert runner.all_follow_up_texts() == [(t1.seq, "first"), (t2.seq, "second")]
    assert runner.unconsumed_follow_up_texts() == [(t2.seq, "second")]


@pytest.mark.asyncio
async def test_step_reports_context_compression(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """A compression during the step is announced to the caller.

    The notice must be emitted before the LLM request so the webchat UI can
    explain the shape of the answer while the user is still waiting.
    """
    provider = MockProvider()
    provider.max_calls_before_normal_response = 0
    provider.provider_config["max_context_tokens"] = 100
    provider_request.contexts = [
        {"role": "user", "content": "u" * 300},
        {"role": "assistant", "content": "a" * 300},
    ]
    provider_request.prompt = "p" * 50

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    responses = [response async for response in runner.step()]

    notices = [
        response for response in responses if response.type == "context_compression"
    ]
    assert len(notices) == 1
    chain = notices[0].data["chain"]
    assert chain.type == "context_compression"
    report = chain.chain[0].data
    assert report["strategy"] == "truncate_by_turns"
    assert report["tokens_before"] > report["tokens_after"]
    # The notice precedes the answer it belongs to.
    assert responses.index(notices[0]) < next(
        index
        for index, response in enumerate(responses)
        if response.type == "llm_result"
    )


@pytest.mark.asyncio
async def test_step_omits_context_compression_when_under_limit(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """No compression means no notice, so the UI is never told a lie."""
    provider = MockProvider()
    provider.max_calls_before_normal_response = 0
    provider.provider_config["max_context_tokens"] = 100000

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    responses = [response async for response in runner.step()]

    assert not [
        response for response in responses if response.type == "context_compression"
    ]


@pytest.mark.asyncio
async def test_compress_threshold_above_window_falls_back_to_ratio(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """A compression threshold above the model window can never fire in time."""
    provider = MockProvider()
    provider.provider_config.update(
        {
            "max_context_tokens": 100000,
            "compress_threshold_tokens": 200000,
        }
    )

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    # Treated as misconfigured: the ratio-based trigger takes over.
    assert runner.request_context_manager_config.compress_threshold_tokens == 0
    assert runner.request_context_manager_config.max_context_tokens == 100000


@pytest.mark.asyncio
async def test_compress_threshold_within_window_is_kept(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """A threshold inside the model window is used as configured."""
    provider = MockProvider()
    provider.provider_config.update(
        {
            "max_context_tokens": 100000,
            "compress_threshold_tokens": 50000,
        }
    )

    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    assert runner.request_context_manager_config.compress_threshold_tokens == 50000


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["sdk", "chat"])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("recovery_rounds", [0, 2])
async def test_step_notices_reach_model_once_per_threshold(
    runner,
    mock_provider,
    provider_request,
    mock_tool_executor,
    mock_hooks,
    entrypoint,
    streaming,
    recovery_rounds,
    monkeypatch,
):
    snapshots = []
    original_chat = mock_provider.text_chat
    # Continue requesting tools after exhaustion to exercise local denial recovery.
    mock_provider.max_calls_before_normal_response = 128 + recovery_rounds

    async def chat_with_two_tools(**kwargs):
        snapshots.append([message.model_dump() for message in kwargs["contexts"]])
        response = await original_chat(**kwargs)
        if response.tools_call_name:
            response.tools_call_name *= 2
            response.tools_call_args *= 2
            response.tools_call_ids = [
                f"call_{mock_provider.call_count}_a",
                f"call_{mock_provider.call_count}_b",
            ]
        return response

    monkeypatch.setattr(mock_provider, "text_chat", chat_with_two_tools)
    event = MagicMock()
    event.is_stopped.return_value = False
    event.get_extra.return_value = None
    event.get_platform_name.return_value = "test"
    event.get_platform_id.return_value = "test"
    event.send = AsyncMock()
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=SimpleNamespace(event=event)),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=streaming,
    )

    # Simulate compaction that drops old notices while retaining the latest tool round.
    async def replace_context(messages, **kwargs):
        return [messages[0], *messages[-3:]] if len(messages) > 4 else list(messages)

    runner.request_context_manager.process = AsyncMock(side_effect=replace_context)
    if entrypoint == "sdk":
        responses = runner.step_until_done(128)
    else:
        # Bootstrap the public API first, as the application does, to avoid import cycles.
        import astrbot.api  # noqa: F401
        from astrbot.core.astr_agent_run_util import run_agent

        responses = run_agent(runner, max_step=128)
    async for _ in responses:
        pass

    assert mock_provider.call_count == 129 + recovery_rounds
    assert runner.req.func_tool is not None
    assert runner.req.denied_tools == set(runner.req.func_tool.names())
    assert runner.done()
    tools = [
        m for result in runner.req.tool_calls_result for m in result.tool_calls_result
    ]
    assert len(tools) == 256 + 2 * recovery_rounds
    assert all("Permission denied" in str(m.content) for m in tools[256:])
    for percent, step, remaining in [(80, 103, 25), (90, 116, 12), (95, 122, 6)]:
        marker = f"[SYSTEM NOTICE: Agent step budget {percent}%]"
        matches = [m for m in tools if marker in str(m.content)]
        assert len(matches) == 1
        assert matches[0].tool_call_id == f"call_{step}_b"
        assert f"Remaining steps: {remaining}." in str(matches[0].content)
        assert not any(marker in str(m) for m in snapshots[step - 1])
        assert any(marker in str(m) for m in snapshots[step])
    assert "Remaining steps: 0." in str(tools[255].content)
    assert "tool-call round limit in AstrBot WebUI" in str(tools[255].content)
    assert any(
        "tool-call round limit in AstrBot WebUI" in str(m) for m in snapshots[128]
    )
    assert runner.request_context_manager.process.await_count == 129 + recovery_rounds


@pytest.mark.asyncio
@pytest.mark.parametrize("max_steps", [1, 15, 16])
async def test_small_step_budgets_and_reset(
    runner,
    mock_provider,
    provider_request,
    mock_tool_executor,
    mock_hooks,
    max_steps,
):
    mock_provider.max_calls_before_normal_response = max_steps
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
    )
    async for _ in runner.step_until_done(max_steps):
        pass
    tools = [m for m in runner.run_context.messages if m.role == "tool"]
    for percent in (80, 90, 95):
        assert sum(
            f"[SYSTEM NOTICE: Agent step budget {percent}%]" in str(m.content)
            for m in tools
        ) == (1 if max_steps >= 16 else 0)
    assert "tool-call round limit in AstrBot WebUI" in str(tools[-1].content)
    assert mock_provider.call_count == max_steps + 1
    assert runner._step_budget_notified
    await runner.reset(
        provider=mock_provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
    )
    assert runner._step_budget_used == 0
    assert runner._step_budget_notified == set()


class PairingProvider(MockProvider):
    """Record immutable request snapshots and replay controlled responses."""

    def __init__(self, responses=(), provider_id="pairing"):
        super().__init__()
        self.provider_config["id"] = provider_id
        self.responses = list(responses)
        self.received_contexts = []

    async def text_chat(self, **kwargs):
        self.call_count += 1
        self.received_contexts.append(copy.deepcopy(kwargs["contexts"]))
        if self.responses:
            return self.responses.pop(0)
        return LLMResponse(role="assistant", completion_text="finished")


class PairingToolExecutor:
    """Yield controlled results while recording actual execution counts."""

    def __init__(self, outputs=None, *, wait_after_yield=False):
        self.outputs = outputs or {}
        self.calls = []
        self.wait_after_yield = wait_after_yield
        self.waiting = asyncio.Event()
        self.proceed = asyncio.Event()
        self.closed = asyncio.Event()

    async def execute(self, tool, run_context, **kwargs):
        self.calls.append(tool.name)
        try:
            for output in self.outputs.get(tool.name, []):
                yield output
                if self.wait_after_yield:
                    self.waiting.set()
                    await self.proceed.wait()
        finally:
            self.closed.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "scenario", ["partial", "all-missing", "multi-yield", "media-error"]
)
async def test_pairing_actual_tool_loop(streaming, scenario):
    from mcp.types import AudioContent, CallToolResult, ImageContent, TextContent

    def text_result(text):
        return CallToolResult(content=[TextContent(type="text", text=text)])

    outputs = {"tool_a": [text_result("real A")], "tool_b": []}
    if scenario == "all-missing":
        outputs = {}
    elif scenario == "multi-yield":
        outputs["tool_a"] = [
            text_result("first"),
            text_result("same"),
            text_result("same"),
            text_result("last"),
        ]
    elif scenario == "media-error":
        outputs["tool_a"] = [
            CallToolResult(
                content=[
                    TextContent(type="text", text="first evidence"),
                    ImageContent(type="image", data="Zmlyc3Q=", mimeType="image/png"),
                ]
            ),
            CallToolResult(
                content=[
                    AudioContent(type="audio", data="YXVkaW8=", mimeType="audio/wav"),
                    TextContent(type="text", text="last evidence"),
                    ImageContent(type="image", data="bGFzdA==", mimeType="image/png"),
                ],
                isError=True,
                structuredContent={"outcome": "failed"},
                _meta={"evidence_id": "known-execution"},
            ),
        ]
    provider = PairingProvider(
        [
            LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["tool_a", "tool_b"],
                tools_call_args=[{}, {}],
                tools_call_ids=["A", "B"],
            )
        ]
    )
    executor = PairingToolExecutor(outputs)
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="run tools",
            func_tool=ToolSet(
                tools=[
                    FunctionTool(
                        name=name,
                        description=name,
                        parameters={"type": "object", "properties": {}},
                        handler=AsyncMock(),
                    )
                    for name in ("tool_a", "tool_b")
                ]
            ),
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=executor,
        agent_hooks=MockHooks(),
        streaming=streaming,
    )
    async for _ in runner.step_until_done(3):
        pass
    assert provider.call_count == 2
    assert executor.calls == ["tool_a", "tool_b"]
    results = {
        message.tool_call_id: message
        for message in provider.received_contexts[1]
        if message.role == "tool"
    }
    assert list(results) == ["A", "B"]
    assert (
        len(
            [
                message
                for message in provider.received_contexts[1]
                if message.role == "tool"
            ]
        )
        == 2
    )
    assert "execution status is unknown" in results["B"].content
    if scenario == "partial":
        assert results["A"].content == "real A"
    elif scenario == "all-missing":
        assert "execution status is unknown" in results["A"].content
    elif scenario == "multi-yield":
        assert results["A"].content == "first\n\nsame\n\nsame\n\nlast"
    else:
        content = results["A"].content
        assert isinstance(content, list)
        texts = "\n".join(part.text for part in content if part.type == "text")
        assert texts.index("first evidence") < texts.index("last evidence")
        assert "Tool result status: error" in texts
        assert '"outcome": "failed"' in texts
        assert "known-execution" not in texts
        assert [part.audio_url.url for part in content if part.type == "audio_url"] == [
            "data:audio/wav;base64,YXVkaW8="
        ]
        images = [
            part.image_url.url
            for message in provider.received_contexts[1]
            if message.role == "user" and isinstance(message.content, list)
            for part in message.content
            if part.type == "image_url"
        ]
        assert images == [
            "data:image/png;base64,Zmlyc3Q=",
            "data:image/png;base64,bGFzdA==",
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "scenario",
    [
        "partial",
        "reversed",
        "reused-id",
        "user-boundary",
        "batch-boundary",
        "duplicate",
        "orphan",
    ],
)
async def test_pairing_historical_requests_preserve_original_records(
    streaming, scenario
):
    def calls(ids):
        return {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "probe", "arguments": "{}"},
                }
                for call_id in ids
            ],
        }

    def result(call_id, text):
        return {
            "role": "tool",
            "tool_call_id": call_id,
            "content": text,
        }

    if scenario == "partial":
        history = [calls(["A", "B"]), result("A", "real A")]
        expected = [("A", "real A"), ("B", None)]
    elif scenario == "reversed":
        history = [calls(["A", "B"]), result("B", "real B"), result("A", "real A")]
        expected = [("B", "real B"), ("A", "real A")]
    elif scenario == "reused-id":
        history = [
            calls(["A"]),
            result("A", "first"),
            calls(["A"]),
            result("A", "second"),
        ]
        expected = [("A", "first"), ("A", "second")]
    elif scenario == "user-boundary":
        history = [
            calls(["A"]),
            {"role": "user", "content": "new request"},
            result("A", "late"),
        ]
        expected = [("A", None)]
    elif scenario == "batch-boundary":
        history = [
            calls(["A"]),
            calls(["B"]),
            result("A", "late"),
            result("B", "real B"),
        ]
        expected = [("A", None), ("B", "real B")]
    elif scenario == "duplicate":
        history = [calls(["A"]), result("A", "same"), result("A", "same")]
        expected = [("A", "same")]
    else:
        history = [result("orphan", "saved record")]
        expected = []
    history.insert(0, {"role": "user", "content": "original request"})
    original = copy.deepcopy(history)
    provider = PairingProvider()
    executor = PairingToolExecutor()
    runner = ToolLoopAgentRunner()
    request = ProviderRequest(prompt=None, contexts=history)
    await runner.reset(
        provider=provider,
        request=request,
        run_context=ContextWrapper(context=None),
        tool_executor=executor,
        agent_hooks=MockHooks(),
        streaming=streaming,
    )
    async for _ in runner.step_until_done(1):
        pass
    assert provider.call_count == 1
    results = [
        message for message in provider.received_contexts[0] if message.role == "tool"
    ]
    assert len(results) == len(expected)
    for message, (call_id, text) in zip(results, expected):
        assert message.tool_call_id == call_id
        if text is None:
            assert "execution status is unknown" in message.content
        else:
            assert message.content == text
    assert executor.calls == []
    assert request.contexts == original
    assert [message.model_dump() for message in runner.run_context.messages[:-1]] == [
        Message.model_validate(message).model_dump() for message in original
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "invalid", ["conflict", "duplicate-call", "missing-call", "missing-result"]
)
async def test_pairing_protocol_error_blocks_all_providers(streaming, invalid):
    call_ids = (
        ["A", "A"]
        if invalid == "duplicate-call"
        else [""]
        if invalid == "missing-call"
        else ["A"]
    )
    history = [
        {"role": "user", "content": "old request"},
        {"role": "assistant", "content": "old reply"},
        {"role": "user", "content": "current request"},
        {
            "role": "assistant",
            "tool_calls": [
                {"id": call_id, "function": {"name": "probe", "arguments": "{}"}}
                for call_id in call_ids
            ],
        },
        {
            "role": "tool",
            "tool_call_id": None if invalid == "missing-result" else "A",
            "content": "first",
        },
    ]
    if invalid == "conflict":
        history.append({"role": "tool", "tool_call_id": "A", "content": "conflict"})
    primary = PairingProvider(provider_id="primary")
    fallback = PairingProvider(provider_id="fallback")
    executor = PairingToolExecutor()
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=primary,
        request=ProviderRequest(prompt=None, contexts=history),
        run_context=ContextWrapper(context=None),
        tool_executor=executor,
        agent_hooks=MockHooks(),
        streaming=streaming,
        fallback_providers=[fallback],
    )
    with pytest.raises(ToolProtocolIntegrityError):
        async for _ in runner.step_until_done(1):
            pass
    assert primary.call_count == fallback.call_count == 0
    assert executor.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", [False, True])
async def test_pairing_waits_for_execution_end_and_honors_stop(stop):
    from mcp.types import CallToolResult, TextContent

    provider = PairingProvider(
        [
            LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["probe"],
                tools_call_args=[{}],
                tools_call_ids=["A"],
            )
        ]
    )
    executor = PairingToolExecutor(
        {
            "probe": [
                CallToolResult(content=[TextContent(type="text", text="first")]),
                CallToolResult(content=[TextContent(type="text", text="last")]),
            ]
        },
        wait_after_yield=True,
    )
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="execute",
            func_tool=ToolSet(
                tools=[
                    FunctionTool(
                        name="probe",
                        description="probe",
                        parameters={"type": "object", "properties": {}},
                        handler=AsyncMock(),
                    )
                ]
            ),
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=executor,
        agent_hooks=MockHooks(),
    )

    async def consume():
        async for _ in runner.step_until_done(3):
            pass

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(executor.waiting.wait(), timeout=3)
        assert provider.call_count == 1
        assert not executor.closed.is_set()
        if stop:
            runner.request_stop()
        else:
            executor.proceed.set()
        await asyncio.wait_for(task, timeout=3)
        assert executor.calls == ["probe"]
        assert executor.closed.is_set()
        assert provider.call_count == (1 if stop else 2)
        if not stop:
            result = next(
                message
                for message in provider.received_contexts[1]
                if message.role == "tool"
            )
            assert result.content == "first\n\nlast"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["duplicate", "missing", "count-mismatch"])
async def test_pairing_invalid_live_plan_never_executes_tools(invalid):
    ids = (
        ["A", "A"]
        if invalid == "duplicate"
        else ["A"]
        if invalid == "count-mismatch"
        else ["A", ""]
    )
    provider = PairingProvider(
        [
            LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["probe", "probe"],
                tools_call_args=[{}, {}],
                tools_call_ids=ids,
            )
        ]
    )
    executor = PairingToolExecutor()
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="execute",
            func_tool=ToolSet(
                tools=[
                    FunctionTool(
                        name="probe",
                        description="probe",
                        parameters={"type": "object", "properties": {}},
                        handler=AsyncMock(),
                    )
                ]
            ),
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=executor,
        agent_hooks=MockHooks(),
    )
    with pytest.raises(ToolProtocolIntegrityError):
        async for _ in runner.step_until_done(3):
            pass
    assert provider.call_count == 1
    assert executor.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [False, True])
async def test_pairing_retains_authoritative_execution_evidence(unknown):
    from mcp.types import CallToolResult, TextContent

    from astrbot.core.agent_team_execution import (
        CheckpointRecoveryError,
        NodeExecutionBinding,
        current_team_execution,
    )

    checkpoints = []
    records = []

    async def save_checkpoint(checkpoint):
        checkpoints.append(copy.deepcopy(checkpoint))

    async def record_process(record_id, kind, data):
        records.append((record_id, kind, copy.deepcopy(data)))

    class EvidenceExecutor(PairingToolExecutor):
        async def execute(self, tool, run_context, **kwargs):
            self.calls.append(tool.name)
            yield CallToolResult(
                content=[TextContent(type="text", text="partial")],
                _meta={"execution_id": "kept-in-raw-record"},
            )
            if unknown:
                raise RuntimeError("execution outcome is unknown")
            yield CallToolResult(content=[TextContent(type="text", text="last")])

    binding = NodeExecutionBinding(
        run_id="run",
        team_id="team",
        member_id="member",
        node_id=None,
        umo="test:pairing",
        owner_username="owner",
        config_id=None,
        save_checkpoint=save_checkpoint,
        record_process=record_process,
    )
    provider = PairingProvider(
        [
            LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["probe"],
                tools_call_args=[{}],
                tools_call_ids=["A"],
            )
        ]
    )
    executor = EvidenceExecutor()
    request = ProviderRequest(
        prompt="execute",
        func_tool=ToolSet(
            tools=[
                FunctionTool(
                    name="probe",
                    description="probe",
                    parameters={"type": "object", "properties": {}},
                    handler=AsyncMock(),
                )
            ]
        ),
    )
    token = current_team_execution.set(binding)
    try:
        runner = ToolLoopAgentRunner()
        await runner.reset(
            provider=provider,
            request=request,
            run_context=ContextWrapper(context=None),
            tool_executor=executor,
            agent_hooks=MockHooks(),
        )
        if unknown:
            with pytest.raises(CheckpointRecoveryError):
                async for _ in runner.step_until_done(3):
                    pass
            saved = copy.deepcopy(checkpoints[-1])
            assert saved["tool_calls"][0]["status"] == "unknown"
            binding.checkpoint = saved
            restored_provider = PairingProvider()
            restored_executor = PairingToolExecutor()
            restored = ToolLoopAgentRunner()
            await restored.reset(
                provider=restored_provider,
                request=request,
                run_context=ContextWrapper(context=None),
                tool_executor=restored_executor,
                agent_hooks=MockHooks(),
            )
            with pytest.raises(CheckpointRecoveryError):
                async for _ in restored.step_until_done(3):
                    pass
            assert restored_provider.call_count == 0
            assert restored_executor.calls == []
            assert binding.checkpoint == saved
        else:
            async for _ in runner.step_until_done(3):
                pass
            applied = next(
                checkpoint
                for checkpoint in checkpoints
                if checkpoint["phase"] == "tools_applied"
            )
            call = applied["tool_calls"][0]
            assert call["status"] == "applied"
            assert [raw["content"][0]["text"] for raw in call["raw_results"]] == [
                "partial",
                "last",
            ]
            assert len(call["protocol_results"]) == 2
            assert call["raw_results"][0]["meta"] == {
                "execution_id": "kept-in-raw-record"
            }
            assert call["context_position"] == 2
            visible = [
                message
                for message in provider.received_contexts[1]
                if message.role == "tool"
            ]
            assert len(visible) == 1
            assert visible[0].content == "partial\n\nlast"
            assert [
                data["raw_result"]["content"][0]["text"]
                for _, kind, data in records
                if kind == "tool_result" and data.get("raw_result")
            ] == ["partial", "last"]
        assert executor.calls == ["probe"]
    finally:
        current_team_execution.reset(token)


@pytest.mark.asyncio
async def test_pairing_unsafe_live_result_fails_before_next_request():
    from mcp.types import CallToolResult, TextContent

    provider = PairingProvider(
        [
            LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["probe"],
                tools_call_args=[{}],
                tools_call_ids=["A"],
            )
        ]
    )
    executor = PairingToolExecutor(
        {
            "probe": [
                CallToolResult(content=[TextContent(type="text", text="first")]),
                CallToolResult(
                    content=[TextContent(type="text", text="last")],
                    structuredContent={"unrepresentable": object()},
                ),
            ]
        }
    )
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="execute",
            func_tool=ToolSet(
                tools=[
                    FunctionTool(
                        name="probe",
                        description="probe",
                        parameters={"type": "object", "properties": {}},
                        handler=AsyncMock(),
                    )
                ]
            ),
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=executor,
        agent_hooks=MockHooks(),
    )
    with pytest.raises(ToolProtocolIntegrityError, match="represented safely"):
        async for _ in runner.step_until_done(3):
            pass
    assert provider.call_count == 1
    assert executor.calls == ["probe"]


REPEATED_REASONING = ("OK.\nLet me write.\nLet me go.\nLet me go.\n") * 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("loop_attempts", "stop_on_retry"), [(1, False), (4, False), (4, True)]
)
async def test_streaming_reasoning_loop_retries_the_same_request(
    runner,
    provider_request,
    mock_tool_executor,
    mock_hooks,
    loop_attempts,
    stop_on_retry,
):
    requests, closed = [], []

    class LoopProvider(MockProvider):
        async def text_chat_stream(self, **kwargs):
            attempt = len(requests)
            assert closed == list(range(attempt))
            requests.append(kwargs)
            try:
                if attempt < loop_attempts:
                    period = "Check the same configuration and restart the reasoning. "
                    offset = 0
                    while True:
                        delta = (period * 2)[offset : offset + 15]
                        offset = (offset + len(delta)) % len(period)
                        yield LLMResponse(
                            role="assistant", is_chunk=True, reasoning_content=delta
                        )
                else:
                    yield LLMResponse(role="assistant", completion_text="Finished.")
            finally:
                closed.append(attempt)

    await runner.reset(
        provider=LoopProvider(),
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=True,
    )

    notices = []
    async with asyncio.timeout(5):
        async for event in runner.step():
            if event.type in ("reasoning_loop_retry", "reasoning_loop_failed"):
                notices.append(event.data["chain"].chain[0].data)
                if stop_on_retry:
                    runner.request_stop()

    if stop_on_retry:
        assert len(requests) == 1
        assert closed == [0]
        assert notices == [{"status": "retry", "retry": 1, "max_retries": 3}]
        assert runner.was_aborted()
        return

    retries = min(loop_attempts, 3)
    assert len(requests) == 1 + retries
    assert all(request == requests[0] for request in requests)
    assert all(not request["abort_signal"].is_set() for request in requests)
    assert notices[:retries] == [
        {"status": "retry", "retry": index, "max_retries": 3}
        for index in range(1, retries + 1)
    ]
    assert all(
        not isinstance(part, ThinkPart)
        for item in runner.run_context.messages
        if isinstance(item.content, list)
        for part in item.content
    )
    final = runner.get_final_llm_resp()
    assert final is not None
    if loop_attempts == 4:
        assert closed == [0, 1, 2, 3]
        assert notices[3:] == [{"status": "failed", "retry": 3, "max_retries": 3}]
        assert final.role == "err"
    else:
        assert closed == [0, 1]
        assert notices[1:] == []
        assert final.completion_text == "Finished."


@pytest.mark.asyncio
async def test_build_think_part_sanitizes_repetition():
    runner = object.__new__(ToolLoopAgentRunner)
    runner.provider = SimpleNamespace(provider_config={})
    response = LLMResponse(
        role="assistant",
        reasoning_content=REPEATED_REASONING,
    )

    part = await runner._build_think_part(response)

    assert isinstance(part, ThinkPart)
    assert part.think.count("Let me go.") == 2
    assert "[context sanitizer:" in part.think


@pytest.mark.asyncio
async def test_build_think_part_keeps_encrypted_reasoning():
    runner = object.__new__(ToolLoopAgentRunner)
    runner.provider = SimpleNamespace(provider_config={})
    response = LLMResponse(
        role="assistant",
        reasoning_content=REPEATED_REASONING,
        reasoning_signature="signed-state",
    )

    part = await runner._build_think_part(response)

    assert part.think == REPEATED_REASONING
    assert part.encrypted == "signed-state"


@pytest.mark.asyncio
async def test_build_think_part_respects_provider_switch():
    runner = object.__new__(ToolLoopAgentRunner)
    runner.provider = SimpleNamespace(
        provider_config={"context_sanitizer": {"enabled": False}}
    )
    response = LLMResponse(
        role="assistant",
        reasoning_content=REPEATED_REASONING,
    )

    part = await runner._build_think_part(response)

    assert part.think == REPEATED_REASONING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "signature", "expect_log"),
    [(True, None, True), (False, None, False), (True, "signed-state", False)],
)
async def test_build_think_part_observes_approximate_loops(
    monkeypatch, enabled, signature, expect_log
):
    log_info = MagicMock()
    monkeypatch.setattr("astrbot.core.agent.context.repetition.logger.info", log_info)
    runner = object.__new__(ToolLoopAgentRunner)
    runner.provider = SimpleNamespace(
        provider_config={"context_sanitizer": {"enabled": enabled}}
    )
    reasoning = (
        "Before proceeding, verify the configuration file with the current validation settings. "
        "Please verify the configuration file with the current validation settings before proceeding. "
        "Now verify the configuration file with the current validation settings before proceeding."
    )

    part = await runner._build_think_part(
        LLMResponse(
            role="assistant", reasoning_content=reasoning, reasoning_signature=signature
        )
    )

    assert part.think == reasoning
    assert part.encrypted == signature
    if expect_log:
        log_info.assert_called_once()
        message, *values = log_info.call_args.args
        assert "suspected n-gram reasoning loop" in message
        assert values[:4] == [1, 0, len(reasoning), len(reasoning)]
        assert "verify" not in message
    else:
        log_info.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_first_request_sanitizes_loaded_reasoning(
    runner, mock_tool_executor, mock_hooks, monkeypatch, enabled
):
    observer = MagicMock()
    monkeypatch.setattr("astrbot.core.agent.context.repetition.observe_loop", observer)
    provider = PairingProvider()
    provider.provider_config["context_sanitizer"] = {"enabled": enabled}
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="Continue",
            contexts=[
                {"role": "user", "content": "Previous request"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "think", "think": REPEATED_REASONING},
                        {"type": "text", "text": "Previous reply"},
                    ],
                },
            ],
        ),
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step():
        pass

    message = next(
        msg for msg in provider.received_contexts[0] if msg.role == "assistant"
    )
    think, reply = message.content
    if enabled:
        assert think.think.count("Let me go.") == 2
    else:
        assert think.think == REPEATED_REASONING
    assert reply.text == "Previous reply"
    observer.assert_not_called()


class RepeatedReasoningProvider(MockProvider):
    """Return a plain assistant response carrying repeated reasoning."""

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        return LLMResponse(
            role="assistant",
            completion_text="done",
            reasoning_content=REPEATED_REASONING,
            usage=TokenUsage(input_other=10, output=5),
        )


class RepeatedReasoningToolProvider(MockProvider):
    """Return one tool call with repeated reasoning, then a plain response."""

    async def text_chat(self, **kwargs) -> LLMResponse:
        self.call_count += 1
        if self.call_count == 1:
            return LLMResponse(
                role="assistant",
                completion_text="",
                reasoning_content=REPEATED_REASONING,
                tools_call_name=["test_tool"],
                tools_call_args=[{"query": "test"}],
                tools_call_ids=["call_repeated_reasoning"],
                usage=TokenUsage(input_other=10, output=5),
            )
        return LLMResponse(
            role="assistant",
            completion_text="done",
            usage=TokenUsage(input_other=10, output=5),
        )


@pytest.mark.asyncio
async def test_plain_response_write_point_sanitizes_reasoning(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """The plain assistant write point must use the sanitized ThinkPart."""
    provider = RepeatedReasoningProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step():
        pass

    assistant = runner.run_context.messages[-1]
    assert assistant.role == "assistant"
    think = next(part for part in assistant.content if isinstance(part, ThinkPart))
    assert think.think.count("Let me go.") == 2
    assert "[context sanitizer:" in think.think


@pytest.mark.asyncio
async def test_tool_call_write_point_sanitizes_reasoning(
    runner, provider_request, mock_tool_executor, mock_hooks
):
    """The tool-call write point must use the sanitized ThinkPart."""
    provider = RepeatedReasoningToolProvider()
    await runner.reset(
        provider=provider,
        request=provider_request,
        run_context=ContextWrapper(context=None),
        tool_executor=mock_tool_executor,
        agent_hooks=mock_hooks,
        streaming=False,
    )

    async for _ in runner.step_until_done(5):
        pass

    assistant = next(
        message
        for message in runner.run_context.messages
        if message.role == "assistant"
        and any(isinstance(part, ThinkPart) for part in message.content)
    )
    think = next(part for part in assistant.content if isinstance(part, ThinkPart))
    assert think.think.count("Let me go.") == 2
    assert "[context sanitizer:" in think.think
