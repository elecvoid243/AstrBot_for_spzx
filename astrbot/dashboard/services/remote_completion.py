"""Return one verified processing outcome over a separately authorized binding."""

import asyncio
import time
from urllib.parse import quote

from sqlmodel import col, select, update

from astrbot.builtin_stars.session_messages.tools import (
    AgentMessageSource,
    SessionMessageChain,
)
from astrbot.core import logger
from astrbot.core.db.po import (
    ChatSessionInboxMessage,
    ChatSessionRemoteRequest,
    DashboardAccount,
    RemoteChatConnection,
    RemoteChatCredential,
)
from astrbot.core.utils.webchat_access import DashboardPrincipal
from astrbot.dashboard.responses import ApiError
from astrbot.dashboard.services.chat_service import ChatServiceError, SessionInboxFull
from astrbot.dashboard.services.remote_chat_service import (
    RemoteChatService,
    verified_agent_receipt,
)


def schedule_return_retries(
    service: RemoteChatService,
    account_id: str,
    credential_id: str,
) -> None:
    """Coalesce pending returns after an outage, restart or authenticated reconnect.

    Args:
        service: Worker's direct connection service.
        account_id: Account that accepted the original task.
        credential_id: Original inbound grant to revalidate before each return.
    """
    scope = (account_id, credential_id)
    if service.return_retry_at.get(scope, 0) > time.monotonic():
        return
    service.return_retry_at[scope] = float("inf")

    async def retry():
        """Bound automatic attempts and leave unconfirmed rows durable."""
        inbox = ChatSessionInboxMessage
        try:
            for delay in (1, 5, 30, 120, 600):
                await asyncio.sleep(delay)
                async with service.db.get_db() as db:
                    items = (
                        (
                            await db.execute(
                                select(inbox)
                                .where(
                                    inbox.account_id == account_id,
                                    col(inbox.request_id).startswith(
                                        f"remote:{credential_id}:"
                                    ),
                                    inbox.completion_status == "pending",
                                    inbox.status == "consumed",
                                    col(inbox.processing_status).in_(
                                        ("completed", "failed", "cancelled")
                                    ),
                                )
                                .order_by(col(inbox.input_message_id))
                                .limit(8)
                            )
                        )
                        .scalars()
                        .all()
                    )
                if not items:
                    service.return_retry_at.pop(scope, None)
                    return
                for item in items:
                    await send_remote_completion(service, item)
        except asyncio.CancelledError:
            service.return_retry_at.pop(scope, None)
            raise
        except Exception:
            logger.warning("Remote completion retry remains pending")
        # Later authenticated activity can rearm a dormant batch. Control polls
        # alone cannot extend an outage into an unlimited retry loop.
        service.return_retry_at[scope] = time.monotonic() + 60

    task = asyncio.create_task(retry(), name="remote_completion_retry")
    service.control_tasks.add(task)
    task.add_done_callback(service.control_tasks.discard)


async def send_remote_completion(
    service: RemoteChatService, item: ChatSessionInboxMessage
) -> None:
    """Signal a committed terminal result without transmitting its contents.

    Args:
        service: Worker instance's authorized connection service.
        item: Original consumed message with a durable notification obligation.
    """
    route = item.remote_return or {}
    if not route.get("token") or not route.get("target_id"):
        return
    _, connection_id, revision, source = route["target_id"].split(":", 3)
    _, credential_id, request_id = item.request_id.split(":", 2)
    outcome = "pending"
    try:
        for attempt in range(2):
            try:
                async with service.db.get_db() as db:
                    owner = await db.get(DashboardAccount, item.account_id)
                    credential = await db.get(RemoteChatCredential, credential_id)
                    current = await db.get(ChatSessionInboxMessage, item.message_id)
                if (
                    not current
                    or current.completion_status != "pending"
                    or source != item.source_id
                    or not owner
                    or not owner.enabled
                    or not credential
                    or credential.account_id != owner.account_id
                    or credential.revoked
                    or credential.account_token_version != owner.token_version
                ):
                    outcome = "cancelled"
                    break
                service.chat.require_session_message_limit()
                await service.require_session(owner, item.session_id)
                response = await service.read_connection(
                    owner,
                    connection_id,
                    f"agent/requests/{request_id}/return",
                    revision=revision,
                    method="POST",
                    payload={"token": route["token"], "notify": True},
                )
                if isinstance(response, dict) and response.get("status") in (
                    "queued",
                    "cancelled",
                ):
                    outcome = response["status"]
                break
            except ApiError as exc:
                if (exc.data or {}).get("code") in (
                    "remote_acceptance_unknown",
                    "remote_offline",
                ):
                    # Replay only the idempotent signal. Recovery can retry a
                    # still-pending obligation after the worker is restarted.
                    if not attempt:
                        continue
                else:
                    outcome = "cancelled"
                break
            except ChatServiceError:
                outcome = "cancelled"
                break
        if outcome != "pending":
            async with service.db.get_db() as db, db.begin():
                await db.execute(
                    update(ChatSessionInboxMessage)
                    .where(
                        col(ChatSessionInboxMessage.message_id) == item.message_id,
                        col(ChatSessionInboxMessage.completion_status) == "pending",
                    )
                    .values(completion_status=outcome)
                )
    except Exception:
        logger.warning("Remote completion acknowledgement remains pending")
        outcome = "pending"
    if outcome == "pending":
        schedule_return_retries(service, item.account_id, credential_id)


async def check_remote_completion(
    service: RemoteChatService,
    account: DashboardAccount,
    source_id: str,
    credential_id: str,
    connection_id: str,
    revision: str,
) -> None:
    """Revalidate both local grants for an incoming notification.

    Args:
        service: Requester's connection service.
        account: Original sender's account.
        source_id: Original requesting conversation.
        credential_id: Reverse credential proven by the worker.
        connection_id: Original binding to the worker.
        revision: Immutable binding revision.

    Raises:
        ApiError: A credential, session or binding is no longer authorized.
        ChatServiceError: Agent messaging is disabled.
    """
    await service.require_session(account, source_id)
    async with service.db.get_db() as db:
        credential = await db.get(RemoteChatCredential, credential_id)
        binding = await db.get(RemoteChatConnection, connection_id)
    service.chat.require_session_message_limit()
    if (
        not credential
        or credential.revoked
        or credential.account_id != account.account_id
        or credential.account_token_version != account.token_version
        or not binding
        or binding.account_id != account.account_id
        or binding.revision != revision
    ):
        raise ApiError("Return authorization changed", status_code=403)


async def receive_remote_completion(
    service: RemoteChatService,
    account: DashboardAccount,
    credential: RemoteChatCredential,
    original: ChatSessionRemoteRequest,
) -> dict:
    """Read the outcome on the original binding and atomically queue it once.

    Args:
        service: Requester's connection service.
        account: Account authenticated on the independent return binding.
        credential: Live direct credential matching the request-specific proof.
        original: Persisted outbound request owned by this account.

    Returns:
        Delivery acknowledgement with no user content or history identifiers.

    Raises:
        ApiError: The original grant was revoked or its outcome cannot be verified.
        ChatServiceError: An admission or access check failed.
    """
    chat = service.chat
    key = ("completion", original.request_id)
    async with chat._delivery_locks.setdefault(key, asyncio.Lock()):
        async with service.db.get_db() as db:
            status = await db.scalar(
                select(ChatSessionRemoteRequest.completion_status).where(
                    ChatSessionRemoteRequest.request_id == original.request_id
                )
            )
        if status != "pending":
            return {"status": "queued" if status == "queued" else "cancelled"}
        revision = chat.session_message_stop_revisions.get(original.source_id, 0)
        page = await service.read_connection(
            account,
            original.connection_id,
            "agent/sessions/" + quote(original.session_id, safe="") + "/history",
            revision=original.connection_revision,
            params={"request_id": original.request_id, "snapshot": True},
        )
        raw = page.get("receipt") if isinstance(page, dict) else None
        if (
            not isinstance(page, dict)
            or not isinstance(raw, dict)
            or raw.get("request_id") != original.request_id
            or page.get("session_id") != original.session_id
            or page.get("supports_session_wait") is not True
        ):
            raise ApiError("Unable to verify remote completion", status_code=409)
        receipt = verified_agent_receipt(raw, original.session_id)
        if (
            receipt["status"] != "accepted"
            or not receipt.get("notify_on_completion")
            or receipt.get("inbox_status") != "consumed"
            or not receipt.get("processing_run_id")
            or receipt.get("processing_status")
            not in ("completed", "failed", "cancelled")
        ):
            raise ApiError("Remote processing is not confirmed", status_code=409)
        report = {
            name: receipt[name]
            for name in (
                "message_id",
                "processing_run_id",
                "processing_status",
                "result_message_id",
            )
        }
        if report["processing_status"] == "failed":
            report["error"] = (
                "The processing run failed. Check the worker's history for details."
            )

        async def check_grant():
            await check_remote_completion(
                service,
                account,
                original.source_id,
                credential.credential_id,
                original.connection_id,
                original.connection_revision,
            )

        source = AgentMessageSource(
            DashboardPrincipal(
                account.account_id,
                account.resource_owner,
                account.role,
                account.username,
            ),
            original.session_id,
            original.session_id,
            SessionMessageChain(
                count=chat.require_session_message_limit(),
                max_sends=chat.require_session_message_limit(),
            ),
            target_stop_revision=revision,
            remote_source={
                "account_id": "remote-peer",
                "login_name": "Remote Agent",
                "session_id": original.session_id,
                "display_name": original.session_id,
                "remote": True,
                "connection_name": credential.name,
                "instance_name": credential.name,
            },
            trusted_target_id=f"remote:{original.connection_id}:{original.connection_revision}:{original.session_id}",
            return_credential_id=credential.credential_id,
            request_id=f"completion:{original.request_id}",
            delivery_mode="queue",
            completion=report,
        )
        try:
            await chat.build_chat_stream(
                account.resource_owner,
                {
                    "session_id": original.source_id,
                    "message": f"Processing {report['processing_status']}. This outcome does not certify task success.",
                },
                admission_check=check_grant,
                agent_source=source,
            )
        except SessionInboxFull:
            return {"status": "pending"}
        return {"status": "queued"}
