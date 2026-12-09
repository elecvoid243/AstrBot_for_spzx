"""Tests for the ChatUI "parents only" sidebar tree edges.

2026-12-09: the sidebar folds a session under the session it was derived
from. Two edges feed that tree: a branch fork (session_branches) and an
agent-created session (chat_session_creations, kind=local_agent). Remote
creations carry no source session, so they must never become a tree edge.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrbot.core.db.po import ChatSessionCreation
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.dashboard.services.chat_service import ChatService


def _make_service(db: SQLiteDatabase) -> ChatService:
    """Build a ChatService over a real in-memory database."""
    core_lifecycle = SimpleNamespace(
        conversation_manager=Mock(),
        platform_message_history_manager=Mock(),
        umop_config_router=Mock(),
    )
    service = ChatService(Mock(), core_lifecycle)
    service.db = db
    return service


async def _add_agent_creation(
    db: SQLiteDatabase,
    session_id: str,
    source_session_id: str | None,
    kind: str = "local_agent",
) -> None:
    """Record one creation edge the way the service does."""
    async with db.get_db() as connection:
        connection.add(
            ChatSessionCreation(
                session_id=session_id,
                owner="alice",
                kind=kind,
                source_session_id=source_session_id,
            )
        )
        await connection.commit()


@pytest.mark.asyncio
async def test_branch_and_agent_children_fold_under_the_parent():
    """Both edge kinds name their parent, with the edge kind preserved."""
    db = SQLiteDatabase(":memory:")
    await db.initialize()
    try:
        parent = await db.create_platform_session(creator="alice")
        branch_child = await db.create_platform_session(creator="alice")
        agent_child = await db.create_platform_session(creator="alice")
        await db.upsert_session_branch_relation(
            branch_child.session_id, parent.session_id, 1
        )
        await _add_agent_creation(db, agent_child.session_id, parent.session_id)

        service = _make_service(db)
        rows = {
            row["session_id"]: row
            for row in await service.get_sessions("alice", "webchat")
        }

        assert rows[parent.session_id]["parent_session"] is None
        assert rows[agent_child.session_id]["parent_session"] == {
            "session_id": parent.session_id,
            "kind": "agent",
        }
        assert rows[branch_child.session_id]["parent_session"] == {
            "session_id": parent.session_id,
            "kind": "branch",
        }
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_remote_creation_is_not_a_tree_edge():
    """A remote-created session has no parent, so it stays top level."""
    db = SQLiteDatabase(":memory:")
    await db.initialize()
    try:
        session = await db.create_platform_session(creator="alice")
        await _add_agent_creation(
            db, session.session_id, None, kind="remote"
        )

        service = _make_service(db)
        rows = {
            row["session_id"]: row
            for row in await service.get_sessions("alice", "webchat")
        }

        assert rows[session.session_id]["parent_session"] is None
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_archived_child_is_dropped_from_the_tree():
    """A child hidden from the sidebar must not appear under its parent."""
    db = SQLiteDatabase(":memory:")
    await db.initialize()
    try:
        parent = await db.create_platform_session(creator="alice")
        child = await db.create_platform_session(creator="alice")
        await db.upsert_session_branch_relation(
            child.session_id, parent.session_id, 1
        )
        await db.update_platform_session(child.session_id, archived=1)

        service = _make_service(db)
        rows = {
            row["session_id"]: row
            for row in await service.get_sessions("alice", "webchat")
        }

        # The child is archived, so the list never shows it at all and the
        # parent carries no tree marker.
        assert child.session_id not in rows
        assert rows[parent.session_id]["parent_session"] is None
    finally:
        await db.engine.dispose()
