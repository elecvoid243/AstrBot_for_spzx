"""Tests for the ChatUI next-step suggestion (ChatService)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.dashboard.services.chat_service import (
    NEXT_STEP_SUGGESTION_INSTRUCTION,
    NEXT_STEP_SUGGESTION_MAX_CHARS,
    NEXT_STEP_SUGGESTION_VERSION,
    ChatService,
    ChatServiceError,
    _clip_head_tail,
    normalize_next_step_suggestion,
    parse_next_step_suggestion,
)

SESSION_ID = "session-1"


def _record(role: str, text: str):
    """One stored history record in the shape the service reads."""
    return SimpleNamespace(
        content={"type": role, "message": [{"type": "plain", "text": text}]}
    )


def _provider(
    answer: str = "<next_step>Run the backend tests</next_step>",
) -> SimpleNamespace:
    return SimpleNamespace(
        text_chat=AsyncMock(
            return_value=SimpleNamespace(completion_text=answer),
        )
    )


def _make_service(*, records=None, provider=None) -> ChatService:
    """Build a ChatService whose model and history are stubbed out."""
    db = Mock()
    db.get_platform_message_history = AsyncMock(
        return_value=(
            records
            if records is not None
            else [_record("bot", "Done: 3 files changed."), _record("user", "Fix it")]
        )
    )
    manager = Mock()
    manager.get_provider_by_id = AsyncMock(return_value=provider or _provider())
    manager.get_using_provider_async = AsyncMock(return_value=provider or _provider())
    core_lifecycle = SimpleNamespace(
        conversation_manager=Mock(),
        platform_message_history_manager=Mock(),
        umop_config_router=Mock(),
        provider_manager=manager,
    )
    service = ChatService(Mock(), core_lifecycle)
    service.db = db
    service.validate_chat_selection = AsyncMock(
        return_value={"selected_provider": "p1", "selected_model": "m1"}
    )
    return service


def test_instruction_demands_the_block_format():
    """The contract and the parser must name the same tag."""
    assert "<next_step>" in NEXT_STEP_SUGGESTION_INSTRUCTION
    assert "</next_step>" in NEXT_STEP_SUGGESTION_INSTRUCTION
    assert NEXT_STEP_SUGGESTION_VERSION == "task-next-action-v2"


def test_parse_reads_the_action_out_of_its_block():
    assert (
        parse_next_step_suggestion("<next_step>跑一遍 pytest</next_step>")
        == "跑一遍 pytest"
    )


def test_parse_ignores_prose_and_fences_around_the_block():
    """A chatty wrapper is tolerated; the block alone carries the answer."""
    assert (
        parse_next_step_suggestion("Sure! <next_step>跑一遍 pytest</next_step> ok")
        == "跑一遍 pytest"
    )
    assert (
        parse_next_step_suggestion("```xml\n<next_step>跑一遍 pytest</next_step>\n```")
        == "跑一遍 pytest"
    )


def test_parse_takes_the_last_block():
    """A model that restates its answer must not make the first draft win."""
    answer = "<next_step>先跑 pytest</next_step>\n<next_step>再跑 ruff</next_step>"
    assert parse_next_step_suggestion(answer) == "再跑 ruff"


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "任务已完成",
        "<assistant></assistant>",
        "**跑一遍 pytest**",
        "<next_step>跑一遍 pytest",
        "<next_step></next_step>",
        "<next_step>   </next_step>",
        "<next_step>无</next_step>",
        "<next_step><assistant></assistant></next_step>",
    ],
)
def test_parse_drops_anything_it_cannot_trust(answer):
    """Unparsed, empty or content-free answers never reach the composer."""
    assert parse_next_step_suggestion(answer) == ""


def test_parse_handles_missing_input():
    assert parse_next_step_suggestion(None) == ""


def test_normalize_keeps_one_clean_line():
    """Multi-line answers collapse to the first line: a placeholder is a line."""
    assert normalize_next_step_suggestion("  Run pytest\nand report  ") == "Run pytest"


def test_normalize_strips_wrapping_quotes():
    """Models like to quote their own answer; the quotes are not the answer."""
    assert normalize_next_step_suggestion('"Re-run the build"') == 'Re-run the build'
    assert normalize_next_step_suggestion("「再跑一次」") == "再跑一次"


def test_normalize_drops_an_over_long_answer():
    """A half sentence reads like a typo, so an over-long line is dropped."""
    over = "x" * (NEXT_STEP_SUGGESTION_MAX_CHARS + 1)
    assert normalize_next_step_suggestion(over) == ""


def test_normalize_accepts_the_exact_budget():
    exact = "x" * NEXT_STEP_SUGGESTION_MAX_CHARS
    assert normalize_next_step_suggestion(exact) == exact


def test_normalize_empty_input():
    assert normalize_next_step_suggestion(None) == ""
    assert normalize_next_step_suggestion("   \n  ") == ""


@pytest.mark.parametrize(
    "answer",
    [
        "无",
        "无。",
        "「无」",
        "**无**",
        "没有建议",
        "暂无建议。",
        "None",
        "none.",
        "N/A",
        "-",
        "—",
        "……",
    ],
)
def test_normalize_rejects_a_content_free_answer(answer):
    """A model that means "nothing" often says so instead of returning empty."""
    assert normalize_next_step_suggestion(answer) == ""


@pytest.mark.parametrize(
    "answer",
    [
        "<assistant></assistant>",
        "<assistant>",
        "</assistant>",
        "</turn>",
        "<user></user>",
        "<assistant>  </assistant>",
    ],
)
def test_normalize_rejects_a_transcript_fragment(answer):
    """A model with nothing to say sometimes echoes the prompt tags instead."""
    assert normalize_next_step_suggestion(answer) == ""


def test_normalize_unwraps_a_tagged_answer():
    """Tags that wrap real words are stripped, not thrown away with them."""
    assert (
        normalize_next_step_suggestion("<assistant>跑一遍 pytest</assistant>")
        == "跑一遍 pytest"
    )


def test_normalize_keeps_a_tag_mentioned_mid_sentence():
    """Only a LEADING tag marks a fragment; a real request keeps its words."""
    assert (
        normalize_next_step_suggestion("把 <user> 标签换成占位符")
        == "把 <user> 标签换成占位符"
    )


def test_normalize_keeps_a_real_answer_that_mentions_nothing():
    """Only a bare sentinel is dropped; a sentence that mentions one is kept."""
    assert normalize_next_step_suggestion("无建议？先看完再做") == "无建议？先看完再做"


def test_clip_keeps_head_and_tail():
    """A reply states its next step last, so the tail must survive clipping."""
    clipped = _clip_head_tail("a" * 100 + "TAIL", 40, 0.5)
    assert len(clipped) < 100
    assert clipped.startswith("a")
    assert clipped.endswith("TAIL")


def test_clip_keeps_short_text_untouched():
    assert _clip_head_tail("short", 40, 0.5) == "short"


@pytest.mark.asyncio
async def test_returns_the_normalized_line():
    service = _make_service()

    result = await service.next_step_suggestion("alice", SESSION_ID, {})

    assert result == {
        "suggestion": "Run the backend tests",
        "prompt_version": NEXT_STEP_SUGGESTION_VERSION,
    }


@pytest.mark.asyncio
async def test_sends_the_transcript_with_the_instruction():
    """The instruction travels with the transcript; neither is client supplied."""
    service = _make_service()

    await service.next_step_suggestion("alice", SESSION_ID, {})

    provider = service.core_lifecycle.provider_manager.get_provider_by_id.return_value
    prompt = provider.text_chat.call_args.kwargs["prompt"]
    assert "<conversation>" in prompt
    assert "<user>Fix it</user>" in prompt
    assert "<assistant>Done: 3 files changed.</assistant>" in prompt
    assert NEXT_STEP_SUGGESTION_INSTRUCTION in prompt


@pytest.mark.asyncio
async def test_does_not_inherit_the_session_effort():
    """One short line must not carry a reasoning budget."""
    service = _make_service()

    await service.next_step_suggestion("alice", SESSION_ID, {})

    provider = service.core_lifecycle.provider_manager.get_provider_by_id.return_value
    params = provider.text_chat.call_args.kwargs["llm_params"]
    assert params["thinking_effort"] == "off"
    assert params["max_tokens"] <= 128


@pytest.mark.asyncio
async def test_without_a_final_reply_returns_empty():
    """A user message with no answer yet has no step to continue."""
    service = _make_service(records=[_record("user", "Fix it")])

    result = await service.next_step_suggestion("alice", SESSION_ID, {})

    assert result["suggestion"] == ""
    provider = service.core_lifecycle.provider_manager.get_provider_by_id.return_value
    provider.text_chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_provider_failure_is_silent():
    """A hint the user never asked for must not surface an error."""
    provider = _provider()
    provider.text_chat.side_effect = RuntimeError("model exploded")
    service = _make_service(provider=provider)

    result = await service.next_step_suggestion("alice", SESSION_ID, {})

    assert result["suggestion"] == ""


@pytest.mark.asyncio
async def test_over_long_answer_is_dropped():
    service = _make_service(provider=_provider(f"<next_step>{'y' * 400}</next_step>"))

    result = await service.next_step_suggestion("alice", SESSION_ID, {})

    assert result["suggestion"] == ""


@pytest.mark.asyncio
async def test_ownership_error_propagates():
    """A foreign session is an authorization problem, not a missing hint."""
    service = _make_service()
    service.validate_chat_selection = AsyncMock(
        side_effect=ChatServiceError("Permission denied")
    )

    with pytest.raises(ChatServiceError, match="Permission denied"):
        await service.next_step_suggestion("alice", SESSION_ID, {})


@pytest.mark.asyncio
async def test_transcript_keeps_only_the_newest_turns():
    """Older turns add cost without changing the answer."""
    records = [
        _record("bot", "reply four"),
        _record("user", "ancient request"),
        _record("bot", "reply three"),
        _record("user", "third request"),
        _record("bot", "reply two"),
        _record("user", "second request"),
        _record("bot", "reply one"),
        _record("user", "first request"),
    ]
    service = _make_service(records=records)

    await service.next_step_suggestion("alice", SESSION_ID, {})

    provider = service.core_lifecycle.provider_manager.get_provider_by_id.return_value
    prompt = provider.text_chat.call_args.kwargs["prompt"]
    assert "ancient request" not in prompt
    assert "third request" in prompt
