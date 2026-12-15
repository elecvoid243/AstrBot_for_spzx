"""Recover accepted ordinary ChatUI messages before admitting new requests."""

from sqlalchemy import tuple_
from sqlmodel import col, select, update

from astrbot.builtin_stars.session_messages.tools import SessionMessageChain
from astrbot.core import logger
from astrbot.core.db.po import ChatSessionInboxMessage, ChatSessionRemoteReservation
from astrbot.dashboard.services.chat_service import ChatService, ChatServiceError


async def recover_session_inboxes(chat: ChatService) -> None:
    """Restore one shared budget per active chain and resume unsent inputs.

    Args:
        chat: Fresh Dashboard service with the ordinary WebChat adapter.
    """
    inbox = ChatSessionInboxMessage
    unsent = ("pending", "claimed")
    chains: dict[tuple[str, str], SessionMessageChain] = {}
    sessions: dict[str, None] = {}
    async with chat.db.get_db() as connection, connection.begin():
        # Consumption is certain, but a crash before the terminal write can
        # leave external effects without a verifiable execution result.
        await connection.execute(
            update(inbox)
            .where(
                col(inbox.status) == "consumed",
                col(inbox.processing_status).is_(None),
            )
            .values(processing_status="unknown")
        )
        try:
            limit = chat.require_session_message_limit()
        except ChatServiceError:
            # Re-enabling access must not revive work revoked during downtime.
            await connection.execute(
                update(inbox)
                .where(col(inbox.status).in_(unsent))
                .values(status="cancelled")
            )
            await connection.execute(
                update(inbox)
                .where(col(inbox.completion_status) == "pending")
                .values(completion_status="cancelled")
            )
            return

        # Include earlier deliveries for budget and participant recovery, but
        # never reconstruct tasks from history or replay provider dispatches.
        active = select(inbox.account_id, inbox.chain_id).where(
            col(inbox.status).in_(unsent)
        )
        rows = (
            (
                await connection.execute(
                    select(inbox)
                    .where(
                        tuple_(col(inbox.account_id), col(inbox.chain_id)).in_(active)
                    )
                    .order_by(col(inbox.session_id), col(inbox.sequence))
                )
            )
            .scalars()
            .all()
        )
        for row in rows:
            identity = (row.account_id, row.chain_id)
            if identity not in chains:
                chains[identity] = SessionMessageChain(chain_id=row.chain_id)
            chain = chains[identity]
            chain.sessions.update((row.source_id, row.session_id))
            chain.count = max(chain.count, row.chain_count)
            chain.max_sends = min(chain.max_sends or limit, row.chain_limit)
            if row.source.get("remote") and row.source.get("kind") != "completion":
                # Notifications are inert. Their direct grants are rechecked on consumption.
                # A dead control channel must never become a local authority.
                chain.stopped.add("remote-control:disconnected")
        # The authority can grant remote sends after its last local admission.
        # A lost acknowledgement cannot refund one of those reservations.
        reservations = (
            await connection.execute(
                select(ChatSessionRemoteReservation).where(
                    tuple_(
                        col(ChatSessionRemoteReservation.account_id),
                        col(ChatSessionRemoteReservation.chain_id),
                    ).in_(active)
                )
            )
        ).scalars()
        for reservation in reservations:
            chain = chains[reservation.account_id, reservation.chain_id]
            decision = reservation.decision
            chain.decisions[reservation.request_id] = decision
            chain.count = max(chain.count, decision["count"])
            chain.max_sends = min(chain.max_sends or limit, decision["limit"])
        for row in rows:
            if row.status not in unsent:
                continue
            chain = chains[row.account_id, row.chain_id]
            if chain.is_stopped_for(row.session_id):
                row.status = "failed"
                continue
            # A claim is recoverable only before prepare_session_inputs
            # commits 'unknown' at the provider boundary.
            row.status = "pending"
            row.chain_limit = min(row.chain_limit, limit)
            chat.pending_session_chains[row.message_id] = chain
            chat.session_message_chains.add(chain)
            sessions[row.session_id] = None

    await chat.retry_session_completions()
    for session_id in sessions:
        try:
            await chat.resume_session_inbox(session_id)
        except ChatServiceError:
            logger.warning("Failed to resume a ChatUI inbox", exc_info=True)
