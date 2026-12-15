# Author: elecvoid243 · Created: 2026-08-30
"""Kernel-side standing-goal loop service.

Owns everything the astrbot_plugin_goal plugin used to own: goal state
storage (shared-preferences KV), the judge LLM caller, the synthetic-turn
injection, the on_llm_request guard, and the on_agent_done judge/loop
driver. The ``/goal`` command surface lives in the ``goal`` builtin star
(``astrbot/builtin_stars/goal``) and delegates here.

Rendering integration: when a run registrar is set (the dashboard wires it
to ``ChatService.register_synthetic_chat_run`` at startup), injected turns
on webchat sessions become first-class chat runs — they render through the
exact primary-run pipeline (back_queue → standard consume/persist → run
stream) instead of the orphan system-mirror channel. Non-webchat sessions
skip the registrar and keep the platform's native reply path.
"""

from __future__ import annotations

import asyncio
import copy
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from astrbot.core import logger, sp
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.goal.goal_judge import JUDGE_MAX_TOKENS, judge_goal
from astrbot.core.goal.goal_manager import GoalManager
from astrbot.core.goal.goal_state import GoalState
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.trace import TraceSpan
from astrbot.core.utils.webchat_access import DashboardPrincipal

INTERNAL_TURN_EXTRA = "internal_turn"
GOAL_ID_EXTRA = "goal_id"
GOAL_EPOCH_EXTRA = "goal_epoch"
GOAL_TURN_EXTRA = "_goal_turn_snapshot"
GOAL_VERDICT_EXTRA = "goal_verdict"

# Storage scope for kernel goal state (the legacy plugin used the
# ("plugin", "astrbot_plugin_goal") namespace; migrate_legacy_states()
# imports and cleans those keys once).
KV_SCOPE = "goal"
KV_SCOPE_ID = "kernel"

# Default tool names stripped from the LLM request during goal-loop
# continuation turns. These tools are *blocking* — they wait on user
# input — which contradicts the goal loop's design (Agent must complete
# decisions autonomously). Users can extend this list via the
# ``block_tools_during_goal`` config.
#
# "ask_user_choice" is the explicit blocker called out in the design
# review: it suspends the Agent until the user clicks an option in
# the dashboard, which would silently exhaust the turn budget.
DEFAULT_BLOCKED_TOOLS_DURING_GOAL: frozenset[str] = frozenset(
    {
        "ask_user_choice",
        "ask_user",
        "human_input",
        "request_human",
        "request_user_input",
    }
)

RegistrarFn = Callable[[str, str, str], Awaitable[None]]
"""Async callable (umo, message_id, llm_checkpoint_id) -> None; set by the
dashboard to register injected turns as first-class chat runs."""


def build_goal_turn_event(
    event: AstrMessageEvent, text: str, goal_id: str
) -> AstrMessageEvent:
    """Clone an event as an internal goal turn carrying ``text``.

    Internal turns bypass command/regex filter activation (WakingCheckStage
    short-circuits on the ``internal_turn`` extra), so goal text shaped like
    a command can never re-enter plugin command handlers. The clone gets a
    fresh message_id, trace, created_at and temp-file list — nothing
    observability- or lifecycle-related is inherited from the source event.

    Args:
        event: The source event of the just-finished turn.
        text: The user-role text for the synthetic turn.
        goal_id: Current goal instance id; the guard drops the turn when the
            session's goal has been replaced.

    Returns:
        A new event ready for ``context.get_event_queue().put_nowait()``.
    """
    new_event = copy.copy(event)
    msg_obj = copy.deepcopy(event.message_obj)
    msg_obj.message = [Plain(text)]
    msg_obj.message_str = text
    msg_obj.message_id = uuid.uuid4().hex
    msg_obj.timestamp = int(time.time())
    new_event.message_obj = msg_obj
    # Event-level message_str must be updated too: downstream stages read
    # event.message_str (NOT message_obj.message_str).
    new_event.message_str = text
    # Reset per-run runtime flags inherited from the source event, or the
    # ProcessStage agent gate (`not event._has_send_oper and ...`) silently
    # skips the LLM stage for the internal turn.
    new_event._has_send_oper = False
    new_event.call_llm = False
    new_event._force_stopped = False
    if hasattr(new_event, "_extras"):
        new_event._extras = {INTERNAL_TURN_EXTRA: "goal", GOAL_ID_EXTRA: goal_id}
    else:
        new_event.set_extra(INTERNAL_TURN_EXTRA, "goal")
        new_event.set_extra(GOAL_ID_EXTRA, goal_id)
    # API-key restrictions remain effective across every automatic turn.
    allow_admin = event.get_extra("_api_key_allow_admin_role")
    if isinstance(allow_admin, bool):
        new_event.set_extra("_api_key_allow_admin_role", allow_admin)
    principal = event.get_extra("_dashboard_account")
    if (
        isinstance(event, WebChatMessageEvent)
        and isinstance(principal, DashboardPrincipal)
        and principal.resource_owner == event.get_sender_id()
    ):
        new_event.set_extra("_dashboard_account", principal)
        # Snapshot only consumed inputs. Keep the original authorities so that
        # later sends and stops affect every turn sharing the same budget.
        session_id = event.session_id.rsplit("!", 1)[-1]
        sources = event.get_extra("_session_message_sources", {})
        pending = event.get_extra("_pending_session_inputs", {})
        boundary = event.get_extra("_session_message_human_boundary")
        if pending:
            if boundary is not None:
                boundary = sum(key not in pending for key in list(sources)[:boundary])
            sources = {
                key: source for key, source in sources.items() if key not in pending
            }
        if all(
            source.account == principal and session_id in source.chain.sessions
            for source in sources.values()
        ):
            chain = event.get_extra("_session_message_chain")
            if (
                chain is not None
                and session_id in chain.sessions
                and (
                    event.message_obj.message_id not in pending
                    or event.get_extra("_session_message_human_task")
                )
            ):
                new_event.set_extra("_session_message_chain", chain)
            if sources:
                new_event.set_extra("_session_message_sources", sources.copy())
                new_event.set_extra(
                    "_session_message_human_boundary",
                    boundary,
                )
        # The trusted ordinary-account role overrides sender-ID matching,
        # including a stale role copied from an already processed event.
        if principal.role == "user":
            new_event.set_extra("_api_key_allow_admin_role", False)
            new_event.role = "member"
    # Fresh observability/lifecycle state: the turn is a new run, not a
    # continuation of the source event's trace.
    new_event.created_at = time.time()
    new_event._temporary_local_files = []
    new_event.trace = TraceSpan(
        name="GoalTurn",
        umo=event.unified_msg_origin,
        sender_name=event.get_sender_name(),
        message_outline=text[:50],
    )
    new_event.span = new_event.trace
    try:
        new_event.clear_result()
    except Exception:
        pass
    new_event.is_at_or_wake_command = True
    new_event.is_wake = True
    return new_event


class _SpKVStorage:
    """GoalManager storage adapter over the shared-preferences KV."""

    async def get(self, key: str) -> Any:
        return await sp.get_async(KV_SCOPE, KV_SCOPE_ID, key, None)

    async def set(self, key: str, value: Any) -> None:
        await sp.put_async(KV_SCOPE, KV_SCOPE_ID, key, value)

    async def delete(self, key: str) -> None:
        await sp.remove_async(KV_SCOPE, KV_SCOPE_ID, key)


class GoalService:
    """Kernel-side standing-goal loop: state, judge, and turn injection."""

    def __init__(self) -> None:
        self.goals = GoalManager(_SpKVStorage(), on_change=self._emit_goal_change)
        self._context = None
        self._judged_runs: set[str] = set()
        self._turn_selection_resolver: Callable[[str], Awaitable[dict]] | None = None
        self._run_registrar: Callable[[str, str, str], Awaitable[None]] | None = None
        self._state_listener = None
        self._migrated = False

    def set_state_change_listener(self, listener) -> None:
        """Set an async listener (umo, GoalState | None) fired on every goal
        state mutation; the dashboard wires it to the webchat system stream."""
        self._state_listener = listener

    async def _emit_goal_change(self, umo: str, state) -> None:
        listener = self._state_listener
        if listener is None:
            return
        try:
            await listener(umo, state)
        except Exception as e:
            logger.warning(f"goal loop: state change listener failed: {e}")

    def bind(self, context) -> None:
        """Bind the astrbot Context (event queue / llm_generate / send).

        Args:
            context: The core Context instance.
        """
        self._context = context

    def set_run_registrar(
        self, registrar: Callable[[str, str, str], Awaitable[None]] | None
    ) -> None:
        """Set the first-class run registrar (wired by the dashboard).

        Args:
            registrar: Async callable (umo, message_id, llm_checkpoint_id)
              that registers the injected turn as a first-class chat run.
        """
        self._run_registrar = registrar

    def set_turn_selection_resolver(
        self, resolver: Callable[[str], Awaitable[dict]] | None
    ) -> None:
        """Bind the ordinary WebChat session selection resolver.

        Args:
            resolver: Async callback taking the target UMO. It raises when a
                session or its selected resources are no longer available.
        """
        self._turn_selection_resolver = resolver

    def _config(self) -> dict:
        if self._context is None:
            return {}
        try:
            return self._context.get_config().get("goal", {}) or {}
        except Exception:
            return {}

    def check_permission(self, event: AstrMessageEvent) -> str | None:
        """Return a refusal message when the sender may not use /goal."""
        if self._config().get("admin_only", True) and event.role != "admin":
            return "⛔ 仅管理员可以使用 /goal。"
        return None

    async def pause_goal(self, umo: str, reason: str = "user-paused"):
        """Pause the goal and stop only its own in-flight turn.

        Ordinary user messages running in the same session must survive:
        they carry no ``goal_id`` extra, so the filtered stop leaves them
        untouched.
        """
        state = await self.goals.pause(umo, reason=reason)
        if state is not None:
            stopped = active_event_registry.request_agent_stop_all(
                umo, goal_id=state.goal_id
            )
            if stopped:
                logger.info(
                    f"goal loop: requested stop for {stopped} goal turn(s), umo={umo}"
                )
        return state

    async def clear_goal(self, umo: str) -> bool:
        """Clear the goal and stop only its own in-flight turn.

        The goal id is read before the record is deleted; the filtered stop
        then affects just the goal-owned event(s), never an ordinary task the
        user started after the goal finished.
        """
        state = await self.goals.get(umo)
        goal_id = state.goal_id if state is not None else None
        had = await self.goals.clear(umo)
        if had and goal_id:
            stopped = active_event_registry.request_agent_stop_all(umo, goal_id=goal_id)
            if stopped:
                logger.info(
                    f"goal loop: requested stop for {stopped} goal turn(s), umo={umo}"
                )
        return had

    async def set_goal(
        self, umo: str, goal: str, *, max_turns: int | None = None
    ) -> GoalState:
        """Start a standing goal.

        Args:
            umo: Unified message origin of the session.
            goal: The goal text.
            max_turns: Optional turn-budget override. ``None`` follows the
                ``goal.max_turns`` config.

        Returns:
            The created goal state.

        Raises:
            ValueError: If the goal text is empty or max_turns is not an int.
        """
        if max_turns is None:
            max_turns = self._config().get("max_turns")
        return await self.goals.set(umo, goal, max_turns=max_turns)

    async def update_goal(
        self, umo: str, goal: str, *, max_turns: int | None = None
    ) -> GoalState | None:
        """Edit a standing goal in place without starting another turn.

        Args:
            umo: Unified message origin of the session.
            goal: New goal text.
            max_turns: Optional new turn budget; ``None`` keeps the current one.

        Returns:
            The updated state, or None when the goal is gone.

        Raises:
            ValueError: If the goal text is empty.
        """
        return await self.goals.update(umo, goal, max_turns=max_turns)

    async def _notify(self, event: AstrMessageEvent, text: str) -> None:
        """Proactively push a message to the session of ``event``."""
        try:
            await self._context.send_message(
                event.unified_msg_origin, MessageChain().message(text)
            )
        except Exception as e:
            logger.warning(f"goal loop: notify failed: {e}")

    async def _judge_llm_caller(self, umo: str, system_prompt: str, user_prompt: str):
        """Call the judge model; return raw text, or None on transport error.

        The returned ``completion_text`` is the provider-parsed body: thinking
        is already separated into ``LLMResponse.reasoning_content`` (and
        openai_source even strips ``<think>`` tags out of the text), so the
        verdict text is clean. ``goal_judge.parse_judge_response`` additionally
        strips any leftover tracing markup as a provider-agnostic fallback.
        """
        try:
            pid = self._config().get("judge_provider_id") or (
                await self._context.get_current_chat_provider_id(umo)
            )
            resp = await asyncio.wait_for(
                self._context.llm_generate(
                    chat_provider_id=pid,
                    prompt=user_prompt,
                    system_prompt=system_prompt,
                    max_tokens=JUDGE_MAX_TOKENS,
                    temperature=0,
                ),
                timeout=float(self._config().get("judge_timeout", 30.0)),
            )
            return resp.completion_text or ""
        except Exception as e:
            logger.info(f"goal judge call failed ({type(e).__name__}): {e}")
            return None

    def _get_blocked_tools(self) -> frozenset[str]:
        """Return the effective set of tool names to strip on continuation turns.

        The config value ``block_tools_during_goal`` may be:
        - missing / empty list  → fall back to :data:`DEFAULT_BLOCKED_TOOLS_DURING_GOAL`
        - a list of strings     → merged with the default (union, not replace),
          so users only need to *add* niche tools without losing the built-in
          safety net.
        - any other type        → ignored, default is used.

        Returns:
            A frozenset of tool names to remove from ``req.func_tool`` before
            the LLM is invoked on a synthetic continuation turn.
        """
        cfg_value = self._config().get("block_tools_during_goal", None)
        if not isinstance(cfg_value, (list, tuple)):
            return DEFAULT_BLOCKED_TOOLS_DURING_GOAL
        extras = {str(name).strip() for name in cfg_value if str(name).strip()}
        if not extras:
            return DEFAULT_BLOCKED_TOOLS_DURING_GOAL
        return DEFAULT_BLOCKED_TOOLS_DURING_GOAL | frozenset(extras)

    def _strip_blocked_tools(self, req) -> int:
        """Remove blocking tools from ``req.func_tool``.

        Only mutates the request when ``req`` and ``req.func_tool`` are
        present and non-empty; otherwise it's a no-op. The mutation is
        in-place on the tool list (uses :meth:`ToolSet.remove_tool`) so
        the LLM never sees these tools in the function-calling schema
        for the current turn.

        Args:
            req: The LLM request object passed to ``on_llm_request``.

        Returns:
            Number of tools actually removed (0 if nothing matched).
        """
        if req is None:
            return 0
        tool_set = getattr(req, "func_tool", None)
        if tool_set is None:
            return 0
        # `ToolSet` exposes the live list at `.tools` and a `.remove_tool(name)`
        # method; both are part of the public API used elsewhere in AstrBot.
        tools_list = getattr(tool_set, "tools", None)
        if not tools_list:
            return 0
        blocked = self._get_blocked_tools()
        present = {t.name for t in tools_list if getattr(t, "name", None)}
        targets = present & blocked
        if not targets:
            return 0
        for name in targets:
            # Prefer the structured API; fall back to list comprehension so
            # this stays robust against ToolSet variants in tests/mocks.
            # Both paths use getattr(..., "name", None) so a tool object
            # without a `.name` attribute (theoretically possible if a
            # future AstrBot release ships a heterogeneous ToolSet) is
            # silently preserved rather than crashing the goal loop.
            remover = getattr(tool_set, "remove_tool", None)
            if callable(remover):
                remover(name)
            else:
                tool_set.tools = [
                    t for t in tool_set.tools if getattr(t, "name", None) != name
                ]
        logger.info(
            f"goal loop: stripped blocking tool(s) for continuation turn: "
            f"{sorted(targets)}"
        )
        return len(targets)

    def _inject_control_tools(self, req) -> bool:
        """Inject goal_done/goal_blocked control tools into a goal turn.

        The tools are the loop's primary completion signal: the Agent reports
        done/blocked structurally instead of relying on judge parsing. Only
        the current request's ToolSet is mutated — nothing is registered
        globally. Providers without function calling (``req.func_tool`` is
        None) simply skip injection and every turn falls back to the judge.

        Args:
            req: The LLM request object passed to ``on_llm_request``.

        Returns:
            True when the tools were injected, False when there is no ToolSet.
        """
        tool_set = getattr(req, "func_tool", None)
        if tool_set is None:
            return False

        params = {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Evidence of completion or the blocker, one sentence.",
                }
            },
            "required": ["reason"],
        }

        async def _record_verdict(event, reason: str, status: str) -> str:
            reason = (reason or "").strip()
            if not reason:
                return "error: reason must be a non-empty sentence of evidence"
            event.set_extra(
                GOAL_VERDICT_EXTRA, {"status": status, "reason": reason[:500]}
            )
            return "Recorded."

        async def _goal_done(event, reason: str) -> str:
            return await _record_verdict(event, reason, "done")

        async def _goal_blocked(event, reason: str) -> str:
            return await _record_verdict(event, reason, "blocked")

        tool_set.add_tool(
            FunctionTool(
                name="goal_done",
                description=(
                    "Report that the standing goal (and every additional "
                    "criterion) is fully satisfied. Call this instead of merely "
                    "claiming completion in prose; reason must cite concrete "
                    "evidence."
                ),
                parameters=params,
                handler=_goal_done,
            )
        )
        tool_set.add_tool(
            FunctionTool(
                name="goal_blocked",
                description=(
                    "Report that the standing goal cannot proceed without user "
                    "input or is unachievable; reason describes the blocker."
                ),
                parameters=params,
                handler=_goal_blocked,
            )
        )
        return True

    async def inject_continuation(
        self,
        event: AstrMessageEvent,
        text: str,
        goal_id: str,
        goal_epoch: int | None = None,
    ) -> None:
        """Inject a synthetic continuation turn into the event queue.

        On webchat sessions the turn is first registered as a first-class
        chat run (via the registrar wired by the dashboard), so it renders
        and recovers through the exact primary-run pipeline instead of the
        orphan system-mirror channel.

        Args:
            event: The source event of the just-finished turn.
            text: The user-role text for the synthetic turn.
            goal_id: Goal that scheduled the turn.
            goal_epoch: Goal revision used to prepare the turn text. Older
                callers that omit it bind to the revision at admission.
        """
        new_event = build_goal_turn_event(event, text, goal_id)
        if goal_epoch is not None:
            new_event.set_extra(GOAL_EPOCH_EXTRA, goal_epoch)
        if isinstance(new_event, WebChatMessageEvent) and self._turn_selection_resolver:
            selection = await self._turn_selection_resolver(event.unified_msg_origin)
            for key in ("selected_provider", "selected_model", "thinking_effort"):
                new_event.set_extra(key, selection.get(key))
        message_id = str(new_event.message_obj.message_id)
        registrar = self._run_registrar
        if registrar is not None:
            try:
                await registrar(
                    event.unified_msg_origin,
                    message_id,
                    uuid.uuid4().hex,
                )
            except Exception as e:
                # Registration failure must not wedge the loop: the turn
                # degrades to the orphan system-mirror rendering path.
                logger.warning(
                    f"goal loop: run registration failed for {message_id}: {e}"
                )
        self._context.get_event_queue().put_nowait(new_event)

    async def guard_goal_turn(self, event: AstrMessageEvent, req) -> None:
        """``on_llm_request`` hook: drop stale goal turns, strip tools.

        Ordinary turns retain their tools and can contribute only to the goal
        active when their request started. Internal turns also check their
        queued identity and strip blocking tools before execution.

        Args:
            event: Source event for this model request.
            req: Provider request whose tool set may be adjusted.
        """
        state = await self.goals.get(event.unified_msg_origin)
        internal = event.get_extra(INTERNAL_TURN_EXTRA) == "goal"
        snapshot = event.get_extra(GOAL_TURN_EXTRA)
        if snapshot is None:
            if not state or state.status != "active":
                # Remember that this turn started without an active goal.
                snapshot = ()
            elif internal:
                snapshot = (
                    event.get_extra(GOAL_ID_EXTRA),
                    event.get_extra(GOAL_EPOCH_EXTRA, state.epoch),
                )
            else:
                snapshot = (state.goal_id, state.epoch)
            event.set_extra(GOAL_TURN_EXTRA, snapshot)
        if not internal:
            return
        if not state or not snapshot or not state.accepts_turn(*snapshot):
            logger.info(
                f"goal loop: internal goal turn dropped before LLM stage "
                f"(goal run no longer active), umo={event.unified_msg_origin}"
            )
            event.stop_event()
            return
        # Strip blocking tools before the LLM sees the function-calling
        # schema. Failures are logged but never break the loop.
        try:
            self._strip_blocked_tools(req)
        except Exception as e:
            logger.warning(
                f"goal loop: failed to strip blocking tools ({type(e).__name__}): {e}"
            )
        try:
            self._inject_control_tools(req)
        except Exception as e:
            logger.warning(
                f"goal loop: failed to inject control tools ({type(e).__name__}): {e}"
            )
        logger.info(
            f"goal loop: internal goal turn entering LLM stage, "
            f"umo={event.unified_msg_origin}"
        )

    async def on_turn_done(self, event: AstrMessageEvent, response) -> None:
        """``on_agent_done`` hook: judge the turn and maybe inject a continuation."""
        umo = event.unified_msg_origin
        logger.info(
            f"goal loop: on_agent_done fired, umo={umo}, "
            f"msg_id={event.message_obj.message_id}"
        )
        snapshot = event.get_extra(GOAL_TURN_EXTRA)
        if not snapshot:
            return

        # Dedup: guard against runners firing on_agent_done twice per run.
        run_key = f"{umo}:{event.message_obj.message_id}"
        if run_key in self._judged_runs:
            return
        self._judged_runs.add(run_key)
        if len(self._judged_runs) > 500:
            self._judged_runs = set(list(self._judged_runs)[-250:])

        # User-interrupted turn: auto-pause instead of judging partial
        # output (mirrors Hermes Ctrl+C handling; otherwise the loop feels
        # unstoppable).
        if event.get_extra("agent_stop_requested"):
            if not await self.goals.pause(
                umo, reason="user interrupted", expected_turn=snapshot
            ):
                return
            await self._notify(
                event,
                "⏸ 目标已暂停（本轮被中断）。/goal resume 继续，/goal clear 停止。",
            )
            return

        text = (getattr(response, "completion_text", None) or "").strip()
        tool_verdict = event.get_extra(GOAL_VERDICT_EXTRA)
        if isinstance(tool_verdict, dict) and tool_verdict.get("status") in {
            "done",
            "blocked",
        }:
            # The Agent reported completion structurally via the control
            # tools; trust it and skip the judge LLM call entirely.
            recorded_status = str(tool_verdict["status"])
            recorded_reason = (
                str(tool_verdict.get("reason") or "").strip() or "agent reported"
            )[:500]

            async def judge(g, r, s):
                return recorded_status, recorded_reason, False, False

        else:

            async def judge(g, r, s):
                return await judge_goal(
                    llm_caller=lambda sp_prompt, up: self._judge_llm_caller(
                        umo, sp_prompt, up
                    ),
                    goal=g,
                    last_response=r,
                    subgoals=s,
                )

        decision = await self.goals.evaluate_after_turn(
            umo,
            text,
            judge=judge,
            max_parse_failures=self._config().get("max_parse_failures"),
            expected_turn=snapshot,
        )

        # WebChat presents verdicts in the goal sidebar instead of chat messages.
        if (
            decision.get("message")
            and self._config().get("verbose", True)
            and not isinstance(event, WebChatMessageEvent)
        ):
            await self._notify(event, decision["message"])

        if decision.get("should_continue") and decision.get("continuation_prompt"):
            # Keep the decision bound to its run even if notification or
            # registration yielded while another goal was being started.
            goal_id, epoch = snapshot[0], decision["goal_epoch"]
            current = await self.goals.get(umo)
            if not current or not current.accepts_turn(goal_id, epoch):
                return
            await self.inject_continuation(
                event, decision["continuation_prompt"], goal_id, epoch
            )
            logger.info(
                f"goal loop: continuation injected, umo={umo}, "
                f"reason={decision.get('reason')}"
            )

    async def sweep_stale_states(self) -> dict:
        """Downgrade leftover active goals to paused after a restart.

        A goal loop never survives a process restart (no in-flight turn
        remains), so an ``active`` record found at boot is stale. Done
        records older than 30 days are removed to bound KV growth.
        Idempotent: a second sweep returns zero counts.

        Returns:
            Dict with ``paused`` and ``cleaned`` counts.
        """
        paused = 0
        cleaned = 0
        cutoff = time.time() - 30 * 86400
        for umo in await self.goals.list_tracked():
            state = await self.goals.get(umo)
            if state is None:
                continue
            if state.status == "active":
                await self.goals.pause(umo, reason="interrupted by restart")
                paused += 1
            elif (
                state.status == "done"
                and state.created_at
                and state.created_at < cutoff
            ):
                await self.goals.clear(umo)
                cleaned += 1
        return {"paused": paused, "cleaned": cleaned}

    async def migrate_legacy_states(self) -> int:
        """One-time import of goal states stored by the legacy plugin.

        Reads the plugin KV namespace ("plugin" / "astrbot_plugin_goal"),
        rewrites every record into the kernel namespace with active goals
        downgraded to paused (a goal loop never survives a process
        restart), then removes the legacy keys. Idempotent: a second run
        finds no legacy keys and returns 0.

        Returns:
            Number of migrated goal states.
        """
        if self._migrated:
            return 0
        index = await sp.get_async("plugin", "astrbot_plugin_goal", "goal:index", None)
        if not index:
            self._migrated = True
            return 0
        migrated = 0
        for umo in index:
            raw = await sp.get_async(
                "plugin", "astrbot_plugin_goal", f"goal:{umo}", None
            )
            if raw is None:
                continue
            state = dict(raw)
            if state.get("status") == "active":
                state["status"] = "paused"
                state["paused_reason"] = "migrated from goal plugin (restart)"
            await sp.put_async(KV_SCOPE, KV_SCOPE_ID, f"goal:{umo}", state)
            migrated += 1
            await sp.remove_async("plugin", "astrbot_plugin_goal", f"goal:{umo}")
        await sp.remove_async("plugin", "astrbot_plugin_goal", "goal:index")
        self._migrated = True
        logger.info(f"goal loop: migrated {migrated} legacy goal state(s)")
        return migrated


goal_service = GoalService()
