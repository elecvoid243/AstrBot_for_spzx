from pathlib import Path
from typing import Any

from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.star.context import Context
from astrbot.core.workspace import RunWorkspace, WorkspaceUnavailable


@dataclass
class AstrAgentContext:
    __pydantic_config__ = {"arbitrary_types_allowed": True}

    context: Context
    """The star context instance"""
    event: AstrMessageEvent
    """The message event associated with the agent context."""
    extra: dict[str, Any] = Field(default_factory=dict)
    """Customized extra data."""
    trace_span: Any = Field(default=None)
    """Optional custom TraceSpan for subagent tracing. When set, tool calls within
    the agent loop will be recorded to this trace instead of event.trace.
    This prevents concurrent subagent and main agent tool calls from mixing up
    trace records."""
    run_workspace: RunWorkspace | WorkspaceUnavailable | None = Field(default=None)
    """Directory selection pinned when building the agent."""
    subagent_workdir: Path | None = None
    """Explicit child cwd. This is never an additional permission grant."""


AgentContextWrapper = ContextWrapper[AstrAgentContext]
