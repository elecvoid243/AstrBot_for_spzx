"""Observe local and directly bound ordinary ChatUI sessions and deliveries."""

import asyncio
import hashlib
import hmac
import json
from dataclasses import dataclass, field

from sqlmodel import col, func, select

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.db.po import PlatformMessageHistory, RemoteChatConnection


@dataclass
class WaitForChatSessionsTool(FunctionTool[AstrAgentContext]):
    name: str = "wait_for_chat_sessions"
    description: str = (
        "Observe 1 to 8 different local or directly bound ChatUI targets. Supply a delivery message_id "
        "to track the actual processing run, or its legacy input run_id. Without a "
        "receipt, idle only describes the session. Wait for any or all targets, "
        "returning early for human input, uncertainty or lost access. Pass each "
        "returned cursor as after_cursor to avoid repeating the same update. "
        "A timeout leaves the targets running. Zero seconds returns a snapshot."
    )
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "targets": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 8,
                    "items": {
                        "type": "object",
                        "properties": {
                            "target_id": {
                                "type": "string",
                                "description": "Stable local or remote target_id from list_chat_sessions.",
                            },
                            "message_id": {
                                "type": "string",
                                "description": "Original delivery ID.",
                            },
                            "run_id": {
                                "type": "string",
                                "description": "Original collector ID. Omit with message_id.",
                            },
                            "after_cursor": {
                                "type": "string",
                                "description": "Cursor from this same target and delivery.",
                            },
                        },
                        "required": ["target_id"],
                        "additionalProperties": False,
                    },
                },
                "wait_mode": {
                    "type": "string",
                    "enum": ["any", "all"],
                    "default": "any",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 3600,
                    "default": 30,
                },
            },
            "required": ["targets"],
            "additionalProperties": False,
        }
    )

    async def unavailable_reason(
        self, context: ContextWrapper[AstrAgentContext]
    ) -> str | None:
        """Revalidate the installed tool for presentation and active waits.

        Args:
            context: Ordinary main execution, including explicit persona tool sets.

        Returns:
            A denial string when the tool cannot be used.
        """
        from astrbot.core.utils.webchat_access import DashboardPrincipal
        from astrbot.dashboard.services.chat_service import ChatServiceError

        agent = context.context
        service = getattr(agent.context, "session_message_service", None)
        if (
            service is None
            or not self.active
            or agent.event.get_extra("agent_team_execution")
            or not isinstance(
                agent.event.get_extra("_dashboard_account"), DashboardPrincipal
            )
        ):
            return "error: Session waiting is unavailable"
        try:
            service.require_session_message_limit()
        except ChatServiceError as exc:
            return f"error: {exc}"
        manager = agent.context.get_llm_tool_manager()
        if manager.get_func(self.name) is not self:
            return "error: Session waiting is unavailable"
        return await manager._check_tool_permission(self.name, context)

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        """Observe authorized targets without invoking any recipient.

        Args:
            context: Trusted ordinary main Agent execution.
            **kwargs: Distinct target selectors, mode and wait duration.

        Returns:
            Bounded status snapshots or an explicit rejection.
        """
        from astrbot.dashboard.services.chat_service import ChatServiceError

        agent = context.context
        service = getattr(agent.context, "session_message_service", None)
        targets = kwargs.get("targets")
        mode = kwargs.get("wait_mode", "any")
        timeout = kwargs.get("timeout_seconds", 30)
        if denial := await self.unavailable_reason(context):
            return denial
        if set(kwargs) - self.parameters["properties"].keys() or mode not in (
            "any",
            "all",
        ):
            return "error: Expected targets, wait_mode any or all, and timeout_seconds"
        if type(timeout) is not int or not 0 <= timeout <= 3600:
            return "error: timeout_seconds must be an integer from 0 to 3600"
        if not isinstance(targets, list) or not 1 <= len(targets) <= 8:
            return "error: Specify 1 to 8 distinct targets"
        selectors = {}
        for target in targets:
            if (
                not isinstance(target, dict)
                or "target_id" not in target
                or set(target) - {"target_id", "message_id", "run_id", "after_cursor"}
                or ("message_id" in target and "run_id" in target)
                or any(
                    not isinstance(value, str)
                    or not value.strip()
                    or len(value) > (512 if key == "target_id" else 255)
                    for key, value in target.items()
                )
            ):
                return "error: Invalid session target or delivery reference"
            target_id = target["target_id"]
            if target_id.startswith("remote:"):
                parts = target_id.split(":", 3)
                if (
                    len(parts) != 4
                    or any(not part.strip() or len(part) > 255 for part in parts[1:])
                    or parts[3] in {".", ".."}
                    or "/" in parts[3]
                    or "\\" in parts[3]
                ):
                    return "error: Invalid remote session target"
            elif (
                not target_id.startswith("local:") or not 1 <= len(target_id[6:]) <= 255
            ):
                return "error: Invalid local session target"
            if target_id in selectors:
                return "error: Use distinct targets"
            selectors[target_id] = target
        try:
            runner = (agent.extra or {}).get("main_agent_runner")
            if (
                runner is None
                or getattr(getattr(runner, "run_context", None), "context", None)
                is not agent
            ):
                return "error: An ordinary ChatUI main Agent execution is required"
            if timeout == 0:
                pages = await self._remote_pages(service, agent.event, selectors)
                items = await self._snapshot(
                    service, agent.event, selectors, pages, initial=True
                )
                if denial := await self.unavailable_reason(context):
                    return denial
                return json.dumps({"status": "snapshot", "targets": items})
            return await self._wait(service, context, runner, selectors, mode, timeout)
        except (ChatServiceError, ValueError) as exc:
            return f"error: {exc}"

    async def _wait(
        self, service, context, runner, selectors: dict, mode: str, timeout: int
    ) -> str:
        """Subscribe before reading and retain a single deadline across all wakes.

        Args:
            service: Local ChatUI runtime.
            context: Permission-checked caller.
            runner: Ordinary main Agent receiving any human follow-ups.
            selectors: One original request per discovered target.
            mode: Whether any or all targets must finish.
            timeout: Tool-managed deadline in seconds.

        Returns:
            Snapshots at the first eligible outcome, interruption or timeout.
        """
        event = context.context.event
        watched = [key[6:] for key in selectors if key.startswith("local:")]
        changed = asyncio.Event()
        has_remote = len(watched) != len(selectors)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        runner._chat_message_waiters += 1
        runner._session_wait_signals.add(changed)
        for sid in watched:
            service.session_waiters.setdefault(sid, set()).add(changed)
        initial = True
        pages = {}
        try:
            while True:
                changed.clear()
                if has_remote and (initial or loop.time() < deadline):
                    pages = await self._remote_pages(
                        service, event, selectors, changed, deadline
                    )
                items = await self._snapshot(
                    service, event, selectors, pages, initial=initial
                )
                initial = False
                if denial := await self.unavailable_reason(context):
                    return denial
                if runner._abort_signal.is_set() or event.get_extra(
                    "agent_stop_requested"
                ):
                    return json.dumps({"status": "stopped", "targets": []})
                if (
                    runner._uncaptured_user_input
                    or runner._chat_message_user_arrived
                    or any(
                        not ticket.agent_message
                        for ticket in runner._pending_follow_ups
                    )
                ):
                    return json.dumps({"status": "user_input", "targets": []})
                if changed.is_set() and loop.time() < deadline:
                    continue
                fresh = [
                    item.get("blocked_by", item["status"])
                    for selector, item in zip(selectors.values(), items, strict=True)
                    if item["cursor"] != selector.get("after_cursor")
                ]
                terminal = {"completed", "failed", "cancelled", "idle"}
                remaining = deadline - loop.time()
                if remaining <= 0 and any(
                    item.get("reason") == "remote_timeout" for item in items
                ):
                    reason = "timeout"
                elif any(
                    status in {"waiting_for_user", "unavailable", "unknown"}
                    for status in fresh
                ):
                    reason = "attention"
                elif any(status in terminal for status in fresh) and (
                    mode == "any" or all(item["status"] in terminal for item in items)
                ):
                    reason = mode
                elif remaining <= 0:
                    reason = "timeout"
                else:
                    # Leave enough time for another query before polling a peer.
                    delay = 0.5 if has_remote and remaining > 1 else remaining
                    try:
                        await asyncio.wait_for(changed.wait(), delay)
                    except asyncio.TimeoutError:
                        # Recheck local permissions and bindings at the boundary,
                        # without starting another peer query past the deadline.
                        pass
                    continue
                return json.dumps({"status": reason, "targets": items})
        finally:
            for sid in watched:
                listeners = service.session_waiters[sid]
                listeners.discard(changed)
                if not listeners:
                    del service.session_waiters[sid]
            runner._session_wait_signals.discard(changed)
            runner._chat_message_waiters -= 1
            if not runner._chat_message_waiters:
                runner._uncaptured_user_input = False
                runner._chat_message_user_arrived = False

    async def _remote_pages(
        self,
        service,
        event,
        selectors: dict,
        changed: asyncio.Event | None = None,
        deadline: float | None = None,
    ) -> dict:
        """Query directly bound peers concurrently within a single time budget.

        Args:
            service: Source ChatUI service.
            event: Trusted execution with the source account.
            selectors: Original targets, keyed by stable discovery ID.
            changed: Local wake signal, including user input and stop.
            deadline: Monotonic end of the entire wait, or None for one snapshot.

        Returns:
            Current authorized metadata or a public reason for each remote target.
        """
        from astrbot.dashboard.services.chat_service import ChatServiceError

        targets = {
            key: key.split(":", 3)[1:] for key in selectors if key.startswith("remote:")
        }
        if not targets:
            return {}
        remote = getattr(service, "remote_chat", None)
        if (
            remote is None
            or remote.config.get("chatui", {}).get("remote_sessions_enabled")
            is not True
        ):
            return dict.fromkeys(targets, "remote_disabled")
        loop = asyncio.get_running_loop()
        end = loop.time() + 3
        if deadline is not None:
            end = min(end, deadline)
            if end <= loop.time():
                return dict.fromkeys(targets, "remote_timeout")
        tasks = {}
        pages = {}
        for key, (connection, revision, target) in targets.items():
            query = selectors[key]
            reference = query.get("message_id", query.get("run_id"))
            tasks[key] = asyncio.create_task(
                remote.agent_history(
                    event,
                    connection,
                    revision,
                    target,
                    params={
                        "limit": 1,
                        "snapshot": True,
                        **({"message_id": reference} if reference else {}),
                    },
                )
            )
        wake = asyncio.create_task(changed.wait()) if changed is not None else None
        batch = set(tasks.values())
        if wake is not None:
            batch.add(wake)
        pending = batch
        try:
            while pending and pending != {wake}:
                done, pending = await asyncio.wait(
                    pending,
                    timeout=max(0, end - loop.time()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done or wake in done:
                    break
            for key, task in tasks.items():
                if task in pending:
                    pages[key] = "remote_timeout"
                    continue
                try:
                    pages[key] = task.result()
                except ChatServiceError as exc:
                    code = str(exc)
                    pages[key] = (
                        code
                        if code
                        in (
                            "remote_unauthorized",
                            "remote_disabled",
                            "remote_rejected",
                            "remote_offline",
                            "remote_unavailable",
                        )
                        else "remote_protocol_error"
                    )
        finally:
            for task in batch:
                task.cancel()
            await asyncio.gather(*batch, return_exceptions=True)
        return pages

    async def _snapshot(
        self,
        service,
        event,
        selectors: dict,
        pages: dict,
        *,
        initial: bool,
    ) -> list[dict]:
        """Read only current, authorized execution metadata and history positions.

        Args:
            service: ChatUI service owning the execution.
            event: Authenticated source event.
            selectors: Validated target IDs mapped to request selectors.
            pages: Latest remote metadata or failure for each direct target.
            initial: Reject unauthorized targets on first examination.

        Returns:
            One snapshot per selector, in request order.

        Raises:
            ValueError: A requested session is outside the source's discovery scope.
        """
        source, owner = await service.require_message_source(event)
        account = event.get_extra("_dashboard_account")
        sessions = {
            session.session_id: session
            for session in await service.db.get_platform_sessions_by_ids(
                [key[6:] for key in selectors if key.startswith("local:")]
            )
            if session.creator == owner
            and session.session_id != source
            and session.platform_id == "webchat"
            and not session.is_group
        }
        # Bind each cursor to its original caller and selector. A cursor
        # never grants access to current session data.
        # A deleted target can then resume as unavailable without disclosing
        # whether arbitrary foreign or nonexistent sessions exist.
        secret = service.core_lifecycle.astrbot_config["dashboard"][
            "jwt_secret"
        ].encode()
        scopes = {}
        for key, query in selectors.items():
            sid = key[6:] if key.startswith("local:") else key
            scope = [
                self.name,
                account.account_id,
                source,
                [key] if key in pages else sid,
                query.get("message_id", query.get("run_id")),
            ]
            scopes[key] = json.dumps(scope).encode()
            if initial and key.startswith("local:") and sid not in sessions:
                state, _, tag = query.get("after_cursor", "").partition(".")
                expected = hmac.digest(
                    secret, scopes[key] + state.encode(), "sha256"
                ).hex()
                if not hmac.compare_digest(tag.encode(), expected.encode()):
                    raise ValueError(
                        "Target must be another accessible ordinary session"
                    )
        sessions = {
            sid: session for sid, session in sessions.items() if not session.archived
        }
        newest = {}
        revisions = {}
        async with service.db.get_db() as db:
            if sessions:
                history = PlatformMessageHistory
                rows = await db.execute(
                    select(history.user_id, func.max(history.id))
                    .where(
                        history.platform_id == "webchat",
                        col(history.user_id).in_(list(sessions)),
                    )
                    .group_by(col(history.user_id))
                )
                newest = dict(rows.all())
            if pages:
                # A binding can change while a different peer is still responding.
                binding = RemoteChatConnection
                rows = await db.execute(
                    select(binding.connection_id, binding.revision).where(
                        binding.account_id == account.account_id,
                        col(binding.connection_id).in_(
                            [key.split(":", 2)[1] for key in pages]
                        ),
                    )
                )
                revisions = dict(rows.all())
        items = []
        for key, query in selectors.items():
            sid = key[6:] if key.startswith("local:") else key
            reference = query.get("message_id", query.get("run_id"))
            session = sessions.get(sid)
            item = {
                "target_id": query["target_id"],
                "scope": "delivery" if reference else "session",
            }
            choice_id = None
            latest = newest.get(sid)
            receipt = {}
            if key.startswith("remote:"):
                from astrbot.dashboard.services.remote_chat_service import (
                    verified_agent_receipt,
                )

                _, connection, revision, target = key.split(":", 3)
                page = pages[key]
                remote = getattr(service, "remote_chat", None)
                if (
                    remote is None
                    or remote.config.get("chatui", {}).get("remote_sessions_enabled")
                    is not True
                ):
                    page = "remote_disabled"
                elif revisions.get(connection) != revision:
                    page = "remote_binding_changed"
                if isinstance(page, str):
                    item["reason"] = page
                    page = {}
                status = page.get("session_status")
                latest = page.get("last_message_id")
                choice_id = page.get("choice_id")
                if page.get("supports_session_wait") is not True:
                    item.setdefault("reason", "remote_unsupported")
                elif (
                    status not in ("running", "waiting_for_user", "idle")
                    or "last_message_id" not in page
                    or (latest is not None and (type(latest) is not int or latest < 1))
                    or (
                        choice_id is not None
                        and (not isinstance(choice_id, str) or len(choice_id) > 255)
                    )
                ):
                    item["reason"] = "remote_protocol_error"
                elif reference:
                    raw = page.get("receipt")
                    if isinstance(raw, dict) and raw.get("message_id") == reference:
                        receipt = verified_agent_receipt(raw, target)
                    status = receipt.get("processing_status", "unavailable")
                    if status == "unavailable":
                        item["reason"] = "remote_unavailable"
                if "reason" in item:
                    status = "unavailable"
            elif session is None:
                status = "unavailable"
            elif reference:
                receipt = await service.session_delivery_receipt(
                    account.account_id, session, reference
                )
                status = receipt["processing_status"]
                if (
                    status == "unknown"
                    and receipt.get("inbox_status") == "unknown"
                    and any(
                        reference in service.chat_runs[run].dispatching_message_ids
                        for run in service.chat_runs_by_session.get(sid, ())
                        if run in service.chat_runs
                    )
                ):
                    # Dispatch is still in flight. Consumption awaits a provider response.
                    status = "queued"
            else:
                status = service.message_session_status(session)
            if status != "unavailable":
                item["last_message_id"] = latest
                item.update(
                    {
                        key: receipt[key]
                        for key in (
                            "message_id",
                            "run_id",
                            "input_message_id",
                            "processing_run_id",
                            "result_message_id",
                            "inbox_status",
                        )
                        if key in receipt
                    }
                )
            # New unrelated history must never re-announce an old delivery.
            marker = [
                sid,
                reference,
                status,
                item.get("processing_run_id")
                if reference
                else item.get("last_message_id"),
            ]
            if "reason" in item:
                marker.append(item["reason"])
            if key.startswith("local:") and status in ("waiting_for_user", "queued"):
                from astrbot.core.tools.interactive_choice_registry import registry
                from astrbot.dashboard.services.chat_service import (
                    build_webchat_unified_msg_origin,
                )

                choice = registry.find_pending_by_umo(
                    build_webchat_unified_msg_origin(session)
                )
                choice_id = choice.request_id if choice else None
            if choice_id and status in ("waiting_for_user", "queued"):
                marker.append(choice_id)
                if status == "queued":
                    # A different turn may need human input before consumption.
                    item["blocked_by"] = "waiting_for_user"
            state = hashlib.sha256(json.dumps(marker).encode()).hexdigest()
            tag = hmac.digest(secret, scopes[key] + state.encode(), "sha256").hex()
            item["cursor"] = f"{state}.{tag}"
            item["status"] = status
            items.append(item)
        return items
