"""Direct account-bound remote reads over the ordinary local ChatUI service."""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote, urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary

import anyio
import httpx
from cryptography.fernet import Fernet, InvalidToken
from pydantic import ValidationError
from sqlmodel import col, delete, select

from astrbot import logger
from astrbot.builtin_stars.session_messages.tools import SessionDeliveryProgress
from astrbot.core.agent.tool import current_tool_invocation
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.db import BaseDatabase
from astrbot.core.db.po import (
    ChatSessionCreation,
    ChatSessionRemoteRequest,
    ChatSessionRemoteReservation,
    DashboardAccount,
    RemoteChatAttachment,
    RemoteChatConnection,
    RemoteChatCredential,
    RemoteChatExposure,
    WebChatSubagentRun,
)
from astrbot.core.platform.sources.webchat.message_parts_helper import (
    message_part_attachment_ids,
)
from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services.chat_service import (
    ChatService,
    ChatServiceError,
    RemoteChatAcceptanceUnknown,
)
from astrbot.dashboard.services.chatui_project_service import (
    ChatUIProjectService,
    ChatUIProjectServiceError,
)


def verified_agent_receipt(raw: dict, session_id: str) -> dict:
    """Apply the same admission checks on initial delivery and later lookup.

    Args:
        raw: Peer response for the authenticated request.
        session_id: Expected remote target.

    Returns:
        Public receipt fields, or unknown when the response cannot prove admission.
    """
    if raw.get("status") in ("rejected", "processing"):
        return {"status": raw["status"]}
    if (
        raw.get("status") not in ("accepted", "accepted_follow_up")
        or raw.get("session_id") != session_id
        or not isinstance(raw.get("message_id"), str)
        or not raw["message_id"].strip()
        or raw["message_id"] != raw.get("run_id")
        or type(raw.get("input_message_id")) is not int
        or raw["input_message_id"] <= 0
    ):
        return {"status": "unknown"}
    try:
        progress = SessionDeliveryProgress.model_validate(raw, strict=True)
    except ValidationError:
        return {"status": "unknown"}
    verified = {
        "status": "accepted",
        "message_id": raw["message_id"],
        "run_id": raw["run_id"],
        "input_message_id": raw["input_message_id"],
        **progress.model_dump(),
    }
    if raw.get("delivery_mode") in ("auto", "queue"):
        verified["delivery_mode"] = raw["delivery_mode"]
    if raw.get("notify_on_completion") is True:
        verified["notify_on_completion"] = True
    return verified


class RemoteChatService:
    """Keep remote credentials separate from global API keys and login secrets."""

    def __init__(
        self,
        db: BaseDatabase,
        config: AstrBotConfig,
        chat: ChatService,
        grant_revisions: dict[str, int],
    ) -> None:
        """Share account invalidations with the final remote admission check.

        Args:
            db: Authoritative account, credential and session storage.
            config: Live instance settings.
            chat: Ordinary local ChatUI execution service.
            grant_revisions: Account service's process-local invalidation epochs.
        """
        self.db = db
        self.config = config
        self.chat = chat
        chat.remote_chat = self
        # Bounded, process-local admission receipts. These never schedule delivery.
        self.exposure_lock = asyncio.Lock()
        self.receipts: dict[tuple[str, str, str], dict] = {}
        # Invalidate admissions whose asynchronous reads overlap a grant change.
        self.grant_revisions = grant_revisions
        self.agent_channels: dict[str, dict] = {}
        self.agent_chains: WeakValueDictionary = WeakValueDictionary()
        self.control_tasks: set[asyncio.Task] = set()
        # Only failed completion routes are tracked. Infinity means a bounded
        # retry sequence is in progress, otherwise the value is its next start.
        self.return_retry_at: dict[tuple[str, str], float] = {}
        self.outbound_controls: dict[tuple, asyncio.Task] = {}

    async def agent_history(
        self, event, connection_id: str, revision: str, session_id: str, params: dict
    ) -> dict:
        """Read authorized history and verify an optional sender-owned request.

        Args:
            event: Trusted ordinary Agent execution.
            connection_id: Direct binding owned by the caller.
            revision: Exact immutable binding revision.
            session_id: Remote target.
            params: Pagination and one optional receipt reference.

        Returns:
            Peer history with a credential-free receipt for the original request.

        Raises:
            ChatServiceError: The caller cannot inspect this request or target.
        """
        from astrbot.core.cron.webchat_turn import parse_webchat_turn_session

        request_id = params.get("request_id")
        if request_id:
            principal = event.get_extra("_dashboard_account")
            source_id, _ = parse_webchat_turn_session(event.unified_msg_origin)
            async with self.db.get_db() as connection:
                owned = await connection.scalar(
                    select(ChatSessionRemoteRequest.request_id).where(
                        ChatSessionRemoteRequest.request_id == request_id,
                        ChatSessionRemoteRequest.account_id == principal.account_id,
                        ChatSessionRemoteRequest.source_id == source_id,
                        ChatSessionRemoteRequest.connection_id == connection_id,
                        ChatSessionRemoteRequest.connection_revision == revision,
                        ChatSessionRemoteRequest.session_id == session_id,
                    )
                )
            if not owned:
                raise ChatServiceError("Remote request is unavailable")
        page = await self.agent_connection(
            event,
            connection_id,
            revision,
            "sessions/" + quote(session_id, safe="") + "/history",
            params=params,
        )
        if not isinstance(page, dict) or page.get("session_id") != session_id:
            raise ChatServiceError("Invalid remote history")
        if request_id:
            # An older peer can ignore the new query parameter. History alone
            # never proves receipt, even if it contains identical text.
            raw = page.get("receipt")
            verified = {"request_id": request_id, "status": "unknown"}
            if not isinstance(raw, dict) or raw.get("request_id") != request_id:
                verified["request_receipts_supported"] = False
            else:
                verified.update(verified_agent_receipt(raw, session_id))
            page["receipt"] = verified
        return page

    async def send_agent_message(
        self,
        event,
        connection_id: str,
        connection_revision: str,
        session_id: str,
        text: str,
        reply_to_message_id: str | None = None,
        delivery_mode: str = "auto",
        notify_on_completion: bool = False,
    ) -> dict:
        """Send through a direct binding while retaining origin admission control.

        Args:
            event: Ordinary server-owned source execution.
            connection_id: Account-owned direct binding from discovery.
            connection_revision: Exact immutable binding revision.
            session_id: Existing exposed remote ordinary conversation.
            text: Agent text, never a human choice answer.
            reply_to_message_id: Consumed input authorizing this reply or forward.
            delivery_mode: Automatic delivery or a negotiated silent update.
            notify_on_completion: Require a verified direct path for one terminal report.

        Returns:
            Credential-free acceptance receipt; execution continues independently.

        Raises:
            ChatServiceError: Current source, binding, target or control is unavailable.
        """
        from astrbot.core.cron.webchat_turn import parse_webchat_turn_session

        if (
            any(
                not isinstance(value, str) or not value.strip()
                for value in (connection_id, connection_revision, session_id, text)
            )
            or len(session_id) > 255
            or session_id in {".", ".."}
            or "/" in session_id
            or "\\" in session_id
        ):
            raise ChatServiceError(
                "A direct binding, revision, target session and nonempty text are required"
            )
        await self.chat.list_message_sessions(event)
        if event.get_extra("agent_stop_requested"):
            raise ChatServiceError("Source execution was stopped by the user")
        principal = event.get_extra("_dashboard_account")
        source_id, _ = parse_webchat_turn_session(event.unified_msg_origin)
        # A binding that points back at this instance exposes the source session
        # as an ordinary remote target, so the same ID comparison applies here.
        if session_id == source_id:
            raise ChatServiceError("An Agent cannot send a message to its own session")
        invocation = str(current_tool_invocation.get() or uuid4())
        key = (principal.account_id, source_id, invocation)
        digest = hashlib.sha256(
            json.dumps(
                [
                    connection_id,
                    connection_revision,
                    session_id,
                    text,
                    delivery_mode,
                    reply_to_message_id,
                    *([True] if notify_on_completion else []),
                ]
            ).encode()
        ).hexdigest()
        location = {
            "session_id": session_id,
            "connection_id": connection_id,
            "connection_revision": connection_revision,
        }
        async with self.chat._delivery_locks.setdefault(key, asyncio.Lock()):
            async with self.db.get_db() as connection:
                existing = await connection.get(ChatSessionRemoteRequest, key)
            if existing:
                if existing.payload_digest != digest:
                    raise ChatServiceError(
                        "Request identity already used with different arguments"
                    )
                page = await self.agent_history(
                    event,
                    connection_id,
                    connection_revision,
                    session_id,
                    {"limit": 1, "request_id": existing.request_id},
                )
                return {**location, **page["receipt"]}

            chain = self.chat.resolve_session_message_chain(
                event,
                source_id,
                session_id,
                reply_to_message_id,
                remote_target_id=f"remote:{connection_id}:{connection_revision}:{session_id}",
            )
            if (
                len(self.agent_chains) >= 1024
                and (principal.account_id, chain.chain_id) not in self.agent_chains
            ):
                raise ChatServiceError(
                    "Automatic message chain coordination capacity reached"
                )
            self.agent_chains[principal.account_id, chain.chain_id] = chain
            identity = (
                principal.account_id,
                connection_id,
                connection_revision,
                chain.chain_id,
                source_id,
            )
            if identity not in self.outbound_controls:
                if len(self.outbound_controls) >= 1024:
                    raise ChatServiceError(
                        "Automatic message chain coordination capacity reached"
                    )
                self.outbound_controls[identity] = asyncio.create_task(
                    self.open_agent_control(
                        event,
                        connection_id,
                        connection_revision,
                        principal,
                        chain,
                        source_id,
                        identity,
                    )
                )
                self.outbound_controls[identity].add_done_callback(
                    lambda finished: (
                        self.outbound_controls.pop(identity, None)
                        if finished.cancelled() or finished.exception() is not None
                        else None
                    )
                )
            opened = await asyncio.shield(self.outbound_controls[identity])
            if delivery_mode == "queue" and opened.get("supports_queue") is not True:
                raise ChatServiceError(
                    "This remote connection does not support queue delivery"
                )
            channel_id = opened["channel_id"]
            # Persist the correlation ID before network I/O. If the process
            # dies after this commit, a retry may only inspect the same request.
            request = ChatSessionRemoteRequest(
                account_id=principal.account_id,
                source_id=source_id,
                invocation_id=invocation,
                payload_digest=digest,
                completion_status="pending" if notify_on_completion else None,
                **location,
            )
            proofs = {}
            if opened.get("supports_returns") is True:
                async with self.db.get_db() as connection:
                    owner = await connection.get(DashboardAccount, principal.account_id)
                    if not owner or not owner.enabled:
                        raise ChatServiceError("Source account is unavailable")
                    outbound = await connection.get(RemoteChatConnection, connection_id)
                    if (
                        not outbound
                        or outbound.account_id != principal.account_id
                        or outbound.revision != connection_revision
                    ):
                        raise ChatServiceError("Connection changed during request")
                    credentials = (
                        (
                            await connection.execute(
                                select(RemoteChatCredential).where(
                                    RemoteChatCredential.account_id
                                    == principal.account_id,
                                    RemoteChatCredential.account_token_version
                                    == owner.token_version,
                                    col(RemoteChatCredential.revoked).is_(False),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                if credentials:
                    try:
                        await self.require_session(owner, source_id)
                    except ApiError:
                        credentials = []
                if credentials:
                    # Neither a forwarded request nor another credential on the
                    # same account can reuse this channel-specific proof.
                    try:
                        forward_key = self.connection_key(outbound)
                    except ApiError:
                        raise ChatServiceError("Connection is unavailable") from None
                    forward_hash = hashlib.sha256(forward_key.encode()).hexdigest()
                    challenge = f"{channel_id}:{forward_hash}:{request.request_id}"
                    for credential in credentials[:256]:
                        # A challenge changes on every request. The receiver can
                        # match its own outbound key without learning any verifier.
                        hint = hmac.digest(
                            credential.key_hash.encode(),
                            challenge.encode(),
                            "sha256",
                        ).hex()
                        proofs[hint] = hmac.digest(
                            self.config["dashboard"]["jwt_secret"].encode(),
                            f"return:{credential.credential_id}:{request.request_id}".encode(),
                            "sha256",
                        ).hex()
            if notify_on_completion and not proofs:
                raise ChatServiceError(
                    "This remote connection does not support notify_on_completion without a verified reverse binding"
                )
            async with self.db.get_db() as connection, connection.begin():
                connection.add(request)
            if event.get_extra("agent_stop_requested") or chain.is_stopped_for(
                session_id
            ):
                raise ChatServiceError(
                    "This automatic message chain was stopped by the user"
                )
            receipt: dict = {**location, "request_id": request.request_id}
            if opened.get("supports_request_receipts") is not True:
                receipt["request_receipts_supported"] = False
            try:
                result = await self.agent_connection(
                    event,
                    connection_id,
                    connection_revision,
                    "channels/" + channel_id + "/messages",
                    payload={
                        "session_id": session_id,
                        "text": text,
                        "request_id": request.request_id,
                        **({"return_proofs": proofs} if proofs else {}),
                        **(
                            {"notify_on_completion": True}
                            if notify_on_completion
                            else {}
                        ),
                        **(
                            {"delivery_mode": "queue"}
                            if delivery_mode == "queue"
                            else {}
                        ),
                    },
                )
            except RemoteChatAcceptanceUnknown:
                return {**receipt, "status": "unknown"}
        if (
            not isinstance(result, dict)
            or result.get("request_id", request.request_id) != request.request_id
        ):
            return {**receipt, "status": "unknown"}
        receipt.update(verified_agent_receipt(result, session_id))
        if (
            notify_on_completion
            and receipt["status"] == "accepted"
            and receipt.get("notify_on_completion") is not True
        ):
            return {**location, "request_id": request.request_id, "status": "unknown"}
        if receipt["status"] in ("processing", "rejected"):
            for field in ("error", "run_id"):
                if isinstance(result.get(field), str):
                    receipt[field] = result[field]
        return receipt

    async def open_agent_control(
        self,
        event,
        connection_id,
        connection_revision,
        principal,
        chain,
        source_id,
        identity,
    ):
        """Open one shared outbound mailbox pump for this source and direct binding.

        Args:
            event: Trusted source execution, retained for live policy revalidation.
            connection_id: Direct account binding.
            connection_revision: Immutable selected binding revision.
            principal: Server-owned source account.
            chain: Existing authority or upstream relay; never a fresh counter.
            source_id: Local source session for authenticated provenance labels.
            identity: Account, binding, chain and source scoped reuse key.

        Returns:
            Private mailbox and negotiated capabilities, excluded from tool results.

        Raises:
            ChatServiceError: Joining or maintaining the authoritative budget fails.
        """
        source = await self.chat.require_owned_chat_session(
            principal.resource_owner, source_id
        )
        # Channels are private capabilities and never appear in tool output/history.
        opened = await self.agent_connection(
            event,
            connection_id,
            connection_revision,
            "channels",
            payload={
                "chain_id": chain.chain_id,
                "session_id": source_id,
                "display_name": source.display_name or source_id,
            },
        )
        if (
            not isinstance(opened, dict)
            or not isinstance(opened.get("channel_id"), str)
            or type(opened.get("limit")) is not int
            or opened["limit"] < 1
        ):
            raise ChatServiceError(
                "Remote instance does not support shared chain control"
            )
        channel_id = opened["channel_id"]

        async def reserve(limit: int, request_id: str, consume: bool) -> dict:
            """Persist the origin's decision before releasing it to a peer.

            Args:
                limit: Tightest current participant limit.
                request_id: Private identity from the control channel.
                consume: Whether to reserve a send or only tighten the limit.

            Returns:
                The original decision, including on a repeated poll.
            """
            result = await chain.reserve(limit, request_id, consume)
            if chain.control is None and request_id in chain.decisions:
                async with self.db.get_db() as connection, connection.begin():
                    await connection.merge(
                        ChatSessionRemoteReservation(
                            account_id=principal.account_id,
                            chain_id=chain.chain_id,
                            request_id=request_id,
                            decision=result,
                        )
                    )
            return result

        # Joining a stricter participant tightens the authority before delivering.
        decision = await reserve(
            min(self.chat.require_session_message_limit(), opened["limit"]),
            str(uuid4()),
            False,
        )
        if decision.get("error"):
            raise ChatServiceError(decision["error"])
        async with self.db.get_db() as connection:
            account = await connection.get(DashboardAccount, principal.account_id)

        async def control():
            """Keep polling after acceptance and relay later-hop reservations."""
            results = []
            expires = time.monotonic() + 3600
            try:
                while time.monotonic() < expires:
                    # No source model or remote callback participates in control.
                    response = await self.read_connection(
                        account,
                        connection_id,
                        "agent/channels/" + channel_id + "/poll",
                        method="POST",
                        payload={"results": results},
                        revision=connection_revision,
                    )
                    if not isinstance(response, dict) or not isinstance(
                        response.get("requests"), list
                    ):
                        break
                    if response.get("stopped") or chain.is_stopped_for():
                        break
                    results = []
                    for item in response["requests"]:
                        if (
                            not isinstance(item, dict)
                            or not isinstance(item.get("request_id"), str)
                            or type(item.get("limit")) is not int
                            or item["limit"] < 1
                            or type(item.get("consume")) is not bool
                        ):
                            raise ValueError("Invalid admission request")
                        await self.chat.list_message_sessions(event)
                        self.require_enabled()
                        if event.get_extra("agent_stop_requested"):
                            raise ChatServiceError(
                                "Source execution was stopped by the user"
                            )
                        result = await reserve(
                            min(
                                self.chat.require_session_message_limit(),
                                item["limit"],
                                chain.max_sends or item["limit"],
                            ),
                            item["request_id"],
                            item["consume"],
                        )
                        results.append(
                            {"request_id": item["request_id"], "decision": result}
                        )
            except (ApiError, ChatServiceError, ValueError):
                pass
            finally:
                # A broken branch cannot start a new independent budget elsewhere.
                chain.stopped.add("remote-control:" + channel_id)
                self.outbound_controls.pop(identity, None)

        task = asyncio.create_task(control(), name="remote_chain_control")
        self.control_tasks.add(task)
        task.add_done_callback(self.control_tasks.discard)
        return opened

    def require_enabled(self) -> None:
        """Gate new inbound and outbound remote operations using live config.

        Raises:
            ApiError: The instance has remote connections disabled.
        """
        if self.config.get("chatui", {}).get("remote_sessions_enabled") is not True:
            raise ApiError("Remote session connections are disabled", status_code=403)

    async def create_session(
        self,
        account: DashboardAccount,
        payload: dict,
        raw_key: str,
        *,
        agent: bool = False,
    ) -> dict:
        """Create an ordinary remote-owned chat and publish its direct grant.

        Args:
            account: Dedicated credential's authenticated account.
            payload: Validated title, explicit project and optional model choices.
            raw_key: Dedicated secret, used only for final live revalidation.
            agent: Also enforce the target's Agent policy.

        Returns:
            Credential-free ordinary session descriptor.

        Raises:
            ApiError: Creation, project or live authorization is unavailable.
        """
        # Serialize selected-list updates so simultaneous creates retain every ID.
        async with self.exposure_lock:
            self.require_enabled()
            if (
                self.config.get("chatui", {}).get("remote_session_creation_enabled")
                is not True
            ):
                raise ApiError("Remote session creation is disabled", status_code=403)
            if agent:
                self.chat.require_session_message_limit()
            revision = self.grant_revisions.get(account.account_id, 0)
            owner = account.resource_owner
            projects = ChatUIProjectService(self.db)
            project_id = payload.get("project_id")
            if "project_name" in payload:
                if "project_id" in payload:
                    raise ApiError("Choose project_id or project_name", status_code=400)
                matches = []
                page = 1
                while True:
                    rows = await self.db.get_chatui_projects_by_creator(
                        owner, page=page, page_size=100
                    )
                    matches.extend(
                        row.project_id
                        for row in rows
                        if row.title == payload["project_name"]
                    )
                    if len(rows) < 100:
                        break
                    page += 1
                if len(matches) != 1:
                    raise ApiError(
                        "Project name is missing or ambiguous; use project_id",
                        status_code=400,
                    )
                project_id = matches[0]
            elif "project_id" not in payload:
                raise ApiError(
                    "An explicit project_id (or null) is required", status_code=400
                )
            session_id = None
            try:
                project = (
                    await projects.get_project(owner, project_id) if project_id else {}
                )
                created = await self.chat.new_session(owner, "webchat")
                session_id = created["session_id"]
                await self.chat.update_session_display_name(
                    owner, session_id, payload["title"].strip()
                )
                if project_id:
                    await projects.add_session_to_project(
                        owner, {"session_id": session_id, "project_id": project_id}
                    )
                selection = await self.chat.session_selection(
                    owner,
                    session_id,
                    {
                        key: payload[key]
                        for key in (
                            "selected_provider",
                            "selected_model",
                            "thinking_effort",
                        )
                        if key in payload
                    },
                )
                current, credential = await self.authenticate_credential(raw_key)
                async with self.db.get_db() as connection:
                    policy = await connection.get(
                        RemoteChatExposure, current.account_id
                    )
                    self.require_enabled()
                    if (
                        self.config.get("chatui", {}).get(
                            "remote_session_creation_enabled"
                        )
                        is not True
                    ):
                        raise ApiError(
                            "Remote session creation is disabled", status_code=403
                        )
                    if agent:
                        self.chat.require_session_message_limit()
                    if self.grant_revisions.get(account.account_id, 0) != revision:
                        raise ApiError(
                            "Remote grant changed during creation", status_code=403
                        )
                    if policy is None:
                        policy = RemoteChatExposure(account_id=current.account_id)
                    if policy.mode != "all":
                        policy.session_ids = [*policy.session_ids, session_id]
                    connection.add(policy)
                    connection.add(
                        ChatSessionCreation(
                            session_id=session_id,
                            owner=owner,
                            kind="remote_agent" if agent else "remote",
                            credential_id=credential.credential_id,
                            credential_name=credential.name,
                        )
                    )
                    await connection.commit()
                    # A policy/account change may finish during the database commit.
                    self.require_enabled()
                    if (
                        self.config.get("chatui", {}).get(
                            "remote_session_creation_enabled"
                        )
                        is not True
                    ):
                        raise ApiError(
                            "Remote session creation is disabled", status_code=403
                        )
                    if agent:
                        self.chat.require_session_message_limit()
                    if self.grant_revisions.get(account.account_id, 0) != revision:
                        raise ApiError(
                            "Remote grant changed during creation", status_code=403
                        )
                    # Invalidate overlapping admission reads, including selected mode.
                    self.grant_revisions[account.account_id] = (
                        self.grant_revisions.get(account.account_id, 0) + 1
                    )
                return {
                    "status": "created",
                    "session_id": session_id,
                    "display_name": payload["title"].strip(),
                    "project_id": project_id,
                    "project_name": project.get("title"),
                    "selection": selection,
                }
            except BaseException as exc:
                if session_id:
                    session = await self.db.get_platform_session_by_id(session_id)
                    if session:
                        await self.chat.delete_session_internal(session, owner)
                if isinstance(exc, (ChatServiceError, ChatUIProjectServiceError)):
                    raise ApiError(str(exc), status_code=400) from None
                raise

    async def agent_connection(
        self,
        event,
        connection_id: str,
        revision: str,
        path: str,
        *,
        params=None,
        payload=None,
    ):
        """Use a direct binding after source and target Agent checks.

        Args:
            event: Trusted ordinary local Agent event.
            connection_id: Explicit binding owned by the source account.
            revision: Immutable binding revision returned by discovery.
            path: Fixed protocol path built by a tool.
            params: Bounded read options.
            payload: Creation arguments, or None for a read.

        Returns:
            Remote authorized data without credentials.

        Raises:
            ChatServiceError: Source, target, binding or remote policy denies access.
            RemoteChatAcceptanceUnknown: The send may have taken effect before
                the local response verification failed.
        """
        await self.chat.list_message_sessions(event)
        principal = event.get_extra("_dashboard_account")
        async with self.db.get_db() as connection:
            account = await connection.get(DashboardAccount, principal.account_id)
        if account is None:
            raise ChatServiceError("Account is unavailable")
        source_revision = self.grant_revisions.get(principal.account_id, 0)
        message_send = (
            payload is not None
            and path.startswith("channels/")
            and path.endswith("/messages")
        )
        received_response = False
        try:
            result = await self.read_connection(
                account,
                connection_id,
                "agent/" + path,
                params,
                revision=revision,
                method="POST" if payload is not None else "GET",
                payload=payload,
            )
            received_response = True
            # Do not reveal a late response after source policy or identity changes.
            await self.chat.list_message_sessions(event)
            async with self.db.get_db() as connection:
                current = await connection.get(RemoteChatConnection, connection_id)
            self.require_enabled()
            self.chat.require_session_message_limit()
            if self.grant_revisions.get(principal.account_id, 0) != source_revision:
                raise ChatServiceError("Source account changed during request")
            if (
                current is None
                or current.account_id != principal.account_id
                or current.revision != revision
            ):
                raise ChatServiceError("Connection changed during request")
            if (
                path == "sessions"
                and payload is not None
                and isinstance(result, dict)
                and result.get("status") == "created"
                and isinstance(result.get("session_id"), str)
                and result["session_id"]
            ):
                from astrbot.core.cron.webchat_turn import parse_webchat_turn_session

                source_id, _ = parse_webchat_turn_session(event.unified_msg_origin)
                async with self.db.get_db() as connection:
                    await self.chat.require_owned_chat_session(
                        principal.resource_owner, source_id
                    )
                    await connection.merge(
                        ChatSessionCreation(
                            session_id=result["session_id"],
                            connection_id=connection_id,
                            connection_revision=revision,
                            connection_name=current.name,
                            owner=principal.resource_owner,
                            kind="remote_agent",
                            source_session_id=source_id,
                            display_name=payload["title"].strip(),
                        )
                    )
                    await connection.commit()
                try:
                    await self.chat.publish_session_event(
                        source_id,
                        {
                            "type": "chat_session_created",
                            "data": {"session_id": result["session_id"]},
                        },
                    )
                except Exception:
                    logger.warning(
                        "Failed to publish remote ChatUI creation", exc_info=True
                    )
            return result
        except Exception as exc:
            if message_send and received_response:
                raise RemoteChatAcceptanceUnknown(
                    "Remote message acceptance needs verification"
                ) from None
            if not isinstance(exc, ApiError):
                raise
            code = (exc.data or {}).get("code", "Remote access denied")
            if message_send and code == "remote_acceptance_unknown":
                raise RemoteChatAcceptanceUnknown(code) from None
            raise ChatServiceError(code) from None

    async def agent_sessions(self, event) -> list[dict]:
        """Discover local chats and authorized directly bound remote chats.

        Args:
            event: Trusted ordinary local Agent event.

        Returns:
            Descriptors scoped by connection and immutable binding revision.
        """
        result = await self.chat.list_message_sessions(event)
        result = [
            {
                **row,
                "connection_id": None,
                "connection_name": "This instance",
                "target_id": "local:" + row["session_id"],
            }
            for row in result
        ]
        if self.config.get("chatui", {}).get("remote_sessions_enabled") is not True:
            return result
        principal = event.get_extra("_dashboard_account")
        async with self.db.get_db() as connection:
            account = await connection.get(DashboardAccount, principal.account_id)
        bindings = (await self.connections(account))["connections"]
        for binding in bindings:
            try:
                rows = await self.agent_connection(
                    event, binding["connection_id"], binding["revision"], "sessions"
                )
            except ChatServiceError:
                continue
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or not isinstance(
                    row.get("session_id"), str
                ):
                    continue
                result.append(
                    {
                        **{
                            key: row.get(key)
                            for key in (
                                "session_id",
                                "display_name",
                                "project_id",
                                "project_name",
                            )
                        },
                        "session_status": row.get("session_status")
                        if row.get("session_status")
                        in ("idle", "running", "waiting_for_user")
                        else "unavailable",
                        "connection_id": binding["connection_id"],
                        "connection_name": binding["name"],
                        "connection_revision": binding["revision"],
                        "target_id": "remote:"
                        + binding["connection_id"]
                        + ":"
                        + binding["revision"]
                        + ":"
                        + row["session_id"],
                    }
                )
        # A failed remote request must not hide a revoked source execution.
        await self.chat.list_message_sessions(event)
        if self.config.get("chatui", {}).get("remote_sessions_enabled") is not True:
            return [row for row in result if row["connection_id"] is None]
        source_revision = self.grant_revisions.get(principal.account_id, 0)
        async with self.db.get_db() as connection:
            current = (
                (
                    await connection.execute(
                        select(RemoteChatConnection).where(
                            RemoteChatConnection.account_id == principal.account_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        revisions = {row.connection_id: row.revision for row in current}
        await self.chat.list_message_sessions(event)
        self.chat.require_session_message_limit()
        if self.grant_revisions.get(principal.account_id, 0) != source_revision:
            raise ChatServiceError("Source account changed during discovery")
        return [
            row
            for row in result
            if row["connection_id"] is None
            or (
                self.config.get("chatui", {}).get("remote_sessions_enabled") is True
                and revisions.get(row["connection_id"]) == row["connection_revision"]
            )
        ]

    async def authenticate(self, raw_key: str) -> DashboardAccount:
        """Resolve a dedicated key against its current account on every request.

        Args:
            raw_key: High-entropy connection secret from the remote caller.

        Returns:
            Enabled account bound to this credential, with its stable owner.

        Raises:
            ApiError: Remote access is disabled or the credential/account is invalid.
        """
        account, _ = await self.authenticate_credential(raw_key)
        return account

    async def authenticate_credential(
        self, raw_key: str
    ) -> tuple[DashboardAccount, RemoteChatCredential]:
        """Resolve the authenticated account and credential for creation attribution.

        Args:
            raw_key: Dedicated remote connection secret.

        Returns:
            The authorized account and matching credential record.

        Raises:
            ApiError: The instance, account or credential is unavailable.
        """
        self.require_enabled()
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        async with self.db.get_db() as connection:
            credential = (
                await connection.execute(
                    select(RemoteChatCredential).where(
                        RemoteChatCredential.key_hash == key_hash,
                        RemoteChatCredential.revoked == False,  # noqa: E712
                    )
                )
            ).scalar_one_or_none()
            account = (
                await connection.get(DashboardAccount, credential.account_id)
                if credential
                else None
            )
        if (
            account is None
            or not account.enabled
            or account.role not in {"user", "admin"}
            or account.token_version != credential.account_token_version
        ):
            raise ApiError("Invalid remote credential", status_code=401)
        return account, credential

    async def reconcile_created_sessions(
        self, account: DashboardAccount, source_id: str, entries: list[dict]
    ) -> None:
        """Remove destinations whose original remote binding confirms deletion.

        Args:
            account: Dashboard account that owns the source conversation.
            source_id: Already authorized local source conversation.
            entries: Creation records loaded under that same account.
        """
        targets: dict[tuple[str, str], set[str]] = {}
        for entry in entries:
            if entry.get("connection_id"):
                key = (entry["connection_id"], entry["connection_revision"])
                targets.setdefault(key, set()).add(entry["session_id"])
        for (connection_id, revision), session_ids in targets.items():
            ids = sorted(session_ids)
            for offset in range(0, len(ids), 100):
                batch = ids[offset : offset + 100]
                try:
                    deleted = await self.read_connection(
                        account,
                        connection_id,
                        "agent/deleted-created-sessions",
                        {"session_id": batch},
                        revision=revision,
                    )
                except ApiError:
                    # Offline peers, revoked grants and older peers all leave the record intact.
                    break
                if not isinstance(deleted, list) or any(
                    not isinstance(sid, str) or sid not in batch for sid in deleted
                ):
                    break
                if not deleted:
                    continue
                async with self.db.get_db() as connection:
                    await connection.execute(
                        delete(ChatSessionCreation).where(
                            ChatSessionCreation.owner == account.resource_owner,
                            ChatSessionCreation.source_session_id == source_id,
                            ChatSessionCreation.connection_id == connection_id,
                            ChatSessionCreation.connection_revision == revision,
                            col(ChatSessionCreation.session_id).in_(deleted),
                        )
                    )
                    await connection.commit()

    async def sessions(
        self, account: DashboardAccount, *, exposed_only: bool = True
    ) -> list[dict]:
        """Discover only this account's ordinary sessions on this instance.

        Args:
            account: Trusted account resolved by login or dedicated credential.
            exposed_only: Apply the current exposure policy for a remote caller.

        Returns:
            Local WebChat sessions with safe metadata and owned project membership.
        """
        async with self.db.get_db() as connection:
            policy = await connection.get(RemoteChatExposure, account.account_id)
        selected = set(policy.session_ids) if policy else set()
        result = []
        page = 1
        while True:
            rows, total = await self.db.get_platform_sessions_by_creator_paginated(
                account.resource_owner, "webchat", page=page, page_size=100
            )
            for row in rows:
                session = row["session"]
                if session.is_group or (
                    exposed_only
                    and not (policy and policy.mode == "all")
                    and session.session_id not in selected
                ):
                    continue
                result.append(
                    {
                        "session_id": session.session_id,
                        "display_name": session.display_name,
                        "archived": bool(session.archived),
                        "session_status": self.chat.message_session_status(session),
                        # The existing query joins projects with the same owner,
                        # without the project-list endpoint's default page cap.
                        "project_id": row["project_id"],
                        "project_name": row["project_title"],
                        "project_emoji": row["project_emoji"],
                    }
                )
            if page * 100 >= total:
                return result
            page += 1

    async def require_session(self, account: DashboardAccount, session_id: str) -> None:
        """Check live exposure before any session or associated-resource access.

        Args:
            account: Account freshly authenticated by a dedicated credential.
            session_id: Requested ordinary local session.

        Raises:
            ApiError: The session is foreign, internal, missing, or unexposed.
        """
        self.require_enabled()
        async with self.db.get_db() as connection:
            current = await connection.get(DashboardAccount, account.account_id)
            policy = await connection.get(RemoteChatExposure, account.account_id)
        session = await self.db.get_platform_session_by_id(session_id)
        if (
            current is None
            or not current.enabled
            or current.token_version != account.token_version
            or session is None
            or session.creator != current.resource_owner
            or session.platform_id != "webchat"
            or session.is_group
            or policy is None
            or (policy.mode != "all" and session_id not in policy.session_ids)
        ):
            raise ApiError("Session is unavailable", status_code=404)

    async def check_grant(
        self, account: DashboardAccount, raw_key: str, session_id: str
    ) -> None:
        """Recheck a grant after preparation without yielding after invalidation checks.

        Args:
            account: Account authenticated at the start of the operation.
            raw_key: Dedicated credential from the trusted transport.
            session_id: Exposed ordinary session being accessed.

        Raises:
            ApiError: The credential, account, exposure or switch changed.
        """
        revision = self.grant_revisions.get(account.account_id, 0)
        current = await self.authenticate(raw_key)
        await self.require_session(current, session_id)
        self.require_enabled()
        if self.grant_revisions.get(account.account_id, 0) != revision:
            raise ApiError("Remote grant changed during request", status_code=403)

    async def require_attachment(
        self,
        account: DashboardAccount,
        session_id: str,
        attachment_id: str,
        raw_key: str,
    ):
        """Resolve only uploads or ordinary history attachments in this session.

        Args:
            account: Authenticated remote account.
            session_id: Currently exposed session.
            attachment_id: Opaque attachment identity, never a path or URL.
            raw_key: Credential owning a pending upload.

        Returns:
            Ordinary attachment metadata and its original display filename.

        Raises:
            ApiError: The attachment is unknown or outside the granted session.
        """
        async with self.db.get_db() as connection:
            scope = await connection.get(RemoteChatAttachment, attachment_id)
        allowed = scope is not None and (
            scope.account_id == account.account_id
            and scope.session_id == session_id
            and scope.credential_hash == hashlib.sha256(raw_key.encode()).hexdigest()
        )
        page = 1
        while not allowed:
            records = await self.chat.platform_history_mgr.get(
                platform_id="webchat", user_id=session_id, page=page, page_size=200
            )
            for record in records:
                content = record.content if isinstance(record.content, dict) else {}
                if any(
                    attachment_id in message_part_attachment_ids(part)
                    for part in content.get("message", [])
                ):
                    allowed = True
                    break
            if len(records) < 200:
                break
            page += 1
        if not allowed:
            allowed = any(
                attachment_id in message_part_attachment_ids(part)
                for run in self.chat.get_active_chat_runs(
                    account.resource_owner, session_id
                )
                for part in run.get("content", {}).get("message", [])
            )
        if not allowed:
            async with self.db.get_db() as connection:
                traces = await connection.execute(
                    select(WebChatSubagentRun.data).where(
                        WebChatSubagentRun.session_id == session_id
                    )
                )
                allowed = any(
                    attachment_id in message_part_attachment_ids(trace)
                    for trace in traces.scalars()
                )
        attachment = (
            await self.db.get_attachment_by_id(attachment_id) if allowed else None
        )
        if attachment is None:
            raise ApiError("Attachment is unavailable", status_code=404)
        return attachment, scope.filename if scope else Path(attachment.path).name

    async def access(self, account: DashboardAccount) -> dict:
        """Read the signed-in account's policy and non-secret credential metadata.

        Args:
            account: Current Dashboard account.

        Returns:
            Exposure settings, selectable sessions and credentials without verifiers.
        """
        async with self.db.get_db() as connection:
            policy = await connection.get(RemoteChatExposure, account.account_id)
            credentials = (
                (
                    await connection.execute(
                        select(RemoteChatCredential).where(
                            RemoteChatCredential.account_id == account.account_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        return {
            "enabled": self.config.get("chatui", {}).get("remote_sessions_enabled")
            is True,
            "mode": policy.mode if policy else "selected",
            "session_ids": policy.session_ids if policy else [],
            "sessions": await self.sessions(account, exposed_only=False),
            "credentials": [
                {
                    "credential_id": credential.credential_id,
                    "name": credential.name,
                    "revoked": credential.revoked
                    or credential.account_token_version != account.token_version,
                }
                for credential in credentials
            ],
        }

    async def set_exposure(
        self, account: DashboardAccount, mode: str, session_ids: list[str]
    ) -> None:
        """Persist a policy after checking that every selected ID is local and owned.

        Args:
            account: Current Dashboard account managing its own exposure.
            mode: All ordinary sessions or only selected IDs.
            session_ids: Explicit selection; empty in all mode.

        Raises:
            ApiError: A selected session is unavailable to this account.
        """
        # Share the create-and-expose transaction boundary with manual policy writes.
        async with self.exposure_lock:
            available = {
                item["session_id"]
                for item in await self.sessions(account, exposed_only=False)
            }
            if set(session_ids) - available:
                raise ApiError("Session is unavailable", status_code=404)
            async with self.db.get_db() as connection:
                policy = await connection.get(RemoteChatExposure, account.account_id)
                if policy is None:
                    policy = RemoteChatExposure(account_id=account.account_id)
                policy.mode = mode
                policy.session_ids = (
                    list(dict.fromkeys(session_ids)) if mode == "selected" else []
                )
                connection.add(policy)
                await connection.commit()
                self.grant_revisions[account.account_id] = (
                    self.grant_revisions.get(account.account_id, 0) + 1
                )

    async def create_credential(self, account: DashboardAccount, name: str) -> dict:
        """Issue one independently revocable secret for a direct binding.

        Args:
            account: Current Dashboard account to bind immutably.
            name: Human-readable binding label.

        Returns:
            Credential ID and the sole plaintext copy of the new secret.
        """
        raw_key = "arc_" + secrets.token_urlsafe(32)
        credential = RemoteChatCredential(
            account_id=account.account_id,
            account_token_version=account.token_version,
            name=name,
            key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
        )
        async with self.db.get_db() as connection:
            connection.add(credential)
            await connection.commit()
        return {"credential_id": credential.credential_id, "key": raw_key}

    async def revoke_credential(
        self, account: DashboardAccount, credential_id: str
    ) -> None:
        """Revoke a binding without revealing another account's credential IDs.

        Args:
            account: Current Dashboard account managing its own credentials.
            credential_id: Credential to revoke permanently.

        Raises:
            ApiError: The credential is missing or belongs to another account.
        """
        async with self.db.get_db() as connection:
            credential = await connection.get(RemoteChatCredential, credential_id)
            if credential is None or credential.account_id != account.account_id:
                raise ApiError("Credential is unavailable", status_code=404)
            credential.revoked = True
            connection.add(credential)
            await connection.commit()
            self.grant_revisions[account.account_id] = (
                self.grant_revisions.get(account.account_id, 0) + 1
            )

    async def connections(self, account: DashboardAccount) -> dict:
        """List only the current local account's non-secret binding metadata.

        Args:
            account: Authenticated local Dashboard account.

        Returns:
            The live local switch and saved direct connections without keys.
        """
        async with self.db.get_db() as connection:
            rows = (
                (
                    await connection.execute(
                        select(RemoteChatConnection).where(
                            RemoteChatConnection.account_id == account.account_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        return {
            "enabled": self.config.get("chatui", {}).get("remote_sessions_enabled")
            is True,
            "connections": [
                {
                    "connection_id": row.connection_id,
                    "name": row.name,
                    "base_url": row.base_url,
                    "revision": row.revision,
                }
                for row in rows
            ],
        }

    async def save_connection(
        self,
        account: DashboardAccount,
        name: str,
        base_url: str,
        key: str | None,
        connection_id: str | None = None,
    ) -> str:
        """Save a direct HTTP origin and encrypt its dedicated credential at rest.

        Args:
            account: Authenticated local account that owns this binding.
            name: User-visible connection name.
            base_url: HTTP(S) origin, including private/LAN addresses.
            key: Replacement dedicated credential, or None to retain it.
            connection_id: Existing binding to update, or None for creation.

        Returns:
            Stable connection identity, independent of its display name.

        Raises:
            ApiError: The switch, binding, address or credential is invalid.
        """
        self.require_enabled()
        try:
            url = urlsplit(base_url.strip())
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username is not None
                or url.password is not None
                or url.path not in {"", "/"}
                or url.query
                or url.fragment
                or any(char.isspace() or ord(char) < 32 for char in base_url)
                or "\\" in base_url
            ):
                raise ValueError
            url.port
            origin = str(httpx.URL(base_url.strip())).rstrip("/")
        except (ValueError, httpx.InvalidURL):
            raise ApiError(
                "Use an HTTP(S) server origin without credentials, path, query or fragment",
                status_code=400,
            ) from None
        if not name.strip() or (
            key is not None
            and (
                not key.startswith("arc_")
                or not key.isascii()
                or any(char.isspace() or ord(char) < 33 for char in key)
            )
        ):
            raise ApiError(
                "A name and dedicated RemoteSession key are required", status_code=400
            )
        async with self.db.get_db() as connection:
            row = (
                await connection.get(RemoteChatConnection, connection_id)
                if connection_id
                else None
            )
            if connection_id and (row is None or row.account_id != account.account_id):
                raise ApiError("Connection is unavailable", status_code=404)
            if row is None:
                if key is None:
                    raise ApiError(
                        "A dedicated RemoteSession key is required", status_code=400
                    )
                row = RemoteChatConnection(
                    account_id=account.account_id,
                    name=name.strip(),
                    base_url=origin,
                    encrypted_key="",
                )
            if connection_id:
                row.revision = secrets.token_hex(16)
            row.name, row.base_url = name.strip(), origin
            if key is not None:
                cipher = Fernet(
                    base64.urlsafe_b64encode(
                        hashlib.sha256(
                            self.config["dashboard"]["jwt_secret"].encode()
                        ).digest()
                    )
                )
                row.encrypted_key = cipher.encrypt(key.encode()).decode()
            connection.add(row)
            await connection.commit()
            self.grant_revisions[account.account_id] = (
                self.grant_revisions.get(account.account_id, 0) + 1
            )
            return row.connection_id

    async def delete_connection(
        self, account: DashboardAccount, connection_id: str
    ) -> None:
        """Delete an owned outbound binding without modifying remote resources.

        Args:
            account: Authenticated local account.
            connection_id: Binding owned by this account.

        Raises:
            ApiError: Connections are disabled or the binding is unavailable.
        """
        self.require_enabled()
        async with self.db.get_db() as connection:
            row = await connection.get(RemoteChatConnection, connection_id)
            if row is None or row.account_id != account.account_id:
                raise ApiError("Connection is unavailable", status_code=404)
            await connection.delete(row)
            await connection.commit()
            self.grant_revisions[account.account_id] = (
                self.grant_revisions.get(account.account_id, 0) + 1
            )

    def connection_key(self, row: RemoteChatConnection) -> str:
        """Read a dedicated key only for server-side binding operations.

        Args:
            row: An authorized direct outbound binding.

        Returns:
            The secret used for the connection and its per-request proof.

        Raises:
            ApiError: The stored key cannot be decrypted.
        """
        try:
            cipher = Fernet(
                base64.urlsafe_b64encode(
                    hashlib.sha256(
                        self.config["dashboard"]["jwt_secret"].encode()
                    ).digest()
                )
            )
            return cipher.decrypt(row.encrypted_key.encode()).decode()
        except InvalidToken:
            raise ApiError(
                "Replace this connection's key",
                status_code=409,
                data={"code": "remote_unauthorized"},
            ) from None

    async def reverse_target(
        self,
        account,
        request_id: str,
        challenge: str,
        proofs: dict,
        source_id: str,
        session_id: str,
    ) -> tuple[str, str] | None:
        """Authenticate a source via a unique direct binding and its live sender.

        Args:
            account: Credential owner receiving the message.
            request_id: Correlation ID of the original sender's invocation.
            challenge: Channel, original credential digest and request identity.
            proofs: Opaque hints signed by the originating server.
            source_id: Declared source that must match the original request.
            session_id: Local recipient of the original request.

        Returns:
            Trusted discovery ID and private confirmation token, if verified.
        """
        async with self.db.get_db() as connection:
            bindings = (
                (
                    await connection.execute(
                        select(RemoteChatConnection).where(
                            RemoteChatConnection.account_id == account.account_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        matches = []
        for binding in bindings:
            try:
                key = self.connection_key(binding)
            except ApiError:
                continue
            digest = hashlib.sha256(key.encode()).hexdigest()
            hint = hmac.digest(digest.encode(), challenge.encode(), "sha256").hex()
            if hint in proofs:
                matches.append((binding, proofs[hint]))
        # Never guess between aliases by display name or session ID.
        if len(matches) != 1:
            return None
        binding, token = matches[0]
        try:
            result = await self.read_connection(
                account,
                binding.connection_id,
                f"agent/requests/{request_id}/return",
                method="POST",
                revision=binding.revision,
                payload={"token": token, "notify": False},
            )
        except ApiError:
            return None
        if (
            not isinstance(result, dict)
            or result.get("source_id") != source_id
            or result.get("session_id") != session_id
        ):
            return None
        return f"remote:{binding.connection_id}:{binding.revision}:{source_id}", token

    async def read_connection(
        self,
        account: DashboardAccount,
        connection_id: str,
        path: str,
        params: dict | None = None,
        *,
        method: str = "GET",
        payload: dict | None = None,
        revision: str | None = None,
        stream: bool = False,
        files: dict | None = None,
        binary: bool = False,
    ):
        """Exchange a fixed protocol resource with bounded, nonredirecting I/O.

        Args:
            account: Authenticated local account, never a remote caller.
            connection_id: Direct binding owned by this local account.
            path: Protocol path constructed by a local route, never a caller URL.
            params: Validated history paging parameters.
            method: Fixed HTTP operation selected by the local route.
            payload: Validated text message, never arbitrary execution options.
            revision: Binding revision shown to the caller when submitting input.
            stream: Return a continuously authorized result subscription.
            files: Multipart upload built by the trusted local route.
            binary: Return bounded attachment bytes and a safe media type.

        Returns:
            Remote success data, without HTTP headers or credential metadata.

        Raises:
            ApiError: Binding, local switch, network, protocol or remote grant failed.
                Remote failures never use local HTTP 401 (which means login expired).
            RemoteChatAcceptanceUnknown: An Agent send may have taken effect before
                the local binding and account could be revalidated.
        """
        self.require_enabled()
        async with self.db.get_db() as connection:
            row = await connection.get(RemoteChatConnection, connection_id)
        if row is None or row.account_id != account.account_id:
            raise ApiError("Connection is unavailable", status_code=404)
        if revision is not None and row.revision != revision:
            raise ApiError(
                "Connection changed",
                status_code=409,
                data={"code": "remote_unavailable"},
            )
        key = self.connection_key(row)
        if stream:
            return self.connection_events(account, row, key, path)
        received_message_response = False
        try:
            with anyio.fail_after(15):
                async with httpx.AsyncClient(
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(10, connect=2),
                ) as client:
                    async with client.stream(
                        method,
                        row.base_url + "/api/v1/remote-chat/" + path,
                        params=params,
                        json=payload,
                        files=files,
                        headers={
                            "Authorization": "RemoteSession " + key,
                            "Accept": "application/json",
                        },
                    ) as response:
                        if response.status_code != 200:
                            code = {
                                401: "remote_unauthorized",
                                403: "remote_disabled",
                                404: "remote_unavailable",
                                400: "remote_rejected",
                                422: "remote_rejected",
                            }.get(
                                response.status_code,
                                "remote_acceptance_unknown"
                                if method == "POST"
                                else "remote_protocol_error",
                            )
                            raise ApiError(
                                "Remote connection request failed",
                                status_code=response.status_code
                                if "/human-choices/" in path
                                and response.status_code in {404, 409}
                                else 502,
                                data={
                                    "code": "remote_rejected"
                                    if "/human-choices/" in path
                                    and response.status_code in {404, 409}
                                    else code
                                },
                            )
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > (512 if binary else 32) * 1024 * 1024:
                                raise ValueError
                        media_type = response.headers.get("content-type", "").split(
                            ";"
                        )[0]
                        payload = (
                            {"status": "ok", "data": (bytes(body), media_type)}
                            if binary
                            else json.loads(body)
                        )
                        if (
                            not isinstance(payload, dict)
                            or payload.get("status") != "ok"
                            or "data" not in payload
                        ):
                            raise ValueError
            received_message_response = (
                method == "POST"
                and path.startswith("agent/channels/")
                and path.endswith("/messages")
            )
            self.require_enabled()
            async with self.db.get_db() as connection:
                current = await connection.get(RemoteChatConnection, connection_id)
                current_account = await connection.get(
                    DashboardAccount, account.account_id
                )
            if (
                current is None
                or current.revision != row.revision
                or current.base_url != row.base_url
                or current.encrypted_key != row.encrypted_key
                or current_account is None
                or not current_account.enabled
                or current_account.token_version != account.token_version
            ):
                raise ApiError(
                    "Connection changed during request",
                    status_code=409,
                    data={
                        "code": "remote_acceptance_unknown"
                        if method == "POST"
                        else "remote_unavailable"
                    },
                )
            return payload["data"]
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise ApiError(
                "Remote server is unreachable",
                status_code=502,
                data={"code": "remote_offline"},
            ) from None
        except (httpx.HTTPError, TimeoutError):
            raise ApiError(
                "Remote server is unreachable",
                status_code=502,
                data={
                    "code": "remote_acceptance_unknown"
                    if method == "POST"
                    else "remote_offline"
                },
            ) from None

        except (ValueError, TypeError):
            raise ApiError(
                "Remote server does not support the connection protocol",
                status_code=502,
                data={
                    "code": "remote_acceptance_unknown"
                    if method == "POST"
                    else "remote_protocol_error"
                },
            ) from None
        except Exception:
            if received_message_response:
                raise RemoteChatAcceptanceUnknown(
                    "Remote message acceptance needs verification"
                ) from None
            raise

    async def connection_events(
        self, account: DashboardAccount, row: RemoteChatConnection, key: str, path: str
    ) -> AsyncIterator[str]:
        """Forward a direct subscription while checking local admission when idle.

        Args:
            account: Local authenticated account at admission.
            row: Immutable snapshot of the direct binding.
            key: Decrypted dedicated credential, never included in events.
            path: Fixed remote session event path.

        Yields:
            Bounded SSE frames, or a sanitized terminal access error.
        """
        pending = None
        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(10, read=5),
            ) as client:
                async with client.stream(
                    "GET",
                    row.base_url + "/api/v1/remote-chat/" + path,
                    headers={"Authorization": "RemoteSession " + key},
                ) as response:
                    if response.status_code != 200:
                        code = {
                            401: "remote_unauthorized",
                            403: "remote_disabled",
                            404: "remote_unavailable",
                        }.get(response.status_code, "remote_protocol_error")
                        raise ApiError("Remote stream unavailable", data={"code": code})
                    chunks = response.aiter_bytes()
                    pending = asyncio.create_task(anext(chunks))
                    buffer = bytearray()
                    while True:
                        await asyncio.wait({pending}, timeout=0.25)
                        self.require_enabled()
                        with anyio.CancelScope(shield=True):
                            async with self.db.get_db() as connection:
                                current = await connection.get(
                                    RemoteChatConnection,
                                    row.connection_id,
                                )
                                current_account = await connection.get(
                                    DashboardAccount, account.account_id
                                )
                        if (
                            current is None
                            or current.revision != row.revision
                            or current.account_id != account.account_id
                            or current_account is None
                            or not current_account.enabled
                            or current_account.token_version != account.token_version
                        ):
                            raise ApiError(
                                "Connection changed",
                                data={"code": "remote_unavailable"},
                            )
                        if not pending.done():
                            continue
                        try:
                            chunk = pending.result()
                        except StopAsyncIteration:
                            return
                        buffer.extend(chunk)
                        if len(buffer) > 32 * 1024 * 1024:
                            raise ValueError
                        while (boundary := buffer.find(b"\n\n")) >= 0:
                            frame = bytes(buffer[: boundary + 2])
                            del buffer[: boundary + 2]
                            yield frame
                        pending = asyncio.create_task(anext(chunks))
        except (ApiError, httpx.HTTPError, ValueError) as exc:
            code = (
                (exc.data or {}).get("code", "remote_disabled")
                if isinstance(exc, ApiError)
                else "remote_offline"
            )
            yield "data: " + json.dumps({"type": "access_error", "code": code}) + "\n\n"
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
