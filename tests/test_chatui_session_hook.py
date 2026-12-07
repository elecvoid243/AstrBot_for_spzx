"""Tests for ChatUI session creation notifications."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.star.star_handler import EventType, star_handlers_registry


@pytest.mark.asyncio
async def test_chatui_session_hook_runs_after_commit(temp_db, monkeypatch):
    await temp_db.initialize()
    seen = []

    async def on_created(session_id, creator):
        saved = await temp_db.get_platform_session_by_id(session_id)
        seen.append((saved.session_id, creator))

    handler = SimpleNamespace(handler=on_created)
    monkeypatch.setattr(
        star_handlers_registry,
        "get_handlers_by_event_type",
        lambda event: (
            [handler] if event == EventType.OnChatUISessionCreatedEvent else []
        ),
    )
    session = await temp_db.create_platform_session("alice", "webchat")
    await temp_db.create_platform_session("alice", "other")
    assert seen == [(session.session_id, "alice")]


@pytest.mark.asyncio
async def test_chatui_session_hook_failure_does_not_undo_creation(temp_db, monkeypatch):
    await temp_db.initialize()
    failing = SimpleNamespace(handler=AsyncMock(side_effect=ValueError("failure")))
    succeeding = SimpleNamespace(handler=AsyncMock())
    monkeypatch.setattr(
        star_handlers_registry,
        "get_handlers_by_event_type",
        lambda event: [failing, succeeding],
    )
    session = await temp_db.create_platform_session("alice", "webchat")
    assert await temp_db.get_platform_session_by_id(session.session_id) is not None
    succeeding.handler.assert_awaited_once_with(session.session_id, "alice")
