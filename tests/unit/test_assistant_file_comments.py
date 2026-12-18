from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain
from astrbot.core.assistant_file_comments import (
    GUIDANCE_MARKER,
    collect_assistant_comments,
)
from astrbot.core.astr_agent_hooks import MAIN_AGENT_HOOKS
from astrbot.core.astr_main_agent import _apply_workspace_instructions
from astrbot.core.message.message_event_result import (
    MessageEventResult,
    ResultContentType,
)
from astrbot.core.platform.sources.webchat import webchat_event
from astrbot.core.platform.sources.webchat.webchat_queue_mgr import WebChatQueueMgr
from astrbot.core.provider.entities import LLMResponse, ProviderRequest
from astrbot.core.workspace import RunWorkspace


def _directive(
    *,
    title: str = "Finding",
    body: str = "Explain the issue and its impact.",
    file: str = "app.py",
    start: int = 1,
    end: int | None = None,
    priority: int | None = None,
) -> str:
    fields = [
        f"title={json.dumps(title, ensure_ascii=False)}",
        f"body={json.dumps(body, ensure_ascii=False)}",
        f"file={json.dumps(file, ensure_ascii=False)}",
        f"start={start}",
    ]
    if end is not None:
        fields.append(f"end={end}")
    if priority is not None:
        fields.append(f"priority={priority}")
    return "::code-comment{" + " ".join(fields) + "}"


def _revision(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_collects_only_standalone_comments_with_current_file_revision(tmp_path):
    source = tmp_path / "file name.py"
    source.write_bytes(b"first\r\nsecond\r\nthird\r\n")
    body = 'A quoted "value" with a closing } brace.'
    directive = _directive(body=body, file="file name.py", start=2, end=3, priority=2)
    response = f"Example:\r\n````text\r\n```\r\n{directive}\r\n````\r\n\r\n{directive}"

    assert collect_assistant_comments(response, str(tmp_path)) == [
        {
            "title": "Finding",
            "body": body,
            "path": str(source.resolve()),
            "file": source.name,
            "start_line": 2,
            "end_line": 3,
            "priority": 2,
            "revision": _revision(source),
            "directive": directive,
        }
    ]


def test_ignores_invalid_fenced_duplicate_and_missing_targets(tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "file.py").write_text("one\n", encoding="utf-8")
    (tmp_path / "outside.py").write_text("secret\n", encoding="utf-8")
    valid = _directive(file="file.py", start=1)
    directives = [
        valid,
        valid,
        _directive(title="Outside", file="../outside.py", start=1),
        _directive(title="Missing", file="missing.py", start=1),
        _directive(title="Past EOF", file="file.py", start=2),
        _directive(title="Invalid range", file="file.py", start=2, end=1),
        _directive(title="Zero line", file="file.py", start=0),
        _directive(title="Duplicate attr", file="file.py", start=1).replace(
            "start=1", "start=1 start=2"
        ),
        _directive(title="Git metadata", file=".git/config", start=1),
        "    " + _directive(title="Indented", start=1),
        "> " + _directive(title="Quoted", start=1),
        "```text",
        _directive(title="Fenced", file="file.py", start=1),
        "```",
        "~~~text",
        _directive(title="Tilde fenced", file="file.py", start=1),
        "~~~",
    ]

    assert collect_assistant_comments("\n".join(directives), str(worktree)) == [
        {
            "title": "Finding",
            "body": "Explain the issue and its impact.",
            "path": str((worktree / "file.py").resolve()),
            "file": "file.py",
            "start_line": 1,
            "end_line": 1,
            "priority": None,
            "revision": _revision(worktree / "file.py"),
            "directive": valid,
        }
    ]


def test_enforces_comment_count_limit(tmp_path):
    source = tmp_path / "file.py"
    source.write_text("one\n", encoding="utf-8")
    directives = [
        _directive(title=f"Finding {index}", file="file.py", start=1)
        for index in range(25)
    ]

    comments = collect_assistant_comments("\n".join(directives), str(tmp_path))

    assert len(comments) == 20
    assert [comment["title"] for comment in comments] == [
        f"Finding {index}" for index in range(20)
    ]


def test_enforces_total_comment_size_limit(tmp_path):
    source = tmp_path / "file.py"
    source.write_text("one\n", encoding="utf-8")
    body = "汉" * 2000
    directives = [
        _directive(title=f"Finding {index}", body=body, file="file.py", start=1)
        for index in range(12)
    ]

    comments = collect_assistant_comments("\n".join(directives), str(tmp_path))

    sizes = [
        len(json.dumps(comment, ensure_ascii=False).encode("utf-8"))
        for comment in comments
    ]
    assert 0 < len(comments) < 12
    assert sum(sizes) <= 48 * 1024
    assert sum(sizes) + sizes[0] > 48 * 1024


def test_guidance_is_injected_once_and_pinned_to_run_workspace(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    for root in (first, second):
        extras = {}
        event = SimpleNamespace(
            run_workspace=RunWorkspace(root, root),
            unified_msg_origin="webchat:FriendMessage:webchat!user!session",
            get_sender_id=lambda: "user",
            set_extra=extras.__setitem__,
            get_extra=extras.get,
        )
        request = ProviderRequest(system_prompt="Base prompt.")
        _apply_workspace_instructions(event, request, "local")
        _apply_workspace_instructions(event, request, "local")

        assert request.system_prompt.count(GUIDANCE_MARKER) == 1
        assert "::code-comment{" in request.system_prompt
        assert "relative" in request.system_prompt
        assert "one-based inclusive" in request.system_prompt
        assert "Priority ranges from 0 to 3" in request.system_prompt
        assert "Only annotate files you have inspected" in request.system_prompt
        assert extras["_assistant_file_comment_root"] == str(root)


def _make_webchat_event(monkeypatch, request_id, conversation_id, root):
    manager = WebChatQueueMgr()
    queue = manager.get_or_create_back_queue(request_id, conversation_id)
    monkeypatch.setattr(webchat_event, "webchat_queue_mgr", manager)
    monkeypatch.setattr(webchat_event, "_persist_bot_reply_if_orphan", AsyncMock())
    monkeypatch.setattr(webchat_event.AstrMessageEvent, "send", AsyncMock())
    monkeypatch.setattr(webchat_event.AstrMessageEvent, "send_streaming", AsyncMock())
    event = webchat_event.WebChatMessageEvent.__new__(webchat_event.WebChatMessageEvent)
    event.message_obj = SimpleNamespace(message_id=request_id)
    event.session = SimpleNamespace(session_id=f"webchat!user!{conversation_id}")
    event._extras = {"_assistant_file_comment_root": str(root)}
    event.plugins_name = None
    event._force_stopped = False
    event._result = MessageEventResult(result_content_type=ResultContentType.LLM_RESULT)
    return event, queue


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [True, False])
async def test_webchat_pipeline_publishes_valid_comments_from_assistant_reply(
    tmp_path, monkeypatch, streaming
):
    roots = [tmp_path / "first", tmp_path / "second"]
    for index, root in enumerate(roots):
        root.mkdir()
        (root / "app.py").write_text(f"line one {index}\nline two\n")
    directive = _directive(start=1, end=2, priority=1)
    response_text = f"Review complete.\n\n{directive}"

    for index, root in enumerate(roots):
        event, queue = _make_webchat_event(
            monkeypatch, f"request-{index}", f"conversation-{index}", root
        )
        await MAIN_AGENT_HOOKS.on_agent_done(
            SimpleNamespace(context=SimpleNamespace(event=event)),
            LLMResponse(role="assistant", completion_text=response_text),
        )
        chain = MessageChain([Plain(response_text)])
        if streaming:

            async def generate():
                yield chain

            await event.send_streaming(generate())
        else:
            await event.send(chain)

        payloads = [queue.get_nowait() for _ in range(queue.qsize())]
        comments_parts = [
            payload
            for payload in payloads
            if payload["type"] == "assistant_file_comments"
        ]
        assert len(comments_parts) == 1
        comments = comments_parts[0]["data"]["comments"]
        assert len(comments) == 1
        assert comments[0]["path"] == str((root / "app.py").resolve())
        assert comments[0]["file"] == "app.py"
        assert comments[0]["start_line"] == 1
        assert comments[0]["end_line"] == 2
        assert comments[0]["priority"] == 1
        assert comments[0]["revision"] == _revision(root / "app.py")


@pytest.mark.asyncio
async def test_webchat_pipeline_omits_part_when_no_valid_comment_exists(
    tmp_path, monkeypatch
):
    root = tmp_path / "worktree"
    root.mkdir()
    (root / "app.py").write_text("one\n")
    response_text = "\n".join(
        [
            "Review complete.",
            _directive(file="missing.py", start=1),
            _directive(file="app.py", start=5),
            "```text",
            _directive(file="app.py", start=1),
            "```",
        ]
    )
    event, queue = _make_webchat_event(monkeypatch, "request", "conversation", root)

    await MAIN_AGENT_HOOKS.on_agent_done(
        SimpleNamespace(context=SimpleNamespace(event=event)),
        LLMResponse(role="assistant", completion_text=response_text),
    )

    async def generate():
        yield MessageChain([Plain(response_text)])

    await event.send_streaming(generate())
    payloads = [queue.get_nowait() for _ in range(queue.qsize())]
    assert [payload["type"] for payload in payloads] == ["plain", "complete"]
    assert await event._publish_assistant_file_comments() is None
