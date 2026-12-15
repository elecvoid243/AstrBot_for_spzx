"""Side chats share their parent workspace without inheriting its reply origin."""

import pytest

from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.workspace import resolve_run_workspace
from astrbot.dashboard.services.chat_service import build_thread_unified_msg_origin


@pytest.mark.asyncio
async def test_reject_side_chat_with_unrelated_quoted_message(tmp_path):
    """Reject invalid parent links even on a background request without a principal.

    Args:
        tmp_path: Temporary database location.
    """
    db = SQLiteDatabase(str(tmp_path / "side.db"))
    try:
        await db.initialize()
        parent = await db.create_platform_session("alice", platform_id="webchat")
        other = await db.create_platform_session("bob", platform_id="webchat")
        message = await db.insert_platform_message_history(
            "webchat", other.session_id, {"type": "bot"}
        )
        thread = await db.create_webchat_thread(
            "alice", parent.session_id, message.id, "checkpoint", "quote"
        )
        origin = build_thread_unified_msg_origin("alice", thread.thread_id)
        with pytest.raises(ValueError, match="Permission denied"):
            await resolve_run_workspace(origin, db)
    finally:
        await db.engine.dispose()
