"""File access decisions and revocable, in-memory session grants."""

import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from anyio import CancelScope
from sqlalchemy import event as db_event
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from astrbot.core.agent.tool import current_tool_invocation
from astrbot.core.computer.process_sandbox.base import ProcessGrant
from astrbot.core.db.po import DashboardAccount, PlatformSession, WebChatThread
from astrbot.core.ptc.result import approval_handoff, current_subcall
from astrbot.core.subagent_policy import SubAgentPolicy
from astrbot.core.tools import fs_access
from astrbot.core.tools.file_tool_mode import file_tool_allowed, resolve_file_tool_mode
from astrbot.core.utils.webchat_access import DashboardPrincipal
from astrbot.core.workspace import (
    RunWorkspace,
    parse_webchat_umo,
    resolve_run_workspace,
)

execution_budget: ContextVar[tuple[CancelScope, float] | None] = ContextVar(
    "execution_budget", default=None
)
APPROVAL_SECONDS = 30 * 60
DENIED = (
    "File approval denied by user. Do not repeat the request, switch tools or "
    "seek broader permissions to bypass the refusal. Continue other permitted work."
)


def eligible(event, cfg) -> bool:
    """Check immutable request provenance before exposing the approval path.

    Args:
        event: Original WebChat event.
        cfg: Effective profile.

    Returns:
        Whether this turn can ask for local file access.
    """
    if sys.platform != "win32" or not hasattr(event, "get_extra"):
        return False
    account = event.get_extra("_dashboard_account")
    settings = cfg.get("provider_settings", {})
    return (
        isinstance(account, DashboardPrincipal)
        and account.role == "admin"
        and event.get_sender_id() == account.resource_owner
        and event.get_extra("_api_key_allow_admin_role") is None
        and not event.get_extra("agent_team_execution")
        and settings.get("computer_use_runtime", "local") == "local"
        and (
            not settings.get("computer_use_require_admin", True)
            or event.role == "admin"
            and account.resource_owner in cfg.get("admins_id", [])
        )
        and bool(parse_webchat_umo(event.unified_msg_origin))
    )


@dataclass(frozen=True)
class GrantScope:
    account: DashboardPrincipal
    service: object
    session_id: str
    policy_session_id: str
    workspace: RunWorkspace
    config: object
    origin: str
    router: object
    route_id: str | None
    version: int
    mode: fs_access.FileAccessMode
    roots: tuple[Path, ...]
    policy_config: object
    policy_route_id: str | None


@dataclass(frozen=True)
class SessionGrant:
    scope: GrantScope
    operation: str
    path: str
    process_key: tuple | None = field(default=None, repr=False)
    process_grant: ProcessGrant | None = field(default=None, compare=False)


@dataclass
class Pending:
    account: DashboardPrincipal
    service: object
    card: dict
    valid: Callable[[], Awaitable[bool]]
    answer: asyncio.Future[str]
    scope: GrantScope
    grant_ids: tuple[str, ...]
    invalid_reason: str = ""

    async def publish(self):
        """Send a snapshot so later state changes cannot mutate queued events."""
        await self.service.publish_session_event(
            self.card["session_id"],
            {"type": "file_approval", "data": self.card.copy()},
            owner=self.account.resource_owner,
        )


class ApprovalRegistry:
    def __init__(self):
        self.pending: dict[str, Pending] = {}
        self.grants: dict[str, SessionGrant] = {}

    def revoke(self, grant_id: str):
        """Withdraw a single grant before another invocation can use it.

        Args:
            grant_id: Server-generated grant identifier.
        """
        grant = self.grants.pop(grant_id, None)
        if grant and grant.process_grant:
            grant.process_grant.revoked = True
        for item in self.pending.values():
            if grant_id in item.grant_ids and item.card["execution"] == "not_started":
                item.invalid_reason = "session grant revoked"
                if not item.answer.done():
                    item.answer.set_result("invalid")

    def invalidate(
        self,
        *,
        reason,
        session_id=None,
        account_id=None,
        project_id=None,
        config=None,
        router=None,
    ):
        """Permanently close requests affected by a policy transition.

        Args:
            reason: Explanation delivered to the waiting tool.
            session_id: Session or inherited permission source.
            account_id: Account losing authority.
            project_id: Project whose workspace changed.
            config: Configuration profile whose access rules changed.
            router: Updated profile routing table to check against original bindings.
        """

        def affected(scope: GrantScope):
            return (
                (
                    session_id is None
                    or session_id in (scope.session_id, scope.policy_session_id)
                )
                and (account_id is None or account_id == scope.account.account_id)
                and (project_id is None or project_id == scope.workspace.project_id)
                and (
                    config is None
                    or config is scope.config
                    or config is scope.policy_config
                )
                and (
                    router is None
                    or (
                        router is scope.router
                        and (
                            router.get_conf_id_for_umop(scope.origin) != scope.route_id
                            or (
                                scope.workspace.permission_umo
                                and router.get_conf_id_for_umop(
                                    scope.workspace.permission_umo
                                )
                                != scope.policy_route_id
                            )
                        )
                    )
                )
            )

        for grant_id, grant in list(self.grants.items()):
            if affected(grant.scope):
                self.revoke(grant_id)
        for item in self.pending.values():
            if affected(item.scope) and item.card["execution"] == "not_started":
                item.invalid_reason = reason
                if not item.answer.done():
                    item.answer.set_result("invalid")

    async def decide(self, request_id, decision, account, service):
        """Resolve the first authorized response after rechecking the operation.

        Args:
            request_id: Server-generated nonce.
            decision: One-time approval, session grant or denial.
            account: Authenticated Dashboard account.
            service: Chat service of the receiving instance.

        Returns:
            False if already closed or invalidated.

        Raises:
            PermissionError: Caller does not own the request.
        """
        item = self.pending.get(request_id)
        if item is None or item.answer.done():
            return False
        if (
            item.service is not service
            or account.role != "admin"
            or not account.enabled
            or account.account_id != item.account.account_id
            or account.resource_owner != item.account.resource_owner
            or decision not in ("once", "session", "deny")
            or (decision == "session" and not item.card["reusable"])
        ):
            raise PermissionError("Not the approving administrator")
        valid = await item.valid()
        if item.answer.done() or self.pending.get(request_id) is not item:
            return False
        if time.time() >= item.card["expires_at"]:
            decision = "expired"
        elif not valid:
            decision = "invalid"
        item.answer.set_result(decision)
        return decision in ("once", "session", "deny")

    @asynccontextmanager
    async def request(
        self, context, tool, *, operation, details, validate, process_key=None
    ):
        """Keep approval and its sole consumer in the original tool task.

        Args:
            context: Running agent context.
            tool: Invocation-local tool carrying runner identity.
            operation: System-determined action.
            details: Concrete reviewed inputs.
            process_key: Private directory identities and effective environment.
            validate: Operation-specific preflight repeated before consumption.

        Yields:
            The process dependency or the file request identifier.

        Raises:
            PermissionError: Approval was missing, denied or no longer valid.
        """
        ctx = context.context
        event = ctx.event
        umo = event.unified_msg_origin
        service = getattr(ctx.context, "session_message_service", None)
        account = event.get_extra("_dashboard_account")
        parsed = parse_webchat_umo(umo)
        run_id = event.message_obj.message_id
        call_id = current_tool_invocation.get()
        handoff = approval_handoff.get()
        if current_subcall.get() and (
            not handoff
            or not handoff.allowed
            or operation
            not in {
                "astrbot_file_write_tool": ("create", "overwrite"),
                "astrbot_file_edit_tool": ("edit", "rollback"),
                "astrbot_file_remove": ("delete",),
                "astrbot_apply_patch": ("patch", "rollback"),
                "astrbot_execute_shell": ("shell",),
                "astrbot_execute_python": ("python",),
            }.get(tool.name, ())
        ):
            raise PermissionError("PTC approval unavailable for this operation")
        selected = getattr(ctx, "run_workspace", None) or getattr(
            event, "run_workspace", None
        )
        if (
            not parsed
            or not service
            or not selected
            or not call_id
            or not run_id
            or not isinstance(account, DashboardPrincipal)
            or parsed[0] != account.resource_owner
        ):
            raise PermissionError("No eligible WebChat approver")
        owner, session_id = parsed
        from astrbot.core.tools.computer_tools.util import workspace_root_for_context

        cwd = await workspace_root_for_context(context)
        extra = ctx.extra
        subagent = extra.get("subagent_name") if extra.get("is_subagent") else None
        config_id = extra.get("subagent_config_id")
        if extra.get("is_subagent") and not subagent:
            raise PermissionError("Missing subagent identity")
        mode = fs_access.get_mode(context)
        roots = await fs_access.extra_write_roots(context)
        name = tool.name
        policy_origin = fs_access.permission_origin(context)
        policy = parse_webchat_umo(policy_origin) or parsed
        manager = getattr(ctx.context, "astrbot_config_mgr", None)
        profile = (
            manager.get_conf(umo, live=True)
            if manager
            else ctx.context.get_config(umo=umo)
        )
        # Record actual inputs only. An alternate spelling of the same path
        # or a rewritten justification cannot reset a denial.
        inputs = {
            k: v for k, v in details.items() if k not in ("reason", "original_path")
        }
        if "path" in inputs:
            inputs["path"] = os.path.normcase(inputs["path"])
        key = (
            run_id,
            name,
            operation,
            str(cwd),
            json.dumps(inputs, sort_keys=True),
        )
        denied = event.get_extra("_file_approval_denials")
        if denied is None:
            denied = set()
            event.set_extra("_file_approval_denials", denied)
        if key in denied:
            raise PermissionError(DENIED)
        async with service.db.get_db() as db:
            initial = await db.get(DashboardAccount, account.account_id)
            if initial is None:
                raise PermissionError("Account unavailable")
            version = initial.token_version

        card = None

        async def valid():
            """Recheck the original identity, live policy and operation."""
            try:
                async with service.db.get_db() as db:
                    current = await db.get(DashboardAccount, account.account_id)
                session = await service.require_owned_chat_session(
                    owner, session_id, allow_thread=True
                )
                if isinstance(session, WebChatThread):
                    if session.kind != "side" or session.parent_session_id != policy[1]:
                        return False
                    session = await service.require_owned_chat_session(owner, policy[1])
                workspace = await resolve_run_workspace(umo, service.db)
                cfg = (
                    manager.get_conf(umo, live=True)
                    if manager
                    else ctx.context.get_config(umo=umo)
                )
                settings = cfg.get("provider_settings", {})
                if subagent and (live := SubAgentPolicy.from_profile(cfg)):
                    if (
                        not live.enabled
                        or name in live.tools_blacklist
                        or (
                            config_id not in live.agent_ids
                            if config_id
                            else not live.dynamic_enabled
                        )
                    ):
                        return False
                return (
                    current is not None
                    and not event.get_extra("agent_stop_requested")
                    and current.enabled
                    and current.role == "admin"
                    and current.resource_owner == owner
                    and current.token_version == version
                    and not session.archived
                    and not session.is_group
                    and event.get_extra("_dashboard_account") == account
                    and event.unified_msg_origin == umo
                    and event.message_obj.message_id == run_id
                    and tool.name == name
                    and tool.active
                    and bool(extra.get("is_subagent")) == bool(subagent)
                    and extra.get("subagent_name") == subagent
                    and extra.get("subagent_config_id") == config_id
                    and name not in extra.get("denied_tools", ())
                    and not await tool.check_permission(context)
                    and (not handoff or await handoff.allowed())
                    and eligible(event, cfg)
                    and file_tool_allowed(name, resolve_file_tool_mode(settings))
                    and workspace == selected
                    and await workspace_root_for_context(context) == cwd
                    and await fs_access.extra_write_roots(context) == roots
                    and fs_access.get_mode(context) == mode
                    and await validate()
                    and (
                        card is None
                        or (
                            card["details"] is details
                            and card["operation"] == operation
                            and card["tool"] == name
                            and card["cwd"] == str(cwd)
                            and card["subagent_name"] == subagent
                            and card["call_id"] == call_id
                            and (
                                not handoff
                                or card.get("ptc_subcall_id") == handoff.subcall_id
                            )
                            and card["session_id"] == session_id
                        )
                    )
                )
            except Exception:
                return False

        if not await valid():
            raise PermissionError("File approval conditions invalid")
        if key in denied:
            raise PermissionError(DENIED)
        router = getattr(manager, "ucr", None)
        scope = GrantScope(
            account,
            service,
            session_id,
            policy[1],
            selected,
            profile,
            umo,
            router,
            router.get_conf_id_for_umop(umo) if router else None,
            version,
            mode,
            # An explicit child cwd adds the parent cwd to extra_write_roots.
            # It is already represented by the shared session workspace.
            tuple(root for root in roots if root != selected.cwd),
            ctx.context.get_config(umo=policy_origin),
            router.get_conf_id_for_umop(policy_origin) if router else None,
        )
        # Patch operations are classified per target. Never split a destructive
        # patch into reusable parts or grant already writable targets.
        targets = []
        if (
            operation in ("shell", "python")
            and process_key
            and not details["full_access"]
        ):
            # Use the exact displayed inputs as a single indivisible target.
            targets = [
                (
                    operation,
                    json.dumps(
                        {"tool": name, "cwd": str(cwd), **inputs},
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                )
            ]
        elif operation in ("create", "edit"):
            targets = [(operation, details["path"])]
        elif operation == "patch" and all(
            change["operation"] in ("create", "edit") for change in details["changes"]
        ):
            targets = [
                (change["operation"], change["path"])
                for change in details["changes"]
                if change["requires_approval"]
            ]
        matched = {
            (grant.operation, grant.path): grant_id
            for grant_id, grant in self.grants.items()
            if grant.scope.service is service
            and grant.scope.config is profile
            and grant.scope == scope
            and grant.process_key == process_key
            and (grant.operation, grant.path) in targets
        }
        missing = [target for target in targets if target not in matched]
        request_id = uuid4().hex
        card = {
            "request_id": request_id,
            "session_id": session_id,
            "policy_session_id": policy[1],
            "project_id": selected.project_id,
            "run_id": str(run_id),
            "call_id": call_id,
            "tool": name,
            "operation": operation,
            "details": details,
            "cwd": str(cwd),
            "mode": mode.value,
            "initiator": account.login_name,
            "subagent_name": subagent,
            "expires_at": time.time() + APPROVAL_SECONDS,
            "reusable": bool(targets),
            "decision": "pending",
            "execution": "not_started",
        }
        if handoff:
            card["ptc_subcall_id"] = handoff.subcall_id
        item = Pending(
            account,
            service,
            card,
            valid,
            asyncio.get_running_loop().create_future(),
            scope,
            tuple(matched.values()),
        )
        if targets and not missing:
            if (
                event.get_extra("agent_stop_requested")
                or getattr(asyncio.current_task(), "cancelling", lambda: 0)()
            ):
                raise PermissionError("Operation cancelled")
            card["decision"] = "reused"
            card["execution"] = "failed"
            try:
                yield (
                    self.grants[item.grant_ids[0]].process_grant
                    if process_key
                    else request_id
                )
                card["execution"] = "succeeded"
            finally:
                await item.publish()
            return
        if handoff:
            handoff.card = card
            handoff.completed.put_nowait(handoff)
            await handoff.release.wait()
            if not await valid():
                card["decision"] = "invalid"
                raise PermissionError("File approval conditions invalid")
            card["expires_at"] = time.time() + APPROVAL_SECONDS
        self.pending[request_id] = item
        try:
            await item.publish()
            loop = asyncio.get_running_loop()
            budget, duration = execution_budget.get() or (None, 0)
            deadline = budget.deadline if budget else None
            started = loop.time()
            if budget and deadline is not None:
                if deadline <= started:
                    raise asyncio.TimeoutError
                budget.deadline = float("inf")
            try:
                card["decision"] = await asyncio.wait_for(
                    item.answer, max(0, card["expires_at"] - time.time())
                )
            except asyncio.TimeoutError:
                card["decision"] = "expired"
            finally:
                if budget and deadline is not None:
                    budget.deadline = deadline + (loop.time() - started)
            if card["decision"] == "deny":
                denied.add(key)
                raise PermissionError(DENIED)
            if card["decision"] not in ("once", "session"):
                reason = item.invalid_reason or card["decision"]
                raise PermissionError(f"File approval {reason}")
            await item.publish()
            if (
                current_tool_invocation.get() != call_id
                or not await valid()
                or item.invalid_reason
                or event.get_extra("agent_stop_requested")
                or getattr(asyncio.current_task(), "cancelling", lambda: 0)()
            ):
                card["execution"] = "invalid"
                raise PermissionError("Approved operation no longer valid")
            if handoff and budget:
                # This is now a standalone execution. Retain the original tool
                # limit, without charging it for preflight or V8 teardown.
                budget.deadline = loop.time() + duration
            dependency = None
            if card["decision"] == "session":
                for action, path in missing:
                    grant = SessionGrant(
                        scope,
                        action,
                        path,
                        process_key,
                        ProcessGrant() if process_key else None,
                    )
                    # Concurrent approvals for identical calls share one revocation.
                    existing = next(
                        (
                            g
                            for g in self.grants.values()
                            if g == grant
                            and g.scope.service is service
                            and g.scope.config is profile
                        ),
                        None,
                    )
                    if existing is None:
                        self.grants[uuid4().hex] = grant
                    dependency = (existing or grant).process_grant
            card["execution"] = "failed"
            yield dependency if operation in ("python", "shell") else request_id
            card["execution"] = "succeeded"
        finally:
            self.pending.pop(request_id, None)
            if (
                card["decision"] in ("once", "session")
                and card["execution"] == "not_started"
            ):
                card["execution"] = "invalid"
            if card["decision"] == "pending":
                card["decision"] = "cancelled"
            await item.publish()


registry = ApprovalRegistry()


@db_event.listens_for(Session, "after_flush")
def _invalidate_identity_changes(session, flush_context):
    """Observe ownership and account changes even if subsequently reversed.

    Args:
        session: SQLAlchemy unit of work.
        flush_context: SQLAlchemy flush metadata.
    """
    for row in session.dirty.union(session.deleted):
        if isinstance(row, DashboardAccount):
            fields = ("enabled", "role", "legacy_owner", "token_version")
            scope = {"account_id": row.account_id}
        elif isinstance(row, PlatformSession):
            fields = ("creator", "archived", "is_group")
            scope = {"session_id": row.session_id}
        elif isinstance(row, WebChatThread):
            fields = ("creator", "parent_session_id", "kind", "parent_message_id")
            scope = {"session_id": row.thread_id}
        else:
            continue
        if row in session.deleted or any(
            inspect(row).attrs[field].history.has_changes() for field in fields
        ):
            registry.invalidate(
                **scope, reason="account or session eligibility changed"
            )
