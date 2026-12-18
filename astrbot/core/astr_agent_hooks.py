import asyncio
from typing import Any

from mcp.types import CallToolResult

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.assistant_file_comments import collect_assistant_comments
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.pipeline.context_utils import call_event_hook
from astrbot.core.star.star_handler import EventType


class MainAgentHooks(BaseAgentRunHooks[AstrAgentContext]):
    async def before_context_compaction(self, run_context, info) -> None:
        await call_event_hook(
            run_context.context.event, EventType.BeforeContextCompactionEvent, info
        )

    async def after_context_compaction(self, run_context, info) -> None:
        await call_event_hook(
            run_context.context.event, EventType.AfterContextCompactionEvent, info
        )

    async def on_agent_begin(
        self, run_context: ContextWrapper[AstrAgentContext]
    ) -> None:
        await call_event_hook(
            run_context.context.event,
            EventType.OnAgentBeginEvent,
            run_context,
        )

    async def on_agent_done(self, run_context, llm_response) -> None:
        event = run_context.context.event
        # 执行事件钩子
        if llm_response and llm_response.reasoning_content:
            # we will use this in result_decorate stage to inject reasoning content to chain
            event.set_extra("_llm_reasoning_content", llm_response.reasoning_content)
        if (
            llm_response is not None
            and getattr(llm_response, "role", None) == "assistant"
        ):
            text = getattr(llm_response, "completion_text", "") or ""
            stage_comments = getattr(event, "stage_assistant_file_comments", None)
            if callable(stage_comments) and "::code-comment{" in text:
                get_extra = getattr(event, "get_extra", None)
                root = (
                    get_extra("_assistant_file_comment_root")
                    if callable(get_extra)
                    else None
                )
                if not root:
                    selected = getattr(event, "run_workspace", None)
                    cwd = getattr(selected, "cwd", None)
                    root = str(cwd) if cwd is not None else None
                if root:
                    comments = await asyncio.to_thread(
                        collect_assistant_comments, text, root
                    )
                    if comments:
                        stage_comments(comments)

        await call_event_hook(
            run_context.context.event,
            EventType.OnLLMResponseEvent,
            llm_response,
        )
        await call_event_hook(
            run_context.context.event,
            EventType.OnAgentDoneEvent,
            run_context,
            llm_response,
        )

    async def on_tool_start(
        self,
        run_context: ContextWrapper[AstrAgentContext],
        tool: FunctionTool[Any],
        tool_args: dict | None,
    ) -> None:
        await call_event_hook(
            run_context.context.event,
            EventType.OnUsingLLMToolEvent,
            tool,
            tool_args,
        )

    async def on_tool_end(
        self,
        run_context: ContextWrapper[AstrAgentContext],
        tool: FunctionTool[Any],
        tool_args: dict | None,
        tool_result: CallToolResult | None,
    ) -> None:
        run_context.context.event.clear_result()
        await call_event_hook(
            run_context.context.event,
            EventType.OnLLMToolRespondEvent,
            tool,
            tool_args,
            tool_result,
        )


class EmptyAgentHooks(BaseAgentRunHooks[AstrAgentContext]):
    pass


MAIN_AGENT_HOOKS = MainAgentHooks()
