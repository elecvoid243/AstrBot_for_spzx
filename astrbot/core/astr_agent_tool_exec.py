import asyncio
import inspect
import json
import time
import traceback
import typing as T
import uuid
from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from contextlib import aclosing
from copy import copy
from pathlib import Path

import mcp

from astrbot import logger
from astrbot.core.agent.context.token_counter import EstimateTokenCounter
from astrbot.core.agent.handoff import HandoffTool
from astrbot.core.agent.mcp_client import MCPTool
from astrbot.core.agent.message import Message, TextPart
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolSet
from astrbot.core.agent.tool_executor import BaseFunctionToolExecutor
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.astr_main_agent_resources import (
    BACKGROUND_TASK_RESULT_WOKE_SYSTEM_PROMPT,
)
from astrbot.core.config.agent_runner import (
    TOOL_SCHEMA_MODES,
    resolve_context_compression_config,
)
from astrbot.core.cron.events import CronMessageEvent
from astrbot.core.message.message_event_result import (
    CommandResult,
    MessageChain,
    MessageEventResult,
)
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.sources.webchat.message_parts_helper import (
    strip_message_parts_path_fields,
    webchat_message_parts_to_message_chain,
)
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.provider.entites import ProviderRequest
from astrbot.core.provider.provider import Provider
from astrbot.core.provider.register import llm_tools
from astrbot.core.subagent_event_sink import SubAgentEventSink
from astrbot.core.subagent_manager import (
    RET_PENDING_TASK_CREATE_FAILED,
    SubAgentConversation,
    SubAgentManager,
    SubAgentRunHandle,
    SubAgentStatus,
)
from astrbot.core.subagent_policy import SubAgentPolicy, current_subagent_policy
from astrbot.core.tools.computer_tools import (
    CuaKeyboardTypeTool,
    CuaMouseClickTool,
    CuaScreenshotTool,
    ExecuteShellTool,
    FileDownloadTool,
    FileReadTool,
    FileUploadTool,
    GrepTool,
    LocalExecuteShellTool,
    LocalPythonTool,
    PythonTool,
    ShellSessionTool,
)
from astrbot.core.tools.computer_tools.util import workspace_root_for_context
from astrbot.core.tools.file_tool_mode import (
    DEFAULT_FILE_TOOL_MODE,
    file_tool_allowed,
    file_tool_classes,
    file_tool_names,
    resolve_file_tool_mode,
)
from astrbot.core.tools.message_tools import SendMessageToUserTool
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.async_generator import iterate_in_task
from astrbot.core.utils.config_number import coerce_int_config
from astrbot.core.utils.history_saver import persist_agent_history
from astrbot.core.utils.image_ref_utils import is_supported_image_ref
from astrbot.core.utils.string_utils import normalize_and_dedupe_strings
from astrbot.core.utils.webchat_access import DashboardPrincipal
from astrbot.core.workspace import (
    PlatformWorkspaceDenied,
    WorkspaceUnavailable,
    command_history_origin,
    history_origin,
)

# Fork request guard: fork only when the estimated inherited
# prefix stays at or below this fraction of the subagent provider's
# max_context_tokens. Deliberately well below the 0.82 compression
# trigger — the estimate excludes per-request tool schemas, and the
# subagent's own steps (tool calls / results) consume unbounded tokens
# on top of the prefix. A prefix near the compression line would make
# the runner compress after a step or two, which is strictly worse than
# a clean normal start (cache lost, context truncated, full reprocess).
_FORK_MAX_USAGE_RATIO = 0.45

# Appended to the handoff result whenever the user sent follow-up messages
# directly to the subagent, so the main agent stays aware of interventions
# that may have shaped the subagent's result.
_FOLLOW_UP_NOTICE_TEMPLATE = (
    "\n\n[SYSTEM NOTICE] While the subagent was running, the user sent "
    "additional message(s) directly to the subagent:\n"
    "{follow_up_lines}\n"
    "Messages marked [delivered] were injected into the subagent's context and "
    "may have changed its behavior; messages marked [not delivered] arrived too "
    "late to reach it. Take them into account when composing your reply."
)


def build_subagent_compression_kwargs(
    compression_cfg: dict, ctx: T.Any, provider_id: str
) -> dict[str, T.Any]:
    """Resolve the compression kwargs handed to a subagent runner.

    Subagents never reset windows. The archive is keyed by umo, which a subagent
    shares with the main conversation, so a reset would splice the subagent's
    window into the main chain while the subagent has no history tools to read
    it back. They therefore always use LLM compression, scoped to the run; the
    configured summary model is preferred so the summary request shares the chat
    requests' prefix cache.

    Args:
        compression_cfg: Output of ``resolve_context_compression_config``.
        ctx: Plugin context exposing ``get_provider_by_id``.
        provider_id: The subagent's own provider, used as the fallback.

    Returns:
        Keyword arguments for the subagent runner's ``reset``.
    """
    compress_provider: Provider | None = None
    compress_provider_id = compression_cfg["llm_compress_provider_id"]
    if compress_provider_id:
        candidate = ctx.get_provider_by_id(compress_provider_id)
        if isinstance(candidate, Provider):
            compress_provider = candidate
        else:
            logger.warning(
                "指定的上下文压缩模型 %s 不可用，子代理将回退到自身模型压缩",
                compress_provider_id,
            )
    if compress_provider is None:
        candidate = ctx.get_provider_by_id(provider_id)
        if isinstance(candidate, Provider):
            compress_provider = candidate
    if compress_provider is None:
        return {}
    return {
        "llm_compress_provider": compress_provider,
        "llm_compress_keep_recent_ratio": compression_cfg[
            "llm_compress_keep_recent_ratio"
        ],
    }


class FunctionToolExecutor(BaseFunctionToolExecutor[AstrAgentContext]):
    @classmethod
    def _collect_image_urls_from_args(cls, image_urls_raw: T.Any) -> list[str]:
        if image_urls_raw is None:
            return []

        if isinstance(image_urls_raw, str):
            return [image_urls_raw]

        if isinstance(image_urls_raw, (Sequence, AbstractSet)) and not isinstance(
            image_urls_raw, (str, bytes, bytearray)
        ):
            return [item for item in image_urls_raw if isinstance(item, str)]

        logger.debug(
            "Unsupported image_urls type in handoff tool args: %s",
            type(image_urls_raw).__name__,
        )
        return []

    @classmethod
    def _collect_handoff_image_urls(cls, image_urls_raw: T.Any) -> list[str]:
        candidates = cls._collect_image_urls_from_args(image_urls_raw)
        normalized = normalize_and_dedupe_strings(candidates)
        extensionless_local_roots = (get_astrbot_temp_path(),)
        sanitized = [
            item
            for item in normalized
            if is_supported_image_ref(
                item,
                allow_extensionless_existing_local_file=True,
                extensionless_local_roots=extensionless_local_roots,
            )
        ]
        dropped_count = len(normalized) - len(sanitized)
        if dropped_count > 0:
            logger.debug(
                "Dropped %d invalid image_urls entries in handoff image inputs.",
                dropped_count,
            )
        return sanitized

    @classmethod
    def _get_session_from_context(cls, run_context: ContextWrapper[AstrAgentContext]):
        """Extract the SubAgentSession from run_context.

        Walks through run_context -> context -> event -> unified_msg_origin
        to locate the session_id, then returns the corresponding session
        from SubAgentManager.  Returns ``None`` when any step fails.
        """
        run_context_context = getattr(run_context, "context", None)
        event = (
            getattr(run_context_context, "event", None) if run_context_context else None
        )
        session_id = (
            history_origin(event)
            if event and getattr(event, "unified_msg_origin", None)
            else None
        )
        if not session_id:
            return None

        return SubAgentManager.get_session(session_id)

    @classmethod
    def _resolve_handoff_by_name(
        cls, run_context: ContextWrapper[AstrAgentContext], name: str
    ) -> HandoffTool | None:
        """Resolve a HandoffTool from SubAgentManager by subagent name."""
        session = cls._get_session_from_context(run_context)
        if not session:
            return None

        return session.handoff_tools.get(name, None)

    @classmethod
    def _list_available_subagents(
        cls, run_context: ContextWrapper[AstrAgentContext]
    ) -> list[str]:
        """List available subagent names for the current session."""
        session = cls._get_session_from_context(run_context)
        if not session:
            return []

        return list(session.handoff_tools.keys())

    @classmethod
    async def execute(cls, tool, run_context, **tool_args):
        """Execute a tool using scoped subagent settings and current permissions.

        Args:
            tool: Tool selected by the runner.
            run_context: Calling agent and conversation.
            **tool_args: Validated arguments supplied by the model.

        Yields:
            Results produced by the authorized tool.
        """
        ctx = run_context.context
        event = ctx.event
        context = ctx.context
        extra = getattr(ctx, "extra", None)
        subagent = isinstance(extra, dict) and extra.get("is_subagent")
        config_manager = getattr(context, "astrbot_config_mgr", None)
        if config_manager is not None:
            profile = config_manager.get_conf(event.unified_msg_origin, live=True)
        else:
            profile = (
                context.get_config(umo=event.unified_msg_origin)
                if hasattr(context, "get_config")
                else None
            )
        live = (
            SubAgentPolicy.from_profile(profile) if isinstance(profile, dict) else None
        )
        if (
            subagent
            and live is not None
            and cls.denied_by_subagent_policy(tool, live, profile, context)
        ):
            yield mcp.types.CallToolResult(
                content=[
                    mcp.types.TextContent(
                        type="text",
                        text="Tool is unavailable under the current subagent policy.",
                    )
                ],
                isError=True,
            )
            return
        token = current_subagent_policy.set(live) if not subagent else None
        try:
            async with aclosing(
                cls._execute_with_policy(tool, run_context, **tool_args)
            ) as results:
                async for result in results:
                    yield result
        finally:
            if token is not None:
                current_subagent_policy.reset(token)

    @classmethod
    def denied_by_subagent_policy(
        cls, tool, policy: SubAgentPolicy, profile, context
    ) -> bool:
        """Check the same live policy before advertising or executing a tool.

        Args:
            tool: The candidate registration, optionally permission guarded.
            policy: The effective subagent policy.
            profile: The profile containing file-access settings.
            context: The application context used for MCP policy matching.

        Returns:
            Whether the current subagent policy disallows the tool.
        """
        wrapped = getattr(tool, "_wrapped", tool)
        return (
            tool.name in policy.tools_blacklist
            or (
                isinstance(wrapped, MCPTool)
                and cls._matches_mcp_policy(
                    wrapped, policy.mcp_blacklist, context.get_llm_tool_manager()
                )
            )
            or not file_tool_allowed(
                tool.name,
                resolve_file_tool_mode(profile.get("provider_settings", {})),
            )
        )

    @classmethod
    async def _execute_with_policy(cls, tool, run_context, **tool_args):
        """执行函数调用。

        Args:
            event (AstrMessageEvent): 事件对象, 当 origin 为 local 时必须提供。
            **kwargs: 函数调用的参数。

        Returns:
            AsyncGenerator[None | mcp.types.CallToolResult, None]

        """
        # Hydrate the persisted per-conversation file-access mode before any
        # tool runs; process-local overrides are otherwise empty after restart
        # until the dashboard reads the mode.
        try:
            from astrbot.core.tools import fs_access

            await fs_access.load_mode_for_umo(fs_access.permission_origin(run_context))
        except Exception:
            pass

        policy = current_subagent_policy.get()
        orchestrator = getattr(
            run_context.context.context, "subagent_orchestrator", None
        )
        current_handoff = None
        if policy and (
            isinstance(tool, HandoffTool)
            or tool.name in {"transfer_to_subagent", "create_subagent"}
        ):
            candidate = (
                cls._resolve_handoff_by_name(run_context, tool_args.get("name"))
                if tool.name == "transfer_to_subagent"
                else tool
                if isinstance(tool, HandoffTool)
                else None
            )
            if candidate and candidate.subagent_config_id:
                manager = run_context.context.context.provider_manager
                allowed = (
                    orchestrator.available_handoffs(policy, manager.inst_map)
                    if orchestrator
                    else []
                )
                current_handoff = next(
                    (
                        h
                        for h in allowed
                        if h.subagent_config_id == candidate.subagent_config_id
                        and h.agent.name == candidate.agent.name
                    ),
                    None,
                )
                admitted = current_handoff is not None
                if isinstance(tool, HandoffTool) and current_handoff:
                    tool = current_handoff
            else:
                admitted = policy.dynamic_enabled
                provider_id = (
                    candidate.provider_id if candidate else tool_args.get("provider_id")
                ) or policy.default_provider_id
                if admitted and provider_id:
                    provider = await run_context.context.context.provider_manager.get_provider_by_id(
                        provider_id
                    )
                    admitted = isinstance(provider, Provider) and (
                        "*" in policy.provider_pool
                        or provider_id in policy.provider_pool
                    )
            if not policy.enabled or not admitted:
                yield mcp.types.CallToolResult(
                    content=[
                        mcp.types.TextContent(
                            type="text",
                            text="Subagent is unavailable under the current configuration profile.",
                        )
                    ],
                    isError=True,
                )
                return

        if isinstance(tool, HandoffTool) or tool.name == "transfer_to_subagent":
            context_mode = tool_args.get("context_mode", "normal")
            if context_mode not in ("normal", "fork"):
                yield mcp.types.CallToolResult(
                    content=[
                        mcp.types.TextContent(
                            type="text",
                            text="Invalid context_mode. Use 'normal' or 'fork'.",
                        )
                    ],
                    isError=True,
                )
                return

        if (
            isinstance(tool, FunctionTool)
            and not isinstance(tool, HandoffTool)
            and tool.name == "transfer_to_subagent"
        ):
            tool_args = dict(tool_args)
            subagent_name = tool_args.pop("name", None)
            if not subagent_name:
                yield mcp.types.CallToolResult(
                    content=[
                        mcp.types.TextContent(
                            type="text",
                            text="Error: 'name' parameter is required for transfer_to_subagent. Use list_subagents to see available names.",
                        )
                    ]
                )
                return

            handoff_tool = current_handoff or cls._resolve_handoff_by_name(
                run_context, subagent_name
            )
            if handoff_tool is None:
                available = cls._list_available_subagents(run_context)
                yield mcp.types.CallToolResult(
                    content=[
                        mcp.types.TextContent(
                            type="text",
                            text=f"Error: Subagent '{subagent_name}' not found. Available subagents: {available}. Use create_subagent to create new ones.",
                        )
                    ]
                )
                return

            # Reject delegation while the target subagent is already running to
            # keep each subagent strictly single-task at a time.
            resolved_agent_name = getattr(handoff_tool.agent, "name", None)
            if (
                resolved_agent_name
                and SubAgentManager.get_subagent_status(
                    history_origin(run_context.context.event), resolved_agent_name
                )
                == SubAgentStatus.RUNNING
            ):
                yield mcp.types.CallToolResult(
                    content=[
                        mcp.types.TextContent(
                            type="text",
                            text=(
                                f"Error: SubAgent '{resolved_agent_name}' is currently RUNNING. "
                                "Wait for it to finish (e.g. via wait_for_subagent) or pick another subagent."
                            ),
                        )
                    ]
                )
                return

            is_bg = tool_args.pop("background_task", False)
            if is_bg:
                async with aclosing(
                    cls._execute_handoff_background(
                        handoff_tool, run_context, **tool_args
                    )
                ) as results:
                    async for r in results:
                        yield r
            else:
                async with aclosing(
                    cls._execute_handoff(handoff_tool, run_context, **tool_args)
                ) as results:
                    async for r in results:
                        yield r
            return

        if isinstance(tool, HandoffTool):
            # Same single-task guard as above for direct HandoffTool invocations.
            direct_agent_name = getattr(tool.agent, "name", None)
            if (
                direct_agent_name
                and SubAgentManager.get_subagent_status(
                    history_origin(run_context.context.event), direct_agent_name
                )
                == SubAgentStatus.RUNNING
            ):
                yield mcp.types.CallToolResult(
                    content=[
                        mcp.types.TextContent(
                            type="text",
                            text=(
                                f"Error: SubAgent '{direct_agent_name}' is currently RUNNING. "
                                "Wait for it to finish (e.g. via wait_for_subagent) or pick another subagent."
                            ),
                        )
                    ]
                )
                return

            is_bg = tool_args.pop("background_task", False)
            if is_bg:
                async with aclosing(
                    cls._execute_handoff_background(tool, run_context, **tool_args)
                ) as results:
                    async for r in results:
                        yield r
                return
            async with aclosing(
                cls._execute_handoff(tool, run_context, **tool_args)
            ) as results:
                async for r in results:
                    yield r
            return

        elif isinstance(tool, MCPTool):
            async with aclosing(
                cls._execute_mcp(tool, run_context, **tool_args)
            ) as results:
                async for r in results:
                    yield r
            return

        elif tool.is_background_task:
            event = run_context.context.event
            if active_event_registry.get_background_stop_signal(event).is_set():
                return
            task_id = uuid.uuid4().hex

            async def _run_in_background() -> None:
                try:
                    await cls._execute_background(
                        tool=tool,
                        run_context=run_context,
                        task_id=task_id,
                        **tool_args,
                    )
                except Exception as e:  # noqa: BLE001
                    logger.error(
                        f"Background task {task_id} failed: {e!s}",
                        exc_info=True,
                    )

            task = asyncio.create_task(_run_in_background())
            active_event_registry.register_background_task(event, task)
            text_content = mcp.types.TextContent(
                type="text",
                text=f"Background task submitted. task_id={task_id}",
            )
            yield mcp.types.CallToolResult(content=[text_content])

            return
        else:
            async with aclosing(
                cls._execute_local(tool, run_context, **tool_args)
            ) as results:
                async for r in results:
                    yield r
            return

    @classmethod
    def _get_runtime_computer_tools(
        cls,
        runtime: str,
        tool_mgr,
        booter: str | None = None,
        mode: str = DEFAULT_FILE_TOOL_MODE,
    ) -> dict[str, FunctionTool]:
        booter = "" if booter is None else str(booter).lower()
        if runtime == "sandbox":
            shell_tool = tool_mgr.get_builtin_tool(ExecuteShellTool)
            python_tool = tool_mgr.get_builtin_tool(PythonTool)
            upload_tool = tool_mgr.get_builtin_tool(FileUploadTool)
            download_tool = tool_mgr.get_builtin_tool(FileDownloadTool)
            read_tool = tool_mgr.get_builtin_tool(FileReadTool)
            grep_tool = tool_mgr.get_builtin_tool(GrepTool)
            file_tools = {
                name: tool_mgr.get_builtin_tool(file_tool_classes()[name])
                for name in file_tool_names(mode)
            }
            tools = {
                shell_tool.name: shell_tool,
                python_tool.name: python_tool,
                upload_tool.name: upload_tool,
                download_tool.name: download_tool,
                read_tool.name: read_tool,
                grep_tool.name: grep_tool,
                **file_tools,
            }
            if booter == "cua":
                screenshot_tool = tool_mgr.get_builtin_tool(CuaScreenshotTool)
                mouse_click_tool = tool_mgr.get_builtin_tool(CuaMouseClickTool)
                keyboard_type_tool = tool_mgr.get_builtin_tool(CuaKeyboardTypeTool)
                tools.update(
                    {
                        screenshot_tool.name: screenshot_tool,
                        mouse_click_tool.name: mouse_click_tool,
                        keyboard_type_tool.name: keyboard_type_tool,
                    }
                )
            return tools
        if runtime == "local":
            shell_tool = LocalExecuteShellTool()
            shell_session_tool = tool_mgr.get_builtin_tool(ShellSessionTool)
            python_tool = tool_mgr.get_builtin_tool(LocalPythonTool)
            read_tool = tool_mgr.get_builtin_tool(FileReadTool)
            grep_tool = tool_mgr.get_builtin_tool(GrepTool)
            file_tools = {
                name: tool_mgr.get_builtin_tool(file_tool_classes()[name])
                for name in file_tool_names(mode)
            }
            return {
                shell_tool.name: shell_tool,
                shell_session_tool.name: shell_session_tool,
                python_tool.name: python_tool,
                read_tool.name: read_tool,
                grep_tool.name: grep_tool,
                **file_tools,
            }
        return {}

    @staticmethod
    def _matches_mcp_policy(
        tool: MCPTool, policy: set[str], tool_mgr, *, inherent: bool = False
    ) -> bool:
        """Match an MCP policy while preserving unambiguous legacy runtime names.

        Args:
            tool: The MCP tool to check.
            policy: Configured server policy identifiers.
            tool_mgr: Manager providing the saved MCP server names.
            inherent: Whether the policy grants, rather than denies, tools.

        Returns:
            Whether the policy applies to this tool.
        """
        if tool.mcp_policy_name in policy:
            if inherent:
                if tool.mcp_policy_name != tool.mcp_server_name:
                    saved = tool_mgr.load_mcp_config().get("mcpServers", {})
                    if tool.mcp_policy_name in saved:
                        return False
                elif tool.mcp_policy_name.startswith("runtime:"):
                    runtime_name = tool.mcp_policy_name.removeprefix("runtime:")
                    runtime = getattr(tool_mgr, "mcp_server_runtime_view", {}).get(
                        runtime_name
                    )
                    if (
                        runtime is not None
                        and getattr(runtime.client, "_astrbot_mcp_source", "runtime")
                        != "config"
                    ) or any(
                        isinstance(other, MCPTool)
                        and other.mcp_policy_name == tool.mcp_policy_name
                        and other.mcp_policy_name != other.mcp_server_name
                        for other in getattr(tool_mgr, "func_list", [])
                    ):
                        return False
            return True
        if (
            tool.mcp_policy_name == tool.mcp_server_name
            or tool.mcp_server_name not in policy
        ):
            return False
        saved = tool_mgr.load_mcp_config().get("mcpServers", {})
        return tool.mcp_server_name not in saved

    @classmethod
    def _build_handoff_toolset(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        tools: list[str | FunctionTool] | None,
        mcp_policy: bool = False,
        *,
        for_discovery: bool = False,
    ) -> ToolSet | None:
        """Collect the independent subagent's allowed tool registrations.

        Args:
            run_context: The calling agent and conversation.
            tools: Selected tools, or None to include every available tool.
            mcp_policy: Whether to apply dynamic subagent MCP configuration.
            for_discovery: Keep same-name registrations from different MCP sources.

        Returns:
            The child tool set, or None if it has no tools.
        """
        ctx = run_context.context.context
        event = run_context.context.event
        cfg = ctx.get_config(umo=event.unified_msg_origin)
        provider_settings = cfg.get("provider_settings", {})
        mode = resolve_file_tool_mode(provider_settings)
        runtime = str(provider_settings.get("computer_use_runtime", "none"))
        tool_mgr = (
            ctx.get_llm_tool_manager()
            if hasattr(ctx, "get_llm_tool_manager")
            else llm_tools
        )
        if runtime == "local" and isinstance(
            getattr(event, "run_workspace", None), PlatformWorkspaceDenied
        ):
            runtime = "none"
        runtime_computer_tools = cls._get_runtime_computer_tools(
            runtime,
            tool_mgr,
            provider_settings.get("sandbox", {}).get("booter"),
            mode=mode,
        )
        registered_tools = (
            tool_mgr.get_full_tool_set(for_discovery=for_discovery)
            if tools is None or mcp_policy
            else ()
        )

        # Keep persona semantics aligned with the main agent: tools=None means
        # "all tools", including runtime computer-use tools.
        if tools is None:
            toolset = ToolSet(for_discovery=for_discovery)
            handoff_names = {
                tool.name
                for tool in tool_mgr.func_list
                if isinstance(tool, HandoffTool)
            }
            for registered_tool in registered_tools:
                if registered_tool.name in handoff_names:
                    continue
                if registered_tool.active:
                    toolset.add_tool(registered_tool)
            for runtime_tool in runtime_computer_tools.values():
                toolset.add_tool(runtime_tool)
            if not mcp_policy:
                return None if toolset.empty() else toolset
        else:
            if not tools and not mcp_policy:
                return None
            toolset = ToolSet(for_discovery=for_discovery)
        for tool_name_or_obj in tools or []:
            if isinstance(tool_name_or_obj, str):
                if not file_tool_allowed(tool_name_or_obj, mode):
                    continue
                registered_tool = tool_mgr.get_func(tool_name_or_obj)
                if registered_tool and registered_tool.active:
                    # The registry uses the sandbox schema for both shell names.
                    # PTC needs the local class for its runtime and result checks.
                    if (
                        runtime == "local"
                        and type(registered_tool) is ExecuteShellTool
                        and cfg.get("agent_runner", {})
                        .get("config", {})
                        .get("misc", {})
                        .get("ptc_enabled")
                        is True
                    ):
                        registered_tool = runtime_computer_tools[tool_name_or_obj]
                    toolset.add_tool(registered_tool)
                    continue
                runtime_tool = runtime_computer_tools.get(tool_name_or_obj)
                if runtime_tool:
                    toolset.add_tool(runtime_tool)
            elif isinstance(tool_name_or_obj, FunctionTool):
                toolset.add_tool(tool_name_or_obj)

        # Always add send_shared_context tool for shared context feature
        try:
            from astrbot.core.subagent_tools import SEND_SHARED_CONTEXT_TOOL

            session_id = history_origin(event)
            session = SubAgentManager.get_session(session_id)
            if session and session.shared_context_enabled:
                toolset.add_tool(SEND_SHARED_CONTEXT_TOOL)
        except Exception as e:
            logger.debug(f"[SubAgent] Failed to add shared context tool: {e}")

        for registered_tool in registered_tools if mcp_policy else ():
            if (
                isinstance(
                    getattr(registered_tool, "_wrapped", registered_tool), MCPTool
                )
                and registered_tool.active
                and cls._matches_mcp_policy(
                    getattr(registered_tool, "_wrapped", registered_tool),
                    SubAgentManager.policy_value("mcp_inherent"),
                    tool_mgr,
                    inherent=True,
                )
                and registered_tool.name
                not in SubAgentManager.policy_value("tools_blacklist")
            ):
                toolset.add_tool(registered_tool)

        toolset.tools = [
            item
            for item in toolset.tools
            if (
                not mcp_policy
                or item.name not in SubAgentManager.policy_value("tools_blacklist")
            )
            and not (
                mcp_policy
                and isinstance(getattr(item, "_wrapped", item), MCPTool)
                and cls._matches_mcp_policy(
                    getattr(item, "_wrapped", item),
                    SubAgentManager.policy_value("mcp_blacklist"),
                    tool_mgr,
                )
            )
        ]
        return None if toolset.empty() else toolset

    @classmethod
    def _maybe_create_subagent_sink(
        cls,
        event,
        prov_settings: dict,
        agent_name: str,
        input_text: str | None,
        background: bool = False,
        workdir: Path | None = None,
    ) -> SubAgentEventSink | None:
        """Create a progress sink for WebChat subagent invocations.

        Returns None (feature off) for non-webchat platforms, when
        ``provider_settings.show_subagent_progress`` is False, or when the
        event carries no message id to bind the back queue to.

        Args:
            event: The current message event.
            prov_settings: The ``provider_settings`` config section.
            agent_name: Name of the subagent being delegated to.
            input_text: The delegated task text (truncated for preview).
            background: Whether the invocation runs independently of its parent.
            workdir: Effective directory selected at delegation.

        Returns:
            A bound SubAgentEventSink, or None when progress streaming is off.
        """
        if not prov_settings.get("show_subagent_progress", True):
            return None
        if event.get_platform_name() != "webchat":
            return None
        message_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        if not message_id:
            return None
        umo = getattr(event, "unified_msg_origin", "")
        agent_session = SubAgentManager.get_session(umo)
        agent_config = (
            agent_session.subagents.get(agent_name) if agent_session else None
        )
        skills = []
        if agent_config:
            from astrbot.core.skills import SkillManager

            available = SubAgentManager._filter_skills_for_current_config(
                SkillManager().list_skills(
                    active_only=True,
                    runtime=prov_settings.get("computer_use_runtime", "local"),
                )
            )
            skills = sorted(
                skill.name
                for skill in available
                if agent_config.skills is None or skill.name in agent_config.skills
            )
        return SubAgentEventSink(
            message_id=str(message_id),
            agent_name=agent_name,
            input_preview=(input_text or "")[:200],
            # Keep the complete delegated task on the invocation page.
            input_full=input_text or "",
            umo=umo,
            instance_id=getattr(agent_config, "instance_id", ""),
            background=background,
            configuration={
                "description": getattr(agent_config, "description", ""),
                "workdir": str(workdir) if workdir else None,
                "skills": skills,
            },
        )

    @classmethod
    async def _execute_handoff(
        cls,
        tool: HandoffTool,
        run_context: ContextWrapper[AstrAgentContext],
        *,
        image_urls_prepared: bool = False,
        _background: bool = False,
        **tool_args: T.Any,
    ):
        tool_args = dict(tool_args)
        input_ = tool_args.get("input")
        requested_mode = tool_args.get("context_mode", "normal")
        if requested_mode == "fork" and not _background:
            # The caller can continue mutating messages while setup awaits.
            run_context = copy(run_context)
            run_context.messages = [
                message.model_copy(deep=True) for message in run_context.messages
            ]
        if image_urls_prepared:
            prepared_image_urls = tool_args.get("image_urls")
            if isinstance(prepared_image_urls, list):
                image_urls = prepared_image_urls
            else:
                logger.debug(
                    "Expected prepared handoff image_urls as list[str], got %s.",
                    type(prepared_image_urls).__name__,
                )
                image_urls = []
        else:
            image_urls = cls._collect_handoff_image_urls(tool_args.get("image_urls"))
        tool_args["image_urls"] = image_urls

        ctx = run_context.context.context
        event = run_context.context.event
        umo = history_origin(event)
        agent_name = getattr(tool.agent, "name", "unknown")

        session = SubAgentManager.get_session(umo)
        config_entry = session.subagents.get(agent_name) if session else None
        explicit = (
            Path(config_entry.workdir)
            if config_entry and config_entry.workdir
            else None
        )
        try:
            workdir = await workspace_root_for_context(run_context, workdir=explicit)
        except PermissionError as exc:
            if explicit or not isinstance(exc, WorkspaceUnavailable):
                yield mcp.types.CallToolResult(
                    isError=True,
                    content=[mcp.types.TextContent(type="text", text=f"Error: {exc}")],
                )
                return
            workdir = None
        parent_workspace = getattr(
            run_context.context, "run_workspace", None
        ) or getattr(event, "run_workspace", None)

        # The main runner's actual provider for this turn. Its config ID is
        # both the fork prefix-parity anchor (see the fork check below) and
        # the preferred fallback for an unspecified subagent provider.
        main_runner = (run_context.context.extra or {}).get("main_agent_runner")
        main_provider = getattr(main_runner, "provider", None)
        for_discovery = (
            getattr(main_runner, "tool_schema_mode", None) == "tool_discovery"
        )
        main_provider_id = (
            str(main_provider.provider_config.get("id") or "")
            if main_provider is not None
            else ""
        )

        # Use per-subagent provider override if configured; otherwise prefer
        # the main agent's provider so the documented "empty = the main
        # agent's provider" behavior holds even when the session preference
        # chain would resolve to a different entry (the webchat per-request
        # model picker is not persisted into the session preference); finally
        # fall back to the current/default provider resolution.
        policy = current_subagent_policy.get()
        prov_id = (
            getattr(tool, "provider_id", None)
            or (
                policy.default_provider_id
                if policy and not tool.subagent_config_id
                else None
            )
            or main_provider_id
            or await ctx.get_current_chat_provider_id(event.unified_msg_origin)
        )

        config = ctx.get_config(umo=event.unified_msg_origin)
        prov_settings: dict = config.get("provider_settings", {})
        ptc_enabled = config.get("agent_runner", {}).get("config", {}).get(
            "misc", {}
        ).get("ptc_enabled") is True and getattr(
            main_runner, "tool_schema_mode", "full"
        ) in ("full", "tool_discovery")

        # Build the subagent's own instruction block once. Fork mode reuses it
        # as the appended user message; normal mode uses it as the system prompt.
        subagent_system_prompt = cls._build_subagent_system_prompt(
            umo, tool, prov_settings, workdir
        )

        fallback_reason = None
        if requested_mode == "fork":
            if main_runner is None or not run_context.messages:
                fallback_reason = "missing_parent_context"
            elif not await cls._fork_context_fits(
                run_context, ctx, prov_id, agent_name, subagent_system_prompt, input_
            ):
                fallback_reason = "context_limit"
        use_fork_context = requested_mode == "fork" and fallback_reason is None
        mcp_policy = bool(session and agent_name not in session.protected_agents)
        tool_mgr = (
            ctx.get_llm_tool_manager()
            if hasattr(ctx, "get_llm_tool_manager")
            else llm_tools
        )
        if (
            use_fork_context
            and mcp_policy
            and SubAgentManager.policy_value("mcp_inherent")
        ):
            toolset, _ = cls._build_fork_toolset(
                run_context, tool, mcp_policy=mcp_policy
            )
            # Discovery can address distinct registrations with the same exposed name.
            inherited_mcp_registrations = {
                id(t) if for_discovery else (t.name, t.mcp_policy_name)
                for t in (getattr(item, "_wrapped", item) for item in toolset or ())
                if isinstance(t, MCPTool)
            }
            required_mcp_registrations = {
                id(t) if for_discovery else (t.name, t.mcp_policy_name)
                for t in (
                    getattr(item, "_wrapped", item)
                    for item in tool_mgr.get_full_tool_set(for_discovery=for_discovery)
                )
                if isinstance(t, MCPTool)
                and t.active
                and cls._matches_mcp_policy(
                    t,
                    SubAgentManager.policy_value("mcp_inherent"),
                    tool_mgr,
                    inherent=True,
                )
                and not cls._matches_mcp_policy(
                    t,
                    SubAgentManager.policy_value("mcp_blacklist"),
                    tool_mgr,
                )
                and t.name not in SubAgentManager.policy_value("tools_blacklist")
            }
            if not required_mcp_registrations <= inherited_mcp_registrations:
                use_fork_context = False
                fallback_reason = "tool_mismatch"

        if use_fork_context:
            # Fork only pays off when the inherited prefix can hit the
            # provider's prefix cache — a subagent on a DIFFERENT provider
            # never can, so the inheritance would be pure overhead. Compare
            # the delegated provider against the main runner's actual
            # provider and fall back to normal mode on mismatch. Applies to
            # each fork request. If the provider ID is unavailable, retain
            # the inherited context.
            if main_provider_id and prov_id != main_provider_id:
                logger.info(
                    "[SubAgent:Fork] subagent provider %s != main agent provider %s; "
                    "fork prefix cache cannot hit, falling back to normal mode",
                    prov_id,
                    main_provider_id,
                )
                fallback_reason = "provider_mismatch"
                use_fork_context = False
            else:
                # Same provider, but the fork can still miss: provider prefix
                # caches are namespaced per model. The main agent may pin a
                # model for this turn (req.model) while the forked subagent
                # always runs the provider default model, so fall back to
                # normal mode whenever the effective models diverge. When the
                # models cannot be determined, keep fork.
                main_model = getattr(getattr(main_runner, "req", None), "model", None)
                if isinstance(main_model, str) and main_model:
                    sub_model = None
                    try:
                        sub_provider = await ctx.provider_manager.get_provider_by_id(
                            prov_id
                        )
                        sub_model = (
                            sub_provider.get_model()
                            if sub_provider is not None
                            else None
                        )
                    except Exception:
                        sub_model = None
                    if (
                        isinstance(sub_model, str)
                        and sub_model
                        and sub_model != main_model
                    ):
                        logger.info(
                            "[SubAgent:Fork] main agent model %s != subagent model %s; "
                            "fork prefix cache cannot hit, falling back to normal mode",
                            main_model,
                            sub_model,
                        )
                        fallback_reason = "model_mismatch"
                        use_fork_context = False

        if use_fork_context:
            toolset, subagent_schema_mode = cls._build_fork_toolset(
                run_context, tool, mcp_policy=mcp_policy
            )
            # The runner reads discovery IDs from the inherited history and
            # keeps the host metadata out of provider serialization.
            contexts = [
                msg.model_dump_for_context()
                if subagent_schema_mode == "tool_discovery" or msg.discovered_tool_ids
                else msg.model_dump()
                for msg in run_context.messages
            ]
            # Fork 子代理可见但被禁的工具 = 主 agent 专用工具 ∩ 继承工具集:
            # 在 fork 提示词里预告,避免子代理浪费一轮试错才发现拒绝。仅列
            # 实际存在于工具段的名字(主 agent 本就没有的工具不可见,无需提)。
            prompt_text = cls._build_fork_prompt(
                agent_name,
                subagent_system_prompt,
                input_,
                denied_tools=sorted(
                    name
                    for name in SubAgentManager.get_main_agent_only_tools()
                    | {
                        t.name
                        for t in (toolset.tools if toolset else [])
                        if mcp_policy
                        and not for_discovery
                        and isinstance(getattr(t, "_wrapped", t), MCPTool)
                        and cls._matches_mcp_policy(
                            getattr(t, "_wrapped", t),
                            SubAgentManager.policy_value("mcp_blacklist"),
                            tool_mgr,
                        )
                    }
                    if toolset is not None and toolset.get_tool(name)
                ),
            )
            system_prompt = ""
            # Inherit the main agent's per-request LLM params (e.g.
            # thinking_effort). Providers map them onto request fields such as
            # reasoning_effort that some backends render into the prompt, so a
            # fork request without them would diverge from the cached prefix at
            # token 0. Shallow-copied because the main runner keeps running
            # while a background handoff executes.
            main_llm_params = getattr(
                getattr(main_runner, "req", None), "llm_params", None
            )
            fork_llm_params = (
                dict(main_llm_params) if isinstance(main_llm_params, dict) else {}
            )
        else:
            # Build handoff toolset from registered tools plus runtime computer tools.
            toolset = cls._build_handoff_toolset(
                run_context,
                tool.agent.tools,
                mcp_policy=mcp_policy,
                for_discovery=for_discovery,
            )
            subagent_schema_mode = "tool_discovery" if for_discovery else None
            prompt_text = input_
            system_prompt = subagent_system_prompt
            fork_llm_params = {}

            # prepare begin dialogs
            contexts = None
            dialogs = tool.agent.begin_dialogs
            if dialogs:
                contexts = []
                for dialog in dialogs:
                    try:
                        contexts.append(
                            dialog
                            if isinstance(dialog, Message)
                            else Message.model_validate(dialog)
                        )
                    except Exception:
                        continue

        # Subagent context compression: reuse the session's compression
        # section (single source of truth — no per-subagent settings). When
        # the strategy is llm_compress, prefer the configured compression
        # provider and fall back to the subagent's own provider, so the
        # summary request shares the chat requests' prefix cache. Without a
        # resolvable provider the runner keeps its truncation default.
        compress_kwargs: dict[str, T.Any] = {}
        compression_cfg = resolve_context_compression_config(
            config.get("agent_runner", {}).get("config", {}).get("compression", {})
        )
        compress_kwargs = build_subagent_compression_kwargs(
            compression_cfg, ctx, prov_id
        )

        agent_max_step = coerce_int_config(
            config.get("agent_runner", {})
            .get("config", {})
            .get("misc", {})
            .get("max_steps", 128),
            default=128,
            min_value=1,
            field_name="agent_runner.config.misc.max_steps",
        )
        stream = prov_settings.get("streaming_response", False)
        # Progress sink for webchat ChatUI (None when platform/config opts out).
        sink = cls._maybe_create_subagent_sink(
            event,
            prov_settings,
            agent_name,
            input_,
            background=_background,
            workdir=workdir,
        )

        # Create trace span for subagent execution
        from astrbot.core.utils.trace import TraceSpan

        parent_trace = getattr(event, "trace", None)
        subagent_trace = TraceSpan(
            name=f"SubAgent:{agent_name}",
            umo=event.unified_msg_origin,
            sender_name=event.get_sender_name()
            if hasattr(event, "get_sender_name")
            else None,
            message_outline=f"Handoff to {agent_name}: {input_[:100] if input_ else ''}",
            parent_span_id=parent_trace.span_id if parent_trace else None,
        )
        subagent_trace.record(
            "subagent_execution_begin",
            agent_name=agent_name,
            input=input_ if input_ else None,
            image_count=len(image_urls),
            tools=[t.name for t in toolset] if toolset else [],
            max_steps=agent_max_step,
            stream=stream,
        )
        inherit_mode = "fork" if use_fork_context else "normal"
        subagent_trace.record(
            "subagent_context_inherit_mode",
            mode=inherit_mode,
            requested_mode=requested_mode,
            fallback_reason=fallback_reason,
        )

        subagent_trace.record(
            "subagent_system_prompt",
            agent_name=agent_name,
            prompt_length=len(subagent_system_prompt),
            prompt=subagent_system_prompt if subagent_system_prompt else None,
        )

        extra_content_parts = SubAgentManager.build_subagent_extra_content_parts(
            umo, agent_name, include_shared_context=use_fork_context
        )

        # 获取子代理的超时时间
        execution_timeout = cls._get_subagent_execution_timeout()

        # 用于存储本轮的完整历史上下文
        runner_messages = []

        # Mark the subagent's agent context so the agent runner denies
        # orchestration and handoff tool calls from within a subagent. Their
        # schemas stay visible in the payload (fork mode needs byte-identical
        # tool segments for prefix-cache consistency); execution is rejected
        # with a tool-result error the subagent can perceive.
        denied_subagent_tools = SubAgentManager.get_main_agent_only_tools()
        if toolset:
            denied_subagent_tools |= {
                t.name
                for t in toolset.tools
                if isinstance(t, HandoffTool)
                or (
                    # Discovery authorizes MCP registrations by source. Other
                    # modes only address tools by their exposed names.
                    mcp_policy
                    and not for_discovery
                    and isinstance(getattr(t, "_wrapped", t), MCPTool)
                    and cls._matches_mcp_policy(
                        getattr(t, "_wrapped", t),
                        SubAgentManager.policy_value("mcp_blacklist"),
                        tool_mgr,
                    )
                )
            }
        # Share the turn's file-change log with the subagent. File tools append
        # to ``extra["changed_files"]`` and the main runner reads that same list
        # when it builds the end-of-turn summary card, so the list object has to
        # exist here — before the subagent could record into a copy of its own —
        # and be handed over as-is. The remaining extra keys stay per-subagent.
        parent_extra = getattr(run_context.context, "extra", None)
        shared_changed_files: list = []
        if isinstance(parent_extra, dict):
            parent_extra.setdefault("changed_files", [])
            shared_changed_files = parent_extra["changed_files"]

        subagent_agent_context = AstrAgentContext(
            context=ctx,
            event=event,
            run_workspace=parent_workspace,
            subagent_workdir=explicit,
            trace_span=subagent_trace,
            extra={
                "is_subagent": True,
                "subagent_name": agent_name,
                "subagent_config_id": getattr(tool, "subagent_config_id", None),
                "denied_tools": denied_subagent_tools,
                "changed_files": shared_changed_files,
            },
        )

        # Register the live subagent runner once tool_loop_agent has created
        # and reset it, so dashboard follow-up messages can reach this run.
        def _on_runner_ready(runner) -> None:
            if sink is None:
                return
            SubAgentManager.register_subagent_runner(
                umo,
                SubAgentRunHandle(
                    umo=umo,
                    subagent_run_id=sink.subagent_run_id,
                    agent_name=agent_name,
                    runner=runner,
                    sink=sink,
                ),
            )

        async def _append_follow_up_notice(text: str) -> str:
            """Report user follow-ups sent to the subagent in the result text.

            Every accepted follow-up is listed with its delivery status so the
            main agent stays aware of user interventions that may have shaped
            the subagent's behavior. Unconsumed follow-ups additionally emit a
            ``user_message_relayed`` event so the UI marks them.

            Args:
                text: The result text about to be returned to the main agent.

            Returns:
                The text with the follow-up notice appended when needed.
            """
            if sink is None:
                return text
            handle = SubAgentManager.get_subagent_run_handle(umo, sink.subagent_run_id)
            if handle is None:
                return text
            all_follow_ups = handle.runner.all_follow_up_texts()
            if not all_follow_ups:
                return text
            unconsumed = {seq for seq, _ in handle.runner.unconsumed_follow_up_texts()}
            for seq, _text in all_follow_ups:
                if seq in unconsumed:
                    await sink.user_message_relayed(seq)
            follow_up_lines = "\n".join(
                f"{idx}. [{'not delivered' if seq in unconsumed else 'delivered'}] "
                f"{follow_up_text}"
                for idx, (seq, follow_up_text) in enumerate(all_follow_ups, start=1)
            )
            return text + _FOLLOW_UP_NOTICE_TEMPLATE.format(
                follow_up_lines=follow_up_lines
            )

        # 构建 tool_loop_agent 协程
        tool_call_timeout = run_context.tool_call_timeout
        previous_discovery_summary = (
            getattr(main_runner, "tool_discovery_summary", None)
            if use_fork_context and for_discovery
            else None
        )

        async def _run_subagent(
            next_prompt=prompt_text,
            *,
            next_event=None,
            next_history=None,
            next_provider_id=None,
            next_images=None,
            next_content=None,
            next_tools=None,
            next_agent_tools=tool.agent.tools,
            next_ptc_enabled=ptc_enabled,
            next_schema_mode=None,
        ):
            nonlocal previous_discovery_summary
            prepared_runner = None

            def _capture_runner(runner):
                nonlocal prepared_runner
                prepared_runner = runner
                if next_event is None:
                    _on_runner_ready(runner)

            schema_mode = (
                subagent_schema_mode if next_event is None else next_schema_mode
            )
            registrations = toolset if next_event is None else next_tools
            ptc_options = {}
            if registrations:
                from astrbot.core.ptc.tool import RunCodeTool

                inherited = registrations.get_tool("run_code")
                if next_ptc_enabled or isinstance(inherited, RunCodeTool):
                    # Never project in place on the parent's or continuation's set.
                    registrations = copy(registrations)
                    registrations.tools = list(registrations)
                    ptc_options["ptc_enabled"] = True
                    if isinstance(inherited, RunCodeTool):
                        registrations.remove_tool("run_code")
                        ptc_options["ptc_fork_entry"] = inherited
                        assigned = cls._build_handoff_toolset(
                            run_context,
                            next_agent_tools,
                            for_discovery=schema_mode == "tool_discovery",
                        )
                        # A plugin with the same name cannot grant a builtin.
                        for builtin in inherited.tools.values():
                            candidate = (
                                assigned.get_tool(builtin.name) if assigned else None
                            )
                            if type(candidate) is type(builtin) and builtin.active:
                                registrations.tools.append(candidate)
            result = await ctx.tool_loop_agent(
                event=next_event or event,
                chat_provider_id=next_provider_id or prov_id,
                prompt=next_prompt,
                image_urls=next_images if next_event else image_urls,
                system_prompt=""
                if next_history and next_history[0].get("role") == "system"
                else system_prompt,
                tools=registrations,
                **ptc_options,
                contexts=next_history if next_event else contexts,
                max_steps=agent_max_step,
                tool_call_timeout=tool_call_timeout,
                stream=stream,
                runner_messages=runner_messages,
                extra_user_content_parts=next_content
                if next_event
                else extra_content_parts,
                trace_span=subagent_trace,
                response_sink=sink,
                on_runner_ready=_capture_runner,
                agent_context=(
                    AstrAgentContext(
                        context=ctx,
                        event=next_event,
                        run_workspace=parent_workspace,
                        subagent_workdir=explicit,
                        trace_span=subagent_trace,
                        extra={
                            "is_subagent": True,
                            "subagent_name": agent_name,
                            "subagent_config_id": getattr(
                                tool, "subagent_config_id", None
                            ),
                            "denied_tools": SubAgentManager.get_main_agent_only_tools()
                            | {
                                item.name
                                for item in next_tools or ()
                                if isinstance(
                                    getattr(item, "_wrapped", item), HandoffTool
                                )
                            },
                        },
                    )
                    if next_event
                    else subagent_agent_context
                ),
                **({"tool_schema_mode": schema_mode} if schema_mode else {}),
                **(
                    {"inherited_tool_discovery_summary": previous_discovery_summary}
                    if previous_discovery_summary is not None
                    else {}
                ),
                **({"llm_params": fork_llm_params} if fork_llm_params else {}),
                **compress_kwargs,
            )
            previous_discovery_summary = getattr(
                prepared_runner, "tool_discovery_summary", None
            )
            return result

        conversation = None
        if sink and session and sink.instance_id:
            sequence = 0

            async def _resume_subagent(
                text: str, principal: DashboardPrincipal, attachments: list[dict]
            ) -> None:
                """Run another user turn without reopening the parent handoff.

                Args:
                    text: The authenticated user's next message.
                    principal: Current dashboard identity of the session owner.
                    attachments: Resolved WebChat attachment parts owned by the sender.
                """
                nonlocal sequence
                sequence -= 1
                message = copy(event.message_obj)
                message.message_id = uuid.uuid4().hex
                message.message_str = text
                message.message = []
                message.raw_message = None
                follow_up = WebChatMessageEvent(
                    text, message, event.platform_meta, event.session_id
                )
                follow_up.set_extra("_dashboard_account", principal)
                follow_up.role = (
                    "admin"
                    if principal.role == "admin" and event.is_admin()
                    else "member"
                )
                previous = list(runner_messages)
                runner_messages.clear()
                started = time.monotonic()
                active_event_registry.register(follow_up)
                opened = False
                try:
                    await sink.continue_turn(
                        sequence, text, strip_message_parts_path_fields(attachments)
                    )
                    opened = True
                    parts = (
                        [{"type": "plain", "text": text}] if text else []
                    ) + attachments
                    message.message = webchat_message_parts_to_message_chain(
                        parts, strict=True
                    ).chain
                    config_manager = getattr(ctx, "astrbot_config_mgr", None)
                    profile = (
                        config_manager.get_conf(event.unified_msg_origin, live=True)
                        if config_manager is not None
                        else ctx.get_config(umo=event.unified_msg_origin)
                    )
                    latest = SubAgentPolicy.from_profile(profile)
                    next_provider_id = prov_id
                    timeout = execution_timeout
                    next_agent_tools = tool.agent.tools
                    if latest is not None:
                        if tool.subagent_config_id:
                            orchestrator = ctx.subagent_orchestrator
                            candidates = (
                                orchestrator.available_handoffs(
                                    latest, ctx.provider_manager.inst_map
                                )
                                if orchestrator
                                else []
                            )
                            selected = next(
                                (
                                    candidate
                                    for candidate in candidates
                                    if candidate.subagent_config_id
                                    == tool.subagent_config_id
                                ),
                                None,
                            )
                            admitted = selected is not None
                            override = selected.provider_id if selected else None
                            if selected is not None:
                                next_agent_tools = selected.agent.tools
                        else:
                            admitted = latest.dynamic_enabled
                            override = tool.provider_id or latest.default_provider_id
                        next_provider_id = (
                            override
                            or await ctx.get_current_chat_provider_id(
                                event.unified_msg_origin
                            )
                        )
                        provider = await ctx.provider_manager.get_provider_by_id(
                            next_provider_id
                        )
                        if (
                            not latest.enabled
                            or not admitted
                            or not isinstance(provider, Provider)
                            or (
                                "*" not in latest.provider_pool
                                and next_provider_id not in latest.provider_pool
                            )
                        ):
                            await sink.fail(
                                "failed",
                                "Subagent is unavailable under the current configuration profile.",
                            )
                            return
                        timeout = latest.execution_timeout
                    next_schema_mode = (
                        profile.get("agent_runner", {})
                        .get("config", {})
                        .get("misc", {})
                        .get("tool_schema_mode", "full")
                    )
                    if next_schema_mode not in TOOL_SCHEMA_MODES:
                        next_schema_mode = "full"
                    next_for_discovery = next_schema_mode == "tool_discovery"
                    next_ptc_enabled = (
                        next_schema_mode in ("full", "tool_discovery")
                        and profile.get("agent_runner", {})
                        .get("config", {})
                        .get("misc", {})
                        .get("ptc_enabled")
                        is True
                    )
                    next_tools = toolset
                    if (
                        next_for_discovery != for_discovery
                        or next_ptc_enabled != ptc_enabled
                        or (
                            (next_for_discovery or next_ptc_enabled)
                            and not use_fork_context
                        )
                    ):
                        policy_token = current_subagent_policy.set(latest)
                        try:
                            next_tools = cls._build_handoff_toolset(
                                run_context,
                                next_agent_tools,
                                mcp_policy=mcp_policy,
                                for_discovery=next_for_discovery,
                            )
                        finally:
                            current_subagent_policy.reset(policy_token)
                    run = _run_subagent(
                        text,
                        next_event=follow_up,
                        next_history=previous,
                        next_provider_id=next_provider_id,
                        next_tools=next_tools,
                        next_agent_tools=next_agent_tools,
                        next_ptc_enabled=next_ptc_enabled,
                        next_schema_mode=next_schema_mode,
                        next_images=[
                            part["path"]
                            for part in attachments
                            if part["type"] == "image"
                        ],
                        next_content=[
                            TextPart(
                                text=f"[File Attachment: name {part['filename']}, path {part['path']}]"
                            )
                            for part in attachments
                            if part["type"] != "image"
                        ],
                    )
                    result = (
                        await asyncio.wait_for(run, timeout)
                        if timeout > 0
                        else await run
                    )
                    await sink.complete(
                        result.completion_text or "", time.monotonic() - started
                    )
                except asyncio.CancelledError:
                    if opened:
                        await sink.fail("failed", "Subagent execution cancelled.")
                    raise
                except asyncio.TimeoutError:
                    await sink.fail("timeout", "Subagent execution timed out.")
                except Exception:
                    if not opened:
                        raise
                    logger.exception("Failed to continue a WebChat subagent")
                    await sink.fail("failed", "Subagent execution failed.")
                finally:
                    if not runner_messages:
                        runner_messages.extend(previous)
                    active_event_registry.unregister(follow_up)
                    follow_up.cleanup_temporary_local_files()

            live_config = session.subagents.get(agent_name)
            if live_config and live_config.instance_id == sink.instance_id:
                conversation = SubAgentConversation(
                    sink.instance_id, asyncio.Event(), _resume_subagent
                )
                session.conversations[sink.subagent_run_id] = conversation

        # 添加执行超时控制
        try:
            if sink:
                sink.configuration.update(
                    system_prompt=subagent_system_prompt,
                    provider_id=prov_id,
                    context_inherit_mode=inherit_mode,
                    requested_context_mode=requested_mode,
                    context_mode_fallback_reason=fallback_reason,
                    execution_timeout=execution_timeout,
                    tools=sorted(
                        t.name
                        for t in (toolset.tools if toolset else [])
                        if t.name not in denied_subagent_tools
                    ),
                    blocked_tools=sorted(
                        t.name
                        for t in (toolset.tools if toolset else [])
                        if t.name in denied_subagent_tools
                    ),
                )
                await sink.start()
            if execution_timeout > 0:
                llm_resp = await asyncio.wait_for(
                    _run_subagent(), timeout=execution_timeout
                )
            else:
                # 不设置超时
                llm_resp = await _run_subagent()
        except asyncio.TimeoutError:
            # 若超时，保存已产生的部分历史
            if not use_fork_context:
                cls._save_subagent_history(umo, runner_messages, agent_name)
            subagent_trace.record(
                "subagent_execution_timeout",
                timeout_seconds=execution_timeout,
            )
            error_msg = f"SubAgent '{agent_name}' execution timeout after {execution_timeout:.1f} seconds."
            logger.warning(f"[SubAgent:Timeout] {error_msg}")

            cls._handle_subagent_timeout(umo=umo, agent_name=agent_name)

            # Relay before the terminal event so the UI marks the follow-up
            # while the run is still shown as active.
            error_result = await _append_follow_up_notice(f"error: {error_msg}")
            if sink:
                await sink.fail("timeout", error_msg)
            yield mcp.types.CallToolResult(
                content=[mcp.types.TextContent(type="text", text=error_result)]
            )
            return
        except asyncio.CancelledError:
            if sink:
                await sink.fail("failed", "Subagent execution cancelled.")
            raise
        except Exception as exc:
            if sink:
                await sink.fail("failed", str(exc))
            raise
        else:
            execution_time = time.time() - subagent_trace.started_at
            subagent_trace.record(
                "subagent_execution_complete",
                agent_name=agent_name,
                result=llm_resp.completion_text
                if hasattr(llm_resp, "completion_text") and llm_resp.completion_text
                else None,
                result_length=len(llm_resp.completion_text)
                if hasattr(llm_resp, "completion_text") and llm_resp.completion_text
                else 0,
                execution_time=execution_time,
            )

            # 保存历史上下文
            if not use_fork_context:
                cls._save_subagent_history(umo, runner_messages, agent_name)
                subagent_trace.record(
                    "subagent_history_saved",
                    messages_count=len(runner_messages),
                )

            result_text = (
                llm_resp.completion_text
                if hasattr(llm_resp, "completion_text") and llm_resp.completion_text
                else ""
            )
            # Relay before the terminal event so the UI marks the follow-up
            # while the run is still shown as active.
            result_text = await _append_follow_up_notice(result_text)
            if sink:
                await sink.complete(result_text, execution_time)

            yield mcp.types.CallToolResult(
                content=[mcp.types.TextContent(type="text", text=result_text)]
            )
        finally:
            # Release the live-run registry entry on every terminal path.
            if conversation is not None:
                conversation.ready.set()
            if sink is not None:
                handle = SubAgentManager.get_subagent_run_handle(
                    umo, sink.subagent_run_id
                )
                if handle is not None:
                    SubAgentManager.unregister_subagent_runner(
                        umo, sink.subagent_run_id, handle.runner
                    )

    @classmethod
    async def _execute_handoff_background(
        cls,
        tool: HandoffTool,
        run_context: ContextWrapper[AstrAgentContext],
        **tool_args,
    ):
        """Execute a handoff as a background task.

        Immediately yields a success response with a task_id, then runs
        the subagent asynchronously.  When the subagent finishes, a
        ``CronMessageEvent`` is created so the main LLM can inform the
        user of the result – the same pattern used by
        ``_execute_background`` for regular background tasks.

        当启用增强SubAgent时，会在 SubAgentManager 中创建 pending 任务，
        并返回 task_id 给主 Agent，以便后续通过 wait_for_subagent 获取结果。
        """
        event = run_context.context.event
        if active_event_registry.get_background_stop_signal(event).is_set():
            return
        umo = history_origin(event)
        agent_name = getattr(tool.agent, "name", None)

        if tool_args.get("context_mode") == "fork":
            # Capture the delegation prefix before the parent resumes.
            run_context = copy(run_context)
            run_context.messages = [
                message.model_copy(deep=True) for message in run_context.messages
            ]

        # check if enhanced subagent
        subagent_task_id = cls._register_subagent_task(umo, agent_name)

        original_task_id = uuid.uuid4().hex

        # Create trace span for background task creation
        from astrbot.core.utils.trace import TraceSpan

        parent_trace = getattr(event, "trace", None)
        bg_trace = TraceSpan(
            name=f"SubAgentBackground:{agent_name}",
            umo=event.unified_msg_origin,
            sender_name=event.get_sender_name()
            if hasattr(event, "get_sender_name")
            else None,
            message_outline=f"Background handoff to {agent_name}",
            parent_span_id=parent_trace.span_id if parent_trace else None,
        )
        bg_trace.record(
            "subagent_background_task_created",
            agent_name=agent_name,
            subagent_task_id=subagent_task_id,
            original_task_id=original_task_id,
        )

        async def _run_handoff_in_background() -> None:
            try:
                await cls._do_handoff_background(
                    tool=tool,
                    run_context=run_context,
                    task_id=original_task_id,
                    subagent_task_id=subagent_task_id,
                    **tool_args,
                )

            except Exception as e:  # noqa: BLE001
                logger.error(
                    f"Background handoff {original_task_id} ({tool.name}) failed: {e!s}",
                    exc_info=True,
                )

        task = asyncio.create_task(_run_handoff_in_background())
        active_event_registry.register_background_task(event, task)

        def finish_cancelled_task(done_task: asyncio.Task[None]) -> None:
            # A task cancelled before it starts cannot run coroutine cleanup.
            # Only finalize its own pending record, never a newer or completed run.
            if (
                done_task.cancelled()
                and subagent_task_id
                and subagent_task_id
                in SubAgentManager.get_pending_subagent_tasks(umo, agent_name)
            ):
                SubAgentManager.set_subagent_status(
                    session_id=umo, agent_name=agent_name, status=SubAgentStatus.FAILED
                )
                SubAgentManager.store_subagent_result(
                    session_id=umo,
                    agent_name=agent_name,
                    task_id=subagent_task_id,
                    success=False,
                    result="",
                    error="Subagent execution cancelled.",
                )

        task.add_done_callback(finish_cancelled_task)

        text_content = cls._build_background_submission_message(
            agent_name, original_task_id, subagent_task_id
        )
        yield mcp.types.CallToolResult(content=[text_content])

    @classmethod
    async def _do_handoff_background(
        cls,
        tool: HandoffTool,
        run_context: ContextWrapper[AstrAgentContext],
        task_id: str,
        **tool_args,
    ) -> None:
        """Run the subagent handoff.
        当增强版 SubAgent 启用时，结果存储到 SubAgentManager，主 Agent 可通过 wait_for_subagent 获取。
        否则使用原有的 _wake_main_agent_for_background_result 流程。
        """

        start_time = time.time()
        result_text = ""
        error_text = None
        tool_args = dict(tool_args)
        tool_args["image_urls"] = cls._collect_handoff_image_urls(
            tool_args.get("image_urls")
        )

        event = run_context.context.event
        umo = history_origin(event)
        agent_name = getattr(tool.agent, "name", None)

        # Create trace span for background subagent execution
        from astrbot.core.utils.trace import TraceSpan

        parent_trace = getattr(event, "trace", None)
        bg_trace = TraceSpan(
            name=f"SubAgentBackground:{agent_name}",
            umo=event.unified_msg_origin,
            sender_name=event.get_sender_name()
            if hasattr(event, "get_sender_name")
            else None,
            message_outline=f"Background handoff to {agent_name}",
            parent_span_id=parent_trace.span_id if parent_trace else None,
        )
        bg_trace.record(
            "subagent_background_execution_start",
            agent_name=agent_name,
        )

        # 获取SubAgent的超时时间
        execution_timeout = cls._get_subagent_execution_timeout()

        try:

            async def _run():
                nonlocal result_text
                async with aclosing(
                    cls._execute_handoff(
                        tool,
                        run_context,
                        image_urls_prepared=True,
                        _background=True,
                        **tool_args,
                    )
                ) as results:
                    async for r in results:
                        if isinstance(r, mcp.types.CallToolResult):
                            for content in r.content:
                                if isinstance(content, mcp.types.TextContent):
                                    result_text += content.text + "\n"

            if execution_timeout > 0:
                await asyncio.wait_for(_run(), timeout=execution_timeout)
            else:
                await _run()

        except asyncio.TimeoutError:
            error_text = f"Execution timeout after {execution_timeout:.1f} seconds."
            result_text = f"error: Background SubAgent '{agent_name}' {error_text}"
            logger.warning(f"[SubAgent:BackgroundTask] {error_text}")

        except Exception as e:
            error_text = str(e)
            result_text = (
                f"error: Background task execution failed, internal error: {e!s}"
            )

        execution_time = time.time() - start_time
        bg_trace.record(
            "subagent_background_execution_end",
            agent_name=agent_name,
            success=error_text is None,
            result_preview=result_text[:500] if result_text else None,
            execution_time=execution_time,
        )

        # Check if it's enhanced subagent
        is_managed = cls._is_managed_subagent(umo, agent_name)
        if is_managed:
            await cls._handle_subagent_background_result(
                umo=umo,
                agent_name=agent_name,
                task_id=tool_args.get("subagent_task_id"),
                result_text=result_text,
                error_text=error_text,
                execution_time=execution_time,
                run_context=run_context,
                tool=tool,
                tool_args=tool_args,
            )
        else:
            await cls._wake_main_agent_for_background_result(
                run_context=run_context,
                task_id=task_id,
                tool_name=tool.name,
                result_text=result_text,
                tool_args=tool_args,
                note=(
                    event.get_extra("background_note")
                    or f"Background task for subagent '{agent_name}' finished."
                ),
                summary_name=f"Dedicated to subagent `{agent_name}`",
                extra_result_fields={"subagent_name": agent_name},
            )

    @classmethod
    async def _execute_background(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
        task_id: str,
        **tool_args,
    ) -> None:
        # run the tool
        result_text = ""
        try:
            async with aclosing(
                cls._execute_local(
                    tool, run_context, tool_call_timeout=3600, **tool_args
                )
            ) as results:
                async for r in results:
                    # Collect text results from the background tool.
                    if isinstance(r, mcp.types.CallToolResult):
                        result_text = ""
                        for content in r.content:
                            if isinstance(content, mcp.types.TextContent):
                                result_text += content.text + "\n"
        except Exception as e:
            result_text = (
                f"error: Background task execution failed, internal error: {e!s}"
            )

        event = run_context.context.event

        await cls._wake_main_agent_for_background_result(
            run_context=run_context,
            task_id=task_id,
            tool_name=tool.name,
            result_text=result_text,
            tool_args=tool_args,
            note=(
                event.get_extra("background_note")
                or f"Background task {tool.name} finished."
            ),
            summary_name=tool.name,
        )

    @classmethod
    async def _wake_main_agent_for_background_result(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        *,
        task_id: str,
        tool_name: str,
        result_text: str,
        tool_args: dict[str, T.Any],
        note: str,
        summary_name: str,
        extra_result_fields: dict[str, T.Any] | None = None,
    ) -> None:
        from astrbot.core.astr_main_agent import (
            MainAgentBuildConfig,
            _get_session_conv,
            build_main_agent,
        )

        event = run_context.context.event
        stop_signal = active_event_registry.get_background_stop_signal(event)
        if stop_signal.is_set():
            return
        ctx = run_context.context.context

        task_result = {
            "task_id": task_id,
            "tool_name": tool_name,
            "result": result_text or "",
            "tool_args": tool_args,
        }
        if extra_result_fields:
            task_result.update(extra_result_fields)
        extras = {
            "background_task_result": task_result,
            "_background_stop_signal": stop_signal,
        }

        session = MessageSession.from_str(event.unified_msg_origin)
        cron_event = CronMessageEvent(
            context=ctx,
            session=session,
            message=note,
            extras=extras,
            message_type=session.message_type,
        )
        cron_event.role = event.role
        if history_origin(event) != event.unified_msg_origin:
            # Synthetic group events otherwise use the room ID as their sender.
            cron_event.message_obj.sender = copy(event.message_obj.sender)
            if await command_history_origin(cron_event, ctx) != history_origin(event):
                return
        cfg = ctx.get_config(umo=event.unified_msg_origin) or {}
        provider_settings = cfg.get("provider_settings") or {}
        persona_config = (
            cfg.get("agent_runner", {}).get("config", {}).get("persona", {})
        )
        agent_max_step = coerce_int_config(
            cfg.get("agent_runner", {})
            .get("config", {})
            .get("misc", {})
            .get("max_steps", 128),
            default=128,
            min_value=1,
            field_name="agent_runner.config.misc.max_steps",
        )
        config = MainAgentBuildConfig(
            tool_call_timeout=run_context.tool_call_timeout,
            tool_call_timeout_exclude=run_context.tool_call_timeout_exclude,
            fallback_provider_ids=cfg.get("agent_runner", {})
            .get("config", {})
            .get("model", {})
            .get("fallback_provider_ids", []),
            **resolve_context_compression_config(
                cfg.get("agent_runner", {}).get("config", {}).get("compression", {})
            ),
            streaming_response=provider_settings.get("stream", False),
            llm_safety_mode=persona_config.get("safety_mode", True),
            safety_mode_strategy=persona_config.get(
                "safety_mode_strategy", "system_prompt"
            ),
            computer_use_runtime=provider_settings.get("computer_use_runtime", "none"),
            sandbox_cfg=provider_settings.get("sandbox", {}),
            provider_settings=provider_settings,
        )

        req = ProviderRequest()
        conv = await _get_session_conv(event=cron_event, plugin_context=ctx)
        if stop_signal.is_set():
            return
        req.conversation = conv
        req.contexts = json.loads(conv.history)

        bg = json.dumps(extras["background_task_result"], ensure_ascii=False)
        req.system_prompt += BACKGROUND_TASK_RESULT_WOKE_SYSTEM_PROMPT.format(
            background_task_result=bg
        )
        req.prompt = (
            "Proceed according to your system instructions. "
            "Output using same language as previous conversation. "
            "If you need to deliver the result to the user immediately, "
            "you MUST use `send_message_to_user` tool to send the message directly to the user, "
            "otherwise the user will not see the result. "
            "After completing your task, summarize and output your actions and results. "
        )
        if not req.func_tool:
            req.func_tool = ToolSet()
        req.func_tool.add_tool(
            ctx.get_llm_tool_manager().get_builtin_tool(SendMessageToUserTool)
        )

        result = await build_main_agent(
            event=cron_event, plugin_context=ctx, config=config, req=req
        )
        if stop_signal.is_set():
            return
        if not result:
            logger.error(f"Failed to build main agent for background task {tool_name}.")
            return

        runner = result.agent_runner
        async for _ in runner.step_until_done(agent_max_step):
            # agent will send message to user via using tools
            pass
        llm_resp = runner.get_final_llm_resp()
        task_meta = extras.get("background_task_result", {})
        summary_note = (
            f"[BackgroundTask] {summary_name} "
            f"(task_id={task_meta.get('task_id', task_id)}) finished. "
            f"Result: {task_meta.get('result') or result_text or 'no content'}"
        )
        if llm_resp and llm_resp.completion_text:
            summary_note += (
                f"I finished the task, here is the result: {llm_resp.completion_text}"
            )
        await persist_agent_history(
            ctx.conversation_manager,
            event=cron_event,
            req=req,
            summary_note=summary_note,
        )
        if not llm_resp:
            logger.warning("background task agent got no response")
            return
        if (
            not cron_event._has_send_oper
            and event.get_platform_name() == "webchat"
            and llm_resp.completion_text
            and not stop_signal.is_set()
        ):
            # A normal final answer must reach ChatUI even when the awakened
            # model did not explicitly call send_message_to_user.
            delivered = await ctx.send_message(
                session, MessageChain().message(llm_resp.completion_text)
            )
            cron_event._has_send_oper = bool(delivered)
        # Set once anything reaches this session, e.g. via send_message_to_user.
        if not cron_event._has_send_oper:
            logger.warning(
                f"Background task {tool_name} (task_id={task_id}) finished, but "
                "nothing was sent to the user. The result was only saved to the "
                "conversation history."
            )

    @classmethod
    async def _execute_local(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
        *,
        tool_call_timeout: float | None = None,
        **tool_args,
    ):
        event = run_context.context.event
        if not event:
            raise ValueError("Event must be provided for local function tools.")

        is_override_call = False
        for ty in type(tool).mro():
            if "call" in ty.__dict__ and ty.__dict__["call"] is not FunctionTool.call:
                is_override_call = True
                break

        # 检查 tool 下有没有 run 方法
        if not tool.handler and not hasattr(tool, "run") and not is_override_call:
            raise ValueError("Tool must have a valid handler or override 'run' method.")

        awaitable = None
        method_name = ""
        if tool.handler:
            awaitable = tool.handler
            method_name = "decorator_handler"
        elif is_override_call:
            awaitable = tool.call
            method_name = "call"
        elif hasattr(tool, "run"):
            awaitable = getattr(tool, "run")
            method_name = "run"
        if awaitable is None:
            raise ValueError("Tool must have a valid handler or override 'run' method.")

        from astrbot.core.ptc.tool import RunCodeTool
        from astrbot.core.tools.file_approval import eligible, execution_budget
        from astrbot.core.utils.webchat_access import DashboardPrincipal

        can_seek_approval = (
            tool.name
            in (
                "astrbot_file_write_tool",
                "astrbot_file_edit_tool",
                "astrbot_apply_patch",
                "astrbot_file_remove",
                "astrbot_execute_shell",
                "astrbot_execute_python",
            )
            and hasattr(event, "get_extra")
            and isinstance(event.get_extra("_dashboard_account"), DashboardPrincipal)
            and eligible(
                event,
                run_context.context.context.get_config(umo=event.unified_msg_origin),
            )
        )

        effective_timeout = tool_call_timeout or run_context.tool_call_timeout
        from astrbot.builtin_stars.session_messages.tools import WaitForChatMessageTool
        from astrbot.builtin_stars.session_messages.wait_sessions import (
            WaitForChatSessionsTool,
        )
        from astrbot.core.agent_teams.autonomous_tools import TeamManageTool

        waiting_for_members = (
            isinstance(tool, TeamManageTool) and tool_args.get("action") == "wait"
        )
        if isinstance(tool, ShellSessionTool) and tool_args.get("action") in {
            "poll",
            "write",
            "write_line",
            "interrupt",
        }:
            yield_time_ms = tool_args.get("yield_time_ms", 5_000)
            if isinstance(yield_time_ms, int) and 0 <= yield_time_ms <= 300_000:
                # Allow the requested wait plus time to write input and collect output.
                effective_timeout = max(effective_timeout, yield_time_ms / 1000 + 5)

        wrapper = call_local_llm_tool(
            context=run_context,
            handler=awaitable,
            method_name=method_name,
            **tool_args,
        )
        async with aclosing(wrapper):
            while True:
                timeout: float | None = None
                try:
                    if (
                        isinstance(tool, RunCodeTool)
                        or tool.name in run_context.tool_call_timeout_exclude
                        or waiting_for_members
                        or isinstance(
                            getattr(tool, "_wrapped", tool),
                            (WaitForChatMessageTool, WaitForChatSessionsTool),
                        )
                    ):
                        # Excluded tools wait indefinitely: they manage their own
                        # waiting (e.g. polling a subagent or waiting for user
                        # input) and always return on their own.
                        resp = await anext(wrapper)
                    elif can_seek_approval:
                        from anyio import fail_after

                        timeout = effective_timeout

                        with fail_after(timeout) as budget:
                            token = execution_budget.set((budget, timeout))
                            try:
                                resp = await anext(wrapper)
                            finally:
                                execution_budget.reset(token)
                    else:
                        timeout = effective_timeout
                        resp = await asyncio.wait_for(
                            anext(wrapper),
                            timeout=timeout,
                        )
                    if resp is not None:
                        if isinstance(resp, mcp.types.CallToolResult):
                            yield resp
                        else:
                            text_content = mcp.types.TextContent(
                                type="text",
                                text=str(resp),
                            )
                            yield mcp.types.CallToolResult(content=[text_content])
                    else:
                        # NOTE: Tool 在这里直接请求发送消息给用户
                        # TODO: 是否需要判断 event.get_result() 是否为空?
                        # 如果为空,则说明没有发送消息给用户,并且返回值为空,将返回一个特殊的 TextContent,其内容如"工具没有返回内容"
                        if res := run_context.context.event.get_result():
                            if res.chain:
                                try:
                                    await event.send(
                                        MessageChain(
                                            chain=res.chain,
                                            type="tool_direct_result",
                                        )
                                    )
                                except Exception as e:
                                    logger.error(
                                        f"Tool 直接发送消息失败: {e}",
                                        exc_info=True,
                                    )
                        yield None
                except (TimeoutError, asyncio.TimeoutError):
                    from astrbot.core.ptc.result import current_subcall

                    if (subcall := current_subcall.get()) is not None:
                        subcall.error = "TIMEOUT"
                        return
                    timeout_text = f"{timeout:g}" if timeout is not None else "None"
                    raise Exception(
                        f"tool {tool.name} execution timeout after {timeout_text} seconds.",
                    )
                except StopAsyncIteration:
                    break

    @classmethod
    async def _execute_mcp(
        cls,
        tool: FunctionTool,
        run_context: ContextWrapper[AstrAgentContext],
        **tool_args,
    ):
        res = await tool.call(run_context, **tool_args)
        if not res:
            return
        yield res

    @staticmethod
    def _build_subagent_system_prompt(
        umo: str, tool: HandoffTool, prov_settings: dict, workdir: Path | None
    ) -> str:
        agent_name = getattr(tool.agent, "name", None)
        base = tool.agent.instructions or ""
        subagent_system_prompt = (
            f"# Role\nYour name is **{agent_name}** (used for tool calling)\n{base}\n"
        )
        if agent_name:
            runtime = prov_settings.get("computer_use_runtime", "local")
            subagent_system_prompt += SubAgentManager.build_subagent_system_prompt(
                umo, agent_name, runtime, workdir
            )
        return subagent_system_prompt

    @staticmethod
    def _build_fork_prompt(
        agent_name: str,
        subagent_system_prompt: str,
        input_: T.Any,
        denied_tools: list[str] | None = None,
    ) -> str:
        """Build the fork-mode instruction appended after the inherited prefix.

        Args:
            agent_name: Name of the forked subagent.
            subagent_system_prompt: The subagent's own instruction block.
            input_: The delegated task text from the handoff tool call.
            denied_tools: Tools visible in the inherited payload but denied to
                subagents (main-agent-only tools present in the main agent's
                toolset). Rendered as a "Denied Tools" section so the fork
                does not waste a round discovering the rejection.

        Returns:
            The user message text appended after the inherited context.
        """
        denied_section = ""
        if denied_tools:
            denied_section = (
                "\n## Denied Tools\n"
                "The following tools are NOT available to you as a subagent — "
                "calls will be rejected: "
                + ", ".join(f"`{name}`" for name in denied_tools)
                + "\nDo not call them; work with the inherited context and the "
                "remaining tools.\n"
            )
        return (
            "[SUBAGENT MODE: FORK] You are now acting as the subagent "
            f'"{agent_name}", forked from the orchestrating agent.\n'
            "The conversation above is inherited from the orchestrator. "
            "Do not re-answer it; focus only on the task below.\n"
            f"{subagent_system_prompt}\n"
            f"{denied_section}"
            f"\n## Your Task\n{input_ if input_ is not None else ''}"
        )

    @classmethod
    def _build_fork_toolset(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        tool: HandoffTool,
        mcp_policy: bool = False,
    ) -> tuple[ToolSet | None, str | None]:
        """Inherit the main agent's tool set for a forked subagent.

        The inherited ToolSet object serializes byte-identically to what the
        main agent already sent, so the provider prefix cache also covers the
        tools block.

        Args:
            run_context: The main agent's run context.
            tool: The handoff tool being executed.
            mcp_policy: Whether to apply the dynamic subagent MCP policy.

        Returns:
            The original tool set and the schema mode used to present it to the
            provider. Falls back to the subagent's configured toolset when the
            main runner is unavailable.
        """
        main_runner = (run_context.context.extra or {}).get("main_agent_runner")
        if main_runner is None:
            logger.warning(
                "[SubAgent:Fork] Main agent runner not found in run context; "
                "falling back to normal-mode toolset construction."
            )
            return cls._build_handoff_toolset(
                run_context, tool.agent.tools, mcp_policy=mcp_policy
            ), None
        schema_mode = getattr(main_runner, "tool_schema_mode", "full")
        if schema_mode == "tool_discovery":
            return main_runner.tool_discovery_raw_tool_set, schema_mode
        return main_runner.effective_raw_tool_set, (
            schema_mode if schema_mode == "skills_like" else None
        )

    @classmethod
    async def _fork_context_fits(
        cls,
        run_context: ContextWrapper[AstrAgentContext],
        ctx: T.Any,
        prov_id: str,
        agent_name: str,
        subagent_system_prompt: str,
        input_: T.Any,
    ) -> bool:
        """Check whether the estimated fork prefix leaves room for execution.

        Forking only pays off while the subagent's ContextManager will not
        compress the inherited prefix early in its run, so this uses the
        same estimator (EstimateTokenCounter) and the same
        max_context_tokens the subagent runner will apply on its first
        step, but a decision line well below the compression trigger
        (``_FORK_MAX_USAGE_RATIO``): the estimate does not include
        per-request tool schemas, and the subagent's own steps consume
        unbounded tokens on top of the prefix, so only a prefix that
        leaves ample run headroom keeps the fork beneficial.

        Args:
            run_context: The main agent's run context.
            ctx: The plugin Context (for provider resolution).
            prov_id: The chat provider id the subagent will use.
            agent_name: Name of the delegated subagent.
            subagent_system_prompt: The subagent's instruction block.
            input_: The delegated task text.

        Returns:
            Whether the inherited prefix fits within the fork limit.
        """
        try:
            provider = await ctx.provider_manager.get_provider_by_id(prov_id)
        except Exception:
            provider = None

        max_context_tokens = 0
        if provider is not None:
            try:
                max_context_tokens = int(
                    provider.provider_config.get("max_context_tokens", 0) or 0
                )
            except (TypeError, ValueError):
                max_context_tokens = 0

        # Token guarding disabled (or provider unknown): compression never
        # triggers, the inherited prefix stays intact.
        if max_context_tokens <= 0:
            logger.debug("[SubAgent:Fork] No max_context_tokens limit is configured")
            return True

        fork_prompt = cls._build_fork_prompt(agent_name, subagent_system_prompt, input_)
        estimate_messages = list(run_context.messages) + [
            Message(role="user", content=fork_prompt)
        ]
        estimated_tokens = EstimateTokenCounter().count_tokens(estimate_messages)
        fits = estimated_tokens <= max_context_tokens * _FORK_MAX_USAGE_RATIO
        logger.debug(
            "[SubAgent:Fork] Prefix fits: %s (estimated %d tokens, limit %d, fork ratio %.2f)",
            fits,
            estimated_tokens,
            max_context_tokens,
            _FORK_MAX_USAGE_RATIO,
        )
        return fits

    @staticmethod
    def _save_subagent_history(
        umo: str, runner_messages: list[Message], agent_name: str
    ) -> None:
        if agent_name and runner_messages:
            # 仅在历史功能启用时保存历史
            if SubAgentManager.is_history_enabled():
                SubAgentManager.update_subagent_history(
                    umo, agent_name, runner_messages
                )
            else:
                logger.debug(
                    f"[SubAgentHistory] History is disabled, skipping save for {agent_name}"
                )
        else:
            return

    @staticmethod
    def _register_subagent_task(umo: str, agent_name: str | None) -> str | None:
        if not agent_name:
            return None
        try:
            session = SubAgentManager.get_session(umo)
            if session and (agent_name in session.subagents):
                subagent_task_id = SubAgentManager.create_pending_subagent_task(
                    session_id=umo, agent_name=agent_name
                )

                if subagent_task_id.startswith(RET_PENDING_TASK_CREATE_FAILED):
                    logger.info(
                        f"[SubAgent:BackgroundTask] Failed to created background task {subagent_task_id} for {agent_name}"
                    )
                else:
                    SubAgentManager.set_subagent_status(
                        session_id=umo,
                        agent_name=agent_name,
                        status=SubAgentStatus.RUNNING,
                    )

                    logger.info(
                        f"[SubAgent:BackgroundTask] Created background task {subagent_task_id} for {agent_name}"
                    )
                return subagent_task_id
        except Exception as e:
            logger.info(
                f"[SubAgent:BackgroundTask] Failed to created background task for {agent_name}: {e}"
            )
            return None

    @staticmethod
    def _build_background_submission_message(
        agent_name: str | None,
        original_task_id: str,
        subagent_task_id: str | None,
    ) -> mcp.types.TextContent:
        if subagent_task_id and not subagent_task_id.startswith(
            RET_PENDING_TASK_CREATE_FAILED
        ):
            return mcp.types.TextContent(
                type="text",
                text=(
                    f"Background task submitted. subagent_task_id={subagent_task_id}. "
                    f"SubAgent '{agent_name}' is working on the task. "
                    f"Use wait_for_subagent(subagent_name='{agent_name}', task_id='{subagent_task_id}') to get the result."
                ),
            )
        else:
            return mcp.types.TextContent(
                type="text",
                text=(
                    f"Background task submitted. task_id={original_task_id}. "
                    f"SubAgent '{agent_name}' is working on the task. "
                    f"You will be notified when it finishes."
                ),
            )

    @staticmethod
    def _get_subagent_execution_timeout() -> float:
        try:
            return SubAgentManager.get_execution_timeout()
        except Exception:
            return -1

    @staticmethod
    def _handle_subagent_timeout(
        umo: str,
        agent_name: str,
    ) -> None:
        SubAgentManager.set_subagent_status(
            session_id=umo,
            agent_name=agent_name,
            status=SubAgentStatus.FAILED,
        )

    @staticmethod
    def _is_managed_subagent(umo: str, agent_name: str | None) -> bool:
        if not agent_name:
            return False
        session = SubAgentManager.get_session(umo)
        if session and agent_name in session.subagents:
            return True
        return False

    @classmethod
    async def _handle_subagent_background_result(
        cls,
        *,
        umo: str,
        agent_name: str,
        task_id: str | None,
        result_text: str,
        error_text: str | None,
        execution_time: float,
        run_context: ContextWrapper[AstrAgentContext],
        tool: HandoffTool,
        tool_args: dict,
    ) -> None:
        success = error_text is None
        status = SubAgentStatus.COMPLETED if success else SubAgentStatus.FAILED
        SubAgentManager.set_subagent_status(
            session_id=umo, agent_name=agent_name, status=status
        )

        SubAgentManager.store_subagent_result(
            session_id=umo,
            agent_name=agent_name,
            success=success,
            result=result_text,
            task_id=task_id,
            error=error_text,
            execution_time=execution_time,
        )

        if not await cls._maybe_wake_main_agent_after_background(
            run_context=run_context,
            tool=tool,
            task_id=task_id,
            agent_name=agent_name,
            result_text=result_text,
            tool_args=tool_args,
        ):
            return

    @classmethod
    async def _maybe_wake_main_agent_after_background(
        cls,
        *,
        run_context: ContextWrapper[AstrAgentContext],
        tool: HandoffTool,
        task_id: str,
        agent_name: str | None,
        result_text: str,
        tool_args: dict,
    ) -> bool:
        event = run_context.context.event
        try:
            context_extra = getattr(run_context.context, "extra", None)
            if context_extra and isinstance(context_extra, dict):
                main_agent_runner = context_extra.get("main_agent_runner")
                main_agent_is_running = (
                    main_agent_runner is not None
                    and not event.get_extra("_main_agent_execution_finished", False)
                    and not main_agent_runner.done()
                )
            else:
                main_agent_is_running = False
        except Exception as e:
            logger.error("Failed to check main agent status: %s", e)
            main_agent_is_running = False  # 异常时尝试通知，避免结果丢失

        if main_agent_is_running:
            return False
        else:
            await cls._wake_main_agent_for_background_result(
                run_context=run_context,
                task_id=task_id,
                tool_name=tool.name,
                result_text=result_text,
                tool_args=tool_args,
                note=(
                    event.get_extra("background_note")
                    or f"Background task for subagent '{agent_name}' finished."
                ),
                summary_name=f"Dedicated to subagent `{agent_name}`",
                extra_result_fields={"subagent_name": agent_name},
            )
            return True


async def call_local_llm_tool(
    context: ContextWrapper[AstrAgentContext],
    handler: T.Callable[
        ...,
        T.Awaitable[MessageEventResult | mcp.types.CallToolResult | str | None]
        | T.AsyncGenerator[MessageEventResult | CommandResult | str | None, None],
    ],
    method_name: str,
    *args,
    **kwargs,
) -> T.AsyncGenerator[T.Any, None]:
    """执行本地 LLM 工具的处理函数并处理其返回结果"""
    ready_to_call = None  # 一个协程或者异步生成器

    trace_ = None

    event = context.context.event

    try:
        if method_name == "run" or method_name == "decorator_handler":
            ready_to_call = handler(event, *args, **kwargs)
        elif method_name == "call":
            ready_to_call = handler(context, *args, **kwargs)
        else:
            raise ValueError(f"未知的方法名: {method_name}")
    except ValueError as e:
        raise Exception(f"Tool execution ValueError: {e}") from e
    except TypeError as e:
        # 获取函数的签名（包括类型），除了第一个 event/context 参数。
        try:
            sig = inspect.signature(handler)
            params = list(sig.parameters.values())
            # 跳过第一个参数（event 或 context）
            if params:
                params = params[1:]

            param_strs = []
            for param in params:
                param_str = param.name
                if param.annotation != inspect.Parameter.empty:
                    # 获取类型注解的字符串表示
                    if isinstance(param.annotation, type):
                        type_str = param.annotation.__name__
                    else:
                        type_str = str(param.annotation)
                    param_str += f": {type_str}"
                if param.default != inspect.Parameter.empty:
                    param_str += f" = {param.default!r}"
                param_strs.append(param_str)

            handler_param_str = (
                ", ".join(param_strs) if param_strs else "(no additional parameters)"
            )
        except Exception:
            handler_param_str = "(unable to inspect signature)"

        raise Exception(
            f"Tool handler parameter mismatch, please check the handler definition. Handler parameters: {handler_param_str}"
        ) from e
    except Exception as e:
        trace_ = traceback.format_exc()
        raise Exception(f"Tool execution error: {e}. Traceback: {trace_}") from e

    if not ready_to_call:
        return

    if inspect.isasyncgen(ready_to_call):
        _has_yielded = False
        try:
            async with aclosing(iterate_in_task(ready_to_call)) as results:
                async for ret in results:
                    # 这里逐步执行异步生成器, 对于每个 yield 返回的 ret, 执行下面的代码
                    # 返回值只能是 MessageEventResult 或者 None（无返回值）
                    _has_yielded = True
                    if isinstance(ret, MessageEventResult | CommandResult):
                        # 如果返回值是 MessageEventResult, 设置结果并继续
                        event.set_result(ret)
                        yield
                    else:
                        # 如果返回值是 None, 则不设置结果并继续
                        # 继续执行后续阶段
                        yield ret
            if not _has_yielded:
                # 如果这个异步生成器没有执行到 yield 分支
                yield
        except Exception as e:
            logger.error(f"Previous Error: {trace_}")
            raise e
    elif inspect.iscoroutine(ready_to_call):
        # 如果只是一个协程, 直接执行
        ret = await ready_to_call
        if isinstance(ret, MessageEventResult | CommandResult):
            event.set_result(ret)
            yield
        else:
            yield ret
