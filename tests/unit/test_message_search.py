"""Unit tests for conversation_service.search_messages snippet generation."""

import pytest


def test_extract_plain_text_from_message():
    """Verify plain text extraction from OpenAI-style message content."""
    msg = {"role": "assistant", "content": "Hello world, this is a test message"}
    text_parts = []
    content = msg.get("content", "")
    if isinstance(content, str):
        text_parts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                text_parts.append(part.get("text", ""))
    result = " ".join(text_parts)
    assert result == "Hello world, this is a test message"


def test_snippet_generation():
    """Verify snippet generation with context around keyword."""
    text = "This is a long message with some content that contains the keyword we are searching for"
    keyword = "keyword"
    lower_text = text.lower()
    lower_kw = keyword.lower()
    pos = lower_text.find(lower_kw)
    assert pos >= 0
    ctx_len = 50
    start = max(0, pos - ctx_len)
    end = min(len(text), pos + len(keyword) + ctx_len)
    snippet = text[start:end]
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."
    assert "keyword" in snippet


def test_match_search_in_history():
    """Verify search finds keyword in history messages."""
    history = [
        {"role": "user", "content": "What is this language?"},
        {"role": "assistant", "content": "Python is a programming language"},
    ]
    keyword = "python"
    matches = []
    for idx, msg in enumerate(history):
        if msg.get("role") not in ("user", "assistant"):
            continue
        full_text = msg.get("content", "")
        if keyword.lower() in full_text.lower():
            matches.append({"message_index": idx, "role": msg.get("role")})
    assert len(matches) == 1
    assert matches[0]["message_index"] == 1


# --- search_messages alignment with the ChatUI read path --------------------


class _Record:
    """A platform-history row as the search reads it."""

    def __init__(self, row_id: int, content: dict) -> None:
        self.id = row_id
        self.content = content


def _search_service(history: list, total_rows: int):
    """Build a ConversationService whose history read returns the given rows."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from astrbot.dashboard.services.conversation_service import ConversationService

    core_lifecycle = SimpleNamespace(
        conversation_manager=Mock(), platform_message_history_manager=Mock()
    )
    service = ConversationService(Mock(), core_lifecycle)
    session = SimpleNamespace(
        session_id="s1",
        platform_id="webchat",
        display_name="Session one",
        updated_at=None,
    )
    service.db_helper.get_platform_sessions_by_creator_paginated = AsyncMock(
        return_value=([{"session": session}], 1)
    )
    service.platform_history_mgr.get = AsyncMock(return_value=history)
    service.platform_history_mgr.count = AsyncMock(return_value=total_rows)
    return service


@pytest.mark.asyncio
async def test_match_index_is_absolute_over_the_whole_history():
    """The match index counts from the session's first message.

    The read only returns the newest window of a session, so the enumerate
    index over that window is rebased onto the whole history before it
    becomes the match index. The frontend's data-message-index counts from
    the first message, so an unrebased index would land on a neighbouring
    message.
    """
    from astrbot.dashboard.services.conversation_service import (
        SEARCH_HISTORY_WINDOW,
    )

    # A full window means the session has older rows the read did not
    # return: the read covers the newest 1000 of the 1500 rows.
    history = [
        _Record(
            i + 1,
            {"type": "user", "message": [{"type": "plain", "text": "filler"}]},
        )
        for i in range(SEARCH_HISTORY_WINDOW - 1)
    ]
    history.append(
        _Record(
            1500,
            {"type": "user", "message": [{"type": "plain", "text": "needle here"}]},
        )
    )
    service = _search_service(history, total_rows=1500)

    result = await service.search_messages(
        q="needle", page=1, page_size=20, username="alice"
    )

    match = result["results"][0]["matches"][0]
    assert match["message_index"] == 1499
    assert match["message_id"] == 1500


@pytest.mark.asyncio
async def test_match_index_matches_the_row_order_when_fully_scanned():
    """A session that fits the scan window keeps its plain row order."""
    history = [
        _Record(1, {"type": "user", "message": [{"type": "plain", "text": "hello"}]}),
        _Record(
            2,
            {"type": "bot", "message": [{"type": "plain", "text": "a needle here"}]},
        ),
    ]
    service = _search_service(history, total_rows=2)

    result = await service.search_messages(
        q="needle", page=1, page_size=20, username="alice"
    )

    match = result["results"][0]["matches"][0]
    assert match["message_index"] == 1
    assert match["message_id"] == 2
    assert match["role"] == "assistant"


@pytest.mark.asyncio
async def test_match_finds_the_thinking_text():
    """A hit inside the reasoning is reported with its own record id."""
    history = [
        _Record(
            7,
            {
                "type": "bot",
                "message": [
                    {"type": "think", "think": "pondering the needle"},
                    {"type": "plain", "text": "final answer"},
                ],
            },
        )
    ]
    service = _search_service(history, total_rows=1)

    result = await service.search_messages(
        q="needle", page=1, page_size=20, username="alice"
    )

    match = result["results"][0]["matches"][0]
    assert match["message_index"] == 0
    assert match["message_id"] == 7
    assert "needle" in match["snippet"]
