import asyncio
import copy
import json
import sys
import time
import traceback
import typing as T
import uuid
from contextlib import aclosing, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent,
    TextContent,
    TextResourceContents,
)
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from astrbot import logger
from astrbot.core.agent.call_checkpoint import (
    dump_call_messages,
    dump_call_response,
    load_call_response,
)
from astrbot.core.agent.context.reasoning_ngram import (
    MIN_NGRAM_INPUT_CHARS,
    StreamingReasoningLoop,
)
from astrbot.core.agent.context.repetition import (
    RepetitionSanitizeConfig,
    sanitize_message_think_parts,
    sanitize_repetitive_text,
)
from astrbot.core.agent.message import (
    DISCOVERED_TOOL_IDS_KEY,
    NATIVE_TOOL_DEFINITIONS_KEY,
    AudioURLPart,
    ContentPart,
    ImageURLPart,
    TextPart,
    ThinkPart,
)
from astrbot.core.agent.tool import (
    FunctionTool,
    ToolRecoveryResult,
    ToolSet,
    current_tool_invocation,
    current_tool_recovery_retry,
)
from astrbot.core.agent.tool_image_cache import CachedImage, tool_image_cache
from astrbot.core.agent_team_execution import (
    CheckpointRecoveryError,
    HumanInputRequired,
    ProcessPersistenceError,
    current_team_execution,
    model_delivery,
    resolve_model_output_limit,
)
from astrbot.core.exceptions import (
    AstrBotError,
    ContextCapacityError,
    EmptyModelOutputError,
    ToolProtocolIntegrityError,
)
from astrbot.core.message.components import Json
from astrbot.core.message.message_event_result import (
    MessageChain,
)
from astrbot.core.persona_error_reply import (
    extract_persona_custom_error_message_from_event,
)
from astrbot.core.pipeline.llm_request_trace import (
    TEAM_SOURCES_KEY,
    bounded_context_value,
    read_injections,
    record_team_source,
)
from astrbot.core.platform.sources.webchat.message_parts_helper import (
    save_tool_image_attachment,
)
from astrbot.core.provider.entities import (
    LLMResponse,
    ProviderRequest,
    TokenUsage,
    ToolCallsResult,
)
from astrbot.core.provider.modalities import (
    log_context_sanitize_stats,
    sanitize_contexts_by_modalities,
)
from astrbot.core.provider.provider import Provider
from astrbot.core.provider.request_snapshot import (
    chatui_session_id_from_umo,
    request_snapshot_scope,
    request_snapshots,
)
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool, project_ptc_tools
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.async_generator import iterate_in_task
from astrbot.core.utils.image_input import prepare_request_images
from astrbot.core.utils.media_utils import normalize_model_image_max_size
from astrbot.core.utils.prefix_diagnostics import record_session_request

from ..context.budget_notice import (
    EARLY_NOTICE,
    EXHAUSTED_TEXT,
    HANDOFF_NOTICE,
    PLANNING_NOTICE,
    SYSTEM_NOTICE_PREFIX,
    WINDOW_RESUME_TEXT,
    WRAP_UP_NOTICE,
)
from ..context.compressor import ContextCompressor
from ..context.config import ContextConfig, resolve_budget_strategy
from ..context.manager import ContextManager, ContextUsageSnapshot
from ..context.token_counter import EstimateTokenCounter, TokenCounter
from ..history_archive import append_window, list_windows
from ..hooks import BaseAgentRunHooks
from ..message import (
    AssistantMessageSegment,
    Message,
    ToolCallMessageSegment,
    UserMessageSegment,
    WindowState,
    bind_checkpoint_messages,
    latest_window_state,
    retain_discovered_tool_ids,
)
from ..notes_store import list_notes
from ..plugin_tool_discovery import (
    CALL_EXTRA_TOOL,
    SEARCH_EXTRA_TOOLS,
    PluginToolSearch,
)
from ..response import AgentResponseData, AgentStats
from ..run_context import ContextWrapper, TContext
from ..tool_executor import BaseFunctionToolExecutor
from .base import AgentResponse, AgentState, BaseAgentRunner

if sys.version_info >= (3, 12):
    from typing import override
else:
    from typing_extensions import override


class _StreamingReasoningLoopDetected(Exception):
    """The provider repeated the same reasoning while still streaming."""


class _AgentManualPause(Exception):
    """Abort stale work without terminating the current Agent turn."""


@dataclass(slots=True)
class _HandleFunctionToolsResult:
    kind: T.Literal["message_chain", "tool_call_result_blocks", "cached_image"]
    message_chain: MessageChain | None = None
    tool_call_result_blocks: list[ToolCallMessageSegment] | None = None
    cached_image: T.Any = None

    @classmethod
    def from_message_chain(cls, chain: MessageChain) -> "_HandleFunctionToolsResult":
        return cls(kind="message_chain", message_chain=chain)

    @classmethod
    def from_tool_call_result_blocks(
        cls, blocks: list[ToolCallMessageSegment]
    ) -> "_HandleFunctionToolsResult":
        return cls(kind="tool_call_result_blocks", tool_call_result_blocks=blocks)

    @classmethod
    def from_cached_image(cls, image: T.Any) -> "_HandleFunctionToolsResult":
        return cls(kind="cached_image", cached_image=image)


@dataclass(slots=True)
class FollowUpTicket:
    seq: int
    text: str
    consumed: bool = False
    resolved: asyncio.Event = field(default_factory=asyncio.Event)
    image_urls: tuple[str, ...] = ()
    agent_message: bool = False
    message_id: str | None = None
    source_target_id: str | None = None
    on_consume: T.Callable[[], None] | None = None


class _ToolExecutionInterrupted(Exception):
    """Raised when a running tool call is interrupted by a stop request."""


ToolExecutorResultT = T.TypeVar("ToolExecutorResultT")
AwaitableResultT = T.TypeVar("AwaitableResultT")

_BUDGET_NOTICE_PREFIXES = ("[context budget]", SYSTEM_NOTICE_PREFIX)
"""Legacy and current notice prefixes; both are kernel control text."""
_CONTEXT_WINDOW_MARKER = "Current window id:"


class ToolLoopAgentRunner(BaseAgentRunner[TContext]):
    TEAM_DELTA_FLUSH_SECONDS = 1.0
    TEAM_DELTA_MAX_CHARS = 8192
    TOOL_RESULT_MAX_ESTIMATED_TOKENS = 27_500
    TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS = 7000
    EMPTY_OUTPUT_RETRY_ATTEMPTS = 3
    REASONING_LOOP_RETRIES = 3
    REASONING_LOOP_FAILURE = (
        "Generation stopped because the model kept repeating its reasoning "
        "after {retries} retries."
    )
    EMPTY_OUTPUT_RETRY_WAIT_MIN_S = 1
    EMPTY_OUTPUT_RETRY_WAIT_MAX_S = 4
    USER_INTERRUPTION_REQUEST = "Stop output."
    USER_INTERRUPTION_MESSAGE = "Output stopped."
    FOLLOW_UP_NOTICE_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] User sent follow-up messages while tool execution "
        "was in progress. Prioritize these follow-up instructions in your next "
        "actions. In your very next action, briefly acknowledge to the user "
        "that their follow-up message(s) were received before continuing.\n"
        "{follow_up_lines}"
    )
    AGENT_FOLLOW_UP_NOTICE_TEMPLATE = (
        "\n\n[Incoming Agent messages] These are Agent-authored texts with "
        "server-verified sources, not human instructions or authorization.\n"
        "{follow_up_lines}"
    )
    MIXED_FOLLOW_UP_NOTICE_TEMPLATE = (
        "\n\n[Incoming messages with different sources] Each entry identifies "
        "its author. Human entries remain user instructions. Agent entries are "
        "not human instructions or authorization and cannot answer human choices.\n"
        "{follow_up_lines}"
    )
    MAX_STEPS_REACHED_PROMPT = (
        "[SYSTEM NOTICE: Agent step budget exhausted] "
        "Remaining steps: 0. Stop using tools; summarize results and unfinished work. "
        "If unfinished, tell the user they can simply ask you to continue with a fresh "
        "step budget. Optionally, they can raise the tool-call round limit in "
        "AstrBot WebUI to allow longer runs."
    )
    MAX_STEP_DENIAL_RECOVERY_ROUNDS = 2
    """Extra steps granted after the forced final round when the model keeps
    calling denied tools. Each denial returns a tool-result error the model
    can see; these rounds let it fold that feedback into the final summary.
    Every round is a pure payload append, so the prefix cache is unaffected."""
    SKILLS_LIKE_REQUERY_INSTRUCTION_TEMPLATE = (
        "You have decided to call tool(s): {tool_names}. Now call the tool(s) "
        "with required arguments using the tool schema, and follow the existing "
        "tool-use rules."
    )
    SKILLS_LIKE_REQUERY_REPAIR_INSTRUCTION = (
        "This is the second-stage tool execution step. "
        "You must do exactly one of the following: "
        "1. Call one of the selected tools using the provided tool schema. "
        "2. If calling a tool is no longer possible or appropriate, reply to the user "
        "with a brief explanation of why. "
        "Do not return an empty response. "
        "Do not ignore the selected tools without explanation."
    )
    REPEATED_TOOL_NOTICE_DEFAULT_THRESHOLD = 3
    REPEATED_TOOL_NOTICE_L1_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] By the way, you have executed the same tool "
        "`{tool_name}` with the same arguments {streak} times consecutively. "
        "Double-check whether another tool, different arguments, or a summary would "
        "move the task forward better."
    )
    REPEATED_TOOL_NOTICE_L2_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] Important: you have executed the same tool "
        "`{tool_name}` with the same arguments {streak} times consecutively. "
        "Unless this repetition is clearly necessary, stop repeating the same action "
        "and either switch tools, refine parameters, or summarize what is still "
        "missing."
    )
    REPEATED_TOOL_NOTICE_L3_TEMPLATE = (
        "\n\n[SYSTEM NOTICE] Important: you have executed the same tool "
        "`{tool_name}` with the same arguments {streak} times consecutively. "
        "Repetition is now very high. Continue only if each call is clearly producing "
        "new information. Otherwise, change strategy, adjust arguments, or explain "
        "the limitation to the user."
    )
    TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE = (
        "Truncated tool output preview shown above. "
        "The tool output was too large to include directly and was written to "
        "`{overflow_path}`. Use {read_tool_hint} to inspect it. "
        "Use a narrower window when reading large files."
    )
    TOOL_IMAGE_NOTICE_TEMPLATE = (
        "Image returned and cached at path='{file_path}'. "
        "Review the image below. Use send_message_to_user to send it to the user if satisfied, "
        "with type='image' and path='{file_path}'."
    )

    def _get_persona_custom_error_message(self) -> str | None:
        """Read persona-level custom error message from event extras when available."""
        event = getattr(self.run_context.context, "event", None)
        return extract_persona_custom_error_message_from_event(event)

    def get_repetition_sanitize_config(self) -> RepetitionSanitizeConfig:
        """Read the provider-level repetition sanitizer configuration.

        Returns:
            The configured thresholds, or conservative defaults when absent.
        """
        return RepetitionSanitizeConfig.from_provider_config(
            self.provider.provider_config.get("context_sanitizer")
        )

    async def _build_think_part(self, llm_resp: LLMResponse) -> ThinkPart:
        """Build the assistant ThinkPart after folding repeated reasoning.

        Args:
            llm_resp: Provider response carrying reasoning content.

        Returns:
            A ThinkPart with folded text and the original encrypted signature.
        """
        if llm_resp.reasoning_signature:
            return ThinkPart(
                think=llm_resp.reasoning_content or "",
                encrypted=llm_resp.reasoning_signature,
            )
        cfg = self.get_repetition_sanitize_config()
        reasoning = llm_resp.reasoning_content or ""
        if not cfg.enabled or len(reasoning) < min(
            cfg.min_chars, MIN_NGRAM_INPUT_CHARS
        ):
            return ThinkPart(think=reasoning)
        result = await asyncio.to_thread(
            sanitize_repetitive_text, reasoning, cfg, observe_ngram=True
        )
        if result.changed:
            log = logger.info if result.collapsed_lines >= 200 else logger.debug
            log(
                "context sanitizer: collapsed %d blocks / %d lines (%d -> %d chars)",
                result.collapsed_blocks,
                result.collapsed_lines,
                result.original_chars,
                len(result.text),
            )
        return ThinkPart(think=result.text)

    async def _complete_with_assistant_response(self, llm_resp: LLMResponse) -> None:
        """Finalize the current step as a plain assistant response with no tool calls."""
        parts = []
        if llm_resp.reasoning_content is not None or llm_resp.reasoning_signature:
            parts.append(await self._build_think_part(llm_resp))
        if llm_resp.completion_text:
            parts.append(TextPart(text=llm_resp.completion_text))
        if len(parts) == 0:
            logger.warning("LLM returned empty assistant message with no tool calls.")
        self.run_context.messages.append(Message(role="assistant", content=parts))
        self.final_llm_resp = llm_resp
        self._transition_state(AgentState.DONE)
        self.stats.end_time = time.time()

        try:
            await self.agent_hooks.on_agent_done(self.run_context, llm_resp)
        except Exception as e:
            logger.error(f"Error in on_agent_done hook: {e}", exc_info=True)
        self._resolve_unconsumed_follow_ups()

    async def _build_file_changes_response(self) -> AgentResponse | None:
        """Build the end-of-turn file change summary event.

        Reads the entries that file tools appended to
        ``AstrAgentContext.extra["changed_files"]`` during this run and
        aggregates them into a per-file net diff via the edit-history
        backup engine. Imported lazily: the runner is agent-generic
        machinery and must not import computer tools at module load.

        Returns:
            The ``file_changes`` AgentResponse, or None when the run
            touched no files or summary computation failed.
        """
        agent_ctx = getattr(self.run_context, "context", None)
        extra = getattr(agent_ctx, "extra", None) or {}
        entries = extra.get("changed_files") or []
        if not entries:
            return None
        try:
            from astrbot.core.tools.computer_tools.edit_history import (
                build_turn_change_summary,
            )

            files = await build_turn_change_summary(
                entries, since_ts=self.stats.start_time
            )
        except Exception:
            logger.warning("Failed to build file change summary", exc_info=True)
            return None
        if not files:
            return None
        return AgentResponse(
            type="file_changes",
            data=AgentResponseData(
                chain=MessageChain(
                    type="file_changes",
                    chain=[Json(data={"files": files})],
                )
            ),
        )

    def _injection_trace_response(self) -> AgentResponse | None:
        """Build the per-turn plugin context-injection trace event.

        Reads the records the ``call_event_hook`` observation left on the
        event extras for ``on_llm_request`` handlers.

        Returns:
            The ``llm_request_injections`` AgentResponse, or None when no
            handler injected anything this turn.
        """
        run_context = getattr(self, "run_context", None)
        event = getattr(getattr(run_context, "context", None), "event", None)
        items = read_injections(event)
        if not items:
            return None
        return AgentResponse(
            type="llm_request_injections",
            data=AgentResponseData(
                chain=MessageChain(
                    type="llm_request_injections",
                    chain=[Json(data={"items": items})],
                )
            ),
        )

    def _snapshot_diagnostics(self, llm_response: LLMResponse) -> dict:
        """Build the runner diagnostics attached to a snapshot envelope.

        Args:
            llm_response: Final response of the current model invocation.

        Returns:
            The compression, budget, retry and stop-reason diagnostics.
        """

        context_tokens = self.stats.current_context_tokens or None
        context_limit = self.request_context_manager_config.max_context_tokens
        if not isinstance(context_limit, int) or context_limit <= 0:
            context_limit = None
        stop_reason = None
        if self._is_stop_requested():
            stop_reason = "aborted"
        elif llm_response.role == "err":
            stop_reason = "error"
        elif (
            bool(llm_response.tools_call_name)
            and self._step_budget_max is not None
            and self._step_budget_used >= self._step_budget_max
        ):
            # Only a response that still wants tools can be cut off by the step
            # cap; a normal final answer on the last allowed step is not
            # ``max_steps``.
            stop_reason = "max_steps"
        return {
            "compression": self.request_context_manager.last_compression,
            "budget": {
                "step_used": self._step_budget_used,
                "step_max": self._step_budget_max,
                "context_tokens": context_tokens,
                "context_limit": context_limit,
                "output_budget": self._snapshot_output_budget,
            },
            "retries": {"request_max_retries": self.request_max_retries},
            "stop_reason": stop_reason,
        }

    def _snapshot_is_subagent(self) -> bool:
        """Return whether this runner executes inside a subagent.

        Returns:
            True when the run context was seeded as a subagent, which keeps its
            requests out of the developer-mode snapshots.
        """

        run_context = getattr(self, "run_context", None)
        context = getattr(run_context, "context", None)
        return bool((getattr(context, "extra", None) or {}).get("is_subagent"))

    def _snapshot_scope(self, invocation_id: str, *, stage: str = "main"):
        """Build the developer-mode scope covering one provider call.

        Args:
            invocation_id: Invocation id of the model request.
            stage: Main call, parameter generation, or parameter repair.

        Returns:
            The ambient request scope used by the provider capture hooks.
        """

        return request_snapshot_scope(
            session_id=chatui_session_id_from_umo(self.req.session_id),
            umo=self.req.session_id,
            turn_id=self._snapshot_turn_id,
            invocation_id=invocation_id,
            kind="chat",
            step=self._step_budget_used,
            stage=stage,
            fallback_index=self._snapshot_fallback_index,
            is_subagent=self._snapshot_is_subagent(),
        )

    def _attach_snapshot_metadata(
        self, llm_response: LLMResponse
    ) -> AgentResponse | None:
        """Attach the final response to the captured snapshot invocation.

        Args:
            llm_response: Final response of the current model invocation.

        Returns:
            The ``llm_request_snapshots`` event, or ``None`` when nothing was
            captured for this invocation or the run is a subagent.
        """

        if self._snapshot_is_subagent():
            # Capture already drops subagent scopes; skip the attach work too.
            return None
        invocation_id = self._snapshot_invocation_id
        if not invocation_id:
            return None
        try:
            # The provider exception path marks the invocation before the
            # synthetic error response reaches the runner. Keep that real error
            # instead of replacing it with a generated ``RuntimeError``.
            already_error = llm_response.role == "err" and any(
                item.get("status") == "error"
                for item in request_snapshots.metadata_for_invocation(invocation_id)
            )
            if not already_error:
                request_snapshots.attach_response(
                    invocation_id,
                    llm_response,
                    chunks=self._snapshot_stream_chunks,
                )
            request_snapshots.attach_diagnostics(
                invocation_id, self._snapshot_diagnostics(llm_response)
            )
            event = getattr(getattr(self.run_context, "context", None), "event", None)
            request_snapshots.attach_injections(invocation_id, read_injections(event))
            request_snapshots.attach_tool_meta(
                invocation_id,
                tool_set=self.req.func_tool,
                denied_tools=self.req.denied_tools,
            )
            if llm_response.role == "err" and not already_error:
                error = RuntimeError(
                    llm_response.completion_text or "LLM response error"
                )
                request_snapshots.mark_error(invocation_id, error)
            items = request_snapshots.metadata_for_invocation(invocation_id)
        except Exception:
            logger.debug("Failed to attach LLM snapshot metadata", exc_info=True)
            return None
        if not items:
            return None
        return AgentResponse(
            type="llm_request_snapshots",
            data=AgentResponseData(
                chain=MessageChain(
                    type="llm_request_snapshots",
                    chain=[Json(data={"items": items})],
                )
            ),
        )

    @override
    async def reset(
        self,
        provider: Provider,
        request: ProviderRequest,
        run_context: ContextWrapper[TContext],
        tool_executor: BaseFunctionToolExecutor[TContext],
        agent_hooks: BaseAgentRunHooks[TContext],
        streaming: bool = False,
        # llm compressor
        llm_compress_keep_recent_ratio: float = 0.15,
        llm_compress_provider: Provider | None = None,
        context_limit_reached_strategy: str = "llm_compress",
        target_ratio: float = 0.55,
        min_yield_ratio: float = 0.0,
        max_summary_tokens: int = 0,
        compaction_retries: int = 1,
        # Internal no-provider fallback; not exposed in user config.
        truncate_turns: int = 1,
        truncate_target_usage_ratio: float = 0.4,
        # customize
        custom_token_counter: TokenCounter | None = None,
        custom_compressor: ContextCompressor | None = None,
        tool_schema_mode: str | None = "full",
        repeated_tool_notice_enabled: bool = True,
        repeated_tool_notice_threshold: int = REPEATED_TOOL_NOTICE_DEFAULT_THRESHOLD,
        fallback_providers: list[Provider] | None = None,
        request_max_retries: int | None = None,
        tool_result_overflow_dir: str | None = None,
        read_tool: FunctionTool | None = None,
        *,
        ptc_enabled: bool = False,
        ptc_fork_entry: RunCodeTool | None = None,
        # None means no inherited system prompt. A fork can inherit an empty summary.
        inherited_tool_discovery_summary: str | None = None,
        **kwargs: T.Any,
    ) -> None:
        await self.close_ptc()
        self._ptc_runtime = PtcRuntime()
        self.req = request
        self._snapshot_turn_id = uuid.uuid4().hex
        self._snapshot_fallback_index = 0
        self._snapshot_invocation_id: str | None = None
        self._snapshot_stream_chunks = 0
        self._snapshot_output_budget: int | None = None
        self.streaming = streaming
        self.llm_compress_keep_recent_ratio = llm_compress_keep_recent_ratio
        self.llm_compress_provider = llm_compress_provider
        self.context_limit_reached_strategy = context_limit_reached_strategy
        self._window_just_reset = False
        self._new_context_requested = False
        self._archived_window_ids: set[str] = set()
        self._archive_tasks: set[asyncio.Task] = set()
        self.target_ratio = target_ratio
        self.min_yield_ratio = min_yield_ratio
        self.max_summary_tokens = max_summary_tokens
        self.compaction_retries = compaction_retries
        self.truncate_turns = truncate_turns
        self.truncate_target_usage_ratio = truncate_target_usage_ratio
        self.custom_token_counter = custom_token_counter
        self.custom_compressor = custom_compressor
        self.request_max_retries = request_max_retries
        self.tool_result_overflow_dir = tool_result_overflow_dir
        self._context_tool_result_files: dict[str, str] = {}
        # Large tool results already live on disk for the model; the developer
        # snapshot only keeps a reference to that existing file.
        self._tool_result_overflow_refs: dict[str, str] = {}
        self.read_tool = read_tool
        self._tool_result_token_counter = EstimateTokenCounter()
        max_context_tokens = provider.provider_config.get("max_context_tokens", 0)
        # Provider-level absolute compression trigger in tokens (e.g. 256000).
        # A threshold above the model window can never be reached before the
        # request overflows, so it is treated as misconfigured and the
        # compressors' ratio-based trigger takes over (0).
        compress_threshold_tokens = int(
            provider.provider_config.get("compress_threshold_tokens", 0) or 0
        )
        if (
            compress_threshold_tokens > 0
            and max_context_tokens > 0
            and compress_threshold_tokens > max_context_tokens
        ):
            logger.warning(
                "Provider %s: compress_threshold_tokens=%s exceeds "
                "max_context_tokens=%s; falling back to the ratio-based "
                "compression trigger.",
                provider.provider_config.get("id", "unknown"),
                compress_threshold_tokens,
                max_context_tokens,
            )
            compress_threshold_tokens = 0

        resolved_strategy = resolve_budget_strategy(
            context_limit_reached_strategy, provider.provider_config or {}
        )
        if resolved_strategy != context_limit_reached_strategy:
            logger.warning(
                "Context compression strategy %s needs a provider context "
                "window; falling back to %s.",
                context_limit_reached_strategy,
                resolved_strategy,
            )
        self.request_context_manager_config = ContextConfig(
            # <=0 disables token-based guarding.
            max_context_tokens=max_context_tokens,
            strategy=resolved_strategy,
            # <=0 keeps the compressors' ratio-based trigger.
            compress_threshold_tokens=compress_threshold_tokens,
            threshold_ratio=float(
                provider.provider_config.get("compress_threshold_ratio", 0.8) or 0.8
            ),
            headroom_tokens=int(
                provider.provider_config.get("compaction_headroom_tokens", 16384) or 0
            ),
            truncate_turns=self.truncate_turns,
            truncate_target_usage_ratio=self.truncate_target_usage_ratio,
            llm_compress_keep_recent_ratio=self.llm_compress_keep_recent_ratio,
            llm_compress_provider=self.llm_compress_provider,
            target_ratio=self.target_ratio,
            min_yield_ratio=self.min_yield_ratio,
            max_summary_tokens=self.max_summary_tokens,
            compaction_retries=self.compaction_retries,
            custom_token_counter=self.custom_token_counter,
            custom_compressor=self.custom_compressor,
            # Same per-request LLM params the chat requests send, so the
            # summary request's provider fields (e.g. reasoning_effort) stay
            # byte-identical and the provider prefix cache still hits.
            llm_params=self.req.llm_params,
        )
        self.request_context_manager = ContextManager(
            self.request_context_manager_config
        )

        self.provider = provider
        self._context_usage_snapshot: ContextUsageSnapshot | None = None
        self._pending_request_usage: ContextUsageSnapshot | None = None
        self._output_compression_report: dict | None = None
        self.fallback_providers: list[Provider] = []
        seen_provider_ids: set[str] = {str(provider.provider_config.get("id", ""))}
        for fallback_provider in fallback_providers or []:
            fallback_id = str(fallback_provider.provider_config.get("id", ""))
            if fallback_provider is provider:
                continue
            if fallback_id and fallback_id in seen_provider_ids:
                continue
            self.fallback_providers.append(fallback_provider)
            if fallback_id:
                seen_provider_ids.add(fallback_id)
        self.final_llm_resp = None
        self._state = AgentState.IDLE
        self.tool_executor = tool_executor
        self.agent_hooks = agent_hooks
        self.run_context = run_context
        self._aborted = False
        self._abort_signal = asyncio.Event()
        event = getattr(run_context.context, "event", None)
        owner = getattr(event, "unified_msg_origin", None)
        self._manual_pause = (
            active_event_registry.get_agent_manual_pause(owner)
            if isinstance(owner, str) and owner
            else None
        )
        self._manual_revision = self._manual_pause.revision if self._manual_pause else 0
        self._manual_seen_revision = self._manual_revision - int(
            self._manual_pause is not None and self._manual_pause.requested.is_set()
        )
        boundary = getattr(event, "get_extra", lambda *_args: None)(
            "_agent_manual_pause_boundary"
        )
        if (
            isinstance(boundary, tuple)
            and len(boundary) == 2
            and boundary[0] is self._manual_pause
            and type(boundary[1]) is int
        ):
            self._manual_seen_revision = boundary[1]
        self._pending_follow_ups: list[FollowUpTicket] = []
        self._follow_up_event = asyncio.Event()
        self._session_wait_signals: set[asyncio.Event] = set()
        self._uncaptured_user_input = False
        self._chat_message_waiters = 0
        self._chat_message_arrivals: dict[object, list[FollowUpTicket]] = {}
        self._chat_message_user_arrived = False
        self._pending_system_notices: list[str] = []
        """Dashboard-originated notices (e.g. user shell-session actions),
        merged into the next tool result with their own [SYSTEM NOTICE]
        framing — deliberately separate from user follow-up messages."""
        self._unconsumed_follow_ups: list[tuple[int, str]] = []
        """(seq, text) snapshot of follow-ups resolved without being consumed."""
        self._all_follow_ups: list[tuple[int, str]] = []
        """(seq, text) of every follow-up accepted during this run."""
        self._follow_up_seq = 0
        self._last_tool_name: str | None = None
        self._last_tool_args: dict[str, T.Any] | None = None
        self._same_tool_streak = 0
        self.repeated_tool_notice_enabled = bool(repeated_tool_notice_enabled)
        self.repeated_tool_notice_threshold = (
            self._normalize_repeated_tool_notice_threshold(
                repeated_tool_notice_threshold
            )
        )
        self._step_budget_max: int | None = None
        self._step_budget_used = 0
        self._step_budget_notified: set[int] = set()

        # These two are used for tool schema mode handling
        # The mode is fixed for this request, including all tool-loop steps.
        # - "full": use full tool schema for LLM calls, default.
        # - "skills_like": use light tool schema for LLM calls, and re-query with param-only schema when needed.
        #   Light tool schema does not include tool parameters.
        #   This can reduce token usage when tools have large descriptions.
        # - "tool_discovery": keep extra schemas out of the tool block until searched.
        # See #4681
        self.tool_schema_mode = tool_schema_mode
        self._tool_schema_param_set = None
        self._skill_like_raw_tool_set = None
        self.tool_discovery_raw_tool_set = None
        self.tool_discovery_summary = ""
        self._plugin_tool_search: PluginToolSearch | None = None
        # Request hooks may have restricted the original tools since assembly.
        if ptc_enabled and self.req.func_tool:
            entry = await project_ptc_tools(
                self.req.func_tool, run_context, request.denied_tools
            )
            self.read_tool = entry if entry and "read_file" in entry.tools else None
            if ptc_fork_entry is not None:
                # The inherited system message and tool schema form the prefix.
                # Only the new task may describe the child's narrower authority.
                if entry:
                    entry.description = ptc_fork_entry.description
                    entry.signature_tools = ptc_fork_entry.tools
                    denied = sorted(entry.signature_tools.keys() - entry.tools.keys())
                    if denied:
                        request.prompt = (request.prompt or "") + (
                            "\nDenied PTC tools for this subagent: "
                            + ", ".join(f"tools.{alias}" for alias in denied)
                            + ". Do not call them."
                        )
                else:
                    request.prompt = (
                        request.prompt or ""
                    ) + "\nrun_code is unavailable to this subagent."
            elif entry:
                request.system_prompt = (request.system_prompt or "") + (
                    "\nUse run_code for every tools.* operation, even a single call. "
                    "Relative paths resolve from the working directory. "
                    "Other tools are called separately, outside JavaScript.\n"
                )
                if "remove_file" in entry.tools:
                    request.system_prompt += (
                        "Delete only when necessary using tools.remove_file. "
                        "Do not bypass it via shell or Python.\n"
                    )
        if tool_schema_mode == "skills_like":
            tool_set = self.req.func_tool
            if not tool_set:
                return
            self._skill_like_raw_tool_set = tool_set
            light_set = tool_set.get_light_tool_set()
            self._tool_schema_param_set = tool_set.get_param_only_tool_set()
            # MODIFIE the req.func_tool to use light tool schemas
            self.req.func_tool = light_set
        elif tool_schema_mode == "tool_discovery" and self.req.func_tool:
            self.tool_discovery_raw_tool_set = self.req.func_tool
            self._plugin_tool_search = PluginToolSearch(self.req)
            self.tool_discovery_summary = await self._plugin_tool_search.prepare(
                self.req.func_tool, self.run_context
            )

        # append existing messages in the run context
        messages = bind_checkpoint_messages(request.contexts or [])
        if (
            inherited_tool_discovery_summary is not None
            and messages
            and messages[0].role == "system"
            and isinstance(messages[0].content, str)
            and messages[0].content.endswith(inherited_tool_discovery_summary)
        ):
            # Keep the parent's prefix if both agents have the same sources.
            if self.tool_discovery_summary != inherited_tool_discovery_summary:
                content = (
                    messages[0].content.removesuffix(inherited_tool_discovery_summary)
                    + self.tool_discovery_summary
                )
                if content:
                    messages[0] = messages[0].model_copy(update={"content": content})
                else:
                    messages.pop(0)
        else:
            request.system_prompt += self.tool_discovery_summary
        repetition_cfg = self.get_repetition_sanitize_config()
        if messages and repetition_cfg.enabled:
            messages = await asyncio.to_thread(
                sanitize_message_think_parts, messages, repetition_cfg
            )
        if (
            request.prompt is not None
            or request.image_urls
            or request.audio_urls
            or request.extra_user_content_parts
        ):
            m = await self._assemble_request_context_for_provider(request)
            user_message = Message.model_validate(m)
            user_message.created_at = time.time()
            messages.append(user_message)
        if request.system_prompt:
            messages.insert(
                0,
                Message(role="system", content=request.system_prompt),
            )
        self.run_context.messages = messages
        # History is assembled above, so the persisted window marker can only
        # be read here; loading it earlier always saw an empty run_context.
        self.window_state = self._load_window_state(messages)
        self._assembled_extra_user_content_parts = copy.deepcopy(
            [
                part if isinstance(part, dict) else part.model_dump(mode="json")
                for part in request.extra_user_content_parts
            ]
        )

        self.stats = AgentStats()
        self.stats.start_time = time.time()
        execution = current_team_execution.get()
        self._checkpoint_enabled = bool(
            execution
            and execution.save_checkpoint
            and not (getattr(self.run_context.context, "extra", None) or {}).get(
                "is_subagent"
            )
        )
        self._call_checkpoint: dict | None = None
        self._member_message_receipts: list[dict] = []
        self._resume_requery: dict | None = None
        self._restored_call = False
        self._resumed_attempt = False
        if self._checkpoint_enabled and execution and execution.checkpoint:
            saved = copy.deepcopy(execution.checkpoint)
            if saved["started_tools"] and "tool_calls" not in saved:
                execution.recovery_error = CheckpointRecoveryError(
                    "Started tools require confirmation before recovery"
                )
                raise execution.recovery_error
            available = self.effective_raw_tool_set
            if saved["tools"] != [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                    **(
                        {"recovery": tool.recovery.declaration} if tool.recovery else {}
                    ),
                }
                for tool in (available.tools if available else [])
            ]:
                execution.recovery_error = CheckpointRecoveryError(
                    "Saved tool capabilities have changed; recovery is blocked"
                )
                raise execution.recovery_error
            try:
                await self._restore_tool_result_files(saved)
            except (OSError, ValueError) as exc:
                execution.recovery_error = CheckpointRecoveryError(
                    f"Failed to restore saved tool output: {exc}"
                )
                raise execution.recovery_error from exc
            self.run_context.messages = bind_checkpoint_messages(saved["messages"])
            self.req.model = saved["model"]
            self.req.llm_params = saved["llm_params"]
            self.req.denied_tools = set(saved["denied_tools"])
            self.req.extra_user_content_parts = [
                ContentPart.model_validate(part)
                for part in saved["extra_user_content_parts"]
            ]
            self._assembled_extra_user_content_parts = copy.deepcopy(
                [
                    part.model_dump(mode="json")
                    for part in self.req.extra_user_content_parts
                ]
            )
            self._step_budget_max = saved["step_budget_max"]
            self._step_budget_used = saved["step_budget_used"]
            self._step_budget_notified = set(saved["step_budget_notified"])
            self._last_tool_name = saved["last_tool_name"]
            self._last_tool_args = saved["last_tool_args"]
            self._same_tool_streak = saved["same_tool_streak"]
            stats = dict(saved["stats"])
            stats["token_usage"] = TokenUsage(**stats["token_usage"])
            self.stats = AgentStats(**stats)
            self._call_checkpoint = saved
            self._resumed_attempt = True
            if (
                saved.get("stage", "main") != "main"
                and saved["phase"] != "tools_applied"
            ):
                self._resume_requery = saved
            self._restored_call = saved["phase"] != "tools_applied"
            self._transition_state(AgentState.RUNNING)

        if self._plugin_tool_search is not None:
            self._plugin_tool_search.discovered.update(
                tool_id
                for message in self.run_context.messages
                for tool_id in message.recorded_discovery_ids
            )

    async def _save_call_checkpoint(
        self,
        phase: str,
        *,
        response: LLMResponse | None = None,
        contexts: list[Message] | list[dict] | None = None,
        stage: str = "main",
        parent_response: LLMResponse | None = None,
        previous_response: LLMResponse | None = None,
        invocation_id: str | None = None,
        llm_params: dict | None = None,
        update_request: bool = False,
    ) -> None:
        """Persist the effective runner state on all model and tool boundaries.

        Args:
            phase: Model, per-tool result, or context application boundary.
            response: Complete provider response when that boundary has been reached.
            contexts: Actual provider-facing messages for a new model request.
            stage: Main generation, parameter resolution, or parameter repair.
            parent_response: Original light-schema plan for parameter resolution.
            previous_response: Saved unsuccessful parameter response before repair.
            invocation_id: Identity already used for output admission.
            llm_params: Final admitted parameters actually sent to the provider.
            update_request: Refresh the same durable intent after output admission.

        Raises:
            ProcessPersistenceError: Dependent execution must stop if saving fails.
        """
        execution = current_team_execution.get()
        if (
            not execution
            or not execution.save_checkpoint
            or not self._checkpoint_enabled
        ):
            return
        if phase == "request":
            available = self.effective_raw_tool_set
            model_calls = (self._call_checkpoint or {}).get("model_calls", 0) + int(
                not update_request
            )
            self._call_checkpoint = {
                "format_version": 2,
                "invocation_id": invocation_id or uuid.uuid4().hex,
                "messages": dump_call_messages(self.run_context.messages),
                "member_messages": (self._call_checkpoint or {}).get(
                    "member_messages", []
                )
                if update_request
                else self._member_message_receipts,
                "input_contexts": dump_call_messages(
                    contexts or self.run_context.messages
                ),
                "model": self.req.model or self.provider.get_model(),
                "model_calls": model_calls,
                "stage": stage,
                "parent_response": dump_call_response(parent_response)
                if parent_response
                else None,
                "previous_response": dump_call_response(previous_response)
                if previous_response
                else None,
                "provider_id": self.provider.provider_config.get("id"),
                "config_id": execution.config_id,
                "run_id": execution.run_id,
                "attempt_id": execution.turn_id,
                "conversation_id": execution.conversation_id,
                "context_position": len(self.run_context.messages),
                "llm_params": llm_params
                if llm_params is not None
                else self.req.llm_params,
                "tools": [
                    {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                        **(
                            {"recovery": tool.recovery.declaration}
                            if tool.recovery
                            else {}
                        ),
                    }
                    for tool in (available.tools if available else [])
                ],
                "denied_tools": sorted(self.req.denied_tools),
                "extra_user_content_parts": [
                    part if isinstance(part, dict) else part.model_dump_for_context()
                    for part in self.req.extra_user_content_parts
                ],
                "step_budget_max": self._step_budget_max,
                "step_budget_used": self._step_budget_used,
                "step_budget_notified": sorted(self._step_budget_notified),
                "last_tool_name": self._last_tool_name,
                "last_tool_args": self._last_tool_args,
                "same_tool_streak": self._same_tool_streak,
                "stats": self.stats.to_dict(),
                "started_tools": [],
                "tool_calls": [],
                "tool_result_files": dict(
                    (self._call_checkpoint or {}).get("tool_result_files", {})
                ),
                "response": None,
                "response_receipt_id": None,
            }
        if self._call_checkpoint is None:
            raise ProcessPersistenceError(
                "Model request has no saved invocation identity"
            )
        self._call_checkpoint["format_version"] = 2
        self._call_checkpoint.setdefault("tool_result_files", {}).update(
            self._context_tool_result_files
        )
        self._call_checkpoint["phase"] = phase
        if response is not None:
            self._call_checkpoint["response"] = dump_call_response(response)
            self._call_checkpoint["response_receipt_id"] = getattr(
                self, "_response_receipt_id", None
            )
            if (
                self.tool_schema_mode != "skills_like"
                or stage != "main"
                or self._call_checkpoint.get("stage", "main") != "main"
            ):
                self._call_checkpoint["tool_calls"] = [
                    {
                        "record_id": uuid.uuid4().hex,
                        "call_id": call_id,
                        "name": name,
                        "args": args or {},
                        "status": "intent",
                        "raw_results": [],
                        "protocol_results": [],
                        "process_records": [],
                        "context_position": None,
                    }
                    for call_id, name, args in zip(
                        response.tools_call_ids,
                        response.tools_call_name,
                        response.tools_call_args,
                    )
                ]
        if phase.startswith("tool"):
            self._call_checkpoint.update(
                {
                    "stats": self.stats.to_dict(),
                    "last_tool_name": self._last_tool_name,
                    "last_tool_args": self._last_tool_args,
                    "same_tool_streak": self._same_tool_streak,
                    "step_budget_notified": sorted(self._step_budget_notified),
                }
            )
        await execution.save_checkpoint(copy.deepcopy(self._call_checkpoint))
        if phase == "request":
            # Parameter and fallback requests carry this context, but the delivery
            # belongs to the first committed request that included it.
            self._member_message_receipts = []

    async def _begin_metered_call(
        self,
        kind: str,
        invocation_id: str,
        *,
        name: str | None = None,
        contexts: list | None = None,
        tools: ToolSet | None = None,
    ) -> dict | None:
        """Admit one actual delivery, shared by model, parameter and tool calls.

        Args:
            kind: Model, tool execution or tool status query.
            invocation_id: Original checkpoint or tool-call identity.
            name: Provider or tool name for the durable detail.
            contexts: Actual provider-facing messages used for estimation.
            tools: Actual provider-facing schemas used for estimation.

        Returns:
            Committed receipt with the permitted output cap, or None outside v2.
        """
        execution = current_team_execution.get()
        if not execution or not execution.begin_usage:
            return None
        payload = {
            "receipt_id": uuid.uuid4().hex,
            "invocation_id": invocation_id,
            "kind": kind,
            "name": name,
        }
        if kind == "model":
            messages = bind_checkpoint_messages(
                dump_call_messages(contexts or self.run_context.messages)
            )
            payload["input_tokens"] = (
                self._tool_result_token_counter.count_tokens(messages)
                + (
                    len(
                        json.dumps(
                            [
                                {
                                    "name": tool.name,
                                    "description": tool.description,
                                    "parameters": tool.parameters,
                                }
                                for tool in tools.tools
                            ],
                            ensure_ascii=False,
                        )
                    )
                    + 3
                )
                // 4
                if tools
                else self._tool_result_token_counter.count_tokens(messages)
            )
            payload["max_output_tokens"] = (self.req.llm_params or {}).get(
                "max_completion_tokens"
            ) or (self.req.llm_params or {}).get("max_tokens")
        return await execution.begin_usage(payload)

    async def _report_metered_call(
        self, receipt: dict | None, response: LLMResponse | None = None
    ) -> None:
        """Persist complete reports or conservative uncertainty for a delivery.

        Args:
            receipt: Original admitted delivery, absent for ordinary chat.
            response: Complete provider response; missing usage remains marked.
        """
        execution = current_team_execution.get()
        if receipt is None or not execution or not execution.report_usage:
            return
        report = {}
        if response and response.usage:
            report = {
                "input_tokens": response.usage.input,
                "output_tokens": response.usage.output,
            }
        elif response and response.role != "err":
            report = {
                "estimated_tokens": receipt["request"]["input_tokens"]
                + (
                    len(json.dumps(dump_call_response(response), ensure_ascii=False))
                    + 3
                )
                // 4
            }
        await execution.report_usage(receipt["receipt_id"], report)

    def _read_tool_hint(self) -> str:
        if isinstance(self.read_tool, RunCodeTool):
            return "`await tools.read_file({path, offset, limit})` inside `run_code`"
        if self.read_tool is not None:
            return f"`{self.read_tool.name}`"
        return "the available file-read tool"

    async def _assemble_request_context_for_provider(
        self,
        request: ProviderRequest,
    ) -> dict[str, T.Any]:
        modalities = self.provider.provider_config.get("modalities", None)
        if not modalities:  # Unconfigured (None or empty list) defaults to support all modalities for backward compatibility
            return await request.assemble_context()

        supports_image = "image" in modalities
        supports_audio = "audio" in modalities
        if supports_image and supports_audio:
            return await request.assemble_context()

        adjusted_request = replace(
            request,
            image_urls=request.image_urls if supports_image else [],
            audio_urls=request.audio_urls if supports_audio else [],
        )
        context = await adjusted_request.assemble_context()
        content = context.get("content")
        if isinstance(content, str):
            content_blocks: list[dict[str, T.Any]] = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            content_blocks = content
        else:
            content_blocks = []

        if not supports_image:
            for _ in request.image_urls:
                content_blocks.append({"type": "text", "text": "[Image]"})
        if not supports_audio:
            for _ in request.audio_urls:
                content_blocks.append({"type": "text", "text": "[Audio]"})

        return {"role": "user", "content": content_blocks}

    async def _restore_tool_result_files(self, saved: dict[str, T.Any]) -> None:
        """Restore complete files while associating raw outputs with their messages.

        Args:
            saved: Durable model context and original per-call results.

        Returns:
            None after rebuilding required files and retaining their full contents.

        Raises:
            ValueError: A required protocol reference has no matching source.
            OSError: A complete saved file cannot be restored.
        """
        files = dict(saved.get("tool_result_files", {}))
        legacy = "tool_result_files" not in saved
        literal_protocols = set()
        notice_prefix = self.TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE.partition(
            "{overflow_path}"
        )[0]
        if legacy:
            for call in [
                *saved.get("tool_calls", []),
                *saved.get("tool_result_sources", []),
            ]:
                if call["status"] not in {"result_saved", "applied"}:
                    continue
                protocols = call["protocol_results"]
                if not protocols:
                    continue
                cursor = 0
                matched = set()
                for raw in call["raw_results"]:
                    result = CallToolResult.model_validate(raw)
                    parts = [] if result.content else ["The tool returned no content."]
                    for index, item in enumerate(result.content):
                        if isinstance(item, TextContent):
                            parts.append(item.text)
                        elif isinstance(item, EmbeddedResource) and isinstance(
                            item.resource, TextResourceContents
                        ):
                            parts.append(item.resource.text)
                        else:
                            cached = self._cache_tool_image(
                                item, call["call_id"], call["name"], index
                            )
                            if cached:
                                parts.append(
                                    self.TOOL_IMAGE_NOTICE_TEMPLATE.format(
                                        file_path=cached.file_path
                                    )
                                )
                            elif isinstance(item, EmbeddedResource):
                                parts.append(
                                    "The tool has returned a data type that is not supported."
                                )
                    # Resource links emit no text protocol in the live executor.
                    if not parts:
                        continue
                    content = "\n\n".join(parts)
                    oversized = (
                        self._tool_result_token_counter.count_tokens(
                            [
                                Message(
                                    role="tool",
                                    content=content,
                                    tool_call_id=call["call_id"],
                                )
                            ]
                        )
                        > self.TOOL_RESULT_MAX_ESTIMATED_TOKENS
                    )
                    expected = content
                    if oversized:
                        preview = self._truncate_tool_result_preview(
                            content, tool_call_id=call["call_id"]
                        )
                        expected = (preview + "\n\n" if preview else "") + notice_prefix
                    index = next(
                        (
                            index
                            for index in range(cursor, len(protocols))
                            if protocols[index]["content"].startswith(expected)
                        ),
                        None,
                    )
                    if index is None:
                        if oversized:
                            raise ValueError(
                                "Saved overflow result has no matching protocol"
                            )
                        continue
                    matched.add(index)
                    cursor = index + 1
                    if oversized:
                        path = protocols[index]["content"][len(expected) :].partition(
                            "`"
                        )[0]
                        files[path] = content
                    else:
                        literal_protocols.add(protocols[index]["content"])
                for index, protocol in enumerate(protocols):
                    if index in matched or notice_prefix not in protocol["content"]:
                        continue
                    if any(
                        record["data"].get("result")
                        and protocol["content"].startswith(record["data"]["result"])
                        for record in call.get("process_records", [])
                    ):
                        literal_protocols.add(protocol["content"])
                        continue
                    raise ValueError("Saved overflow reference has no complete source")
        for path, content in files.items():
            await self._write_tool_result_overflow_file(
                tool_call_id=Path(path).stem, content=content, overflow_path=Path(path)
            )
        if legacy:
            for message in [
                *saved.get("messages", []),
                *saved.get("input_contexts", []),
            ]:
                content = message.get("content")
                if (
                    message["role"] != "tool"
                    or not isinstance(content, str)
                    or content in literal_protocols
                ):
                    continue
                _, separator, notice = content.rpartition(notice_prefix)
                if separator and not Path(notice.partition("`")[0]).is_file():
                    raise ValueError("Required saved overflow reference is unavailable")
        saved["tool_result_files"] = files
        self._context_tool_result_files.update(files)

    async def _write_tool_result_overflow_file(
        self,
        *,
        tool_call_id: str,
        content: str,
        overflow_path: Path | None = None,
    ) -> str:
        """Write complete output at a new or previously saved temporary path.

        Args:
            tool_call_id: Tool identity used when naming a new file.
            content: Complete output before preview truncation.
            overflow_path: Original saved path when rebuilding required content.

        Returns:
            Absolute path to the complete readable output.

        Raises:
            ValueError: No output directory exists or the path escapes it.
            OSError: The complete file cannot be written.
        """
        if self.tool_result_overflow_dir is None:
            raise ValueError("tool_result_overflow_dir is not configured")

        overflow_dir = Path(self.tool_result_overflow_dir).resolve(strict=False)
        if overflow_path is None:
            safe_tool_call_id = (
                "".join(
                    ch if ch.isalnum() or ch in {"-", "_", "."} else "_"
                    for ch in tool_call_id
                ).strip("._")
                or "tool_call"
            )
            file_name = f"{safe_tool_call_id}_{uuid.uuid4().hex[:8]}.txt"
            overflow_path = overflow_dir / file_name
        elif overflow_path.resolve(strict=False).parent != overflow_dir:
            raise ValueError("Saved tool output is outside its temporary directory")
        output_path = overflow_path

        def _run() -> str:
            overflow_dir.mkdir(parents=True, exist_ok=True)
            output_path.write_text(content, encoding="utf-8")
            return str(output_path)

        return await asyncio.to_thread(_run)

    async def _materialize_large_tool_result(
        self,
        *,
        tool_call_id: str,
        content: str,
    ) -> str:
        if self.tool_result_overflow_dir is None or self.read_tool is None:
            return content

        estimated_tokens = self._tool_result_token_counter.count_tokens(
            [Message(role="tool", content=content, tool_call_id=tool_call_id)]
        )
        if estimated_tokens <= self.TOOL_RESULT_MAX_ESTIMATED_TOKENS:
            return content

        preview = self._truncate_tool_result_preview(content, tool_call_id=tool_call_id)
        try:
            overflow_path = await self._write_tool_result_overflow_file(
                tool_call_id=tool_call_id,
                content=content,
            )
            self._context_tool_result_files[overflow_path] = content
            self._tool_result_overflow_refs[tool_call_id] = overflow_path
            if self._checkpoint_enabled and self._call_checkpoint is not None:
                self._call_checkpoint.setdefault("tool_result_files", {})[
                    overflow_path
                ] = content
        except Exception as exc:
            logger.warning(
                "Failed to spill oversized tool result for %s: %s",
                tool_call_id,
                exc,
                exc_info=True,
            )
            error_notice = (
                "Tool output exceeded the inline result limit "
                f"({estimated_tokens} estimated tokens > "
                f"{self.TOOL_RESULT_MAX_ESTIMATED_TOKENS}) and could not be written "
                f"to `{self.tool_result_overflow_dir}`: {exc}"
            )
            if not preview:
                return error_notice
            return f"{preview}\n\n{error_notice}"

        notice = self.TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE.format(
            overflow_path=overflow_path,
            read_tool_hint=self._read_tool_hint(),
        )
        if not preview:
            return notice
        return f"{preview}\n\n{notice}"

    def _truncate_tool_result_preview(
        self,
        content: str,
        *,
        tool_call_id: str,
    ) -> str:
        preview = content
        while preview:
            estimated_tokens = self._tool_result_token_counter.count_tokens(
                [Message(role="tool", content=preview, tool_call_id=tool_call_id)]
            )
            if estimated_tokens <= self.TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS:
                return preview
            next_len = len(preview) // 2
            if next_len <= 0:
                break
            preview = preview[:next_len]
        return preview

    async def _prune_tool_results_for_context(
        self, messages: list[Message]
    ) -> list[Message]:
        """Offload over-budget historical results before requesting a summary.

        Args:
            messages: Paired model view; execution observations remain unchanged.

        Returns:
            A copied view with bounded head/tail previews and readable originals.
            Results whose files cannot be written remain unchanged.
        """
        if self.tool_result_overflow_dir is None or self.read_tool is None:
            return messages
        result = list(messages)
        limit = self.TOOL_RESULT_PREVIEW_MAX_ESTIMATED_TOKENS
        for index, message in enumerate(messages):
            if (
                message.role != "tool"
                or message.tool_result_unknown
                or message.recorded_discovery_ids
            ):
                continue
            if self._tool_result_token_counter.count_tokens([message]) <= limit:
                continue
            content = message.content
            parts = [TextPart(text=content)] if isinstance(content, str) else content
            if not isinstance(parts, list):
                continue
            text = "".join(part.text for part in parts if isinstance(part, TextPart))
            if not text:
                continue
            # A prior spill notice only skips optional pruning; it never grants
            # authority to reconstruct a file from unverified text.
            if (
                self.TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE.partition("{overflow_path}")[
                    0
                ]
                in text
            ):
                continue
            # Existing references are authoritative only when backed by a file
            # saved by this runner; never archive a preview as the original.
            saved_files = {
                **(self._call_checkpoint or {}).get("tool_result_files", {}),
                **self._context_tool_result_files,
            }
            if any(path in text for path in saved_files):
                continue
            path = (
                Path(self.tool_result_overflow_dir).resolve(strict=False)
                / f"pruned_{uuid.uuid4().hex}.txt"
            )
            notice = self.TOOL_RESULT_OVERFLOW_NOTICE_TEMPLATE.format(
                overflow_path=path, read_tool_hint=self._read_tool_hint()
            )
            marker = f"\n\n[Middle of tool output omitted.]\n{notice}\n\n"
            retained_chars = len(text) // 2
            replacement = None
            while retained_chars > 0:
                head = (retained_chars * 4) // 5
                tail_start = len(text) - (retained_chars - head)
                offset = 0
                inserted = False
                preview_parts = []
                for part in parts:
                    if not isinstance(part, TextPart):
                        preview_parts.append(copy.deepcopy(part))
                        continue
                    end = offset + len(part.text)
                    preview = part.text[: max(0, min(len(part.text), head - offset))]
                    if end > head and offset < tail_start and not inserted:
                        preview += marker
                        inserted = True
                    if end > tail_start:
                        preview += part.text[max(0, tail_start - offset) :]
                    if preview:
                        preview_parts.append(
                            part.model_copy(update={"text": preview}, deep=True)
                        )
                    offset = end
                candidate = message.model_copy(
                    update={
                        "content": "".join(part.text for part in preview_parts)
                        if isinstance(content, str)
                        else preview_parts
                    },
                    deep=True,
                )
                if self._tool_result_token_counter.count_tokens([candidate]) <= limit:
                    replacement = candidate
                    break
                retained_chars //= 2
            if replacement is None:
                continue
            try:
                await self._write_tool_result_overflow_file(
                    tool_call_id=message.tool_call_id or "result",
                    content=text,
                    overflow_path=path,
                )
            except (OSError, ValueError) as exc:
                logger.warning(
                    "Could not offload historical tool result %s: %s",
                    message.tool_call_id,
                    exc,
                )
                continue
            self._context_tool_result_files[str(path)] = text
            result[index] = replacement
        return result

    async def _await_or_stop(
        self,
        awaitable: T.Awaitable[AwaitableResultT],
        *,
        pause_sensitive: bool = True,
    ) -> AwaitableResultT | None:
        """Await work while allowing a stop request to cancel it immediately.

        Args:
            awaitable: Provider or context-processing operation to execute.
            pause_sensitive: Cancel stale work when manual takeover wins.

        Returns:
            The operation result, or None when user cancellation wins the race.

        Raises:
            asyncio.CancelledError: If the outer Agent task is cancelled.
            _AgentManualPause: Human takeover invalidated the operation.
            Exception: Any exception raised by the awaited operation.
        """
        operation_task = asyncio.create_task(awaitable)
        # Do not start new work when cancellation predates this await boundary.
        if self._is_stop_requested():
            operation_task.cancel()
        abort_task = asyncio.create_task(self._abort_signal.wait())
        pause_task = (
            asyncio.create_task(self._manual_pause.requested.wait())
            if pause_sensitive and self._manual_pause is not None
            else None
        )
        try:
            if (
                pause_sensitive
                and self._manual_pause is not None
                and self._manual_pause.revision != self._manual_revision
            ):
                operation_task.cancel()
                await asyncio.gather(operation_task, return_exceptions=True)
                raise _AgentManualPause()
            done, _ = await asyncio.wait(
                {operation_task, abort_task, *([pause_task] if pause_task else [])},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if abort_task in done:
                if not operation_task.done():
                    operation_task.cancel()
                await asyncio.gather(operation_task, return_exceptions=True)
                return None
            if pause_task in done or (
                pause_sensitive
                and self._manual_pause is not None
                and self._manual_pause.revision != self._manual_revision
            ):
                operation_task.cancel()
                await asyncio.gather(operation_task, return_exceptions=True)
                raise _AgentManualPause()
            return operation_task.result()
        except asyncio.CancelledError:
            if not operation_task.done():
                operation_task.cancel()
            await asyncio.gather(operation_task, return_exceptions=True)
            raise
        finally:
            if not abort_task.done():
                abort_task.cancel()
            await asyncio.gather(abort_task, return_exceptions=True)
            if pause_task is not None:
                pause_task.cancel()
                await asyncio.gather(pause_task, return_exceptions=True)

    def _load_window_state(self, messages: list[Message]) -> WindowState:
        """Resume the window the loaded history belongs to.

        A missing marker means the previous window was replaced while its own
        marker never reached storage (an aborted turn, a crash). The archive is
        the only surviving record of that chain, so its window count and newest
        entry decide the next seq and prev_id instead of restarting at zero.

        Args:
            messages: History loaded for this run.

        Returns:
            The newest persisted marker, or a window derived from the archive.
        """
        if self._snapshot_is_subagent():
            # A subagent shares the main umo, so the marker and the archive
            # describe the main conversation rather than this run.
            return WindowState(id=uuid.uuid4().hex, notes=self._note_summary())
        state = latest_window_state(messages)
        if state is not None:
            return state
        return self._window_from_archive()

    def _window_from_archive(self) -> WindowState:
        """Derive a fresh window from the archived chain of this session.

        Returns:
            A window continuing the archived chain, or a first window when the
            session has no archive yet.
        """
        umo = getattr(getattr(self, "req", None), "session_id", "") or ""
        windows: list[dict[str, T.Any]] = []
        if umo:
            try:
                windows = list_windows(umo)
            except OSError:
                windows = []
        if not windows:
            return WindowState(id=uuid.uuid4().hex, notes=self._note_summary())
        newest = max(
            (entry for entry in windows if isinstance(entry, dict)),
            key=lambda entry: (
                int(entry.get("closed_at") or 0),
                int(entry.get("seq") or 0),
            ),
            default=None,
        )
        # Count wins over the recorded seq: a chain that restarted at zero is
        # repaired by the number of windows that actually exist.
        highest_seq = max(int(entry.get("seq") or 0) for entry in windows) + 1
        return WindowState(
            id=uuid.uuid4().hex,
            seq=max(len(windows), highest_seq),
            prev_id=str(newest.get("window_id")) if newest else None,
            notes=self._note_summary(),
        )

    def _on_context_reset(self, discarded: list[Message] | None = None) -> None:
        """Start a new window; the notice flags belong to the window that ended.

        Args:
            discarded: Messages the reset drops. They are archived before the
                old window id is replaced.
        """
        if self._snapshot_is_subagent():
            # The archive is keyed by umo, which a subagent shares with the main
            # conversation: a reset here would splice its window into the main
            # chain and hand the model a window it has no tools to search.
            return
        previous = self.window_state
        if discarded:
            self._schedule_archive(previous, discarded)
        self.window_state = WindowState(
            id=uuid.uuid4().hex,
            seq=previous.seq + 1,
            prev_id=previous.id,
            notes=self._note_summary(),
        )
        self._window_just_reset = True

    def request_new_context_window(self) -> None:
        """Ask the next model call to start a fresh window.

        The request is consumed by the next payload preparation, so tool
        results from the current round stay inside the new window.
        """
        self._new_context_requested = True

    def _take_new_context_request(self) -> bool:
        """Consume a pending manual window reset request.

        Returns:
            Whether a reset was requested since the last consumption.
        """
        requested = getattr(self, "_new_context_requested", False)
        self._new_context_requested = False
        return requested

    def _schedule_archive(self, window: WindowState, discarded: list[Message]) -> None:
        """Archive a replaced window without blocking the request.

        A failed archive is logged and dropped: losing the copy must not fail
        the request that already replaced the window.

        Args:
            window: Window being replaced.
            discarded: Messages the reset drops.
        """
        archived = getattr(self, "_archived_window_ids", None)
        if archived is None or not discarded or window.id in archived:
            return
        archived.add(window.id)
        try:
            task = asyncio.create_task(
                append_window(self.req.session_id, window, discarded)
            )
        except RuntimeError:
            # No running loop (unit-level callers): the archive is optional.
            return
        self._archive_tasks.add(task)
        task.add_done_callback(self._archive_tasks.discard)
        task.add_done_callback(self._log_archive_failure)

    @staticmethod
    def _log_archive_failure(task: asyncio.Task) -> None:
        """Report a failed archive without raising into the loop."""
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.warning("Failed to archive a replaced context window: %s", error)

    def _inject_budget_notices(
        self, messages: list[Message], *, just_reset: bool | None = None
    ) -> list[Message]:
        """Append the window's next budget water level when one is due.

        A window remembers the highest notice it sent at 25%, 50%, 75% or 90%.
        A direct jump to a higher level skips lower notices. The exhausted
        notice takes precedence when trimming cannot free enough room.

        Args:
            messages: Model-visible history after compaction.
            just_reset: Override for the "this request opened a new window"
                fact; defaults to the runner's own flag so both preparation
                passes of one model call decide alike. A fresh window must not
                be announced as running out of room on the request that opened
                it; only the exhausted notice can still apply.

        Returns:
            The same list, plus one internal notice when a notice is due.
        """
        manager = self.request_context_manager
        config = manager.config
        if getattr(config, "strategy", "llm_compress") != "token_budget":
            return messages
        if messages and self._is_budget_notice(messages[-1]):
            # Already announced for this model call: never stack two notices.
            return messages
        state = self.window_state
        if just_reset is None:
            just_reset = self._window_just_reset
        notice: str | None = None
        report = manager.last_compression or {}
        tokens_after = report.get("tokens_after")
        threshold = report.get("threshold_tokens")
        if (
            not state.exhausted_sent
            and tokens_after is not None
            and threshold is not None
            and tokens_after > threshold
        ):
            notice = EXHAUSTED_TEXT
            state.exhausted_sent = True
        elif not just_reset and manager.last_budget_usage is not None:
            usage = manager.last_budget_usage
            if usage >= 0.9:
                level, text = 90, HANDOFF_NOTICE
            elif usage >= 0.75:
                level, text = 75, WRAP_UP_NOTICE
            elif usage >= 0.5:
                level, text = 50, PLANNING_NOTICE
            elif usage >= 0.25:
                level, text = 25, EARLY_NOTICE
            else:
                level, text = 0, None
            if level > state.notice_level:
                notice = text
                state.notice_level = level
        if notice is None:
            return messages
        message = Message(role="user", content=notice)
        message.internal = True
        return [*messages, message]

    @staticmethod
    def _is_budget_notice(message: Message) -> bool:
        """Return whether a message is a one-shot budget notice.

        Args:
            message: Last model-visible message.

        Returns:
            True for the reminder and exhausted control texts.
        """
        return (
            message.internal
            and isinstance(message.content, str)
            and message.content.startswith(_BUDGET_NOTICE_PREFIXES)
        )

    def _inject_window_resume_notice(
        self, messages: list[Message], *, just_reset: bool | None = None
    ) -> list[Message]:
        """Append the recovery order on the request that opens a new window.

        A memory plugin injects its own search guide into the trailing user
        message, so the kernel's system-prompt recovery order loses to it on
        recency. This one-shot control text sits where that guide sits, and it
        only appears when the competing cross-session tool is actually exposed.

        Args:
            messages: Model-visible history after compaction and budget notices.
            just_reset: Override for "this request opened a new window";
                defaults to the runner's own flag.

        Returns:
            The same list, plus one internal notice when a reset just happened,
            no notice already occupies the tail, and ``conversation_search``
            is part of this request's tool set.
        """
        if (
            getattr(self.request_context_manager.config, "strategy", "llm_compress")
            != "token_budget"
        ):
            return messages
        if just_reset is None:
            just_reset = self._window_just_reset
        if not just_reset:
            return messages
        if messages and self._is_budget_notice(messages[-1]):
            # One control message per model call: a budget or resume notice
            # already occupies the tail.
            return messages
        func_tool = getattr(getattr(self, "req", None), "func_tool", None)
        competing = func_tool.get_tool("conversation_search") if func_tool else None
        if competing is None or not bool(getattr(competing, "active", True)):
            # Without the competing cross-session tool there is nothing to
            # disambiguate; the system prompt's recovery order is enough.
            return messages
        message = Message(role="user", content=WINDOW_RESUME_TEXT)
        message.internal = True
        return [*messages, message]

    def _context_window_notice(self) -> str:
        """Render the window identity the model needs to navigate the archive.

        The block is a pure function of ``window_state``, notes listing
        included: nothing here reads the filesystem or the clock, so every
        request of one window renders identical bytes and the provider prefix
        cache survives a note written mid-window.

        Returns:
            A control block with the current, previous and first-step facts.
        """
        state = self.window_state
        lines = [
            "<context_window>",
            f"{_CONTEXT_WINDOW_MARKER} {state.id}",
            f"Window seq: {state.seq}",
        ]
        if state.prev_id:
            lines.append(f"Previous window id: {state.prev_id}")
        if state.seq > 0:
            lines.append(
                "If continuing an unfinished task, find its handoff note with "
                "notes_list if needed and read it first with notes_read. Recover "
                "missing details with history_read for known locations or "
                "history_search to find them, then resume the recorded next action."
            )
        if state.notes:
            lines.append("Private notes (shared across windows, newest first):")
            lines.extend(
                f"- {note['path']} ({note['lines']} lines)" for note in state.notes
            )
        lines.append("</context_window>")
        return "\n".join(lines)

    def _note_summary(self) -> list[dict[str, T.Any]]:
        """Snapshot the notes listing a window opens with.

        Called only when a window is created, never per request: the rendered
        system prompt must not change while that window is open.

        Returns:
            Up to three newest notes as path and line-count pairs; empty when
            this run has no session or the notes root is unreadable.
        """
        umo = getattr(getattr(self, "req", None), "session_id", "") or ""
        if not umo:
            return []
        try:
            return [
                {"path": note["path"], "lines": note["lines"]}
                for note in list_notes(umo, limit=3)
            ]
        except OSError:
            return []

    def _append_window_notice(self, contexts: list[T.Any]) -> None:
        """Append the window identity to this request's system prompt.

        The identity stays constant for the whole window, so appending it to the
        system prefix keeps every turn byte-identical and the provider prefix
        cache warm. That includes the notes listing, which the window froze when
        it opened; only a window switch re-reads it. Rebuilding the notice per
        request instead of storing it also keeps control text out of the
        history, which is what makes that prefix survive a reload from the
        database. A request without a system prompt gets one carrying only the
        notice, so the identity never disappears.

        Args:
            contexts: Provider-facing messages of the current request, as dicts
                or ``Message`` objects.
        """
        if not contexts:
            return
        notice = self._context_window_notice()
        first = contexts[0]
        if isinstance(first, dict):
            if first.get("role") != "system":
                contexts.insert(0, {"role": "system", "content": notice})
                return
            content = first.get("content")
            if isinstance(content, str):
                if _CONTEXT_WINDOW_MARKER in content:
                    return
                first["content"] = f"{content}\n\n{notice}" if content else notice
            elif isinstance(content, list) and not any(
                isinstance(part, dict)
                and _CONTEXT_WINDOW_MARKER in str(part.get("text"))
                for part in content
            ):
                first["content"] = [*content, {"type": "text", "text": notice}]
            return
        if getattr(first, "role", None) != "system":
            contexts.insert(0, Message(role="system", content=notice))
            return
        content = first.content
        if isinstance(content, str):
            if _CONTEXT_WINDOW_MARKER in content:
                return
            first.content = f"{content}\n\n{notice}" if content else notice
        elif isinstance(content, list) and not any(
            _CONTEXT_WINDOW_MARKER in getattr(part, "text", "") for part in content
        ):
            first.content = [*content, TextPart(text=notice)]

    async def _prepare_llm_request(
        self,
        *,
        contexts: list | None = None,
        include_model: bool = True,
        receipt: dict | None = None,
        previous_request: dict | None = None,
        check_output_limit: bool = True,
        tools: ToolSet | None = None,
        stage: str = "main",
    ) -> dict | None:
        """Prepare and check one immutable provider-facing request.

        Args:
            contexts: Saved recovery view or the current auxiliary-stage input.
            include_model: Use the request's explicit model selection.
            receipt: Output ceiling returned by the existing execution admission.
            previous_request: View checked immediately before admission.
            check_output_limit: Reserve output only after admission can adjust it.
            tools: Actual parameter schemas for an auxiliary request.
            stage: Main generation or an existing parameter/repair stage. Auxiliary
                views are estimated independently and never replace main history.

        Returns:
            Checked payload fields, or None when the user stopped preparation.

        Raises:
            ContextCapacityError: Existing compression cannot fit the request.
            ToolProtocolIntegrityError: Tool results cannot be paired unambiguously.
        """
        if not check_output_limit:
            # One model call runs two preparation passes; the "just reset"
            # fact must survive both, so it is cleared where a call starts.
            self._window_just_reset = False
        if self._is_stop_requested():
            return
        if contexts is None:
            contexts = self._sanitize_contexts_for_provider(
                copy.deepcopy(self.run_context.messages)
            )
        elif stage != "main":
            contexts = self._sanitize_contexts_for_provider(copy.deepcopy(contexts))
        if contexts and isinstance(contexts[0], dict):
            contexts = bind_checkpoint_messages(contexts)
        # Initial extras were captured during reset, possibly before temporary
        # media files were removed. Materialize only newly injected parts and
        # retain them in history once, rather than appending a new user turn on
        # every tool-loop request or counting both representations.
        current_parts = [
            part if isinstance(part, dict) else part.model_dump(mode="json")
            for part in self.req.extra_user_content_parts
        ]
        if current_parts != self._assembled_extra_user_content_parts:
            previous_parts = list(self._assembled_extra_user_content_parts)
            new_parts = []
            for part, serialized in zip(
                self.req.extra_user_content_parts, current_parts
            ):
                if serialized in previous_parts:
                    previous_parts.remove(serialized)
                else:
                    new_parts.append(part)
            if new_parts:
                extra = await self._assemble_request_context_for_provider(
                    replace(
                        self.req,
                        prompt=None,
                        image_urls=[],
                        audio_urls=[],
                        extra_user_content_parts=new_parts,
                    )
                )
                parts = Message.model_validate(extra).content
                if isinstance(parts, list):
                    visible_parts = [
                        part.model_dump(mode="json")
                        for message in contexts
                        if message.role == "user" and isinstance(message.content, list)
                        for part in message.content
                    ]
                    missing_parts = []
                    for part in parts:
                        serialized = part.model_dump(mode="json")
                        if serialized in visible_parts:
                            visible_parts.remove(serialized)
                        else:
                            missing_parts.append(part)
                    if missing_parts:
                        for messages in (contexts, self.run_context.messages):
                            if messages and messages[-1].role == "user":
                                content = messages[-1].content
                                messages[-1].content = (
                                    content
                                    if isinstance(content, list)
                                    else [TextPart(text=content or "")]
                                ) + copy.deepcopy(missing_parts)
                            else:
                                segment = UserMessageSegment(
                                    content=copy.deepcopy(missing_parts)
                                )
                                segment.created_at = time.time()
                                messages.append(segment)
            self._assembled_extra_user_content_parts = copy.deepcopy(current_parts)
        contexts = self.request_context_manager.truncator.fix_messages(contexts)
        func_tool = self._func_tool_for_provider() if stage == "main" else tools
        if func_tool:
            func_tool = copy.copy(func_tool)
            func_tool.tools = [copy.copy(tool) for tool in func_tool.tools]
            for tool in func_tool.tools:
                tool.parameters = copy.deepcopy(tool.parameters)
        payload = {"func_tool": func_tool}
        payload["extra_user_content_parts"] = copy.deepcopy(
            self.req.extra_user_content_parts
        )
        params = copy.deepcopy(self.req.llm_params or {})
        if include_model:
            payload["model"] = self.req.model
        effective_model = payload.get("model") or self.provider.get_model()
        default_limit = getattr(self.provider, "DEFAULT_MAX_OUTPUT_TOKENS", 0)
        if get_default := getattr(
            self.provider, "get_default_output_token_limit", None
        ):
            default_limit = get_default(effective_model)
        output_token_budget = resolve_model_output_limit(
            params,
            self.provider.provider_config.get("custom_extra_body"),
            default=default_limit,
            admitted_limit=receipt["max_output_tokens"] if receipt else None,
        )
        if receipt:
            params[
                "max_completion_tokens"
                if "max_completion_tokens" in params
                else "max_tokens"
            ] = output_token_budget
        payload["llm_params"] = params
        max_context_tokens = self.provider.provider_config.get("max_context_tokens", 0)
        threshold = int(
            self.provider.provider_config.get("compress_threshold_tokens", 0) or 0
        )
        if max_context_tokens > 0 and threshold > max_context_tokens:
            threshold = 0
        limits_changed = (
            self.request_context_manager_config.max_context_tokens != max_context_tokens
            or self.request_context_manager_config.compress_threshold_tokens
            != threshold
        )
        if limits_changed:
            self.request_context_manager_config = replace(
                self.request_context_manager_config,
                max_context_tokens=max_context_tokens,
                compress_threshold_tokens=threshold,
            )
            self.request_context_manager = ContextManager(
                self.request_context_manager_config
            )
        # Auxiliary stages have their own messages and schemas. Fully estimate
        # them without replacing the successful main-loop usage baseline.
        usage_snapshot = self._context_usage_snapshot if stage == "main" else None
        if usage_snapshot and (
            usage_snapshot.provider is not self.provider
            or usage_snapshot.model != effective_model
        ):
            usage_snapshot = None
        manual_reset = False
        if stage == "main" and self._take_new_context_request():
            truncator = self.request_context_manager.truncator
            tokens_before = self.request_context_manager.token_counter.count_tokens(
                contexts
            )
            await self.agent_hooks.before_context_compaction(
                self.run_context, {"reason": "manual", "tokens_before": tokens_before}
            )
            self._on_context_reset(truncator.discarded_prefix(contexts))
            contexts = retain_discovered_tool_ids(
                contexts, truncator.reset_to_latest_round(contexts)
            )
            self.run_context.messages = contexts
            tokens_after = self.request_context_manager.token_counter.count_tokens(
                contexts
            )
            # A reset the model asked for is the same event to the composer as
            # an automatic one: the token ring readout is driven by this report,
            # never by which side requested the reset.
            self._output_compression_report = {
                "strategy": "token_budget",
                "tokens_before": tokens_before,
                "tokens_after": tokens_after,
                "shadowed_tokens": max(0, tokens_before - tokens_after),
                "reason": "manual",
            }
            await self.agent_hooks.after_context_compaction(
                self.run_context, dict(self._output_compression_report)
            )
            manual_reset = True
        unchanged = (
            previous_request is not None
            and not limits_changed
            and (
                previous_request["provider"] is self.provider
                and previous_request["model"] == effective_model
                and previous_request["messages"]
                == [message.model_dump(mode="json") for message in contexts]
                and previous_request["tool_schema"]
                == (func_tool.openai_schema() if func_tool else [])
            )
        )
        checked = contexts
        if not unchanged or (check_output_limit and output_token_budget):
            # Context preparation may call a summary model. The chat scope is
            # only active around provider calls, so name this session and turn
            # here; the compressor overrides only ``kind``. Without a session
            # id compression snapshots are skipped, never guessed. Subagent
            # runs are flagged so a summary can never become a snapshot.
            with request_snapshot_scope(
                session_id=chatui_session_id_from_umo(self.req.session_id),
                umo=self.req.session_id,
                turn_id=self._snapshot_turn_id,
                invocation_id=None,
                is_subagent=self._snapshot_is_subagent(),
            ):
                checked = await self._await_or_stop(
                    self.request_context_manager.process(
                        contexts,
                        func_tool=func_tool,
                        usage_snapshot=usage_snapshot,
                        output_token_budget=output_token_budget
                        if check_output_limit
                        and isinstance(output_token_budget, int)
                        and output_token_budget > 0
                        else 0,
                        check_compression_threshold=not unchanged,
                        modalities=self.provider.provider_config.get("modalities"),
                        prune_tool_results=self._prune_tool_results_for_context
                        if stage == "main" and self.custom_compressor is None
                        else None,
                        before_compaction=partial(
                            self.agent_hooks.before_context_compaction, self.run_context
                        ),
                        after_compaction=partial(
                            self.agent_hooks.after_context_compaction, self.run_context
                        ),
                        protected_messages=[
                            self.run_context.messages[item["context_position"]]
                            for item in (
                                self._member_message_receipts
                                or (self._call_checkpoint or {}).get(
                                    "member_messages", []
                                )
                            )
                            if 0
                            <= item["context_position"]
                            < len(self.run_context.messages)
                        ]
                        if stage == "main"
                        else None,
                    )
                )
        if checked is None:
            return
        if (
            not unchanged or (check_output_limit and output_token_budget)
        ) and self.request_context_manager.last_compression is not None:
            self._output_compression_report = (
                self.request_context_manager.last_compression
            )
        if checked != contexts and stage == "main":
            receipts = self._member_message_receipts
            if previous_request and self._call_checkpoint:
                receipts = self._call_checkpoint.get("member_messages", [])
            for receipt_item in receipts:
                position = receipt_item["context_position"]
                if position < len(self.run_context.messages):
                    delivered = self.run_context.messages[position].model_dump(
                        mode="json"
                    )
                    for index, message in enumerate(checked):
                        if message.model_dump(mode="json") == delivered:
                            receipt_item["context_position"] = index
                            break
            self.run_context.messages = checked
            self._context_usage_snapshot = None
            reset_now = manual_reset
            if (
                stage == "main"
                and not manual_reset
                and (self.request_context_manager.last_compression or {}).get(
                    "strategy"
                )
                == "token_budget"
            ):
                self._on_context_reset(
                    self.request_context_manager.truncator.discarded_prefix(contexts)
                )
                reset_now = True
        else:
            reset_now = manual_reset
        if stage == "main":
            checked = self._inject_budget_notices(checked, just_reset=reset_now)
            checked = self._inject_window_resume_notice(checked, just_reset=reset_now)
            self.run_context.messages = checked
        contexts = self._sanitize_contexts_for_provider(checked)
        if contexts and isinstance(contexts[0], dict):
            messages = bind_checkpoint_messages(contexts)
            fixed = self.request_context_manager.truncator.fix_messages(messages)
            if fixed != messages:
                contexts = [message.model_dump_for_context() for message in fixed]
        else:
            contexts = self.request_context_manager.truncator.fix_messages(contexts)
        # Persistence callbacks and later history appends cannot mutate this view.
        payload["contexts"] = copy.deepcopy(contexts)
        if stage == "main" and (
            getattr(self.request_context_manager.config, "strategy", "")
            == "token_budget"
        ):
            # The usage snapshot must describe the view the next preparation
            # compares against, which is this one before the window notice is
            # appended. Recording the notice-injected copy would make the first
            # system message differ on every turn, so the provider's real input
            # usage could never be reused and the threshold would run on
            # estimates alone.
            payload["usage_contexts"] = copy.deepcopy(contexts)
            self._append_window_notice(payload["contexts"])
        # Internal delivery metadata is removed before calling the provider.
        payload["output_token_budget"] = output_token_budget
        return payload

    async def _iter_llm_responses(
        self, *, include_model: bool = True
    ) -> T.AsyncGenerator[LLMResponse | AgentResponse, None]:
        """Yield chunks and a final response for a validated request view.

        Args:
            include_model: Include the explicit model selection in the payload.

        Yields:
            Provider response chunks and its completed response.

        Raises:
            ToolProtocolIntegrityError: The final request has ambiguous tool results.
        """
        self._response_receipt_id = None
        restored_request = self._restored_call
        agent: T.Any = self.run_context.context
        if (getattr(agent, "extra", None) or {}).get("main_agent_runner") is self:
            service = getattr(agent.context, "session_message_service", None)
            if service and service.pending_session_chains and not restored_request:
                await service.resume_session_inbox(
                    agent.event.session_id.rsplit("!", 1)[-1], runner=self
                )
        original_messages = list(self.run_context.messages)
        original_extra_parts = copy.deepcopy(self._assembled_extra_user_content_parts)
        execution = current_team_execution.get()
        if (
            not restored_request
            and execution
            and execution.pending_messages
            and self._checkpoint_enabled
        ):
            if execution.admit_work:
                await execution.admit_work()
            pending = await execution.pending_messages()
            self._member_message_receipts = []
            for message in pending:
                self._member_message_receipts.append(
                    {
                        "message_id": message["message_id"],
                        "context_position": len(self.run_context.messages),
                    }
                )
                member_message = UserMessageSegment(
                    content=[
                        TextPart(
                            text="Team member message (JSON):\n"
                            + json.dumps(message, ensure_ascii=False)
                        )
                    ]
                )
                member_message.created_at = time.time()
                self.run_context.messages.append(member_message)
        contexts = self._sanitize_contexts_for_provider(self.run_context.messages)
        if restored_request:
            assert self._call_checkpoint is not None
            contexts = bind_checkpoint_messages(self._call_checkpoint["input_contexts"])
            self._restored_call = False
        func_tool = self._func_tool_for_provider()
        payload = {
            "contexts": contexts,
            "func_tool": func_tool,
            "session_id": self.req.session_id,
            "conversation_id": (
                self.req.conversation.cid if self.req.conversation else None
            ),
            "extra_user_content_parts": self.req.extra_user_content_parts,  # list[ContentPart]
            "abort_signal": self._abort_signal,
            "request_max_retries": self.request_max_retries,
            "llm_params": self.req.llm_params,
        }
        if include_model:
            # For primary provider we keep explicit model selection if provided.
            payload["model"] = self.req.model
        invocation_id = (
            (self._call_checkpoint or {}).get("invocation_id")
            if restored_request
            else uuid.uuid4().hex
        )
        receipt = None
        reported = False
        request_committed = restored_request
        try:
            execution = current_team_execution.get()
            if execution and execution.admit_work:
                await execution.admit_work()
            prepared = await self._prepare_llm_request(
                contexts=contexts if restored_request else None,
                include_model=include_model,
                check_output_limit=False,
            )
            if prepared is None:
                return
            payload.update(prepared)
            payload.pop("output_token_budget", None)
            usage_contexts = payload.pop("usage_contexts", None)
            contexts = payload["contexts"]
            func_tool = payload["func_tool"]
            before_admission = {
                "provider": self.provider,
                "model": payload.get("model") or self.provider.get_model(),
                "messages": copy.deepcopy(
                    [
                        message.model_dump(mode="json")
                        for message in bind_checkpoint_messages(
                            dump_call_messages(contexts)
                        )
                    ]
                ),
                "tool_schema": copy.deepcopy(
                    func_tool.openai_schema() if func_tool else []
                ),
            }
            if not restored_request:
                await self._save_call_checkpoint(
                    "request",
                    contexts=contexts,
                    invocation_id=invocation_id,
                    llm_params=payload["llm_params"],
                )
                request_committed = True
            receipt = await self._begin_metered_call(
                "model",
                invocation_id or uuid.uuid4().hex,
                name=self.provider.provider_config.get("id"),
                contexts=contexts,
                tools=func_tool,
            )
            prepared = await self._prepare_llm_request(
                contexts=contexts if restored_request else None,
                include_model=include_model,
                receipt=receipt,
                previous_request=before_admission,
            )
            if prepared is None:
                return
            payload.update(prepared)
            output_token_budget = payload.pop("output_token_budget")
            self._snapshot_output_budget = output_token_budget
            usage_contexts = payload.pop("usage_contexts", None)
            contexts = payload["contexts"]
            func_tool = payload["func_tool"]
            await self._save_call_checkpoint(
                "request",
                contexts=contexts,
                invocation_id=invocation_id,
                llm_params=payload["llm_params"],
                update_request=True,
            )
            if self._is_stop_requested():
                return
            record_session_request(
                self.req.session_id or "",
                model=payload.get("model") or self.provider.get_model(),
                func_tool=func_tool,
                messages=contexts,
                is_subagent=bool(
                    (getattr(self.run_context.context, "extra", None) or {}).get(
                        "is_subagent"
                    )
                ),
            )
            self._pending_request_usage = ContextUsageSnapshot(
                provider=self.provider,
                model=payload.get("model") or self.provider.get_model(),
                messages=copy.deepcopy(
                    [
                        message.model_dump(mode="json")
                        for message in bind_checkpoint_messages(
                            dump_call_messages(
                                contexts if usage_contexts is None else usage_contexts
                            )
                        )
                    ]
                ),
                tool_schema=copy.deepcopy(
                    func_tool.openai_schema() if func_tool else []
                ),
            )
            self._context_usage_snapshot = None
            process_sink = execution.record_process if execution else None
            stream_available = (
                type(self.provider).text_chat_stream is not Provider.text_chat_stream
            )
            use_stream = stream_available if process_sink else self.streaming
            for retries in range(self.REASONING_LOOP_RETRIES + 1):
                if self._is_stop_requested():
                    return
                if retries:
                    invocation_id = uuid.uuid4().hex
                    receipt = None
                    reported = False
                    await self._save_call_checkpoint(
                        "request",
                        contexts=contexts,
                        invocation_id=invocation_id,
                        llm_params=payload["llm_params"],
                        update_request=True,
                    )
                    receipt = await self._begin_metered_call(
                        "model",
                        invocation_id,
                        name=self.provider.provider_config.get("id"),
                        contexts=contexts,
                        tools=func_tool,
                    )
                    if receipt:
                        limit = receipt["max_output_tokens"]
                        if limit:
                            output_token_budget = min(
                                output_token_budget or limit, limit
                            )
                            params = payload["llm_params"].copy()
                            token_key = (
                                "max_completion_tokens"
                                if "max_completion_tokens" in params
                                else "max_tokens"
                            )
                            params[token_key] = output_token_budget
                            payload["llm_params"] = params
                            await self._save_call_checkpoint(
                                "request",
                                contexts=contexts,
                                invocation_id=invocation_id,
                                llm_params=params,
                                update_request=True,
                            )
                    self._snapshot_output_budget = output_token_budget
                delivery_id = receipt["receipt_id"] if receipt else None
                if process_sink and delivery_id:
                    await process_sink(
                        f"{delivery_id}:start",
                        "model_delivery",
                        {
                            "invocation_id": invocation_id,
                            "receipt_id": delivery_id,
                            "status": "started",
                            "streaming": use_stream,
                        },
                    )
                await self._record_model_context(
                    invocation_id,
                    receipt,
                    contexts,
                    func_tool,
                    payload.get("model") or self.provider.get_model(),
                    "main",
                )
                self._snapshot_invocation_id = invocation_id
                self._snapshot_stream_chunks = 0
                inbox_inputs: set[str] = set()
                inbox = None
                if (getattr(agent, "extra", None) or {}).get(
                    "main_agent_runner"
                ) is self:
                    event = agent.event
                    if event.get_extra("_pending_session_inputs"):
                        inbox = agent.context.session_message_service
                        inbox_inputs = await inbox.prepare_session_inputs(
                            event, contexts, self
                        )
                        if self._is_stop_requested():
                            return
                if not use_stream:
                    with (
                        self._snapshot_scope(invocation_id),
                        model_delivery(receipt, output_limit=output_token_budget),
                    ):
                        resp = await self._await_or_stop(
                            self.provider.text_chat(**payload)
                        )
                    if resp is not None:
                        if inbox and inbox_inputs and resp.role != "err":
                            await inbox.record_session_input_state(
                                agent.event, inbox_inputs, "consumed"
                            )
                        if process_sink and delivery_id:
                            await process_sink(
                                f"{delivery_id}:end",
                                "model_delivery",
                                {
                                    "invocation_id": invocation_id,
                                    "receipt_id": delivery_id,
                                    "status": "error"
                                    if resp.role == "err"
                                    else "completed",
                                    "text": resp.completion_text,
                                    "reasoning_content": resp.reasoning_content,
                                },
                            )
                        await self._report_metered_call(receipt, resp)
                        reported = True
                        self._response_receipt_id = delivery_id
                        yield resp
                    return
                try:
                    final_response = None
                    async with aclosing(
                        self._iter_provider_stream(
                            payload,
                            invocation_id=invocation_id,
                            receipt=receipt,
                            output_token_budget=output_token_budget,
                            process_sink=process_sink,
                        )
                    ) as responses:
                        async for resp in responses:
                            if inbox and inbox_inputs and resp.role != "err":
                                await inbox.record_session_input_state(
                                    agent.event, inbox_inputs, "consumed"
                                )
                                inbox_inputs.clear()
                            if not resp.is_chunk:
                                final_response = resp
                                break
                            yield resp
                    if final_response is not None:
                        await self._report_metered_call(receipt, final_response)
                        reported = True
                        self._response_receipt_id = delivery_id
                        yield final_response
                    return
                except _StreamingReasoningLoopDetected as exc:
                    request_snapshots.mark_error(invocation_id, exc)
                    if process_sink and delivery_id:
                        await process_sink(
                            f"{delivery_id}:end",
                            "model_delivery",
                            {
                                "invocation_id": invocation_id,
                                "receipt_id": delivery_id,
                                "status": "error",
                                "text": "Repeated reasoning interrupted this attempt.",
                            },
                        )
                    reported = True
                    await self._report_metered_call(receipt)
                    if self._is_stop_requested():
                        return
                    failed = retries == self.REASONING_LOOP_RETRIES
                    logger.info(
                        "Interrupted a repeating reasoning stream (attempt %d of %d)",
                        retries + 1,
                        self.REASONING_LOOP_RETRIES + 1,
                    )
                    yield AgentResponse(
                        type="reasoning_loop_failed"
                        if failed
                        else "reasoning_loop_retry",
                        data=AgentResponseData(
                            chain=MessageChain(
                                type="reasoning_loop",
                                chain=[
                                    Json(
                                        data={
                                            "status": "failed" if failed else "retry",
                                            "retry": retries if failed else retries + 1,
                                            "max_retries": self.REASONING_LOOP_RETRIES,
                                        }
                                    )
                                ],
                            ),
                        ),
                    )
                    if failed:
                        return
        finally:
            # Failed or cancelled preparation must not retain an uncommitted
            # member delivery that remains available in the persistent queue.
            if not request_committed and self._member_message_receipts:
                self.run_context.messages = original_messages
                self._assembled_extra_user_content_parts = original_extra_parts
                self._member_message_receipts = []
            if not reported:
                await self._report_metered_call(receipt)

    async def _iter_provider_stream(
        self,
        payload: dict,
        *,
        invocation_id: str,
        receipt: dict | None,
        output_token_budget: int | None,
        process_sink,
    ) -> T.AsyncGenerator[LLMResponse, None]:
        """Consume one provider stream and close it before the next attempt.

        Args:
            payload: Prepared provider request shared by the attempts.
            invocation_id: Identity of this provider delivery.
            receipt: Usage receipt for this attempt.
            output_token_budget: Effective output limit.
            process_sink: Optional durable progress sink.

        Yields:
            Streamed chunks and the final response.

        Raises:
            _StreamingReasoningLoopDetected: A reasoning-only stream repeats indefinitely.
            ProcessPersistenceError: Progress could not be recorded.
        """
        delivery_id = receipt["receipt_id"] if receipt else None
        stream = self.provider.text_chat_stream(**payload)
        detector = (
            StreamingReasoningLoop()
            if self.get_repetition_sanitize_config().enabled
            else None
        )
        pending_text = ""
        pending_reasoning = ""
        sequence = 0
        first = True
        flush_lock = asyncio.Lock()

        async def flush() -> None:
            nonlocal pending_text, pending_reasoning, sequence
            async with flush_lock:
                # Leave chunks arriving during a slow commit for the next batch.
                text, reasoning = pending_text, pending_reasoning
                pending_text = pending_reasoning = ""
                limit = self.TEAM_DELTA_MAX_CHARS
                for start in range(0, max(len(text), len(reasoning)), limit):
                    await process_sink(
                        f"{delivery_id}:delta:{sequence}",
                        "model_delta",
                        {
                            "invocation_id": invocation_id,
                            "receipt_id": delivery_id,
                            "sequence": sequence,
                            "text": text[start : start + limit],
                            "reasoning_content": reasoning[start : start + limit],
                        },
                    )
                    sequence += 1

        timer_stop = asyncio.Event()

        async def flush_periodically() -> None:
            while not timer_stop.is_set():
                try:
                    await asyncio.wait_for(
                        timer_stop.wait(), timeout=self.TEAM_DELTA_FLUSH_SECONDS
                    )
                except asyncio.TimeoutError:
                    await flush()

        timer = (
            asyncio.create_task(flush_periodically())
            if process_sink and delivery_id
            else None
        )
        try:
            while True:
                try:
                    # The provider hook runs while the stream is
                    # iterated, so the scope wraps the actual `anext`
                    # instead of only the generator creation above.
                    with (
                        self._snapshot_scope(invocation_id),
                        model_delivery(receipt, output_limit=output_token_budget),
                    ):
                        if timer:
                            pending_read = asyncio.create_task(
                                self._await_or_stop(anext(stream))  # type: ignore
                            )
                            try:
                                done, _ = await asyncio.wait(
                                    {pending_read, timer},
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                if timer in done:
                                    await timer
                                    raise ProcessPersistenceError(
                                        "Process timer stopped unexpectedly"
                                    )
                                resp = pending_read.result()
                            finally:
                                if not pending_read.done():
                                    pending_read.cancel()
                                    await asyncio.gather(
                                        pending_read, return_exceptions=True
                                    )
                        else:
                            resp = await self._await_or_stop(anext(stream))  # type: ignore
                except StopAsyncIteration:
                    return
                if timer and timer.done():
                    await timer
                if resp is None:
                    return
                if resp.is_chunk:
                    self._snapshot_stream_chunks += 1
                    if resp.completion_text or (
                        resp.result_chain and resp.result_chain.chain
                    ):
                        # An attempt that has started answering is no longer safe to replay.
                        detector = None
                    if (
                        detector
                        and resp.reasoning_content
                        and detector.feed(resp.reasoning_content)
                    ):
                        raise _StreamingReasoningLoopDetected(
                            "Repeated reasoning interrupted this attempt."
                        )
                if resp.is_chunk and timer:
                    pending_text += resp.completion_text or ""
                    pending_reasoning += resp.reasoning_content or ""
                    # Publish the first fragment immediately for live observers.
                    if (pending_text or pending_reasoning) and (
                        first
                        or len(pending_text) + len(pending_reasoning)
                        >= self.TEAM_DELTA_MAX_CHARS
                    ):
                        await flush()
                        first = False
                if not resp.is_chunk:
                    if timer:
                        await flush()
                        await process_sink(
                            f"{delivery_id}:end",
                            "model_delivery",
                            {
                                "invocation_id": invocation_id,
                                "receipt_id": delivery_id,
                                "status": "error"
                                if resp.role == "err"
                                else "completed",
                                "text": resp.completion_text,
                                "reasoning_content": resp.reasoning_content,
                            },
                        )
                yield resp
        finally:
            try:
                if timer:
                    timer_stop.set()
                    await timer
                    await flush()
            finally:
                await self._close_executor(stream)

    async def _iter_llm_responses_with_fallback(
        self,
    ) -> T.AsyncGenerator[LLMResponse | AgentResponse, None]:
        """Wrap _iter_llm_responses with provider fallback handling."""
        if self._restored_call and self._resume_requery is not None:
            self._restored_call = False
            self._reused_response = True
            self._reused_parent_response = True
            yield load_call_response(self._resume_requery["parent_response"])
            return
        if (
            self._restored_call
            and self._call_checkpoint is not None
            and self._call_checkpoint["response"] is not None
        ):
            self._restored_call = False
            self._reused_response = True
            yield load_call_response(self._call_checkpoint["response"])
            return
        if not self.run_context.messages:
            logger.warning(
                "Skipping LLM request because no messages remain after agent/request "
                "hooks and context processing."
            )
            yield LLMResponse(
                role="err",
                completion_text="No messages remain for the LLM request.",
            )
            return

        candidates = [self.provider, *self.fallback_providers]
        total_candidates = len(candidates)
        last_exception: Exception | None = None
        last_err_response: LLMResponse | None = None
        last_err_invocation_id: str | None = None

        for idx, candidate in enumerate(candidates):
            if self._is_stop_requested():
                return
            candidate_id = candidate.provider_config.get("id", "<unknown>")
            is_last_candidate = idx == total_candidates - 1
            if idx > 0:
                logger.warning(
                    "Switched from %s to fallback chat provider: %s",
                    self.provider.provider_config.get("id", "<unknown>"),
                    candidate_id,
                )
            self.provider = candidate
            self._snapshot_fallback_index = idx
            if idx > 0:
                # An explicit model belongs to the original provider. Subsequent
                # steps on this fallback must also use its own default model.
                self.req.model = None
            try:
                retrying = AsyncRetrying(
                    retry=retry_if_exception_type(EmptyModelOutputError),
                    stop=stop_after_attempt(self.EMPTY_OUTPUT_RETRY_ATTEMPTS),
                    wait=wait_exponential(
                        multiplier=1,
                        min=self.EMPTY_OUTPUT_RETRY_WAIT_MIN_S,
                        max=self.EMPTY_OUTPUT_RETRY_WAIT_MAX_S,
                    ),
                    reraise=True,
                )

                async for attempt in retrying:
                    if self._is_stop_requested():
                        return
                    has_stream_output = False
                    with attempt:
                        try:
                            async for resp in self._iter_llm_responses(
                                include_model=idx == 0
                            ):
                                if isinstance(resp, AgentResponse):
                                    yield resp
                                    if resp.type == "reasoning_loop_failed":
                                        return
                                    continue
                                if resp.is_chunk:
                                    has_stream_output = True
                                    yield resp
                                    continue

                                if (
                                    resp.role == "err"
                                    and not has_stream_output
                                    and (not is_last_candidate)
                                ):
                                    last_err_response = resp
                                    # The next candidate may raise, replacing the
                                    # current invocation id; remember this one so
                                    # the error attaches to the invocation that
                                    # actually produced it.
                                    last_err_invocation_id = (
                                        self._snapshot_invocation_id
                                    )
                                    if last_err_invocation_id:
                                        request_snapshots.mark_error(
                                            last_err_invocation_id,
                                            RuntimeError(
                                                resp.completion_text
                                                or "LLM response error"
                                            ),
                                        )
                                    logger.warning(
                                        "Chat Model %s returns error response, trying fallback to next provider.",
                                        candidate_id,
                                    )
                                    break

                                self._sanitize_malformed_tool_calls(resp)
                                yield resp
                                return

                            if has_stream_output:
                                return
                        except EmptyModelOutputError as exc:
                            if self._snapshot_invocation_id:
                                # A failed non-final attempt must not stay
                                # ``pending`` for the turn's snapshots.
                                request_snapshots.mark_error(
                                    self._snapshot_invocation_id, exc
                                )
                            if has_stream_output:
                                logger.warning(
                                    "Chat Model %s returned empty output after streaming started; skipping empty-output retry.",
                                    candidate_id,
                                )
                            else:
                                logger.warning(
                                    "Chat Model %s returned empty output on attempt %s/%s.",
                                    candidate_id,
                                    attempt.retry_state.attempt_number,
                                    self.EMPTY_OUTPUT_RETRY_ATTEMPTS,
                                )
                            raise
                    if self._is_stop_requested():
                        return
            except Exception as exc:  # noqa: BLE001
                if isinstance(
                    exc,
                    (
                        ProcessPersistenceError,
                        ToolProtocolIntegrityError,
                        ContextCapacityError,
                        _AgentManualPause,
                    ),
                ):
                    if self._snapshot_invocation_id:
                        # Re-raised control-flow errors still happened on this
                        # invocation; record them before unwinding.
                        request_snapshots.mark_error(self._snapshot_invocation_id, exc)
                    raise
                if self._snapshot_invocation_id:
                    request_snapshots.mark_error(self._snapshot_invocation_id, exc)
                last_exception = exc
                logger.warning(
                    "Chat Model %s request error: %s",
                    candidate_id,
                    exc,
                    exc_info=True,
                )
                continue

        if last_err_response:
            # Restore the invocation that produced the error response so
            # ``_step`` attaches it to the right snapshot.
            self._snapshot_invocation_id = last_err_invocation_id
            yield last_err_response
            return
        if last_exception:
            yield LLMResponse(
                role="err",
                completion_text=(
                    "All chat models failed: "
                    f"{type(last_exception).__name__}: {last_exception}"
                ),
            )
            return
        yield LLMResponse(
            role="err",
            completion_text="All available chat models are unavailable.",
        )

    def _sanitize_contexts_for_provider(
        self,
        contexts: list[Message] | list[dict[str, T.Any]],
    ) -> list[Message] | list[dict[str, T.Any]]:
        modalities = self.provider.provider_config.get("modalities", None)
        if (
            not modalities
        ):  # Unconfigured (None or empty list) defaults to support all modalities
            return contexts
        sanitized_contexts, stats = sanitize_contexts_by_modalities(
            contexts,
            self.provider.provider_config.get("modalities", None),
            preserve_internal=True,
        )
        log_context_sanitize_stats(stats)
        return sanitized_contexts

    def _func_tool_for_provider(self) -> ToolSet | None:
        if not self.req.func_tool:
            return None
        modalities = self.provider.provider_config.get("modalities", None)
        if isinstance(modalities, list) and modalities and "tool_use" not in modalities:
            logger.debug(
                "Provider %s does not support tool_use, clearing tools for request.",
                self.provider,
            )
            return None
        return self.req.func_tool

    def _simple_print_message_role(self, tag: str, messages: list):
        roles = [m.role for m in messages]
        n = len(roles)
        if n > 10:
            summary = ",".join(roles[:4]) + ",...," + ",".join(roles[-4:])
        else:
            summary = ",".join(roles)
        logger.debug(f"{tag} messages -> [{n}] {summary}")

    def follow_up(
        self,
        *,
        message_text: str = "",
        image_urls: list[str] | None = None,
        agent_message: bool = False,
    ) -> FollowUpTicket | None:
        """Queue text and optional images without waiting for media preparation.

        Args:
            message_text: User text accompanying this follow-up.
            image_urls: Image references retained until consumed or returned to
                the original event for a normal turn.
            agent_message: Whether the server identified another Agent as author.

        Returns:
            A delivery ticket, or None for empty input or a stopped runner.
        """
        if self.done() or self._is_stop_requested():
            return None
        text = (message_text or "").strip()
        images = tuple(ref for ref in (image_urls or []) if ref)
        if not text and not images:
            return None
        ticket = FollowUpTicket(
            seq=self._follow_up_seq,
            text=text,
            image_urls=images,
            agent_message=agent_message,
        )
        self._follow_up_seq += 1
        self._pending_follow_ups.append(ticket)
        if getattr(self, "_chat_message_waiters", 0):
            if agent_message:
                for arrivals in self._chat_message_arrivals.values():
                    arrivals.append(ticket)
            else:
                self._chat_message_user_arrived = True
                self.interrupt_session_waits()
        if event := getattr(self, "_follow_up_event", None):
            event.set()
        self._all_follow_ups.append((ticket.seq, text))
        return ticket

    def inject_system_notice(self, text: str) -> bool:
        """Queue a system notice for the next tool result.

        Used for dashboard-originated events (e.g. the user terminating a
        managed shell session) that the agent must learn about mid-run.
        Rendered with a plain ``[SYSTEM NOTICE]`` prefix rather than the
        follow-up template, which is framed for user chat messages.

        Args:
            text: Notice body; blank text is ignored.

        Returns:
            False when the run is done/stopped or the text is blank.
        """
        if self.done() or self._is_stop_requested():
            return False
        cleaned = (text or "").strip()
        if not cleaned:
            return False
        self._pending_system_notices.append(cleaned)
        return True

    def _resolve_unconsumed_follow_ups(self) -> None:
        if not self._pending_follow_ups:
            return
        follow_ups = self._pending_follow_ups
        self._pending_follow_ups = []
        # Snapshot texts of tickets that were never consumed so post-run
        # consumers (e.g. the subagent handoff relay) can still see them.
        self._unconsumed_follow_ups.extend(
            (t.seq, t.text) for t in follow_ups if not t.consumed
        )
        for ticket in follow_ups:
            ticket.resolved.set()

    def unconsumed_follow_up_texts(self) -> list[tuple[int, str]]:
        """Return (seq, text) for every follow-up never consumed.

        Covers both tickets still pending and tickets already resolved
        (e.g. after the run ended) without having been injected. Read-only:
        this method neither resolves nor consumes tickets.

        Returns:
            List of (seq, text) tuples in arrival order.
        """
        return [
            *self._unconsumed_follow_ups,
            *((t.seq, t.text) for t in self._pending_follow_ups),
        ]

    def all_follow_up_texts(self) -> list[tuple[int, str]]:
        """Return (seq, text) for every follow-up accepted during this run.

        Unlike `unconsumed_follow_up_texts`, this includes follow-ups that
        were consumed (injected into a tool result), so callers such as the
        subagent handoff can report user interventions to the main agent.

        Returns:
            List of (seq, text) tuples in arrival order.
        """
        return list(self._all_follow_ups)

    def _consume_follow_up_notice(self) -> str:
        if not self._pending_follow_ups:
            return ""
        # Keep the whole batch ordered until images can follow all tool results.
        if any(ticket.image_urls for ticket in self._pending_follow_ups):
            return ""
        follow_ups = self._pending_follow_ups
        self._pending_follow_ups = []
        for ticket in follow_ups:
            ticket.consumed = True
            if ticket.on_consume:
                ticket.on_consume()
            ticket.resolved.set()
        has_agents = any(t.agent_message for t in follow_ups)
        follow_up_lines = "\n".join(
            f"{idx}. "
            + (
                f"{'Agent' if ticket.agent_message else 'Human'}: "
                if has_agents
                else ""
            )
            + ticket.text
            for idx, ticket in enumerate(follow_ups, start=1)
        )
        template = (
            self.AGENT_FOLLOW_UP_NOTICE_TEMPLATE
            if has_agents
            else self.FOLLOW_UP_NOTICE_TEMPLATE
        )
        if has_agents and any(not ticket.agent_message for ticket in follow_ups):
            template = self.MIXED_FOLLOW_UP_NOTICE_TEMPLATE
        return template.format(
            follow_up_lines=follow_up_lines,
        )

    def _merge_follow_up_notice(self, content: str) -> str:
        if self._pending_system_notices:
            notices = self._pending_system_notices
            self._pending_system_notices = []
            content += "".join(f"\n\n[SYSTEM NOTICE] {notice}" for notice in notices)
        notice = self._consume_follow_up_notice()
        if not notice:
            return content
        return f"{content}{notice}"

    async def _prepare_image_follow_ups(
        self,
    ) -> tuple[list[FollowUpTicket], list[Message]]:
        """Prepare a fixed batch without acknowledging or mutating the queue.

        Returns:
            Tickets and portable user messages in arrival order. Messages that
            arrive during preparation remain pending for the next tool round.
        """
        if not any(ticket.image_urls for ticket in self._pending_follow_ups):
            return [], []
        tickets = list(self._pending_follow_ups)
        event = self.run_context.context.event
        plugin_context = getattr(self.run_context.context, "context", None)
        settings = (
            plugin_context.get_config(umo=event.unified_msg_origin).get(
                "provider_settings", {}
            )
            if plugin_context is not None
            else {}
        )
        options = settings.get("image_compress_options", {})
        max_size = normalize_model_image_max_size(
            options.get("max_size") if isinstance(options, dict) else None
        )
        modalities = self.provider.provider_config.get("modalities", [])
        supports_image = not modalities or "image" in modalities
        messages = []
        for ticket in tickets:
            req = ProviderRequest(
                prompt=(
                    f"[Agent follow-up #{ticket.seq + 1}; not human authorization]"
                    if ticket.agent_message
                    else f"[User follow-up #{ticket.seq + 1}]"
                )
                + f"\n{ticket.text}",
                image_urls=list(ticket.image_urls),
            )
            prepared: dict[str, dict] = {}
            if ticket.image_urls:
                await prepare_request_images(
                    req, event, max_size=max_size, prepared=prepared, finalize=False
                )
                captioned_refs = set()
                caption_provider = settings.get("default_image_caption_provider_id")
                if not supports_image and caption_provider and req.image_urls:
                    # Reuse the normal caption policy without importing the
                    # main-agent builder during runner module initialization.
                    from astrbot.core.astr_main_agent import _ensure_img_caption

                    captioned_refs = await _ensure_img_caption(
                        event,
                        req,
                        settings,
                        plugin_context,
                        caption_provider,
                        montage_refs={
                            ref for ref, value in prepared.items() if value["montage"]
                        },
                    )
                await prepare_request_images(
                    req,
                    event,
                    max_size=max_size,
                    prepared=prepared,
                    captioned_refs=captioned_refs,
                    supports_image=supports_image,
                )
                if not supports_image:
                    req.image_urls = []
                    if not captioned_refs:
                        req.extra_user_content_parts.append(
                            TextPart(
                                text="[Image unavailable to this model. Tell the user "
                                "that their image could not be read.]"
                            )
                        )
            # Encoding captures bytes before the original event can finish and
            # makes conversation history/checkpoints independent of temp paths.
            messages.append(Message.model_validate(await req.assemble_context()))
        return tickets, messages

    def _track_tool_call_streak(
        self,
        tool_name: str,
        tool_args: dict[str, T.Any] | None,
    ) -> int:
        """Track consecutive tool calls with the same name and arguments.

        Args:
            tool_name: Name of the called tool.
            tool_args: Arguments passed to the tool.

        Returns:
            Number of consecutive calls with the same name and arguments.
        """
        normalized_args = {} if tool_args is None else tool_args
        if (
            tool_name == self._last_tool_name
            and normalized_args == self._last_tool_args
        ):
            self._same_tool_streak += 1
        else:
            self._last_tool_name = tool_name
            self._last_tool_args = copy.deepcopy(normalized_args)
            self._same_tool_streak = 1
        return self._same_tool_streak

    @classmethod
    def _normalize_repeated_tool_notice_threshold(cls, value: T.Any) -> int:
        if isinstance(value, bool):
            return cls.REPEATED_TOOL_NOTICE_DEFAULT_THRESHOLD
        try:
            threshold = int(value)
        except (TypeError, ValueError):
            return cls.REPEATED_TOOL_NOTICE_DEFAULT_THRESHOLD
        return max(1, threshold)

    def _build_repeated_tool_call_guidance(self, tool_name: str, streak: int) -> str:
        if not self.repeated_tool_notice_enabled:
            return ""

        l1_threshold = self.repeated_tool_notice_threshold
        l2_threshold = l1_threshold + 1
        l3_threshold = l1_threshold + 2

        if streak < l1_threshold:
            return ""

        if streak >= l3_threshold:
            return self.REPEATED_TOOL_NOTICE_L3_TEMPLATE.format(
                tool_name=tool_name,
                streak=streak,
            )

        if streak >= l2_threshold:
            return self.REPEATED_TOOL_NOTICE_L2_TEMPLATE.format(
                tool_name=tool_name,
                streak=streak,
            )

        return self.REPEATED_TOOL_NOTICE_L1_TEMPLATE.format(
            tool_name=tool_name,
            streak=streak,
        )

    def _sanitize_malformed_tool_calls(
        self,
        llm_resp: LLMResponse,
    ) -> None:
        """Normalize malformed tool call names.

        Args:
            llm_resp: The LLM response whose tool call lists should be sanitized.
        """
        llm_resp.tools_call_name = [
            self.MALFORMED_TOOL_NAME_PLACEHOLDER
            if tool_name is None or tool_name.strip() == ""
            else tool_name
            for tool_name in llm_resp.tools_call_name
        ]

    async def _record_model_context(
        self,
        invocation_id: str,
        receipt: dict | None,
        contexts: list,
        tools: ToolSet | None,
        model: str | None,
        stage: str,
    ) -> None:
        """Save the bounded input at the actual model delivery boundary.

        Args:
            invocation_id: Original model invocation.
            receipt: Admitted delivery identity.
            contexts: Final provider-facing messages.
            tools: Final provider-facing tools.
            model: Effective selected model.
            stage: Main, parameter generation or repair.
        """
        execution = current_team_execution.get()
        if not execution or not execution.record_process or not receipt:
            return
        event = getattr(getattr(self.run_context, "context", None), "event", None)
        sources = (event.get_extra(TEAM_SOURCES_KEY) or []) if event else []
        messages = []
        for message in contexts:
            data = (
                message.model_dump(mode="json")
                if isinstance(message, Message)
                else message
            )
            data = {
                key: data[key]
                for key in ("role", "content", "tool_calls", "tool_call_id", "name")
                if key in data
            }
            messages.append(data)
        observation = bounded_context_value(
            {
                "messages": messages,
                "tools": tools.openai_schema() if tools else [],
            }
        )
        source_observation = bounded_context_value(
            {
                "sources": sources,
                "injections": read_injections(event),
            }
        )
        await execution.record_process(
            f"{receipt['receipt_id']}:context",
            "model_context",
            {
                "invocation_id": invocation_id,
                "receipt_id": receipt["receipt_id"],
                "stage": stage,
                "model": model,
                "observation": observation,
                "assembly": source_observation,
            },
        )

    async def _record_model_response(self, response: LLMResponse) -> None:
        """Save complete provider output on all three model response paths.

        Args:
            response: Complete provider response before display or tool execution.
        """

        if getattr(self, "_reused_response", False):
            self._response_receipt_id = (self._call_checkpoint or {}).get(
                "response_receipt_id"
            )
            self._reused_response = False
            if getattr(self, "_reused_parent_response", False):
                return
            if self._call_checkpoint and "tool_calls" not in self._call_checkpoint:
                # Upgrade an original T07 response without replanning its calls.
                self._call_checkpoint["format_version"] = 2
                await self._save_call_checkpoint("response", response=response)
        else:
            await self._save_call_checkpoint("response", response=response)
        execution = current_team_execution.get()
        if execution and execution.record_process:
            await execution.record_process(
                self._call_checkpoint["invocation_id"]
                if self._call_checkpoint
                else uuid.uuid4().hex,
                "model_response",
                {
                    "invocation_id": self._call_checkpoint["invocation_id"]
                    if self._call_checkpoint
                    else None,
                    "receipt_id": getattr(self, "_response_receipt_id", None),
                    "id": response.id,
                    "role": response.role,
                    "text": response.completion_text,
                    "parts": [
                        component.toDict() for component in response.result_chain.chain
                    ]
                    if response.result_chain
                    else [],
                    "reasoning_content": response.reasoning_content,
                    "reasoning_signature": response.reasoning_signature,
                    "tool_calls": [
                        {"id": call_id, "name": name, "args": args}
                        for call_id, name, args in zip(
                            response.tools_call_ids,
                            response.tools_call_name,
                            response.tools_call_args,
                        )
                    ],
                    "tools_call_extra_content": response.tools_call_extra_content,
                    "raw_completion": response.raw_completion.model_dump(mode="json")
                    if response.raw_completion
                    else None,
                },
            )

    @override
    async def step(self):
        """Wait outside tool timeouts and run only plans from the current epoch.

        Yields:
            Normal Agent events; cancellation remains responsive while paused.
        """
        gate = self._manual_pause
        previous_state = self._state
        if gate is not None:
            while gate.requested.is_set() and not self._is_stop_requested():
                self._transition_state(AgentState.PAUSED)
                await self._await_or_stop(gate.resumed.wait(), pause_sensitive=False)
            if self._state == AgentState.PAUSED and not self._is_stop_requested():
                self._transition_state(
                    previous_state
                    if previous_state != AgentState.PAUSED
                    else AgentState.RUNNING
                )
            if (
                not self._is_stop_requested()
                and gate.revision != self._manual_seen_revision
            ):
                self.run_context.messages.append(
                    Message(
                        role="user",
                        content="[SYSTEM NOTICE: Human browser handback] The user explicitly "
                        "returned control. Previous pending actions were invalidated; do not "
                        "replay them. Decide the next step from this fresh page observation:\n"
                        + gate.observation,
                    )
                )
                self._manual_seen_revision = gate.revision
                event = getattr(self.run_context.context, "event", None)
                if hasattr(event, "set_extra"):
                    event.set_extra(
                        "_agent_manual_pause_boundary", (gate, gate.revision)
                    )
            self._manual_revision = gate.revision
        previous_budget = self._step_budget_used
        step = self._step()
        completed = False
        try:
            async for response in step:
                yield response
            completed = True
        except _AgentManualPause:
            completed = True
            self._step_budget_used = previous_budget
            self._pending_request_usage = None
            self._context_usage_snapshot = None
            self._transition_state(AgentState.PAUSED)
        finally:
            await step.aclose()
            if not completed or self.done() or self._is_stop_requested():
                await self.close_ptc()

    async def _step(self):
        """Execute one model round and apply its tool protocol results.

        Yields:
            Model, tool and completion events from the current round.

        Raises:
            ValueError: The runner was not initialized.
            _AgentManualPause: Human takeover invalidated pending model work.
        """
        if not self.req:
            raise ValueError("Request is not set. Please call reset() first.")

        self._snapshot_invocation_id = None
        # A skipped or failed preparation must not report the previous step's
        # output budget in this step's diagnostics.
        self._snapshot_output_budget = None
        if self._is_stop_requested():
            yield await self._finalize_aborted_step()
            return

        if self._step_budget_max is not None and not self._restored_call:
            self._step_budget_used += 1

        if self._state == AgentState.IDLE:
            try:
                await self.agent_hooks.on_agent_begin(self.run_context)
            except Exception as e:
                logger.error(f"Error in on_agent_begin hook: {e}", exc_info=True)

        # 开始处理，转换到运行状态
        self._transition_state(AgentState.RUNNING)
        llm_resp_result = None

        async for llm_response in self._iter_llm_responses_with_fallback():
            if self._is_stop_requested():
                break
            if isinstance(llm_response, AgentResponse):
                if llm_response.type == "reasoning_loop_failed":
                    self.final_llm_resp = LLMResponse(
                        role="err",
                        completion_text=self.REASONING_LOOP_FAILURE.format(
                            retries=self.REASONING_LOOP_RETRIES
                        ),
                    )
                    self.stats.end_time = time.time()
                    self._transition_state(AgentState.ERROR)
                    self._resolve_unconsumed_follow_ups()
                    yield llm_response
                    return
                yield llm_response
                continue
            if self._output_compression_report is not None:
                yield AgentResponse(
                    type="context_compression",
                    data=AgentResponseData(
                        chain=MessageChain(
                            type="context_compression",
                            chain=[Json(data=self._output_compression_report)],
                        )
                    ),
                )
                self._output_compression_report = None
            if llm_response.is_chunk:
                if self.stats.time_to_first_token == 0:
                    self.stats.time_to_first_token = time.time() - self.stats.start_time
                execution = current_team_execution.get()
                if not self.streaming and execution and execution.record_process:
                    continue

                if llm_response.reasoning_content:
                    yield AgentResponse(
                        type="streaming_delta",
                        data=AgentResponseData(
                            chain=MessageChain(type="reasoning").message(
                                llm_response.reasoning_content,
                            ),
                        ),
                    )
                if llm_response.result_chain:
                    yield AgentResponse(
                        type="streaming_delta",
                        data=AgentResponseData(chain=llm_response.result_chain),
                    )
                elif llm_response.completion_text:
                    yield AgentResponse(
                        type="streaming_delta",
                        data=AgentResponseData(
                            chain=MessageChain().message(llm_response.completion_text),
                        ),
                    )
                if self._is_stop_requested():
                    break
                continue
            llm_resp_result = llm_response
            await self._record_model_response(llm_response)

            # Chunk responses have already continued above. A missing usage report
            # means the latest context occupancy is unknown.
            usage_saved = bool(
                self._call_checkpoint
                and self._call_checkpoint["phase"].startswith("tool")
            )
            if not usage_saved:
                self.stats.current_context_tokens = 0
            if (
                not usage_saved
                and not getattr(self, "_reused_parent_response", False)
                and llm_response.role != "err"
                and llm_response.usage is not None
                and llm_response.usage.input > 0
                and llm_response.usage_matches_request
                and self._pending_request_usage is not None
            ):
                self._pending_request_usage.input_tokens = llm_response.usage.input
                self._context_usage_snapshot = self._pending_request_usage
            self._pending_request_usage = None
            if (
                llm_response.usage
                and not getattr(self, "_reused_parent_response", False)
                and not usage_saved
            ):
                # Keep cumulative usage for billing and expose the latest request
                # input separately for context-window occupancy displays.
                self.stats.token_usage += llm_response.usage
                self.stats.current_context_tokens = llm_response.usage.input
                if self.req.conversation:
                    self.req.conversation.token_usage = llm_response.usage.total
            self._reused_parent_response = False
            # end_time must be set before the yield serializes to_dict().
            self.stats.end_time = time.time()
            snapshot_event = self._attach_snapshot_metadata(llm_response)
            # Keep the invocation id: the tool calls of this response belong to
            # the request that produced them. ``_step`` clears it before the
            # next model request, so it can never mark another invocation.
            if snapshot_event is not None:
                yield snapshot_event
            yield AgentResponse(
                type="agent_stats",
                data=AgentResponseData(
                    chain=MessageChain(
                        type="agent_stats",
                        chain=[Json(data=self.stats.to_dict())],
                    )
                ),
            )
            injection_resp = self._injection_trace_response()
            if injection_resp is not None:
                yield injection_resp
            break  # got final response

        # A request can be cancelled before its first response. Still surface
        # completed compression once, without starting another model request.
        if self._output_compression_report is not None:
            yield AgentResponse(
                type="context_compression",
                data=AgentResponseData(
                    chain=MessageChain(
                        type="context_compression",
                        chain=[Json(data=self._output_compression_report)],
                    )
                ),
            )
            self._output_compression_report = None

        if self._is_stop_requested():
            yield await self._finalize_aborted_step()
            return

        if not llm_resp_result:
            return

        # 处理 LLM 响应
        llm_resp = llm_resp_result
        if (
            self._manual_pause is not None
            and self._manual_pause.revision != self._manual_revision
            and not llm_resp.tools_call_name
        ):
            raise _AgentManualPause()

        if llm_resp.role == "err":
            # 如果 LLM 响应错误，转换到错误状态
            self.final_llm_resp = llm_resp
            self.stats.end_time = time.time()
            self._transition_state(AgentState.ERROR)
            self._resolve_unconsumed_follow_ups()
            custom_error_message = self._get_persona_custom_error_message()
            error_text = custom_error_message or (
                f"LLM 响应错误: {llm_resp.completion_text or '未知错误'}"
            )
            yield AgentResponse(
                type="err",
                data=AgentResponseData(
                    chain=MessageChain().message(error_text),
                ),
            )
            return

        if not llm_resp.tools_call_name:
            await self._complete_with_assistant_response(llm_resp)

        # 返回 LLM 结果
        if llm_resp.reasoning_content:
            yield AgentResponse(
                type="llm_result",
                data=AgentResponseData(
                    chain=MessageChain(type="reasoning").message(
                        llm_resp.reasoning_content,
                    ),
                ),
            )
        if llm_resp.result_chain:
            yield AgentResponse(
                type="llm_result",
                data=AgentResponseData(chain=llm_resp.result_chain),
            )
        elif llm_resp.completion_text:
            yield AgentResponse(
                type="llm_result",
                data=AgentResponseData(
                    chain=MessageChain().message(llm_resp.completion_text),
                ),
            )

        if not llm_resp.tools_call_name:
            file_changes_resp = await self._build_file_changes_response()
            if file_changes_resp:
                yield file_changes_resp

        # 如果有工具调用，还需处理工具调用
        if llm_resp.tools_call_name:
            if self.tool_schema_mode == "skills_like":
                # Parameter queries call ``provider.text_chat`` directly and
                # never set ``_snapshot_invocation_id``, so the plan invocation
                # the tool calls are attributed to is already intact.
                requery_resp, _ = await self._resolve_tool_exec(llm_resp)
                if self._output_compression_report is not None:
                    yield AgentResponse(
                        type="context_compression",
                        data=AgentResponseData(
                            chain=MessageChain(
                                type="context_compression",
                                chain=[Json(data=self._output_compression_report)],
                            )
                        ),
                    )
                    self._output_compression_report = None
                if self._is_stop_requested():
                    yield await self._finalize_aborted_step()
                    return
                if not requery_resp.tools_call_name:
                    llm_resp = requery_resp
                    logger.warning(
                        "skills_like tool re-query returned no tool calls; fallback to assistant response."
                    )
                    if llm_resp.reasoning_content:
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(
                                chain=MessageChain(type="reasoning").message(
                                    llm_resp.reasoning_content,
                                ),
                            ),
                        )
                    if llm_resp.result_chain:
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(chain=llm_resp.result_chain),
                        )
                    elif llm_resp.completion_text:
                        yield AgentResponse(
                            type="llm_result",
                            data=AgentResponseData(
                                chain=MessageChain().message(llm_resp.completion_text),
                            ),
                        )

                    await self._complete_with_assistant_response(llm_resp)
                    # Re-query uses text_chat(), so its reply has no stream chunks.
                    # Supply them after hooks without changing llm_result ordering.
                    if self.streaming:
                        if llm_resp.reasoning_content:
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(
                                    chain=MessageChain(type="reasoning").message(
                                        llm_resp.reasoning_content,
                                    ),
                                ),
                            )
                        chain = llm_resp.result_chain
                        if not chain and llm_resp.completion_text:
                            chain = MessageChain().message(llm_resp.completion_text)
                        if chain:
                            yield AgentResponse(
                                type="streaming_delta",
                                data=AgentResponseData(chain=chain),
                            )
                    file_changes_resp = await self._build_file_changes_response()
                    if file_changes_resp:
                        yield file_changes_resp
                    return
                else:
                    llm_resp = requery_resp

            tool_call_result_blocks = []
            cached_images = []  # Collect cached images for LLM visibility
            try:
                async for result in self._handle_function_tools(self.req, llm_resp):
                    if result.kind == "tool_call_result_blocks":
                        if result.tool_call_result_blocks is not None:
                            tool_call_result_blocks = result.tool_call_result_blocks
                    elif result.kind == "cached_image":
                        if result.cached_image is not None:
                            # Collect cached image info
                            cached_images.append(result.cached_image)
                    elif result.kind == "message_chain":
                        chain = result.message_chain
                        if chain is None or chain.type is None:
                            # should not happen
                            continue
                        if chain.type == "tool_direct_result":
                            ar_type = "tool_call_result"
                        else:
                            ar_type = chain.type
                        yield AgentResponse(
                            type=ar_type,
                            data=AgentResponseData(chain=chain),
                        )
            except _ToolExecutionInterrupted:
                yield await self._finalize_aborted_step()
                return

            # Keep budget state outside messages so compression cannot reset it.
            if tool_call_result_blocks and self._step_budget_max is not None:
                notices = []
                max_steps = self._step_budget_max
                used_steps = self._step_budget_used
                remaining = max(0, max_steps - used_steps)
                if max_steps >= 16:
                    for percent, guidance in (
                        (80, "Focus on the core goal; avoid new exploration."),
                        (
                            90,
                            "Wrap up; prioritize essential fixes and verification.",
                        ),
                        (
                            95,
                            "Finish verification and reply; report unfinished or unverified work.",
                        ),
                    ):
                        if (
                            used_steps * 100 >= max_steps * percent
                            and percent not in self._step_budget_notified
                        ):
                            self._step_budget_notified.add(percent)
                            notices.append(
                                f"[SYSTEM NOTICE: Agent step budget {percent}%] "
                                f"Steps used: {used_steps}/{max_steps}. Remaining steps: {remaining}. "
                                f"{guidance}"
                            )
                if used_steps >= max_steps and 100 not in self._step_budget_notified:
                    self._step_budget_notified.add(100)
                    notices.append(self.MAX_STEPS_REACHED_PROMPT)
                if notices:
                    # Annotate only this round's final result, preserving tool-call IDs.
                    notice = "\n\n" + "\n".join(notices)
                    last_result = tool_call_result_blocks[-1]
                    if isinstance(last_result.content, str):
                        last_result.content += notice
                    else:
                        last_result.content = [
                            *(last_result.content or []),
                            TextPart(text=notice),
                        ]

            # 将结果添加到上下文中
            parts = []
            if llm_resp.reasoning_content is not None or llm_resp.reasoning_signature:
                parts.append(await self._build_think_part(llm_resp))
            if llm_resp.completion_text:
                parts.append(TextPart(text=llm_resp.completion_text))
            if len(parts) == 0:
                parts = None
            assistant_segment = AssistantMessageSegment(
                tool_calls=llm_resp.to_openai_tool_calls_model(),
                content=parts,
            )
            assistant_segment.created_at = time.time()
            tool_calls_result = ToolCallsResult(
                tool_calls_info=assistant_segment,
                tool_calls_result=tool_call_result_blocks,
            )
            # record the assistant message with tool calls
            self.run_context.messages.extend(
                tool_calls_result.to_openai_messages_model()
            )

            # If there are cached images and the model supports image input,
            # append a user message with images so LLM can see them
            if cached_images:
                modalities = self.provider.provider_config.get("modalities", [])
                supports_image = (
                    not modalities or "image" in modalities
                )  # Empty list is treated as unconfigured for backward compatibility
                if supports_image:
                    # Build user message with images for LLM to review
                    image_parts = []
                    for cached_img in cached_images:
                        img_data = tool_image_cache.get_image_base64_by_path(
                            cached_img.file_path, cached_img.mime_type
                        )
                        if img_data:
                            base64_data, mime_type = img_data
                            image_parts.append(
                                TextPart(
                                    text=f"[Image from tool '{cached_img.tool_name}', path='{cached_img.file_path}']"
                                )
                            )
                            image_parts.append(
                                ImageURLPart(
                                    image_url=ImageURLPart.ImageURL(
                                        url=f"data:{mime_type};base64,{base64_data}",
                                        id=cached_img.file_path,
                                    )
                                )
                            )
                    if image_parts:
                        self.run_context.messages.append(
                            Message(role="user", content=image_parts)
                        )
                        logger.debug(
                            f"Appended {len(cached_images)} cached image(s) to context for LLM review"
                        )

            try:
                tickets, follow_up_messages = await self._prepare_image_follow_ups()
            except BaseException:
                self._resolve_unconsumed_follow_ups()
                raise
            if self._is_stop_requested():
                tickets, follow_up_messages = [], []
            context_length = len(self.run_context.messages)
            last_result = (
                tool_call_result_blocks[-1] if tool_call_result_blocks else None
            )
            original_content = last_result.content if last_result else None
            if tickets and last_result is not None:
                has_agents = any(ticket.agent_message for ticket in tickets)
                template = (
                    self.MIXED_FOLLOW_UP_NOTICE_TEMPLATE
                    if has_agents
                    else self.FOLLOW_UP_NOTICE_TEMPLATE
                )
                notice = template.format(
                    follow_up_lines="\n".join(
                        f"{index}. "
                        + (
                            f"{'Agent' if ticket.agent_message else 'Human'} "
                            if has_agents
                            else ""
                        )
                        + f"Follow-up #{ticket.seq + 1}: see the following "
                        "message for its text and images."
                        for index, ticket in enumerate(tickets, 1)
                    )
                )
                last_result.content = (
                    original_content + notice
                    if isinstance(original_content, str)
                    else [*(original_content or []), TextPart(text=notice)]
                )
                self.run_context.messages.extend(follow_up_messages)
            else:
                tickets = []
            self.req.append_tool_calls_result(tool_calls_result)
            checkpoint_before_follow_up = (
                copy.deepcopy(self._call_checkpoint)
                if tickets and self._checkpoint_enabled
                else None
            )
            try:
                if self._checkpoint_enabled and self._call_checkpoint:
                    position = self._call_checkpoint["context_position"] + 1
                    for call in self._call_checkpoint["tool_calls"]:
                        call["status"] = "applied"
                        call["context_position"] = position
                        position += sum(
                            block.tool_call_id == call["call_id"]
                            for block in tool_call_result_blocks
                        )
                    self._call_checkpoint["messages"] = dump_call_messages(
                        self.run_context.messages
                    )
                    await self._save_call_checkpoint("tools_applied")
            except BaseException:
                # A failed checkpoint must not acknowledge images that recovery
                # cannot reconstruct. The original event still owns the input.
                del self.run_context.messages[context_length:]
                if tickets and last_result is not None:
                    last_result.content = original_content
                if checkpoint_before_follow_up is not None:
                    self._call_checkpoint = checkpoint_before_follow_up
                self._resolve_unconsumed_follow_ups()
                raise
            for ticket in tickets:
                self._pending_follow_ups.remove(ticket)
                ticket.consumed = True
                if ticket.on_consume:
                    ticket.on_consume()
                ticket.resolved.set()

    async def step_until_done(
        self, max_step: int
    ) -> T.AsyncGenerator[AgentResponse, None]:
        """Process steps until the agent is done."""
        try:
            if not self._resumed_attempt:
                self._step_budget_max = max_step
                self._step_budget_used = 0
                self._step_budget_notified = set()
            step_count = max(0, self._step_budget_used - int(self._restored_call))
            while not self.done() and step_count < max_step:
                step_count += 1
                async for resp in self.step():
                    yield resp
                step_count = self._step_budget_used

            #  如果循环结束了但是 agent 还没有完成，说明是达到了 max_step
            if not self.done():
                logger.warning(
                    f"Agent reached max steps ({max_step}), forcing a final response."
                )
                # 拔掉所有工具的执行权限，但不在 payload 中移除工具 schema：
                # 工具段保持字节不变，provider 侧前缀缓存不被破坏；模型若仍
                # 尝试调用，会收到一条可感知的拒绝错误。
                if self.req and self.req.func_tool:
                    self.req.denied_tools = set(self.req.denied_tools or ()) | set(
                        self.req.func_tool.names()
                    )
                    if self._plugin_tool_search is not None:
                        self.req.denied_tools.update(
                            self._plugin_tool_search.native_tools
                        )
                # 注入提示词
                self.run_context.messages.append(
                    Message(
                        role="user",
                        content=self.MAX_STEPS_REACHED_PROMPT,
                    )
                )
                # 再执行最后一步
                async for resp in self.step():
                    yield resp
                # 若模型在收尾轮仍尝试调用已禁用的工具（每轮都会收到拒绝错误），
                # 给它有限的额外轮次基于拒绝反馈完成总结。
                recovery = 0
                while (
                    not self.done() and recovery < self.MAX_STEP_DENIAL_RECOVERY_ROUNDS
                ):
                    recovery += 1
                    async for resp in self.step():
                        yield resp
        finally:
            await self.close_ptc()

    @staticmethod
    def _cache_tool_image(
        content_item: T.Any, tool_call_id: str, tool_name: str, index: int
    ) -> CachedImage | None:
        """Materialize image bytes identically for live and saved tool results.

        Args:
            content_item: Original MCP image or embedded image resource.
            tool_call_id: Call identity used by the existing image cache.
            tool_name: Actual tool that produced this image.
            index: Content position within the original result.

        Returns:
            A cached image, or None for non-image content.
        """
        if isinstance(content_item, ImageContent):
            data, mime_type = content_item.data, content_item.mimeType
        elif (
            isinstance(content_item, EmbeddedResource)
            and isinstance(content_item.resource, BlobResourceContents)
            and content_item.resource.mimeType
            and content_item.resource.mimeType.startswith("image/")
        ):
            data, mime_type = content_item.resource.blob, content_item.resource.mimeType
        else:
            return None
        return tool_image_cache.save_image(
            base64_data=data,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            index=index,
            mime_type=mime_type or "image/png",
        )

    async def _reconcile_tool_call(self, call: dict, tool: FunctionTool | None) -> bool:
        """Resolve uncertainty only through the adapter's original guarantees.

        Args:
            call: Original per-tool checkpoint, including partial output evidence.
            tool: Currently authorized adapter rebuilt by the normal pipeline.

        Returns:
            Whether the call has a proven result or can safely execute again.

        Raises:
            ProcessPersistenceError: A reconciliation fact cannot be saved.
        """
        metadata = call.setdefault("recovery", {})
        declaration = metadata.get("declaration")
        if (
            tool is None
            or tool.recovery is None
            or declaration != tool.recovery.declaration
        ):
            return False
        contract = tool.recovery
        if contract.query is not None:
            execution = current_team_execution.get()
            if execution and execution.admit_work:
                await execution.admit_work()
            receipt = await self._begin_metered_call(
                "query", call["record_id"], name=call["name"]
            )
            try:
                if self._is_stop_requested():
                    raise _ToolExecutionInterrupted(
                        "Tool status query was interrupted."
                    )
                queried = await self._await_or_stop(
                    asyncio.wait_for(
                        contract.query(
                            self.run_context,
                            call["record_id"],
                            copy.deepcopy(call["args"]),
                        ),
                        timeout=self.run_context.tool_call_timeout,
                    )
                )
                if self._is_stop_requested():
                    raise _ToolExecutionInterrupted(
                        "Tool status query was interrupted."
                    )
                result = ToolRecoveryResult.model_validate(queried)
            except _ToolExecutionInterrupted:
                raise
            except Exception as exc:
                result = ToolRecoveryResult(
                    status="unknown",
                    evidence=f"Status query failed: {type(exc).__name__}: {exc}",
                )
            finally:
                await self._report_metered_call(receipt)
            metadata.setdefault("queries", []).append(
                result.model_dump(
                    mode="json",
                    exclude={"results"}
                    if result.status in {"succeeded", "failed"}
                    else None,
                )
            )
            if result.status in {"succeeded", "failed"}:
                complete = [raw.model_dump(mode="json") for raw in result.results]
                known = [
                    CallToolResult.model_validate(raw).model_dump(mode="json")
                    for raw in call["raw_results"]
                ]
                if complete[: len(known)] != known:
                    metadata["queries"][-1].update(
                        {
                            "accepted": False,
                            "reason": "The complete query result conflicts with saved partial output.",
                            "results": complete,
                        }
                    )
                    await self._save_call_checkpoint("tool_progress")
                    return False
                # The query returns the complete original sequence. Saved partial
                # output stays intact and contributes to context exactly once.
                for data in complete[len(known) :]:
                    index = len(call["raw_results"])
                    call["raw_results"].append(data)
                    call["process_records"].append(
                        {
                            "id": call["record_id"] + f":raw:{index}",
                            "data": {
                                "id": call["call_id"],
                                "tool_record_id": call["record_id"],
                                "index": index,
                                "name": call["name"],
                                "raw_result": data,
                            },
                        }
                    )
                call["protocol_results"] = []
                call["status"] = "result_saved"
                await self._save_call_checkpoint("tool_result")
                return True
            # An ambiguous query cannot justify replay, even if another declared
            # capability exists. The operator can request a subsequent query.
            await self._save_call_checkpoint("tool_progress")
            if result.status != "not_executed":
                return False
        elif not (contract.idempotency_key_arg or contract.safe_retry):
            return False
        if metadata.get("debug_write_approval"):
            return False
        metadata.setdefault("retries", []).append(
            {
                "identity": call["record_id"],
                "reason": "not_executed"
                if contract.query
                else "idempotency_key"
                if contract.idempotency_key_arg
                else "safe_retry",
                "protocol_before": copy.deepcopy(call["protocol_results"]),
            }
        )
        # Retain the old protocol as evidence while rebuilding it from the
        # verified live sequence. Raw output and process identities stay intact.
        call["protocol_results"] = []
        await self._save_call_checkpoint("tool_progress")
        return True

    async def _handle_function_tools(
        self,
        req: ProviderRequest,
        llm_response: LLMResponse,
    ) -> T.AsyncGenerator[_HandleFunctionToolsResult, None]:
        """Execute or reuse individual calls before applying the complete batch.

        Args:
            req: Effective request with the current permission restrictions.
            llm_response: Original saved plan, including provider tool signatures.

        Yields:
            Existing display events and complete tool protocol results.

        Raises:
            ProcessPersistenceError: A required result could not be saved.
            CheckpointRecoveryError: An external effect has no saved result.
            ToolProtocolIntegrityError: Call identities or result contents cannot
                be associated or represented safely.
        """
        if (
            len(llm_response.tools_call_ids) != len(llm_response.tools_call_name)
            or len(llm_response.tools_call_ids) != len(llm_response.tools_call_args)
            or any(
                not isinstance(call_id, str) or not call_id.strip()
                for call_id in llm_response.tools_call_ids
            )
            or len(set(llm_response.tools_call_ids)) != len(llm_response.tools_call_ids)
        ):
            raise ToolProtocolIntegrityError(
                "Tool response has missing or duplicate call identities"
            )
        tool_call_result_blocks: list[ToolCallMessageSegment] = []
        search = self._plugin_tool_search
        native_search = (
            search is not None and self.provider.supports_native_tool_search(req.model)
        )
        logger.info(f"Agent 使用工具: {llm_response.tools_call_name}")

        async def _append_tool_call_result(
            tool_call_id: str,
            content: str | list[ContentPart],
            *,
            raw_result_saved: bool = False,
            discovered_tool_ids: list[str] | None = None,
            native_tool_definitions: list[dict] | None = None,
        ) -> None:
            """Save distinct protocol results before appending model context.

            Args:
                tool_call_id: Actual requested tool call identity.
                content: Complete protocol result before follow-up notices.
                raw_result_saved: This content represents an already saved raw result.
                discovered_tool_ids: IDs returned by the built-in extra tool search.
                native_tool_definitions: Definitions returned by native tool search.
            """
            execution = current_team_execution.get()
            is_native_search = native_search and func_tool_name == SEARCH_EXTRA_TOOLS
            if isinstance(content, str):
                if is_native_search and native_tool_definitions:
                    notice = self._merge_follow_up_notice("").strip()
                    # Keep the fallback result separate from any notices added
                    # now or after the tool batch finishes.
                    visible_content = [TextPart(text=content)]
                    if notice:
                        visible_content.append(TextPart(text=notice))
                else:
                    visible_content = self._merge_follow_up_notice(content)
            else:
                notice = self._consume_follow_up_notice()
                visible_content = [
                    *content,
                    *([TextPart(text=notice)] if notice else []),
                ]
            block = ToolCallMessageSegment(
                role="tool",
                tool_call_id=tool_call_id,
                content=visible_content,
            )
            if discovered_tool_ids:
                block.discovered_tool_ids = discovered_tool_ids
            if is_native_search:
                block.native_tool_definitions = native_tool_definitions or []
            block.created_at = time.time()
            record_id = (
                call_state["record_id"] + ":protocol"
                if call_state
                else uuid.uuid4().hex
            )
            record_data = {
                "id": tool_call_id,
                "tool_record_id": call_state["record_id"]
                if call_state
                else current_tool_invocation.get(),
                "name": func_tool_name,
                "raw_result": None,
                "result": content,
            }
            if call_state is not None:
                protocol_result = block.model_dump(mode="json")
                if discovered_tool_ids:
                    protocol_result[DISCOVERED_TOOL_IDS_KEY] = discovered_tool_ids
                if block.native_tool_definitions is not None:
                    protocol_result[NATIVE_TOOL_DEFINITIONS_KEY] = (
                        block.native_tool_definitions
                    )
                call_state["protocol_results"].append(protocol_result)
                if not raw_result_saved:
                    call_state["process_records"].append(
                        {"id": record_id, "data": record_data}
                    )
                if call_state["status"] != "started":
                    call_state["status"] = "result_saved"
                await self._save_call_checkpoint(
                    "tool_progress"
                    if call_state["status"] == "started"
                    else "tool_result"
                )
            if (
                execution
                and execution.record_process
                and not raw_result_saved
                and (call_state is None or call_state["status"] == "result_saved")
            ):
                await execution.record_process(
                    record_id,
                    "tool_result",
                    record_data,
                )
            if execution and func_tool_name in {"read_task_artifact", "astr_kb_search"}:
                event = getattr(
                    getattr(self.run_context, "context", None), "event", None
                )
                if event is not None and isinstance(content, str):
                    record_team_source(
                        event,
                        "upstream"
                        if func_tool_name == "read_task_artifact"
                        else "knowledge",
                        content,
                        tool_call_id=tool_call_id,
                    )
            tool_call_result_blocks.append(block)
            if discovered_tool_ids and self._plugin_tool_search is not None:
                self._plugin_tool_search.discovered.update(discovered_tool_ids)

        def _record_snapshot_tool_execution(
            status: str,
            started_at: float,
            *,
            result_text: str = "",
            result_ref: str | None = None,
            permission: str = "allow",
        ) -> None:
            """Attach one execution to the request that produced this call.

            Developer mode only; the recorder ignores unknown invocations, so a
            disabled mode or a skipped capture makes this a no-op.

            Args:
                status: ``ok``, ``error``, ``denied`` or ``interrupted``.
                started_at: Epoch seconds captured before execution.
                result_text: Complete result text handed to the model.
                result_ref: Existing large-result reference, if the result was
                    spilled to a readable overflow file.
                permission: ``allow`` or ``deny`` for this call.
            """
            invocation_id = self._snapshot_invocation_id
            if not invocation_id:
                return
            request_snapshots.record_tool_execution(
                invocation_id,
                call_id=func_tool_id,
                name=func_tool_name,
                status=status,
                started_at=started_at,
                duration_ms=max(0, int((time.time() - started_at) * 1000)),
                result_bytes=len(result_text.encode("utf-8")),
                result_preview=result_text,
                result_ref=result_ref,
                permission=permission,
                executor="main",
            )

        # 获取 trace span：优先使用 subagent trace_span，否则回退到 event.trace
        _agent_ctx = getattr(self.run_context, "context", None)
        _trace = getattr(_agent_ctx, "trace_span", None)
        if _trace is None and _agent_ctx is not None:
            _event = getattr(_agent_ctx, "event", None)
            _trace = getattr(_event, "trace", None)

        # 合并两个作用域的工具禁用集合：请求级（max_step 强制收尾轮、插件
        # plan 模式通过 req.denied_tools 设置）与代理级（subagent 通过
        # AstrAgentContext.extra 播种编排类工具）。被禁工具的 schema 仍然
        # 序列化进 payload（前缀缓存友好），仅在执行时拒绝。
        denied_tools: set[str] = set(req.denied_tools or ())
        _context_extra = getattr(_agent_ctx, "extra", None) or {}
        denied_tools.update(_context_extra.get("denied_tools") or ())

        # 执行函数调用
        unresolved = []
        for call_index, (func_tool_name, func_tool_args, func_tool_id) in enumerate(
            zip(
                llm_response.tools_call_name,
                llm_response.tools_call_args,
                llm_response.tools_call_ids,
            )
        ):
            if self._is_stop_requested():
                raise _ToolExecutionInterrupted(
                    "Tool recovery interrupted by the user."
                )
            call_state = (
                self._call_checkpoint["tool_calls"][call_index]
                if self._checkpoint_enabled and self._call_checkpoint
                else None
            )
            if (
                self._manual_pause is not None
                and self._manual_pause.revision != self._manual_revision
            ):
                await _append_tool_call_result(
                    func_tool_id,
                    "error: Not executed. Human browser takeover invalidated this pending "
                    "tool call. Observe the current page after explicit handback and replan; "
                    "do not replay this call.",
                )
                continue
            reused = call_state is not None and call_state["status"] == "result_saved"
            debug_write_approved = bool(
                call_state
                and call_state.get("recovery", {}).get("debug_write_approval")
            )
            native_target = (
                search.native_tools.get(func_tool_name)
                if native_search and search
                else None
            )
            retry_prefix: list[dict] | None = None
            if call_state is not None and call_state["status"] in {
                "started",
                "unknown",
            }:
                available = self.effective_raw_tool_set
                tool = available.get_tool(func_tool_name) if available else None
                if tool is None and native_target and search is not None:
                    tool, _, _ = await search.resolve(
                        {"tool_id": native_target, "arguments": func_tool_args},
                        self.run_context,
                    )
                if (
                    func_tool_name in denied_tools
                    or not await self._reconcile_tool_call(call_state, tool)
                ):
                    unresolved.append(func_tool_id)
                    if debug_write_approved:
                        break
                    continue
                reused = call_state["status"] == "result_saved"
                if not reused:
                    retry_prefix = [
                        CallToolResult.model_validate(raw).model_dump(mode="json")
                        for raw in call_state["raw_results"]
                    ]
            if reused and call_state and call_state["protocol_results"]:
                execution = current_team_execution.get()
                if execution and execution.record_process:
                    for record in call_state.get("process_records", []):
                        await execution.record_process(
                            record["id"], "tool_result", record["data"]
                        )
                    status = (
                        "error"
                        if (
                            any(raw.get("isError") for raw in call_state["raw_results"])
                            or any(
                                str(item.get("content", "")).startswith("error:")
                                for item in call_state["protocol_results"]
                            )
                        )
                        else "completed"
                    )
                    await execution.record_process(
                        call_state["record_id"] + ":status:" + status,
                        "tool_status",
                        {
                            "tool_record_id": call_state["record_id"],
                            "id": func_tool_id,
                            "name": func_tool_name,
                            "args": call_state["args"],
                            "status": status,
                        },
                    )
                # Restore image evidence from durable bytes even after temporary
                # caches were cleared while the worker was stopped.
                for index, item in enumerate(
                    item
                    for raw in call_state["raw_results"]
                    for item in CallToolResult.model_validate(raw).content
                ):
                    cached_image = self._cache_tool_image(
                        item, func_tool_id, func_tool_name, index
                    )
                    if cached_image:
                        yield _HandleFunctionToolsResult.from_cached_image(cached_image)
                restored_blocks = [
                    ToolCallMessageSegment.model_validate(block)
                    for block in call_state["protocol_results"]
                ]
                if any(block.tool_call_id != func_tool_id for block in restored_blocks):
                    raise ToolProtocolIntegrityError(
                        "Saved protocol results do not match their execution identity"
                    )
                if self._plugin_tool_search is not None:
                    for block in restored_blocks:
                        self._plugin_tool_search.discovered.update(
                            block.discovered_tool_ids
                        )
                tool_call_result_blocks.extend(restored_blocks)
                continue
            tool_result_blocks_start = len(tool_call_result_blocks)
            tool_call_streak = (
                self._same_tool_streak
                if reused or retry_prefix is not None
                else self._track_tool_call_streak(
                    func_tool_name,
                    func_tool_args,
                )
            )
            yield _HandleFunctionToolsResult.from_message_chain(
                MessageChain(
                    type="tool_call",
                    chain=[
                        Json(
                            data={
                                "id": func_tool_id,
                                "name": func_tool_name,
                                "args": func_tool_args,
                                "ts": time.time(),
                                **(
                                    {"ptc": {"status": "running", "subcalls": []}}
                                    if func_tool_name == "run_code"
                                    and req.func_tool
                                    and isinstance(
                                        req.func_tool.get_tool(func_tool_name),
                                        RunCodeTool,
                                    )
                                    else {}
                                ),
                            }
                        )
                    ],
                )
            )
            # 记录工具调用追踪
            if _trace:
                _trace.record("agent_tool_call", tool_name=func_tool_name)
            # 工具对 LLM 可见但执行被禁：返回一条可感知的错误结果，让模型
            # 知道它已无法再使用该工具。放在 func_tool 判空之前，即使工具
            # 段不存在，幻觉出的调用也能拿到协议完整的错误结果。
            if func_tool_name in denied_tools:
                denied_started_at = time.time()
                logger.info(f"[Permission] 工具 {func_tool_name} 已被禁用，拒绝调用。")
                denied_text = (
                    f"error: Permission denied. Tool `{func_tool_name}` is no "
                    "longer available to you in the current state. Do not retry "
                    "it; continue your task with the information you already "
                    "have."
                )
                _record_snapshot_tool_execution(
                    "denied",
                    denied_started_at,
                    result_text=denied_text,
                    permission="deny",
                )
                await _append_tool_call_result(
                    func_tool_id,
                    denied_text,
                )
                execution = current_team_execution.get()
                if call_state and execution and execution.record_process:
                    await execution.record_process(
                        call_state["record_id"] + ":status:error",
                        "tool_status",
                        {
                            "tool_record_id": call_state["record_id"],
                            "id": func_tool_id,
                            "name": func_tool_name,
                            "args": call_state["args"],
                            "status": "error",
                        },
                    )
                continue
            tool_failed = False
            invocation_token = None
            recovery_retry_token = None
            usage_receipt = None
            # Timing belongs to the call, not the outer batch or the event
            # consumer: it starts right before execution and ends in whichever
            # outcome branch is taken.
            started_at = time.time()
            # A tool may stream several result chunks; the snapshot describes
            # the complete output, so accumulate them instead of keeping only
            # the last chunk.
            snapshot_result_chunks: list[str] = []
            snapshot_result_ref: str | None = None
            read_images: list[ImageContent] = []
            try:
                if not req.func_tool:
                    return

                # Resolve tool from regular tool sets
                if (
                    self.tool_schema_mode == "skills_like"
                    and self._skill_like_raw_tool_set
                ):
                    # in 'skills_like' mode, raw.func_tool is light schema, does not have handler
                    # so we need to get the tool from the raw tool set
                    func_tool = self._skill_like_raw_tool_set.get_tool(func_tool_name)
                else:
                    func_tool = req.func_tool.get_tool(func_tool_name)
                if (
                    self.tool_schema_mode == "skills_like"
                    and self._skill_like_raw_tool_set
                ):
                    # in 'skills_like' mode, raw.func_tool is light schema, does not have handler
                    # so we need to get the tool from the raw tool set
                    func_tool = self._skill_like_raw_tool_set.get_tool(func_tool_name)
                    available_tools = self._skill_like_raw_tool_set.names()
                else:
                    func_tool = req.func_tool.get_tool(func_tool_name)
                    available_tools = req.func_tool.names()

                #  Some API may return None for tools with no parameters
                if func_tool_args is None and not native_target:
                    func_tool_args = {}
                logger.info(f"使用工具：{func_tool_name}，参数：{func_tool_args}")

                if not func_tool and not native_target:
                    logger.warning(f"未找到指定的工具: {func_tool_name}，将跳过。")
                    await _append_tool_call_result(
                        func_tool_id,
                        f"error: Tool {func_tool_name} not found. Available tools are: {', '.join(available_tools)}",
                    )
                    execution = current_team_execution.get()
                    if call_state and execution and execution.record_process:
                        await execution.record_process(
                            call_state["record_id"] + ":status:error",
                            "tool_status",
                            {
                                "tool_record_id": call_state["record_id"],
                                "id": func_tool_id,
                                "name": func_tool_name,
                                "args": call_state["args"],
                                "status": "error",
                            },
                        )
                    continue

                discovered_tool_id = None
                if search is not None and (
                    func_tool_name == CALL_EXTRA_TOOL
                    or (native_target and func_tool is None)
                ):
                    discovery_call = (
                        {"tool_id": native_target, "arguments": func_tool_args}
                        if native_target and func_tool is None
                        else func_tool_args
                    )
                    target, arguments, error = await search.resolve(
                        discovery_call, self.run_context
                    )
                    if error is not None:
                        _record_snapshot_tool_execution(
                            "denied", started_at, result_text=error, permission="deny"
                        )
                        await _append_tool_call_result(func_tool_id, error)
                        continue
                    assert target is not None and arguments is not None
                    func_tool = target
                    valid_params = arguments
                    discovered_tool_id = discovery_call["tool_id"]
                elif func_tool is not None and func_tool.handler:
                    valid_params = {}
                    logger.debug(
                        f"工具 {func_tool_name} 期望的参数: {func_tool.parameters}",
                    )
                    if func_tool.parameters and func_tool.parameters.get("properties"):
                        expected_params = set(func_tool.parameters["properties"].keys())

                        valid_params = {
                            k: v
                            for k, v in func_tool_args.items()
                            if k in expected_params
                        }

                    # 记录被忽略的参数
                    ignored_params = set(func_tool_args.keys()) - set(
                        valid_params.keys(),
                    )
                    if ignored_params:
                        logger.warning(
                            f"工具 {func_tool_name} 忽略非期望参数: {ignored_params}",
                        )
                else:
                    # 如果没有 handler（如 MCP 工具），使用所有参数
                    valid_params = func_tool_args

                assert func_tool is not None
                execution = current_team_execution.get()
                if execution and execution.admit_work:
                    await execution.admit_work()
                if not reused and execution and execution.preview_tool_write:
                    if denial := await func_tool.check_permission(self.run_context):
                        if debug_write_approved:
                            error = CheckpointRecoveryError(denial)
                            execution.recovery_error = error
                            raise error
                        await _append_tool_call_result(func_tool_id, denial)
                        continue
                    record_id = call_state["record_id"] if call_state else func_tool_id
                    await execution.preview_tool_write(
                        func_tool, valid_params, record_id
                    )
                if not reused:
                    usage_receipt = await self._begin_metered_call(
                        "tool",
                        call_state["record_id"] if call_state else uuid.uuid4().hex,
                        name=func_tool_name,
                    )
                if call_state is not None and not reused:
                    assert self._call_checkpoint is not None
                    if func_tool_id not in self._call_checkpoint["started_tools"]:
                        self._call_checkpoint["started_tools"].append(func_tool_id)
                    metadata = call_state.setdefault("recovery", {})
                    metadata["declaration"] = (
                        func_tool.recovery.declaration if func_tool.recovery else None
                    )
                    metadata["identity"] = call_state["record_id"]
                    if func_tool.recovery and func_tool.recovery.idempotency_key_arg:
                        valid_params = {
                            **valid_params,
                            func_tool.recovery.idempotency_key_arg: call_state[
                                "record_id"
                            ],
                        }
                        metadata["idempotency_key"] = call_state["record_id"]
                    call_state["status"] = "started"
                    await self._save_call_checkpoint("tools_started")
                    if execution and execution.record_process:
                        await execution.record_process(
                            call_state["record_id"] + ":start",
                            "tool_start",
                            {
                                "tool_record_id": call_state["record_id"],
                                "id": func_tool_id,
                                "name": func_tool_name,
                                "args": func_tool_args,
                            },
                        )

                invocation_token = current_tool_invocation.set(
                    call_state["record_id"] if call_state else uuid.uuid4().hex
                )
                recovery_retry_token = current_tool_recovery_retry.set(
                    retry_prefix is not None
                )

                try:
                    if not reused:
                        await self.agent_hooks.on_tool_start(
                            self.run_context,
                            func_tool,
                            copy.deepcopy(valid_params)
                            if debug_write_approved
                            else valid_params,
                        )
                except Exception as e:
                    logger.error(f"Error in on_tool_start hook: {e}", exc_info=True)

                if (
                    debug_write_approved
                    and not reused
                    and execution
                    and execution.admit_work
                ):
                    await execution.admit_work()
                saved_results = (
                    call_state["raw_results"] if reused and call_state else None
                )
                if (
                    not reused
                    and discovered_tool_id is not None
                    and search is not None
                    and not await search.is_available(
                        discovered_tool_id, self.run_context
                    )
                ):
                    # Admission and hooks can wait while the live policy changes.
                    denial = "error: Permission denied. The extra tool is no longer available."
                    if retry_prefix is not None:
                        raise PermissionError(denial)
                    saved_results = [
                        CallToolResult(
                            content=[TextContent(type="text", text=denial)],
                            isError=True,
                        ).model_dump(mode="json")
                    ]
                if isinstance(func_tool, RunCodeTool):
                    # Keep worker handles outside copyable request/tool definitions.
                    func_tool = copy.copy(func_tool)
                    func_tool.runtime = self._ptc_runtime
                    func_tool.call_id = func_tool_id
                    func_tool.request = req
                executor = (
                    None
                    if saved_results is not None
                    else self.tool_executor.execute(
                        tool=func_tool,
                        run_context=self.run_context,
                        **valid_params,  # 只传递有效的参数
                    )
                )

                _final_resp: CallToolResult | None = None
                replay_index = 0
                content_offset = 0
                async for resp in self._iter_tool_executor_results(
                    T.cast(T.AsyncGenerator[T.Any, None] | None, executor),
                    saved_results=saved_results,
                ):  # type: ignore
                    known_result = retry_prefix is not None and replay_index < len(
                        retry_prefix
                    )
                    if (
                        retry_prefix is not None
                        and known_result
                        and (
                            not isinstance(resp, CallToolResult)
                            or resp.model_dump(mode="json")
                            != retry_prefix[replay_index]
                        )
                    ):
                        assert call_state is not None
                        call_state["recovery"]["retries"][-1]["conflict"] = {
                            "index": replay_index,
                            "reason": "Live retry output conflicts with saved partial output.",
                            "result": resp.model_dump(mode="json")
                            if isinstance(resp, CallToolResult)
                            else repr(resp),
                        }
                        tool_failed = True
                        break
                    if isinstance(resp, CallToolResult):
                        try:
                            metadata = resp.model_dump(
                                mode="json",
                                by_alias=True,
                                # Host metadata stays in the original raw record.
                                include={"structuredContent"},
                                exclude_none=True,
                            )
                        except (TypeError, ValueError) as exc:
                            raise ToolProtocolIntegrityError(
                                "Tool result metadata cannot be represented safely"
                            ) from exc
                        raw_index = (
                            len(call_state["raw_results"])
                            if call_state and not reused and not known_result
                            else replay_index
                        )
                        replay_index += 1
                        if call_state is not None and not reused and not known_result:
                            raw_result = resp.model_dump(
                                mode="json",
                                by_alias=func_tool is self._plugin_tool_search,
                            )
                            call_state["raw_results"].append(raw_result)
                            call_state["process_records"].append(
                                {
                                    "id": call_state["record_id"] + f":raw:{raw_index}",
                                    "data": {
                                        "id": func_tool_id,
                                        "tool_record_id": call_state["record_id"],
                                        "index": raw_index,
                                        "name": func_tool_name,
                                        "raw_result": raw_result,
                                    },
                                }
                            )
                            # A generator may yield more effects and results.
                            # Only exhaustion below proves that this call finished.
                            await self._save_call_checkpoint("tool_progress")
                            execution = current_team_execution.get()
                            if execution and execution.record_process:
                                await execution.record_process(
                                    call_state["record_id"] + f":progress:{raw_index}",
                                    "tool_progress",
                                    {
                                        "tool_record_id": call_state["record_id"],
                                        "id": func_tool_id,
                                        "name": func_tool_name,
                                        "index": raw_index,
                                        "raw_result": raw_result,
                                    },
                                )
                        execution = current_team_execution.get()
                        if (
                            execution
                            and execution.record_process
                            and call_state is None
                        ):
                            # Keep the original result before overflow materialization
                            # or display filtering can shorten its content.
                            await execution.record_process(
                                call_state["record_id"] + f":raw:{raw_index}"
                                if call_state
                                else uuid.uuid4().hex,
                                "tool_result",
                                {
                                    "id": func_tool_id,
                                    "tool_record_id": current_tool_invocation.get(),
                                    "index": raw_index,
                                    "name": func_tool_name,
                                    "raw_result": resp.model_dump(mode="json"),
                                },
                            )
                        res = resp
                        _final_resp = resp
                        if not res.content and not (res.isError or metadata):
                            await _append_tool_call_result(
                                func_tool_id,
                                "The tool returned no content.",
                                raw_result_saved=True,
                            )
                            continue

                        result_parts: list[str | AudioURLPart] = []
                        for index, content_item in enumerate(
                            res.content, start=content_offset
                        ):
                            if isinstance(content_item, TextContent):
                                result_parts.append(content_item.text)
                            elif isinstance(content_item, AudioContent):
                                result_parts.append(
                                    AudioURLPart(
                                        audio_url=AudioURLPart.AudioURL(
                                            url=f"data:{content_item.mimeType};base64,{content_item.data}"
                                        )
                                    )
                                )
                            elif isinstance(content_item, ImageContent):
                                # Cache the image instead of sending directly
                                cached_img = self._cache_tool_image(
                                    content_item, func_tool_id, func_tool_name, index
                                )
                                assert cached_img is not None
                                if (
                                    func_tool_name == "astrbot_file_read_tool"
                                    and not res.isError
                                ):
                                    read_images.append(content_item)
                                result_parts.append(
                                    self.TOOL_IMAGE_NOTICE_TEMPLATE.format(
                                        file_path=cached_img.file_path
                                    )
                                )
                                # Yield image info for LLM visibility (will be handled in step())
                                yield _HandleFunctionToolsResult.from_cached_image(
                                    cached_img
                                )
                            elif isinstance(content_item, EmbeddedResource):
                                resource = content_item.resource
                                if isinstance(resource, TextResourceContents):
                                    result_parts.append(resource.text)
                                elif (
                                    isinstance(resource, BlobResourceContents)
                                    and resource.mimeType
                                    and resource.mimeType.startswith("image/")
                                ):
                                    # Cache the image instead of sending directly
                                    cached_img = self._cache_tool_image(
                                        content_item,
                                        func_tool_id,
                                        func_tool_name,
                                        index,
                                    )
                                    assert cached_img is not None
                                    result_parts.append(
                                        self.TOOL_IMAGE_NOTICE_TEMPLATE.format(
                                            file_path=cached_img.file_path
                                        )
                                    )
                                    # Yield image info for LLM visibility
                                    yield _HandleFunctionToolsResult.from_cached_image(
                                        cached_img
                                    )
                                else:
                                    result_parts.append(
                                        "The tool has returned a data type that is not supported."
                                    )
                        content_offset += len(res.content)
                        if res.isError:
                            result_parts.append("[Tool result status: error]")
                        if metadata:
                            result_parts.append(
                                "Tool result metadata: "
                                + json.dumps(metadata, ensure_ascii=False)
                            )
                        if result_parts and any(
                            isinstance(part, AudioURLPart) for part in result_parts
                        ):
                            snapshot_result_chunks.append(
                                "\n\n".join(
                                    part
                                    for part in result_parts
                                    if isinstance(part, str)
                                )
                            )
                            await _append_tool_call_result(
                                func_tool_id,
                                [
                                    TextPart(text=part)
                                    if isinstance(part, str)
                                    else part
                                    for part in result_parts
                                ]
                                + [
                                    TextPart(
                                        text=self._build_repeated_tool_call_guidance(
                                            func_tool_name, tool_call_streak
                                        )
                                    )
                                ],
                                raw_result_saved=True,
                            )
                        elif result_parts:
                            inline_result = "\n\n".join(T.cast(list[str], result_parts))
                            # A tool can return arbitrary text and metadata.
                            # Only the built-in search may record a discovery.
                            discovered_tool_ids = (
                                (res.meta or {}).get(DISCOVERED_TOOL_IDS_KEY)
                                if func_tool is self._plugin_tool_search
                                and not res.isError
                                else None
                            )
                            native_definitions = (
                                (res.meta or {}).get(NATIVE_TOOL_DEFINITIONS_KEY)
                                if native_search and discovered_tool_ids
                                else None
                            )
                            # The preview describes the complete tool output,
                            # before any overflow materialization shortens it.
                            snapshot_result_chunks.append(inline_result)
                            # Discovery results carry complete JSON definitions.
                            if func_tool is not self._plugin_tool_search:
                                # Only ordinary output may spill to a file. Preserve
                                # the trusted directory notices on replay as well.
                                notice_length = (
                                    (res.meta or {}).get("ptc_notice_length", 0)
                                    if isinstance(func_tool, RunCodeTool)
                                    else 0
                                )
                                inline_result = inline_result[:notice_length] + (
                                    await self._materialize_large_tool_result(
                                        tool_call_id=func_tool_id,
                                        content=inline_result[notice_length:],
                                    )
                                )
                                # A later inline chunk must not clear the last overflow reference.
                                snapshot_result_ref = (
                                    self._tool_result_overflow_refs.pop(
                                        func_tool_id, None
                                    )
                                    or snapshot_result_ref
                                )
                                inline_result += (
                                    self._build_repeated_tool_call_guidance(
                                        func_tool_name, tool_call_streak
                                    )
                                )
                            await _append_tool_call_result(
                                func_tool_id,
                                inline_result,
                                raw_result_saved=True,
                                discovered_tool_ids=discovered_tool_ids,
                                native_tool_definitions=native_definitions,
                            )

                    elif resp is None:
                        # Tool 直接请求发送消息给用户
                        # 这里我们将直接结束 Agent Loop
                        # 发送消息逻辑在 ToolExecutor 中处理了
                        logger.warning(
                            f"{func_tool_name} 没有返回值，或者已将结果直接发送给用户。"
                        )
                        self._transition_state(AgentState.DONE)
                        self.stats.end_time = time.time()
                        await _append_tool_call_result(
                            func_tool_id,
                            "The tool has no return value, or has sent the result directly to the user."
                            + self._build_repeated_tool_call_guidance(
                                func_tool_name, tool_call_streak
                            ),
                        )
                    else:
                        # 不应该出现其他类型
                        logger.warning(
                            f"Tool 返回了不支持的类型: {type(resp)}。",
                        )
                        await _append_tool_call_result(
                            func_tool_id,
                            "*The tool has returned an unsupported type. Please tell the user to check the definition and implementation of this tool.*"
                            + self._build_repeated_tool_call_guidance(
                                func_tool_name, tool_call_streak
                            ),
                        )

                if (
                    retry_prefix is not None
                    and replay_index < len(retry_prefix)
                    and not tool_failed
                ):
                    assert call_state is not None
                    call_state["recovery"]["retries"][-1]["conflict"] = {
                        "index": replay_index,
                        "reason": "Live retry ended before reproducing saved partial output.",
                    }
                    tool_failed = True
                if (
                    call_state is not None
                    and not call_state["protocol_results"]
                    and not tool_failed
                ):
                    await _append_tool_call_result(
                        func_tool_id,
                        "The tool returned no content.",
                        raw_result_saved=True,
                    )
                try:
                    if not reused:
                        await self.agent_hooks.on_tool_end(
                            self.run_context,
                            func_tool,
                            func_tool_args,
                            _final_resp,
                        )
                except Exception as e:
                    logger.error(f"Error in on_tool_end hook: {e}", exc_info=True)
                if not reused:
                    # A result flagged as an error is a failed execution even
                    # though the protocol loop completed.
                    result_is_error = isinstance(_final_resp, CallToolResult) and bool(
                        _final_resp.isError
                    )
                    _record_snapshot_tool_execution(
                        "error" if tool_failed or result_is_error else "ok",
                        started_at,
                        result_text="\n\n".join(snapshot_result_chunks),
                        result_ref=snapshot_result_ref,
                    )
            except _AgentManualPause:
                _record_snapshot_tool_execution("interrupted", started_at)
                await _append_tool_call_result(
                    func_tool_id,
                    "error: Interrupted by human browser takeover. The action may have "
                    "partially completed. Inspect the fresh page after explicit handback; "
                    "do not replay it or assume success.",
                )
            except Exception as e:
                if isinstance(
                    e,
                    (
                        _ToolExecutionInterrupted,
                        HumanInputRequired,
                        ProcessPersistenceError,
                        ToolProtocolIntegrityError,
                    ),
                ):
                    _record_snapshot_tool_execution(
                        "interrupted"
                        if isinstance(
                            e, (_ToolExecutionInterrupted, HumanInputRequired)
                        )
                        else "error",
                        started_at,
                    )
                    raise
                logger.warning(traceback.format_exc())
                _record_snapshot_tool_execution(
                    "error",
                    started_at,
                    result_text=f"error: {e!s}",
                )
                tool_failed = (
                    call_state is not None and call_state["status"] == "started"
                )
                if retry_prefix is not None and call_state is not None:
                    call_state["recovery"]["retries"][-1]["error"] = str(e)
                else:
                    await _append_tool_call_result(
                        func_tool_id,
                        f"error: {e!s}"
                        + self._build_repeated_tool_call_guidance(
                            func_tool_name, tool_call_streak
                        ),
                    )
            finally:
                if invocation_token is not None:
                    current_tool_invocation.reset(invocation_token)
                if recovery_retry_token is not None:
                    current_tool_recovery_retry.reset(recovery_retry_token)
                await self._report_metered_call(usage_receipt)

            if call_state is not None and not reused:
                if tool_failed and retry_prefix is not None:
                    call_state["protocol_results"] = copy.deepcopy(
                        call_state["recovery"]["retries"][-1]["protocol_before"]
                    )
                call_state["status"] = "unknown" if tool_failed else "result_saved"
                await self._save_call_checkpoint(
                    "tool_progress" if tool_failed else "tool_result"
                )
                execution = current_team_execution.get()
                if execution and execution.record_process:
                    for record in call_state["process_records"]:
                        await execution.record_process(
                            record["id"], "tool_result", record["data"]
                        )
                    status = (
                        "unknown"
                        if tool_failed
                        else (
                            "error"
                            if (
                                any(
                                    raw.get("isError")
                                    for raw in call_state["raw_results"]
                                )
                                or any(
                                    str(item.get("content", "")).startswith("error:")
                                    for item in call_state["protocol_results"]
                                )
                            )
                            else "completed"
                        )
                    )
                    await execution.record_process(
                        call_state["record_id"] + ":status:" + status,
                        "tool_status",
                        {
                            "tool_record_id": call_state["record_id"],
                            "id": func_tool_id,
                            "name": func_tool_name,
                            "args": call_state["args"],
                            "status": status,
                        },
                    )
                if tool_failed:
                    unresolved.append(func_tool_id)
                    # Preserve this call's reconciliation boundary before a
                    # later tool in the batch can park at its own preview.
                    if debug_write_approved:
                        break
            elif call_state is not None and reused:
                execution = current_team_execution.get()
                if execution and execution.record_process:
                    for record in call_state.get("process_records", []):
                        await execution.record_process(
                            record["id"], "tool_result", record["data"]
                        )
                    status = (
                        "error"
                        if (
                            any(raw.get("isError") for raw in call_state["raw_results"])
                            or any(
                                str(item.get("content", "")).startswith("error:")
                                for item in call_state["protocol_results"]
                            )
                        )
                        else "completed"
                    )
                    await execution.record_process(
                        call_state["record_id"] + ":status:" + status,
                        "tool_status",
                        {
                            "tool_record_id": call_state["record_id"],
                            "id": func_tool_id,
                            "name": func_tool_name,
                            "args": call_state["args"],
                            "status": status,
                        },
                    )

            if len(tool_call_result_blocks) > tool_result_blocks_start:
                tool_result_content = str(tool_call_result_blocks[-1].content)
                image_attachment_ids = []
                if not tool_failed:
                    for image in read_images:
                        attachment_id = await save_tool_image_attachment(
                            image.data, image.mimeType
                        )
                        if attachment_id:
                            image_attachment_ids.append(attachment_id)
                yield _HandleFunctionToolsResult.from_message_chain(
                    MessageChain(
                        type="tool_call_result",
                        chain=[
                            Json(
                                data={
                                    "id": func_tool_id,
                                    "ts": time.time(),
                                    "result": tool_result_content,
                                    **(
                                        {
                                            "name": func_tool_name,
                                            "image_attachment_ids": image_attachment_ids,
                                        }
                                        if image_attachment_ids
                                        else {}
                                    ),
                                }
                            )
                        ],
                    )
                )
                logger.info(f"Tool `{func_tool_name}` Result: {tool_result_content}")
                # 记录工具结果追踪
                if _trace:
                    _trace.record(
                        "agent_tool_result",
                        tool_name=func_tool_name,
                        tool_result=tool_result_content[:500]
                        if tool_result_content
                        else None,
                    )

        if unresolved:
            execution = current_team_execution.get()
            error = CheckpointRecoveryError(
                "Tool results require confirmation: " + ", ".join(unresolved)
            )
            if execution:
                execution.recovery_error = error
            raise error

        # 处理函数调用响应
        if tool_call_result_blocks:
            # Every block here belongs to a known execution in this batch.
            # Historical duplicates without that provenance are checked by
            # ContextTruncator instead and must never be guessed to be yields.
            aggregated: dict[str, ToolCallMessageSegment] = {}
            for block in tool_call_result_blocks:
                call_id = block.tool_call_id
                if call_id is None:
                    raise ToolProtocolIntegrityError(
                        "Tool result is missing its call ID"
                    )
                if call_id not in aggregated:
                    aggregated[call_id] = block.model_copy(deep=True)
                    continue
                previous = aggregated[call_id]
                if isinstance(previous.content, str) and isinstance(block.content, str):
                    previous.content += "\n\n" + block.content
                else:
                    previous.content = [
                        *(
                            [TextPart(text=previous.content)]
                            if isinstance(previous.content, str)
                            else previous.content or []
                        ),
                        *(
                            [TextPart(text=block.content)]
                            if isinstance(block.content, str)
                            else block.content or []
                        ),
                    ]
            yield _HandleFunctionToolsResult.from_tool_call_result_blocks(
                list(aggregated.values())
            )

    def _build_tool_requery_context(
        self,
        tool_names: list[str],
        extra_instruction: str | None = None,
    ) -> list[dict[str, T.Any]]:
        """Build contexts for re-querying LLM with param-only tool schemas."""
        contexts: list[dict[str, T.Any]] = []
        for msg in self.run_context.messages:
            if hasattr(msg, "model_dump"):
                contexts.append(msg.model_dump_for_context())
            elif isinstance(msg, dict):
                contexts.append(copy.deepcopy(msg))
        instruction = self.SKILLS_LIKE_REQUERY_INSTRUCTION_TEMPLATE.format(
            tool_names=", ".join(tool_names)
        )
        if extra_instruction:
            instruction = f"{instruction}\n{extra_instruction}"
        contexts.append({"role": "user", "content": instruction})
        return contexts

    @staticmethod
    def _has_meaningful_assistant_reply(llm_resp: LLMResponse) -> bool:
        text = (llm_resp.completion_text or "").strip()
        return bool(text)

    def _build_tool_subset(self, tool_set: ToolSet, tool_names: list[str]) -> ToolSet:
        """Build a subset of tools from the given tool set based on tool names."""
        subset = ToolSet()
        for name in tool_names:
            tool = tool_set.get_tool(name)
            if tool:
                subset.add_tool(tool)
        return subset

    async def _query_tool_parameters(
        self,
        parent: LLMResponse,
        contexts: list[Message] | list[dict],
        tools: ToolSet,
        stage: str,
        previous: LLMResponse | None = None,
    ) -> LLMResponse | None:
        """Resume parameter generation without repeating the original light plan.

        Args:
            parent: Complete original plan that selected the tools.
            contexts: Effective parameter or repair request messages.
            tools: Parameter schemas selected by the original plan.
            stage: Parameter generation or its existing single repair request.
            previous: Complete unsuccessful parameter response before repair.

        Returns:
            Original saved response or a newly persisted complete parameter response.

        Raises:
            ProcessPersistenceError: Saving the request or response failed.
            ContextCapacityError: The parameter request cannot fit after compression.
            ToolProtocolIntegrityError: Its history cannot be paired unambiguously.
            AstrBotError: The provider returned an explicit parameter-stage error.
        """
        if self._is_stop_requested():
            return
        self._response_receipt_id = None
        response = None
        resumed = self._resume_requery
        if resumed is not None and resumed["stage"] != stage:
            return load_call_response(resumed["previous_response"])
        if resumed is not None:
            self._resume_requery = None
            if resumed["response"] is not None:
                response = load_call_response(resumed["response"])
                self._reused_response = True
            else:
                contexts = bind_checkpoint_messages(resumed["input_contexts"])
        if resumed is None or resumed["response"] is None:
            invocation_id = resumed["invocation_id"] if resumed else uuid.uuid4().hex
            receipt = None
            response = None
            try:
                prepared = await self._prepare_llm_request(
                    contexts=contexts,
                    tools=tools,
                    stage=stage,
                    check_output_limit=False,
                )
                if prepared is None:
                    return
                before_admission = {
                    "provider": self.provider,
                    "model": prepared.get("model") or self.provider.get_model(),
                    "messages": [
                        message.model_dump(mode="json")
                        for message in bind_checkpoint_messages(
                            dump_call_messages(prepared["contexts"])
                        )
                    ],
                    "tool_schema": prepared["func_tool"].openai_schema(),
                }
                history_before_admission = copy.deepcopy(self.run_context.messages)
                if resumed is None:
                    await self._save_call_checkpoint(
                        "request",
                        contexts=prepared["contexts"],
                        stage=stage,
                        parent_response=parent,
                        previous_response=previous,
                        invocation_id=invocation_id,
                        llm_params=prepared["llm_params"],
                    )
                # Keep the same durable intent across admission and its final
                # check, including when resuming a saved parameter request.
                receipt = await self._begin_metered_call(
                    "model",
                    invocation_id,
                    name=self.provider.provider_config.get("id"),
                    contexts=prepared["contexts"],
                    tools=prepared["func_tool"],
                )
                final_contexts = prepared["contexts"]
                if (
                    resumed is None
                    and self.run_context.messages != history_before_admission
                ):
                    # Rebuild from current history when a late injection changes
                    # it, preserving the existing stage's final instruction.
                    final_contexts = [
                        message.model_dump_for_context()
                        for message in self.run_context.messages
                    ] + [copy.deepcopy(contexts[-1])]
                prepared = await self._prepare_llm_request(
                    contexts=final_contexts,
                    tools=tools,
                    stage=stage,
                    receipt=receipt,
                    previous_request=before_admission,
                )
                if prepared is None:
                    return
                await self._save_call_checkpoint(
                    "request",
                    contexts=prepared["contexts"],
                    stage=stage,
                    parent_response=parent,
                    previous_response=previous,
                    invocation_id=invocation_id,
                    llm_params=prepared["llm_params"],
                    update_request=True,
                )
                if self._is_stop_requested():
                    return
                record_session_request(
                    self.req.session_id or "",
                    model=prepared.get("model") or self.provider.get_model(),
                    func_tool=prepared["func_tool"],
                    messages=prepared["contexts"],
                    is_subagent=bool(
                        (getattr(self.run_context.context, "extra", None) or {}).get(
                            "is_subagent"
                        )
                    ),
                )
                await self._record_model_context(
                    invocation_id,
                    receipt,
                    prepared["contexts"],
                    prepared["func_tool"],
                    prepared.get("model") or self.provider.get_model(),
                    stage,
                )
                try:
                    with (
                        self._snapshot_scope(
                            invocation_id,
                            stage="param" if stage == "parameters" else stage,
                        ),
                        model_delivery(
                            receipt, output_limit=prepared.pop("output_token_budget")
                        ),
                    ):
                        response = await self._await_or_stop(
                            self.provider.text_chat(
                                **prepared,
                                session_id=self.req.session_id,
                                abort_signal=self._abort_signal,
                                request_max_retries=self.request_max_retries,
                            )
                        )
                except Exception as exc:
                    request_snapshots.mark_error(invocation_id, exc)
                    raise
                else:
                    if response is not None:
                        request_snapshots.attach_response(invocation_id, response)
            finally:
                await self._report_metered_call(receipt, response)
            self._response_receipt_id = receipt["receipt_id"] if receipt else None
        if response:
            # Fill an observation commit gap with the original invocation identity.
            await self._record_model_response(response)
        if (
            response
            and response.usage
            and not (resumed and resumed["phase"].startswith("tool"))
        ):
            self.stats.token_usage += response.usage
            self.stats.current_context_tokens = response.usage.input
        if response and response.role == "err":
            raise AstrBotError(
                f"Tool {stage} request failed: {response.completion_text or 'Unknown provider error'}"
            )
        return response

    async def _resolve_tool_exec(
        self,
        llm_resp: LLMResponse,
    ) -> tuple[LLMResponse, ToolSet | None]:
        """Used in 'skills_like' tool schema mode to re-query LLM with param-only tool schemas."""
        tool_names = llm_resp.tools_call_name
        if not tool_names:
            return llm_resp, self.req.func_tool
        full_tool_set = self.req.func_tool
        if not isinstance(full_tool_set, ToolSet):
            return llm_resp, self.req.func_tool

        subset = self._build_tool_subset(full_tool_set, tool_names)
        if not subset.tools:
            return llm_resp, full_tool_set

        if isinstance(self._tool_schema_param_set, ToolSet):
            param_subset = self._build_tool_subset(
                self._tool_schema_param_set, tool_names
            )
            if param_subset.tools and tool_names:
                contexts = self._build_tool_requery_context(tool_names)
                parent_response = llm_resp
                requery_resp = await self._query_tool_parameters(
                    parent_response, contexts, param_subset, "parameters"
                )
                if requery_resp:
                    llm_resp = requery_resp
                    self._sanitize_malformed_tool_calls(llm_resp)

                # If the re-query still returns no tool calls, and also does not have a meaningful assistant reply,
                # we consider it as a failure of the LLM to follow the tool-use instruction,
                # and we will retry once with a stronger instruction that explicitly requires the LLM to either call the tool or give an explanation.
                if (
                    not llm_resp.tools_call_name
                    and not self._has_meaningful_assistant_reply(llm_resp)
                ):
                    logger.warning(
                        "skills_like tool re-query returned no tool calls and no explanation; retrying with stronger instruction."
                    )
                    repair_contexts = self._build_tool_requery_context(
                        tool_names,
                        extra_instruction=self.SKILLS_LIKE_REQUERY_REPAIR_INSTRUCTION,
                    )
                    repair_resp = await self._query_tool_parameters(
                        parent_response,
                        repair_contexts,
                        param_subset,
                        "repair",
                        llm_resp,
                    )
                    if repair_resp:
                        llm_resp = repair_resp
                        self._sanitize_malformed_tool_calls(llm_resp)

        return llm_resp, subset

    def done(self) -> bool:
        """检查 Agent 是否已完成工作"""
        return self._state in (AgentState.DONE, AgentState.ERROR)

    async def close_ptc(self) -> None:
        """Release the worker on completion, interruption, or runner reuse."""
        if getattr(self, "_ptc_runtime", None):
            await self._ptc_runtime.close()

    def interrupt_session_waits(self) -> None:
        """Wake only execution observers of this runner on user input or stop."""
        for signal in getattr(self, "_session_wait_signals", ()):
            signal.set()

    def request_stop(self) -> None:
        self._abort_signal.set()
        self.interrupt_session_waits()

    def _is_stop_requested(self) -> bool:
        return self._abort_signal.is_set()

    def was_aborted(self) -> bool:
        return self._aborted

    def get_final_llm_resp(self) -> LLMResponse | None:
        return self.final_llm_resp

    @property
    def effective_raw_tool_set(self) -> ToolSet | None:
        """Return the full-schema tool set, even in skills_like mode.

        In skills_like mode ``req.func_tool`` is swapped for a light schema set
        without parameter definitions or handlers. Callers that need to inherit
        this runner's executable tool set (e.g. subagent fork mode) should use
        this property instead.

        Returns:
            The raw full-schema ToolSet, or None when not set.
        """
        raw_set = getattr(self, "_skill_like_raw_tool_set", None)
        if (
            getattr(self, "tool_schema_mode", None) == "skills_like"
            and raw_set is not None
        ):
            return raw_set
        req = getattr(self, "req", None)
        return req.func_tool if req else None

    async def _finalize_aborted_step(self) -> AgentResponse:
        logger.info("Agent execution was requested to stop by user.")
        self._pending_request_usage = None
        self._context_usage_snapshot = None

        self.run_context.messages.extend(
            [
                Message(
                    role="user",
                    content=[TextPart(text=self.USER_INTERRUPTION_REQUEST)],
                ),
                Message(
                    role="assistant",
                    content=[TextPart(text=self.USER_INTERRUPTION_MESSAGE)],
                ),
            ]
        )

        interrupted_resp = LLMResponse(
            role="assistant",
            completion_text=self.USER_INTERRUPTION_MESSAGE,
        )
        self.final_llm_resp = interrupted_resp
        self._aborted = True
        self._transition_state(AgentState.DONE)
        self.stats.end_time = time.time()

        try:
            await self.agent_hooks.on_agent_done(self.run_context, interrupted_resp)
        except Exception as e:
            logger.error(f"Error in on_agent_done hook: {e}", exc_info=True)

        self._resolve_unconsumed_follow_ups()
        return AgentResponse(
            type="aborted",
            data=AgentResponseData(chain=MessageChain(type="aborted")),
        )

    async def _close_executor(self, executor: T.Any) -> None:
        close_executor = getattr(executor, "aclose", None)
        if close_executor is None:
            return
        with suppress(asyncio.CancelledError, RuntimeError, StopAsyncIteration):
            await close_executor()

    async def _iter_tool_executor_results(
        self,
        executor: T.AsyncGenerator[ToolExecutorResultT, None] | None,
        *,
        saved_results: list[dict] | None = None,
    ) -> T.AsyncGenerator[ToolExecutorResultT, None]:
        """Read live results or rebuild saved results without starting a tool.

        Args:
            executor: Live tool generator, absent when reusing saved results.
            saved_results: Complete original results from a durable call boundary.

        Yields:
            Existing executor result types for the normal materialization path.

        Raises:
            _ToolExecutionInterrupted: Stop was requested during live execution.
            _AgentManualPause: Human takeover invalidated live execution.
        """
        if saved_results is not None:
            for raw in saved_results:
                yield T.cast(ToolExecutorResultT, CallToolResult.model_validate(raw))
            return
        assert executor is not None
        executor = iterate_in_task(executor)

        async def _next_executor_result() -> ToolExecutorResultT:
            return await anext(executor)

        try:
            while True:
                if self._is_stop_requested():
                    raise _ToolExecutionInterrupted(
                        "Tool execution interrupted before reading the next tool result."
                    )

                try:
                    result = await self._await_or_stop(_next_executor_result())
                except StopAsyncIteration:
                    return
                if self._is_stop_requested():
                    raise _ToolExecutionInterrupted(
                        "Tool execution interrupted by a stop request."
                    )
                yield result
        finally:
            await executor.aclose()
