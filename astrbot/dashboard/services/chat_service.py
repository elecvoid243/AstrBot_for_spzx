from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any
from weakref import WeakSet

from sqlmodel import col, or_, select

from astrbot.builtin_stars.session_messages.tools import (
    AgentMessageSource,
    SessionMessageChain,
)
from astrbot.core import logger, sp
from astrbot.core.agent.context.repetition import (
    RepetitionSanitizeConfig,
    sanitize_history_think_parts,
)
from astrbot.core.agent.message import get_checkpoint_id, is_checkpoint_message
from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
from astrbot.core.db import BaseDatabase
from astrbot.core.db.po import (
    RUN_CONVERSATION_PREFIX,
    ChatSessionCreation,
    DashboardAccount,
    PlatformMessageHistory,
    PlatformSession,
    WebChatThread,
    is_run_conversation_id,
)
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.webchat.message_parts_helper import (
    build_webchat_message_parts,
    create_attachment_part_from_existing_file,
    message_part_attachment_ids,
    strip_message_parts_path_fields,
    webchat_message_parts_have_content,
)
from astrbot.core.platform.sources.webchat.request_flags import (
    resolve_webchat_request_flags,
)
from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr
from astrbot.core.provider.request_snapshot import (
    build_view as build_snapshot_view,
)
from astrbot.core.provider.request_snapshot import (
    request_snapshots,
)
from astrbot.core.tools.fs_access import (
    FileAccessMode,
    get_custom_roots,
    get_mode_for_umo,
    is_tightening,
    load_mode_for_umo,
    set_custom_roots,
    set_mode_for_umo,
)
from astrbot.core.tools.fs_access import (
    resolve_default as resolve_file_access_default,
)
from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.core.utils.datetime_utils import generate_timestamp_id, to_utc_isoformat
from astrbot.core.utils.media_utils import (
    MEDIA_MIME_EXTENSIONS,
    detect_image_mime_type_async,
)
from astrbot.core.utils.upload import UploadTooLargeError
from astrbot.core.utils.webchat_access import (
    DashboardPrincipal,
    dashboard_account_context,
    webchat_account_role,
    webchat_resource_owner,
)
from astrbot.dashboard.schemas import SESSION_STAR_COLORS
from astrbot.dashboard.services.chatui_settings import (
    normalize_developer_mode,
    normalize_quick_messages,
    normalize_thinking_effort_settings,
    normalize_thinking_effort_value,
    validate_quick_messages,
    validate_thinking_effort_presets,
)
from astrbot.dashboard.services.chunked_upload_service import (
    ChunkedUploadError,
    ChunkedUploadService,
)
from astrbot.dashboard.services.unified_stream import UnifiedStreamHub

SSE_HEARTBEAT = ": heartbeat\n\n"
CHAT_RUN_SUBSCRIBER_QUEUE_SIZE = 256
# Uploaded chat attachments larger than this are rejected.
MAX_UPLOAD_FILE_SIZE_MB = 1024
MAX_UPLOAD_FILE_SIZE_BYTES = MAX_UPLOAD_FILE_SIZE_MB * 1024 * 1024

# ChatUI history windowing: the dashboard chat asks for the most recent
# HISTORY_WINDOW_SIZE records and loads older pages on demand via
# /chat/sessions/{id}/history. The window is opt-in (`limit` query param)
# because the same service call also backs the v1 dashboard query route and the
# archived-session preview, which must keep the legacy full page instead of
# being silently truncated.
HISTORY_WINDOW_SIZE = 50
LEGACY_HISTORY_PAGE_SIZE = 1000
MAX_HISTORY_WINDOW_SIZE = 1000
MAX_HISTORY_PAGE_SIZE = 200
MAX_SESSION_PAGE_SIZE = 200
SESSION_LIST_SNAPSHOT_TTL_SECONDS = 1800
MAX_SESSION_LIST_SNAPSHOTS = 32
# Message marker index (user-message dots on the ChatUI scroll strip):
# capped scan pages so a pathological session cannot run away.
MESSAGE_MARKER_PAGE_SIZE = 500
MAX_MESSAGE_MARKERS = 1000
# Unified stream out-of-band payloads: a frame whose serialized form exceeds
# 64KB is replaced by a ref so one large tool result cannot delay other
# sessions sharing the same SSE connection.
UNIFIED_LARGE_FRAME_THRESHOLD_BYTES = 64 * 1024
UNIFIED_LARGE_FRAME_PREVIEW_CHARS = 4096
UNIFIED_LARGE_FRAME_STORE_LIMIT_BYTES = 64 * 1024 * 1024
UNIFIED_LARGE_FRAME_TTL_SECONDS = 600
WEBCHAT_IMAGE_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def sanitize_upload_filename(filename: str | None) -> str:
    if not filename:
        return generate_timestamp_id()
    normalized = filename.replace("\\", "/")
    name = PurePosixPath(normalized).name.replace("\x00", "").strip()
    if name in ("", ".", ".."):
        return generate_timestamp_id()
    return name


def unique_attachment_filename(filename: str) -> str:
    """Create a distinct stored name within the filesystem byte limit.

    Args:
        filename: Sanitized client-facing filename.

    Returns:
        Timestamp-prefixed name of at most 255 UTF-8 bytes.
    """
    # Pasted screenshots are all named "image.png", so prefix the stored name
    # to keep uploads apart, and stay within the 255-byte filename limit.
    prefix = f"{generate_timestamp_id()}_"
    budget = 255 - len(prefix.encode())
    stem, suffix = os.path.splitext(filename)
    if len(suffix.encode()) >= budget:
        stem, suffix = filename, ""
    stem = stem.encode()[: budget - len(suffix.encode())].decode(errors="ignore")
    return f"{prefix}{stem}{suffix}"


class LocalUploadFile:
    """Adapt a merged local file to the upload contract save_uploaded_file() consumes.

    Mirrors UploadFileAdapter (api/multipart.py) but sources bytes from a
    local path; save() uses a filesystem move when possible and copies across
    devices before removing the source.
    """

    def __init__(self, path: Path, filename: str, content_type: str | None) -> None:
        self._path = path
        self.filename = filename
        self.content_type = content_type
        self.headers: dict = {}
        self.content_length = path.stat().st_size

    async def save(
        self, destination: str | Path, *, max_bytes: int | None = None
    ) -> int:
        """Move the assembled file without reading it back into memory.

        Args:
            destination: Final attachment path.
            max_bytes: Optional upper bound on the file size.

        Returns:
            Number of bytes moved.

        Raises:
            UploadTooLargeError: The assembled file exceeds the limit.
            OSError: Moving or copying fails; copying leaves the source intact.
        """
        if max_bytes is not None and self.content_length > max_bytes:
            raise UploadTooLargeError(max_bytes)
        await asyncio.to_thread(shutil.move, self._path, destination)
        return self.content_length


def normalize_reasoning_message_parts(
    message_parts: list[dict] | None,
    reasoning: str = "",
) -> list[dict]:
    parts: list[dict] = []
    for part in message_parts or []:
        if not isinstance(part, dict):
            continue
        copied = dict(part)
        if copied.get("type") == "reasoning":
            copied = {"type": "think", "think": copied.get("text", "")}
        parts.append(copied)
    if reasoning and not any(part.get("type") == "think" for part in parts):
        parts.insert(0, {"type": "think", "think": reasoning})
    return parts


def extract_reasoning_from_message_parts(message_parts: list[dict]) -> str:
    reasoning_parts: list[str] = []
    for part in message_parts:
        if part.get("type") != "think":
            continue
        think = part.get("think")
        if isinstance(think, str) and think:
            reasoning_parts.append(think)
    return "".join(reasoning_parts)


def collect_plain_text_from_message_parts(message_parts: list[dict]) -> str:
    text_parts: list[str] = []
    for part in message_parts:
        if part.get("type") != "plain":
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            text_parts.append(text)
    return "".join(text_parts)


# Author: elecvoid243
# Date: 2026-07-05
# Plan: docs/superpowers/plans/2026-07-05-interactive-choice-history-roundtrip.md
# §2.2 Amendment F (read-path defence, v2 — see `tests/unit/test_chat_service_sanitize_history.py`
# for the cases that motivated widening the rule).
#
# `BotMessageAccumulator`'s write-path filter (see `_store_tool_call` /
# `_store_tool_call_result`) prevents NEW `tool_call` and `tool_call_result`
# events for `ask_user_choice` from materialising into history parts. It used
# to miss one case: the `interactive_choice` event itself flushes the record
# it lands in, which retired the accumulator that remembered the filtered
# call id, so the result event arriving after the user answered fell through
# to the fallback. Records written before that boundary was fixed carry two
# stale halves per invocation:
#
#   Part A (args only)::
#
#       {"type": "tool_call",
#        "tool_calls": [{"name": "ask_user_choice", "args": {...}, "ts": ...}]}
#
#   Part B (synthesised result fallback)::
#
#       {"type": "tool_call",
#        "tool_calls": [{"id": "...", "result": "...", "finished_ts": ...}]}
#
# Both render in the dashboard as separate ToolCallCards next to the
# InteractiveChoiceBox on a hard refresh. We strip them on the read path so
# the API response is clean regardless of when the record was created. The
# `interactive_choice` part written by the plugin's chain_type event is the
# canonical user-visible representation; the box state itself comes from
# the round-2 per-UMO `submissionStates` store, so no information is lost.
_ASK_USER_CHOICE_TOOL_NAME = "ask_user_choice"


def _is_ask_user_choice_stale_entry(tool_call_entry: object) -> bool:
    """True if a single tool_call entry looks like a stale ask_user_choice half.

    The runtime always sends ``name`` in tool_call events, so a name-less
    entry that carries a result is unambiguously the synthesised fallback
    created by `_store_tool_call_result` for an ask_user_choice call whose
    `tool_call` half was filtered out — never a legitimate real tool
    invocation.
    """
    if not isinstance(tool_call_entry, dict):
        return False
    if tool_call_entry.get("name") == _ASK_USER_CHOICE_TOOL_NAME:
        return True
    if not tool_call_entry.get("name") and tool_call_entry.get("result"):
        return True
    return False


def _drop_stale_entries_from_part(part: dict, drop_predicate: callable) -> dict | None:
    """Return a new tool_call part with stale entries removed.

    Args:
        part: A tool_call part dict.
        drop_predicate: Callable returning True for stale entries.

    Returns:
        A new part with the surviving entries, the SAME part object when
        nothing was stale, or ``None`` if every entry was dropped (so the
        caller can omit the empty shell). For non-dict / id-less entries
        the predicate is bypassed and the entry passes through unchanged so
        we never reshape corrupted data into ``{}`` on the read path.
    """
    kept_tool_calls: list = []
    dropped = False
    for tc in part.get("tool_calls") or []:
        if not isinstance(tc, dict) or not str(tc.get("id") or ""):
            kept_tool_calls.append(tc)
            continue
        if drop_predicate(tc):
            dropped = True
            continue
        kept_tool_calls.append(tc)
    if not dropped:
        return part
    if not kept_tool_calls:
        return None
    return {**part, "tool_calls": kept_tool_calls}


def _sanitize_ask_user_choice_tool_call_parts(parts: object) -> object:
    """Drop stale `ask_user_choice` `tool_call` parts from a bot message.

    Args:
        parts: The `content.message` list of a bot history record. May be
            ``None`` or non-list — those pass through untouched.

    Returns:
        A new list with the matching `tool_call` parts (or matching entries
        inside a multi-entry `tool_call` part) removed. Non-`tool_call`
        parts are preserved unchanged. When no stale entries are found the
        original list is returned so the no-op case stays allocation-free
        in the common (new-history) path.

    Notes:
        Every record gets the same treatment: drop what
        :func:`_is_ask_user_choice_stale_entry` recognises.

        The rule used to be split — records that carry an
        ``interactive_choice`` part lost every stale-looking entry, records
        without one only lost entries paired with an anonymous result half
        in the same message. That pairing assumption does not hold in
        practice: the `interactive_choice` event flushes the record it lands
        in, so the synthesised result half is written into the *next* record
        while the box stays behind in the previous one. A live database held
        56 such orphan halves, each rendering as "已使用 tool 工具". Dropping
        the named half unconditionally is equally safe: `ask_user_choice` is
        rendered exclusively through its box, so a bare card adds nothing.
    """
    if not isinstance(parts, list):
        return parts

    sanitized: list[dict] = []
    mutated = False
    for part in parts:
        if not isinstance(part, dict) or part.get("type") != "tool_call":
            sanitized.append(part)
            continue
        new_part = _drop_stale_entries_from_part(part, _is_ask_user_choice_stale_entry)
        if new_part is None:
            mutated = True
            continue
        if new_part is not part:
            mutated = True
        sanitized.append(new_part)
    if not mutated:
        return parts
    return sanitized


def _sanitize_history_bot_records(history_data: list[dict]) -> list[dict]:
    """Apply :func:`_sanitize_ask_user_choice_tool_call_parts` to bot rows.

    Args:
        history_data: List of platform-history record dicts (as produced by
            ``record.model_dump()``). User rows and rows without a ``content``
            dict are passed through untouched.

    Returns:
        The same list with stale `tool_call` parts stripped from every bot
        record's `content.message`. Mutates the input dicts in place for
        the rows that need cleaning and returns the same list.
    """
    for record in history_data:
        if not isinstance(record, dict):
            continue
        content = record.get("content")
        if not isinstance(content, dict) or content.get("type") != "bot":
            continue
        message = content.get("message")
        sanitized = _sanitize_ask_user_choice_tool_call_parts(message)
        if sanitized is not message:
            content["message"] = sanitized
    sanitize_history_think_parts(history_data, RepetitionSanitizeConfig())
    return history_data


def build_bot_history_content(
    message_parts: list[dict],
    *,
    agent_stats: dict | None = None,
    file_changes: dict | None = None,
    llm_request_injections: dict | None = None,
    refs: dict | None = None,
    include_reasoning_field: bool = True,
) -> dict[str, Any]:
    normalized_parts = normalize_reasoning_message_parts(message_parts)
    content: dict[str, Any] = {"type": "bot", "message": normalized_parts}
    reasoning = extract_reasoning_from_message_parts(normalized_parts)
    if reasoning and include_reasoning_field:
        content["reasoning"] = reasoning
    if agent_stats:
        content["agent_stats"] = agent_stats
    if file_changes:
        content["file_changes"] = file_changes
    if llm_request_injections:
        content["llm_request_injections"] = llm_request_injections
    if refs:
        content["refs"] = refs
    return content


def _parse_snapshot_event_items(result_text: object) -> list[dict]:
    """Decode one ``llm_request_snapshots`` event payload into its envelopes.

    Developer-mode telemetry must never break a chat run, so a malformed
    payload degrades to an empty list instead of raising into the stream.

    Args:
        result_text: Raw event payload emitted by the agent runner.

    Returns:
        The lightweight envelopes carried by the event, or an empty list.
    """
    try:
        payload = json.loads(result_text) if result_text else {}
    except (TypeError, ValueError):
        return []
    items = payload.get("items") if isinstance(payload, dict) else None
    return items if isinstance(items, list) else []


class BotMessageAccumulator:
    def __init__(
        self,
        *,
        filtered_tool_call_ids: set[str] | None = None,
        pending_tool_calls: dict[str, dict] | None = None,
    ) -> None:
        """Create an accumulator for one bot message segment.

        Args:
            filtered_tool_call_ids: Suppressed `ask_user_choice` call ids,
                shared by every accumulator of the same run. A mid-turn
                flush (the `interactive_choice` event saves the record it
                lands in) retires the accumulator, while the matching
                `tool_call_result` only arrives after the user answers —
                an instance-scoped set forgets the id at that boundary
                and `_store_tool_call_result` then synthesises a name-less
                entry (the "已使用 tool 工具" card). Pass one set for the
                run; the default keeps the previous per-instance lifetime.
            pending_tool_calls: Calls whose result has not arrived yet,
                inherited from the accumulator a flush just retired. Their
                result must still match, otherwise it degrades to the same
                name-less fallback.
        """
        self.parts: list[dict] = []
        self.pending_text = ""
        self.pending_tool_calls: dict[str, dict] = (
            pending_tool_calls if pending_tool_calls is not None else {}
        )
        # Author: elecvoid243
        # Date: 2026-07-25
        # Plan: orphan goal-loop turn agent_stats persistence fix.
        # The primary `_consume_chat_run` path decouples `run.agent_stats`
        # from this accumulator (it stores on `ChatRunState` directly and
        # never calls `add_plain(chain_type="agent_stats")`). The system
        # event stream path (orphan goal-loop turns) DOES route
        # `chain_type="agent_stats"` payloads through `add_plain`, so the
        # accumulator needs its own slot to remember the latest stats
        # until `flush()` passes it to `save_bot_message`. Initialised
        # here as a purely additive field — Normal turn flow never reads
        # or writes it, so behavior is unchanged.
        self.pending_agent_stats: dict = {}
        # Author: elecvoid243
        # Date: 2026-07-05
        # Plan: docs/superpowers/plans/2026-07-05-interactive-choice-history-roundtrip.md
        # §2.2 Amendment F — `ask_user_choice` is rendered exclusively as an
        # `interactive_choice` part, so its underlying `tool_call` and
        # `tool_call_result` events must NOT produce a `tool_call` part.
        # We still need to remember which call_ids were filtered so the
        # later `tool_call_result` event can be silently discarded too
        # (otherwise the fallback in `_store_tool_call_result` would
        # synthesise a part with only {id, result, finished_ts} — a
        # name-less "tool" entry that renders next to the
        # InteractiveChoiceBox after a hard refresh).
        #
        # Shared per run when the caller passes one (see `__init__`): the
        # `interactive_choice` event itself flushes the record it lands in,
        # which happens strictly between the `tool_call` and its
        # `tool_call_result`, so an instance-scoped set is empty by the time
        # the result arrives.
        self._filtered_tool_call_ids: set[str] = (
            filtered_tool_call_ids if filtered_tool_call_ids is not None else set()
        )
        # Author: elecvoid243
        # Date: 2026-07-26
        # Plan: docs/superpowers/plans/2026-07-26-subagent-chatui-progress.md
        # Task 4 — persist subagent execution progress as a structured
        # `subagent_run` part so a hard refresh restores the block.
        # run_id -> the SAME dict object appended to self.parts, mutated
        # in place as further events arrive.
        self.subagent_runs: dict[str, dict] = {}
        # 2026-09-13 file change summary: system-stream path routes
        # `chain_type="file_changes"` payloads through `add_plain`, so the
        # accumulator needs its own slot (mirrors `pending_agent_stats`).
        self.pending_file_changes: dict = {}

    def has_content(self) -> bool:
        # Author: elecvoid243
        # Date: 2026-07-25
        # Plan: orphan goal-loop turn agent_stats persistence fix.
        # Include `pending_agent_stats` so orphan turns that consist
        # solely of `agent_stats` events (no plain text, no tool calls)
        # still flush. Safe for the primary path: Normal turn never
        # calls `add_plain(chain_type="agent_stats")`, so the
        # accumulator's `pending_agent_stats` stays `{}` (falsy) and
        # the OR-chain resolves identically to before this change.
        return bool(
            self.parts
            or self.pending_text
            or self.pending_tool_calls
            or self.pending_agent_stats
            or self.pending_file_changes
            or self.subagent_runs
        )

    def add_plain(
        self,
        result_text: str,
        *,
        chain_type: str | None,
        streaming: bool,
    ) -> None:
        if chain_type == "tool_call":
            self._flush_pending_text()
            self._store_tool_call(result_text)
            return

        if chain_type == "tool_call_result":
            self._flush_pending_text()
            self._store_tool_call_result(result_text)
            return

        if chain_type == "reasoning":
            self._flush_pending_text()
            self._append_think_part(result_text)
            return

        if chain_type == "reasoning_loop":
            notice = self._parse_json_object(result_text)
            if notice and notice.get("status") in ("retry", "failed"):
                self.add_part({**notice, "type": "reasoning_loop"})
            return

        # Author: elecvoid243
        # Date: 2026-10-08
        # The context compression notice is live-only: the frontend renders it
        # as a toast, so nothing about it may reach the history row or the
        # snapshot a reloading page re-attaches to. Dropping it here (instead
        # of letting it fall through) also keeps it from replacing pending
        # streamed text or being saved as a literal JSON part.
        if chain_type == "context_compression":
            return

        # Author: elecvoid243
        # Date: 2026-10-08
        # LLM request injection traces are ChatUI-only telemetry: the primary
        # `_consume_chat_run` path handles them before reaching this
        # accumulator, so only orphan turns arrive here. Dropping them keeps
        # the JSON blob from being persisted as a literal text part.
        if chain_type == "llm_request_injections":
            return

        # Developer-mode snapshot envelopes are ChatUI-only telemetry too.
        # The primary `_consume_chat_run` path folds them into the run state
        # before reaching this accumulator, so only orphan turns arrive here;
        # dropping them keeps the JSON blob out of the persisted record.
        if chain_type == "llm_request_snapshots":
            return

        # Author: elecvoid243
        # Date: 2026-07-05
        # Bug fix: history round-trip for `ask_user_choice` (Plan
        # `docs/superpowers/plans/2026-07-05-interactive-choice-history-roundtrip.md`).
        # The plugin emits the box as a chain_type event so this
        # accumulator can persist an `interactive_choice` part into
        # the bot record. Without this, a hard refresh has no part
        # to render in the right slot and orphan-injection dumps
        # every box at the page tail.
        if chain_type == "interactive_choice":
            self._flush_pending_text()
            self._store_interactive_choice(result_text)
            return

        # Author: elecvoid243
        # Date: 2026-07-25
        # Plan: orphan goal-loop turn agent_stats persistence fix.
        # The system event stream forwards every payload (including
        # `type:"plain" + chain_type:"agent_stats"`) verbatim to
        # `add_plain`. Without this branch the JSON stats blob would
        # fall through to the default streaming/pending_text path and
        # end up as a literal `{"type":"plain","text":"{...}"}` part
        # on the persisted bot record. Parse it into a dict and stash
        # on the accumulator; `flush()` (system stream only) passes it
        # to `save_bot_message`.
        #
        # Normal turn path is unaffected: the primary `_consume_chat_run`
        # in this same module does `continue` on `chain_type=="agent_stats"`
        # BEFORE reaching `add_plain`, so this branch is dead code there.
        if chain_type == "agent_stats":
            try:
                self.pending_agent_stats = (
                    json.loads(result_text) if result_text else {}
                )
            except (TypeError, json.JSONDecodeError):
                # Better to drop a malformed stats blob than persist
                # a JSON literal as plain text. Mirrors the existing
                # `json.JSONDecodeError` handling in
                # `_consume_chat_run` (run.agent_stats = {} on failure).
                self.pending_agent_stats = {}
            return

        # 2026-09-13 file change summary: same rationale as the
        # `agent_stats` branch — parse the JSON blob into a dict instead of
        # letting it fall through as a literal-JSON plain text part.
        if chain_type == "file_changes":
            try:
                self.pending_file_changes = (
                    json.loads(result_text) if result_text else {}
                )
            except (TypeError, json.JSONDecodeError):
                self.pending_file_changes = {}
            if not isinstance(self.pending_file_changes, dict):
                self.pending_file_changes = {}
            files = self.pending_file_changes.get("files")
            for item in files if isinstance(files, list) else []:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    item["_canonical_path"] = str(Path(item["path"]).resolve())
            return

        if streaming:
            self.pending_text += result_text
        else:
            self.pending_text = result_text

    def add_part(self, part: dict | None) -> None:
        if not isinstance(part, dict) or not part:
            return
        self._flush_pending_text()
        self.parts.append(part)

    def add_subagent_event(self, data: dict) -> None:
        """Fold one ``subagent_event`` payload into a ``subagent_run`` part.

        The part is appended to ``self.parts`` on first sight (preserving
        chronological position relative to plain text) and mutated in place
        afterwards, so ``build_message_parts`` always reflects the latest
        run state.

        Args:
            data: The ``data`` field of a ``subagent_event`` payload.
        """
        if not isinstance(data, dict):
            return
        run_id = str(data.get("subagent_run_id") or "")
        if not run_id:
            return
        kind = str(data.get("kind") or "")
        payload = data.get("payload")
        payload = payload if isinstance(payload, dict) else {}

        part = self.subagent_runs.get(run_id)
        if part is None:
            self._flush_pending_text()
            part = {
                "type": "subagent_run",
                "subagent_run_id": run_id,
                "agent_name": str(data.get("agent_name") or ""),
                "status": "running",
                "input_preview": "",
                "text": "",
                "reasoning": "",
                "tool_calls": [],
                "activity": [],
                "started_ts": data.get("ts"),
                "execution_time": None,
            }
            self.subagent_runs[run_id] = part
            self.parts.append(part)

        if kind == "started":
            part["input_preview"] = str(payload.get("input_preview") or "")
            part["input_full"] = str(payload.get("input_full") or "")
            if data.get("detached"):
                part["detached"] = True
                part["background"] = bool(data.get("background"))
        elif kind == "text_delta":
            # Streamed assistant text is intermediate narration; keep it in
            # the chronological activity log. The final answer arrives via
            # the completed event's result_text.
            text = str(payload.get("text") or "")
            if part["activity"] and part["activity"][-1]["kind"] == "text":
                part["activity"][-1]["text"] += text
            else:
                part["activity"].append({"kind": "text", "text": text})
        elif kind == "reasoning_delta":
            text = str(payload.get("text") or "")
            part["reasoning"] += text
            # Append to the current think block, or open a new one when a
            # tool call happened in between — preserves the chronological
            # think -> tool_call order of the LLM loop.
            if part["activity"] and part["activity"][-1]["kind"] == "think":
                part["activity"][-1]["text"] += text
            else:
                part["activity"].append({"kind": "think", "text": text})
        elif kind == "tool_call":
            call_id = payload.get("id")
            if call_id is not None:
                existing = next(
                    (t for t in part["tool_calls"] if t.get("id") == call_id), None
                )
                if existing:
                    existing.update(payload)
                else:
                    call = dict(payload)
                    if data.get("ts") is not None:
                        call["ts"] = data["ts"]
                    part["tool_calls"].append(call)
                    part["activity"].append({"kind": "tool_call", "call": call})
        elif kind == "tool_call_result":
            call_id = payload.get("id")
            existing = next(
                (t for t in part["tool_calls"] if t.get("id") == call_id), None
            )
            if existing:
                existing["result"] = payload.get("result", "")
                if payload.get("image_attachment_ids"):
                    existing["image_attachment_ids"] = payload["image_attachment_ids"]
                if data.get("ts") is not None:
                    existing["finished_ts"] = data["ts"]
            elif call_id is not None:
                call = dict(payload)
                if data.get("ts") is not None:
                    call["finished_ts"] = data["ts"]
                part["tool_calls"].append(call)
                part["activity"].append({"kind": "tool_call", "call": call})
        elif kind in {"user_message", "continued"}:
            if kind == "continued":
                previous = [part.get("text"), part.pop("error", None)]
                part["activity"].extend(
                    {"kind": "text", "text": text} for text in previous if text
                )
                part.update(status="running", text="", execution_time=None)
            # A user follow-up sent to the running subagent; keep it in the
            # chronological activity log so a hard refresh restores it.
            part["activity"].append(
                {
                    "kind": "user_message",
                    "text": str(payload.get("text") or ""),
                    **(
                        {"attachments": payload["attachments"]}
                        if payload.get("attachments")
                        else {}
                    ),
                    "seq": payload.get("seq"),
                    "relayed": False,
                }
            )
        elif kind == "user_message_relayed":
            seq = payload.get("seq")
            for entry in reversed(part["activity"]):
                if entry.get("kind") == "user_message" and entry.get("seq") == seq:
                    entry["relayed"] = True
                    break
        elif kind == "completed":
            part["status"] = "completed"
            if payload.get("result_text"):
                part["text"] = str(payload["result_text"])
            # The final turn's streamed text duplicates result_text; drop it
            # from the activity log so the answer only shows in the Result
            # section.
            while part["activity"] and part["activity"][-1]["kind"] == "text":
                part["activity"].pop()
            if isinstance(payload.get("execution_time"), int | float):
                part["execution_time"] = payload["execution_time"]
        elif kind in ("failed", "timeout"):
            part["status"] = kind
            if payload.get("error"):
                part["error"] = str(payload["error"])

    def build_message_parts(
        self, *, include_pending_tool_calls: bool = False
    ) -> list[dict]:
        self._flush_pending_text()
        if include_pending_tool_calls and self.pending_tool_calls:
            for tool_call in self.pending_tool_calls.values():
                self.parts.append({"type": "tool_call", "tool_calls": [tool_call]})
            self.pending_tool_calls = {}
        return self.parts

    def plain_text(self) -> str:
        return collect_plain_text_from_message_parts(self.build_message_parts())

    def reasoning_text(self) -> str:
        return extract_reasoning_from_message_parts(self.build_message_parts())

    def _flush_pending_text(self) -> None:
        if not self.pending_text:
            return

        if self.parts and self.parts[-1].get("type") == "plain":
            last_text = self.parts[-1].get("text")
            self.parts[-1]["text"] = f"{last_text or ''}{self.pending_text}"
        else:
            self.parts.append({"type": "plain", "text": self.pending_text})
        self.pending_text = ""

    def _append_think_part(self, text: str) -> None:
        if not text:
            return

        if self.parts and self.parts[-1].get("type") == "think":
            last_text = self.parts[-1].get("think")
            self.parts[-1]["think"] = f"{last_text or ''}{text}"
        else:
            self.parts.append({"type": "think", "think": text})

    # Author: elecvoid243
    # Date: 2026-07-05
    # Plan: docs/superpowers/plans/2026-07-05-interactive-choice-history-roundtrip.md
    # §2.2 Amendment F.
    #
    # `ask_user_choice` is rendered as an `interactive_choice` part on
    # the dashboard. Persisting its `tool_call` as well would cause the
    # ToolCallCard to render a phantom "tool" entry next to the
    # InteractiveChoiceBox after a hard refresh.
    #
    # We still record the call_id in `_filtered_tool_call_ids` so the
    # later `tool_call_result` event is silently dropped (see
    # `_store_tool_call_result`). The runtime's `Json` payload for
    # `tool_call` always carries the `name` field, so this check is
    # reliable — unlike `tool_call_result` which omits `name`.
    _ASK_USER_CHOICE_NAME = "ask_user_choice"

    def _store_tool_call(self, result_text: str) -> None:
        tool_call = self._parse_json_object(result_text)
        if not tool_call:
            return
        tool_call_id = str(tool_call.get("id") or "")
        if not tool_call_id:
            return
        if tool_call.get("name") == self._ASK_USER_CHOICE_NAME:
            # Mark the id as filtered so the matching tool_call_result
            # is dropped in `_store_tool_call_result`. Do not add to
            # `pending_tool_calls` so a subsequent non-ask_user_choice
            # call cannot accidentally collide on the same id (the
            # `name` filter is per-event, not global).
            self._filtered_tool_call_ids.add(tool_call_id)
            return
        self.pending_tool_calls[tool_call_id] = tool_call

    def _store_tool_call_result(self, result_text: str) -> None:
        tool_result = self._parse_json_object(result_text)
        if not tool_result:
            return

        tool_call_id = str(tool_result.get("id") or "")
        if not tool_call_id:
            return

        # Drop the result if the original `tool_call` was filtered
        # (e.g. `ask_user_choice`). Without this branch the fallback
        # below would synthesise a `tool_call` part with only
        # `{id, result, finished_ts}` — a name-less entry that the
        # dashboard renders as "tool" (the ToolCallCard name
        # fallback), producing the duplicate visible in the bug
        # report.
        #
        # The id stays in the set (no discard): when the run shares one
        # set across its accumulators, the first one to see this event
        # would otherwise clear it for the others, and `_consume_chat_run`
        # also reads it to keep the event off the wire.
        if tool_call_id in self._filtered_tool_call_ids:
            return

        tool_call = self.pending_tool_calls.pop(tool_call_id, None) or {
            "id": tool_call_id
        }
        tool_call["result"] = tool_result.get("result")
        tool_call["finished_ts"] = tool_result.get("ts")
        if tool_result.get("image_attachment_ids"):
            tool_call.setdefault("name", tool_result.get("name"))
            tool_call["image_attachment_ids"] = tool_result["image_attachment_ids"]
        self.parts.append({"type": "tool_call", "tool_calls": [tool_call]})

    # Author: elecvoid243
    # Date: 2026-07-05
    # Plan: docs/superpowers/plans/2026-07-05-interactive-choice-history-roundtrip.md §2.2
    # Persist an `interactive_choice` part alongside the bot record
    # so the box round-trips through history reload. The plugin emits
    # the event with `type="plain"`, `chain_type="interactive_choice"`,
    # and `data` = json string of
    #   {"request_id": ..., "spec": {...}, "expires_at": ...}.
    def _store_interactive_choice(self, result_text: str) -> None:
        """Parse an interactive_choice chain_type event and append a part.

        Args:
            result_text: JSON-stringified envelope produced by
                ``astrbot_plugin_ask_user_choice.ask_user_choice_tool.
                _push_to_webchat_back_queue``. Schema::

                    {
                        "request_id": "<uuid>",
                        "spec": {
                            "type": "interactive_choice",
                            "prompt": "...",
                            "options": [{"id": "...", "label": "..."}],
                            "title": "...",            # optional
                            "input_placeholder": "..." # optional
                            "extra_content": "..."     # optional, v1.1,
                                                        # <= 5000 chars
                                                        # Markdown
                        },
                        "expires_at": <unix ts>       # optional
                    }
        """
        payload = self._parse_json_object(result_text)
        if not payload:
            return
        request_id = str(payload.get("request_id") or "").strip()
        spec = payload.get("spec")
        if not request_id or not isinstance(spec, dict):
            return
        prompt = str(spec.get("prompt") or "").strip()
        options = spec.get("options")
        if not prompt or not isinstance(options, list):
            return
        part: dict = {
            "type": "interactive_choice",
            "request_id": request_id,
            "prompt": prompt,
            "options": options,
        }
        title = spec.get("title")
        if isinstance(title, str) and title.strip():
            part["title"] = title
        placeholder = spec.get("input_placeholder")
        if isinstance(placeholder, str) and placeholder.strip():
            part["input_placeholder"] = placeholder
        # v1.1: persist the LLM-authored Markdown prose so the box
        # round-trips through a hard refresh. Length cap is enforced
        # by `_push_to_webchat_back_queue` in
        # `astrbot_plugin_ask_user_choice` (and re-checked on the
        # frontend by `truncateInteractiveChoice`); the dashboard
        # only mirrors the field, never re-validates the cap.
        extra_content = spec.get("extra_content")
        if isinstance(extra_content, str) and extra_content.strip():
            part["extra_content"] = extra_content
        expires_at = payload.get("expires_at")
        if isinstance(expires_at, (int, float)):
            part["expires_at"] = expires_at
        self.parts.append(part)

    @staticmethod
    def _parse_json_object(raw_text: str) -> dict | None:
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None


_CHOICE_ANSWER_FREE_TEXT_MAX = 2000
"""Cap for a persisted choice answer's free text.

The answer is a display field (the LLM already received the full text as the
tool result), and the user can paste arbitrarily long text into the box — so
the history row must not grow with it.
"""


def stamp_choice_resolution(parts: list[dict], data: dict) -> bool:
    """Record an interactive choice's verdict on the part the turn persisted.

    The plugin broadcasts `interactive_choice_resolved` when a box is answered,
    cancelled, or times out. Stamping that verdict onto the `interactive_choice`
    part makes the history record self-describing: after a reload the frontend
    renders "已选择 X" / "已取消" from the part itself, instead of depending on
    per-browser localStorage (which a wiped cache, another device, or a session
    switch never had).

    Args:
        parts: The parts already written into this turn's history record.
            The matching part is mutated in place.
        data: The event's `data` field — `{request_id, reason, ...}`, where a
            `submitted` reason carries `choice_id` / `free_text`. Malformed
            payloads (not a dict, missing request_id, unknown reason, a submit
            without a choice_id) are ignored rather than raising, because this
            runs inside the run's consume loop.

    Returns:
        True when a part was stamped, so the caller rewrites the history row;
        False when nothing matched or the payload carried nothing to record.
    """
    if not isinstance(data, dict):
        return False
    request_id = str(data.get("request_id") or "").strip()
    reason = str(data.get("reason") or "").strip()
    if not request_id or reason not in ("submitted", "cancelled"):
        return False
    choice_id = str(data.get("choice_id") or "").strip()
    if reason == "submitted" and not choice_id:
        # A submit without an option id has nothing the UI could render —
        # leave the part pending rather than claim it was answered.
        return False
    free_text = str(data.get("free_text") or "")
    for part in parts:
        if (
            not isinstance(part, dict)
            or part.get("type") != "interactive_choice"
            or str(part.get("request_id") or "") != request_id
        ):
            continue
        if reason == "submitted":
            part["answer"] = {
                "choice_id": choice_id,
                "free_text": free_text[:_CHOICE_ANSWER_FREE_TEXT_MAX],
                "answered_at": time.time(),
            }
        else:
            part["resolved"] = {
                "reason": "cancelled",
                "resolved_at": time.time(),
            }
        return True
    return False


def extract_web_search_refs(accumulated_text: str, accumulated_parts: list) -> dict:
    supported = [
        "web_search_baidu",
        "web_search_tavily",
        "web_search_bocha",
        "web_search_brave",
    ]
    web_search_results = {}
    tool_call_parts = [
        p
        for p in accumulated_parts
        if p.get("type") == "tool_call" and p.get("tool_calls")
    ]

    for part in tool_call_parts:
        for tool_call in part["tool_calls"]:
            if tool_call.get("name") not in supported or not tool_call.get("result"):
                continue
            try:
                result_data = json.loads(tool_call["result"])
                for item in result_data.get("results", []):
                    if idx := item.get("index"):
                        web_search_results[idx] = {
                            "url": item.get("url"),
                            "title": item.get("title"),
                            "snippet": item.get("snippet"),
                        }
            except (json.JSONDecodeError, KeyError):
                pass

    if not web_search_results:
        return {}

    ref_indices = {m.strip() for m in re.findall(r"<ref>(.*?)</ref>", accumulated_text)}
    used_refs = []
    for ref_index in ref_indices:
        if ref_index not in web_search_results:
            continue
        payload = {"index": ref_index, **web_search_results[ref_index]}
        if favicon := sp.temporary_cache.get("_ws_favicon", {}).get(payload["url"]):
            payload["favicon"] = favicon
        used_refs.append(payload)

    return {"used": used_refs} if used_refs else {}


def sanitize_message_content(content: dict) -> dict:
    if not isinstance(content, dict):
        raise ValueError("Missing key: content")

    normalized = deepcopy(content)
    message_type = normalized.get("type")
    if message_type not in {"user", "bot"}:
        raise ValueError("Invalid key: content.type")

    message_parts = normalized.get("message")
    if not isinstance(message_parts, list):
        raise ValueError("Missing key: content.message")
    normalized["message"] = strip_message_parts_path_fields(message_parts)
    return normalized


def extract_platform_message_text(content: dict | None) -> str:
    if not isinstance(content, dict):
        return ""
    message_parts = content.get("message")
    if not isinstance(message_parts, list):
        return ""
    texts: list[str] = []
    for part in message_parts:
        if isinstance(part, dict) and part.get("type") == "plain":
            text = part.get("text")
            if isinstance(text, str):
                texts.append(text)
    return "".join(texts)


def build_webchat_unified_msg_origin(session) -> str:
    message_type = (
        MessageType.GROUP_MESSAGE.value
        if session.is_group
        else MessageType.FRIEND_MESSAGE.value
    )
    return (
        f"{session.platform_id}:{message_type}:"
        f"{session.platform_id}!{session.creator}!{session.session_id}"
    )


def build_thread_unified_msg_origin(creator: str, thread_id: str) -> str:
    return f"webchat:{MessageType.FRIEND_MESSAGE.value}:webchat!{creator}!{thread_id}"


def serialize_thread(thread) -> dict:
    from astrbot.core.utils.datetime_utils import to_utc_isoformat

    return {
        "thread_id": thread.thread_id,
        "parent_session_id": thread.parent_session_id,
        "parent_message_id": thread.parent_message_id,
        "base_checkpoint_id": thread.base_checkpoint_id,
        "selected_text": thread.selected_text,
        "created_at": to_utc_isoformat(thread.created_at),
        "updated_at": to_utc_isoformat(thread.updated_at),
    }


def serialize_history_entry(history) -> dict:
    """Serialize a PlatformMessageHistory record with UTC-aware timestamps.

    Args:
        history: A PlatformMessageHistory instance. Must not be None.

    Returns:
        Dict with all model fields plus created_at/updated_at serialized as
        UTC-aware ISO strings (e.g. ``2026-07-06T04:00:00+00:00``).
    """
    return {
        **history.model_dump(),
        "created_at": to_utc_isoformat(history.created_at),
        "updated_at": to_utc_isoformat(history.updated_at),
    }


def find_checkpoint_index(history: list[dict], checkpoint_id: str) -> int | None:
    for index, message in enumerate(history):
        if get_checkpoint_id(message) == checkpoint_id:
            return index
    return None


def find_turn_range(history: list[dict], checkpoint_id: str) -> tuple[int, int] | None:
    checkpoint_index = find_checkpoint_index(history, checkpoint_id)
    if checkpoint_index is None:
        return None

    start = 0
    for index in range(checkpoint_index - 1, -1, -1):
        if is_checkpoint_message(history[index]):
            start = index + 1
            break
    return start, checkpoint_index


def is_latest_checkpoint(history: list[dict], checkpoint_id: str) -> bool:
    for message in reversed(history):
        current_checkpoint_id = get_checkpoint_id(message)
        if current_checkpoint_id:
            return current_checkpoint_id == checkpoint_id
    return False


def replace_user_conversation_content(original_content, edited_text: str):
    if isinstance(original_content, str):
        return edited_text
    if not isinstance(original_content, list):
        return edited_text

    result: list[dict] = []
    inserted_text = False
    for part in original_content:
        if not isinstance(part, dict):
            result.append(part)
            continue
        if part.get("type") != "text":
            result.append(part)
            continue
        text = part.get("text")
        if isinstance(text, str) and text.startswith("<system_reminder>"):
            result.append(part)
            continue
        if not inserted_text and edited_text:
            result.append({"type": "text", "text": edited_text})
            inserted_text = True

    if not inserted_text and edited_text:
        result.insert(0, {"type": "text", "text": edited_text})
    return result


def replace_assistant_conversation_content(
    original_content,
    edited_text: str,
    reasoning: str,
):
    if isinstance(original_content, str):
        return edited_text
    if not isinstance(original_content, list):
        return [{"type": "text", "text": edited_text}] if edited_text else []

    result: list[dict] = []
    inserted_text = False
    inserted_think = False
    for part in original_content:
        if not isinstance(part, dict):
            result.append(part)
            continue
        if part.get("type") == "text":
            if not inserted_text and edited_text:
                result.append({"type": "text", "text": edited_text})
                inserted_text = True
            continue
        if part.get("type") == "think":
            if not inserted_think and reasoning:
                result.append({"type": "think", "think": reasoning})
                inserted_think = True
            continue
        result.append(part)

    if reasoning and not inserted_think:
        result.insert(0, {"type": "think", "think": reasoning})
    if edited_text and not inserted_text:
        result.append({"type": "text", "text": edited_text})
    return result


def find_turn_user_index(history: list[dict], start: int, end: int) -> int | None:
    for index in range(start, end):
        message = history[index]
        if isinstance(message, dict) and message.get("role") == "user":
            return index
    return None


def find_turn_final_assistant_index(
    history: list[dict], start: int, end: int
) -> int | None:
    for index in range(end - 1, start - 1, -1):
        message = history[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        if message.get("tool_calls") and not message.get("content"):
            continue
        return index
    return None


def extract_attachment_ids(history_list) -> list[str]:
    attachment_ids = []
    for history in history_list:
        content = history.content
        if not content or "message" not in content:
            continue
        message_parts = content.get("message", [])
        for part in message_parts:
            attachment_ids.extend(message_part_attachment_ids(part))
    return attachment_ids


class ChatServiceError(Exception):
    pass


class RemoteChatAcceptanceUnknown(ChatServiceError):
    """The remote instance may have accepted the message."""


@dataclass(slots=True)
class ChatRunState:
    """State owned by a WebChat generation independently of its subscribers."""

    run_id: str
    username: str
    session_id: str
    llm_checkpoint_id: str
    platform_history_id: str
    back_queue: asyncio.Queue
    input_message: dict | None = None
    unified_input_message: dict | None = None
    user_message_id: int | None = None
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    message_parts: list[dict] = field(default_factory=list)
    agent_stats: dict = field(default_factory=dict)
    file_changes: dict = field(default_factory=dict)
    llm_request_injections: dict = field(default_factory=dict)
    dev_mode_visible: bool = False
    """Whether this run's owner may receive developer-mode snapshots live."""
    refs: dict = field(default_factory=dict)
    dev_snapshots: dict[str, dict] = field(default_factory=dict)
    """Developer-mode LLM request envelopes seen by this run, keyed by id.

    Memory only: the envelopes are live telemetry for the inspector and never
    reach the history row.
    """
    dev_turn_id: str | None = None
    # A run has at most one unified forwarder; two registration paths (goal
    # registrar + system announce) must not double its frames.
    unified_forwarded: bool = False
    """Turn id shared by the run's snapshots; used to bind the bot message."""
    revision: int = 0
    status: str = "running"
    task: asyncio.Task[None] | None = None
    preceding_plain_text: str = ""
    segment_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    history_record: PlatformMessageHistory | None = None
    """History row for the current chronological segment.

    Mid-segment saves rewrite the same row. A user follow-up closes this
    segment and starts a new row after the user's chronological boundary.
    """
    history_parts: list[dict] = field(default_factory=list)
    """Parts already written into the current segment history row."""


class ChatService:
    def __init__(
        self,
        db: BaseDatabase,
        core_lifecycle: AstrBotCoreLifecycle,
    ) -> None:
        self.db = db
        self.core_lifecycle = core_lifecycle
        self.attachments_dir = os.path.join(get_astrbot_data_path(), "attachments")
        self.webchat_img_dir = os.path.join(get_astrbot_data_path(), "webchat", "imgs")
        os.makedirs(self.attachments_dir, exist_ok=True)

        self.conv_mgr = core_lifecycle.conversation_manager
        self.platform_history_mgr = core_lifecycle.platform_message_history_manager
        self.umop_config_router = core_lifecycle.umop_config_router
        self.running_convs: dict[str, bool] = {}
        self.session_list_snapshots: dict[
            str, tuple[float, str, str | None, bool, list[str]]
        ] = {}
        self.chat_runs: dict[str, ChatRunState] = {}
        self.chat_runs_by_session: dict[str, set[str]] = {}
        self.unified_stream_hub = UnifiedStreamHub()
        # Full payloads referenced by result_ref/snapshot_ref/text_ref. The
        # store is a short-lived transport cache; ownership is checked on every
        # read and entries expire so a long-lived dashboard process cannot grow
        # without bound.
        self.unified_large_frames: dict[str, dict] = {}
        self.unified_large_frame_bytes = 0
        self._unified_publish_tasks: set[asyncio.Task[None]] = set()
        self.session_message_chains: WeakSet[SessionMessageChain] = WeakSet()
        self.session_message_stop_revisions: dict[str, int] = {}
        self.chunked_uploads = ChunkedUploadService(
            Path(get_astrbot_data_path()) / "webchat" / ".chunks"
        )

    async def session_config(
        self, owner: str, session_id: str, config_id: str | None = None
    ) -> dict:
        """Read or change the effective configuration of an owned chat session.

        Args:
            owner: Trusted resource owner from authentication.
            session_id: Existing WebChat session, including a side conversation.
            config_id: Valid profile to bind, or None to read the binding.

        Returns:
            The session's effective config ID without routes or config contents.

        Raises:
            ChatServiceError: The session or profile is unavailable.
        """
        session = await self.require_owned_chat_session(
            owner, session_id, allow_thread=True
        )
        umo = (
            build_thread_unified_msg_origin(owner, session_id)
            if isinstance(session, WebChatThread)
            else build_webchat_unified_msg_origin(session)
        )
        router = self.umop_config_router
        write_binding = config_id is not None
        if config_id is None:
            config_id = router.get_conf_id_for_umop(umo) or "default"
        if (
            not isinstance(config_id, str)
            or config_id not in self.core_lifecycle.astrbot_config_mgr.confs
        ):
            raise ChatServiceError("Config profile is unavailable")
        # Persist default too: deleting it would re-enable a wildcard route.
        if write_binding:
            await router.update_route(umo, config_id)
        return {"config_id": config_id}

    def _default_config(self):
        conf = self.core_lifecycle.astrbot_config_mgr.confs.get("default")
        if conf is None:
            raise ChatServiceError("Default config profile is unavailable")
        return conf

    def get_chatui_thinking_effort(self) -> dict:
        """Read the ChatUI thinking-effort presets from the config file.

        Returns:
            Normalized ``{"active_preset", "value", "presets"}``; corrupt
            entries are dropped instead of failing the request.
        """
        chatui = self._default_config().get("chatui")
        raw = chatui.get("thinking_effort") if isinstance(chatui, dict) else None
        return normalize_thinking_effort_settings(raw)

    def _write_chatui(self, **sections: dict) -> None:
        """Persist chatui sub-sections while keeping the siblings intact.

        `save_config` shallow-merges at the top level, so handing over
        ``{"chatui": ...}`` replaces the whole section: merge first, or writing
        the effort presets would silently drop the quick messages (and vice
        versa).

        Args:
            **sections: Sub-sections to replace, keyed by their config name.
        """
        chatui = self._default_config().get("chatui")
        merged = dict(chatui) if isinstance(chatui, dict) else {}
        merged.update(sections)
        self._default_config().save_config({"chatui": merged})

    def get_chatui_quick_messages(self) -> dict:
        """Read the ChatUI click-to-send phrases from the config file.

        Returns:
            Normalized ``{"items": [{"id", "content"}]}``; corrupt entries are
            dropped instead of failing the request.
        """
        chatui = self._default_config().get("chatui")
        raw = chatui.get("quick_messages") if isinstance(chatui, dict) else None
        return normalize_quick_messages(raw)

    def replace_chatui_quick_messages(self, items_raw: object) -> dict:
        """Replace the whole quick-message list.

        Args:
            items_raw: Candidate item list from the editor.

        Returns:
            The normalized settings as persisted.

        Raises:
            ChatServiceError: If the list is unusable.
        """
        try:
            items = validate_quick_messages(items_raw)
        except ValueError as exc:
            raise ChatServiceError(str(exc)) from exc
        settings = {"items": items}
        self._write_chatui(quick_messages=settings)
        return settings

    def replace_chatui_thinking_effort(
        self,
        presets_raw: object,
        active_preset: object,
        value: object | None = None,
    ) -> dict:
        """Replace the preset list and the active selection as one unit.

        Args:
            presets_raw: Candidate preset list from the editor.
            active_preset: Preset id to activate; falls back to the first
                preset (or empty) when it names nothing.
            value: Selected effort value, or None to keep the stored one.

        Returns:
            The normalized settings as persisted.

        Raises:
            ChatServiceError: If the preset list or the value is unusable.
        """
        try:
            presets = validate_thinking_effort_presets(presets_raw)
        except ValueError as exc:
            raise ChatServiceError(str(exc)) from exc

        active = active_preset.strip() if isinstance(active_preset, str) else ""
        if not any(preset["id"] == active for preset in presets):
            active = presets[0]["id"] if presets else ""

        if value is None:
            stored_value = self.get_chatui_thinking_effort()["value"]
        else:
            try:
                stored_value = normalize_thinking_effort_value(value)
            except ValueError as exc:
                raise ChatServiceError(str(exc)) from exc

        settings = {
            "active_preset": active,
            "value": stored_value,
            "presets": presets,
        }
        self._write_chatui(thinking_effort=settings)
        return settings

    def get_chatui_developer_mode(self) -> bool:
        """Read whether the ChatUI developer mode is enabled.

        Returns:
            The stored flag; anything but a real boolean reads as disabled.
        """
        chatui = self._default_config().get("chatui")
        raw = chatui.get("developer_mode") if isinstance(chatui, dict) else None
        return normalize_developer_mode(raw)

    def set_chatui_developer_mode(self, enabled: object) -> dict:
        """Enable or disable the ChatUI developer mode.

        Args:
            enabled: Requested state; must be a real boolean.

        Returns:
            ``{"enabled": bool}`` as persisted.

        Raises:
            ChatServiceError: If the value is not a boolean.
        """
        if not isinstance(enabled, bool):
            raise ChatServiceError("developer_mode must be a boolean")
        self._write_chatui(developer_mode=enabled)
        return {"enabled": enabled}

    async def _require_owned_platform_session(
        self,
        username: str,
        session_id: str,
    ) -> PlatformSession:
        """Load a platform session and verify the caller owns it.

        Args:
            username: Trusted dashboard username from authentication.
            session_id: Session id whose ownership is required.

        Returns:
            The owned platform session.

        Raises:
            ChatServiceError: The session is missing or owned by another user.
        """
        session = await self.db.get_platform_session_by_id(session_id)
        if (
            session is None
            or session.creator != username
            or session.platform_id != "webchat"
        ):
            raise ChatServiceError("Permission denied")
        return session

    async def get_llm_snapshots(
        self,
        username: str,
        session_id: str,
        *,
        message_id: int | str | None = None,
        turn_id: str | None = None,
        limit: int = 50,
    ) -> dict:
        """List the LLM request snapshots of one owned chat session.

        Args:
            username: Trusted dashboard username from authentication.
            session_id: WebChat session id.
            message_id: Resolve the turn through a recorded message binding.
            turn_id: Explicit turn filter.
            limit: Maximum number of envelopes to return.

        Returns:
            The recorder's list payload (``enabled``, ``expired``, ``items``,
            ``limits``, ``dropped``) with ``enabled`` read from the live
            developer-mode setting.

        Raises:
            ChatServiceError: The caller does not own the session.
        """
        await self._require_owned_platform_session(username, session_id)
        listed = request_snapshots.list_for_session(
            session_id,
            message_id=message_id,
            turn_id=turn_id,
            limit=limit,
        )
        try:
            listed["enabled"] = self.get_chatui_developer_mode()
        except ChatServiceError:
            # A missing default profile must not hide an otherwise usable list.
            listed["enabled"] = False
        return listed

    async def get_llm_snapshot(self, username: str, snapshot_id: str) -> dict:
        """Read one stored snapshot, its raw payload and its derived view.

        Args:
            username: Trusted dashboard username from authentication.
            snapshot_id: Id carried by the snapshot event.

        Returns:
            ``{"envelope", "raw", "view"}``. The envelope is the stored
            envelope with ``raw`` removed, so the payload is shipped exactly
            once.

        Raises:
            ChatServiceError: The snapshot is unknown or its session is not
                owned by the caller.
        """
        snapshot = request_snapshots.get(snapshot_id)
        if not isinstance(snapshot, dict):
            raise ChatServiceError("Snapshot not found")
        session_id = snapshot.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise ChatServiceError("Snapshot not found")
        await self._require_owned_platform_session(username, session_id)
        return {
            "envelope": {key: value for key, value in snapshot.items() if key != "raw"},
            "raw": snapshot.get("raw"),
            "view": build_snapshot_view(snapshot),
        }

    @staticmethod
    def get_llm_snapshot_limits() -> dict:
        """Return the public retention limits of the snapshot store."""
        return request_snapshots.limits()

    def _merge_snapshot_event(self, run: ChatRunState, items: list[dict]) -> None:
        """Fold one snapshot event batch into the run's developer state.

        Args:
            run: Chat run receiving the envelopes.
            items: Envelopes carried by the event; malformed entries are
                dropped instead of raising into the stream.
        """
        if not run.dev_mode_visible:
            return
        envelopes: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            snapshot_id = item.get("snapshot_id")
            if not isinstance(snapshot_id, str) or not snapshot_id:
                continue
            turn_id = item.get("turn_id")
            if run.dev_turn_id is None and isinstance(turn_id, str) and turn_id:
                run.dev_turn_id = turn_id
            run.dev_snapshots[snapshot_id] = item
            envelopes.append(item)
        if not envelopes:
            # Malformed or fully ignored batches are noise; do not bump the
            # run revision or wake subscribers with an empty event.
            return
        limits = request_snapshots.limits()
        max_snapshots = limits.get("max_per_session") or limits.get(
            "max_snapshots_per_session"
        )
        if (
            isinstance(max_snapshots, int)
            and not isinstance(max_snapshots, bool)
            and max_snapshots > 0
        ):
            # Dicts preserve insertion order, so dropping from the front keeps
            # the newest envelopes exactly like the recorder's own cap.
            while len(run.dev_snapshots) > max_snapshots:
                run.dev_snapshots.pop(next(iter(run.dev_snapshots)))
        self._publish_chat_run(
            run,
            {"type": "llm_request_snapshots", "data": {"items": envelopes}},
        )

    def _bind_snapshot_message(self, run: ChatRunState) -> None:
        """Bind the run's history row to its developer-mode turn.

        Args:
            run: Chat run whose row and turn id are bound; a no-op until both
                are known.
        """
        if run.dev_turn_id and run.history_record:
            request_snapshots.bind_message(
                run.history_record.id,
                run.dev_turn_id,
                run.session_id,
            )

    async def get_branch_relations(
        self, username: str | None = None
    ) -> dict[str, dict]:
        """Read branch metadata and scope account requests to their owner.

        Args:
            username: Optional trusted owner for account-backed relation filtering.

        Returns:
            Branch relations whose endpoints belong to the requesting account.
        """
        relations = await self.db.get_branch_relations()
        if username is None or dashboard_account_context.get() is None:
            return relations
        sessions = await self.db.get_platform_sessions_by_ids(
            list(
                {
                    sid
                    for child, relation in relations.items()
                    for sid in (child, relation["source_session_id"])
                }
            )
        )
        owned_ids = {
            s.session_id
            for s in sessions
            if s.creator == username and s.platform_id == "webchat"
        }
        return {
            child: relation
            for child, relation in relations.items()
            if child in owned_ids and relation["source_session_id"] in owned_ids
        }

    async def build_user_message_parts(self, message: str | list) -> list[dict]:
        if isinstance(message, list) and webchat_resource_owner.get() is not None:
            # Reject the whole message before history or queues are modified.
            for part in message:
                if isinstance(part, dict) and part.get("type") in {
                    "image",
                    "record",
                    "audio",
                    "video",
                    "file",
                }:
                    attachment_id = part.get("attachment_id")
                    if (
                        not attachment_id
                        or await self.db.get_attachment_by_id(str(attachment_id))
                        is None
                    ):
                        raise ChatServiceError("Attachment is unavailable")
        return await build_webchat_message_parts(
            message,
            get_attachment_by_id=self.db.get_attachment_by_id,
            strict=False,
        )

    async def create_attachment_from_file(
        self, filename: str, attach_type: str, display_name: str | None = None
    ) -> dict | None:
        return await create_attachment_part_from_existing_file(
            filename,
            attach_type=attach_type,
            insert_attachment=self.db.insert_attachment,
            attachments_dir=self.attachments_dir,
            fallback_dirs=[self.webchat_img_dir],
            display_name=display_name,
        )

    async def resolve_webchat_file(
        self, filename: str | None
    ) -> tuple[str, str | None]:
        if not filename:
            raise ChatServiceError("Missing key: filename")

        if (
            Path(filename).name != filename
            or "\\" in filename
            or filename in {".", ".."}
        ):
            raise ChatServiceError("Invalid filename")
        safe_name = filename
        attachments_dir = Path(self.attachments_dir).resolve(strict=False)
        file_path = (attachments_dir / safe_name).resolve(strict=False)
        file_root = attachments_dir

        if not file_path.exists():
            webchat_img_dir = Path(self.webchat_img_dir).resolve(strict=False)
            webchat_file_path = (webchat_img_dir / safe_name).resolve(strict=False)
            if webchat_file_path.exists():
                file_path = webchat_file_path
                file_root = webchat_img_dir

        if not file_path.is_relative_to(file_root):
            raise ChatServiceError("Invalid file path")
        if not file_path.exists():
            raise ChatServiceError("File access error")

        principal = dashboard_account_context.get()
        if principal is not None:
            attachment = await self.db.get_attachment_by_path(str(file_path))
            if attachment is None:
                raise ChatServiceError("File access error")

        filename_ext = file_path.suffix.lower()
        if filename_ext == ".wav":
            return str(file_path), "audio/wav"
        if filename_ext in WEBCHAT_IMAGE_MIME_TYPES:
            return str(file_path), WEBCHAT_IMAGE_MIME_TYPES[filename_ext]
        return str(file_path), None

    async def resolve_webchat_file_from_dashboard_query(
        self,
        filename: str | None,
    ) -> tuple[str, str | None]:
        return await self.resolve_webchat_file(filename)

    async def resolve_attachment_file(
        self,
        attachment_id: str | None,
    ) -> tuple[str, str | None]:
        if not attachment_id:
            raise ChatServiceError("Missing key: attachment_id")

        attachment = await self.db.get_attachment_by_id(attachment_id)
        if not attachment:
            raise ChatServiceError("Attachment not found")

        file_path = Path(attachment.path).resolve(strict=False)
        if not any(
            file_path.is_relative_to(Path(root).resolve())
            for root in (self.attachments_dir, self.webchat_img_dir)
        ):
            raise ChatServiceError("File access error")
        if not file_path.exists():
            raise ChatServiceError("File access error")
        return str(file_path), attachment.mime_type

    async def resolve_attachment_file_from_dashboard_query(
        self,
        attachment_id: str | None,
    ) -> tuple[str, str | None]:
        return await self.resolve_attachment_file(attachment_id)

    async def save_uploaded_file(self, file) -> dict:
        if (file.content_length or 0) > MAX_UPLOAD_FILE_SIZE_BYTES:
            raise ChatServiceError(
                f"File too large (limit {MAX_UPLOAD_FILE_SIZE_MB} MB)"
            )
        filename = sanitize_upload_filename(file.filename)
        content_type = file.content_type or "application/octet-stream"

        if content_type.startswith("image"):
            attach_type = "image"
        elif content_type.startswith("audio"):
            attach_type = "record"
        elif content_type.startswith("video"):
            attach_type = "video"
        else:
            attach_type = "file"

        attachments_dir = Path(self.attachments_dir).resolve(strict=False)
        file_path = (attachments_dir / unique_attachment_filename(filename)).resolve(
            strict=False
        )
        if not file_path.is_relative_to(attachments_dir):
            raise ChatServiceError("Invalid filename")

        try:
            await file.save(str(file_path), max_bytes=MAX_UPLOAD_FILE_SIZE_BYTES)
        except UploadTooLargeError as exc:
            raise ChatServiceError(
                f"File too large (limit {MAX_UPLOAD_FILE_SIZE_MB} MB)"
            ) from exc
        if file_path.stat().st_size > MAX_UPLOAD_FILE_SIZE_BYTES:
            file_path.unlink(missing_ok=True)
            raise ChatServiceError(
                f"File too large (limit {MAX_UPLOAD_FILE_SIZE_MB} MB)"
            )
        if attach_type == "image":
            detected_mime_type = await detect_image_mime_type_async(
                file_path,
                default_mime_type=None,
            )
            if detected_mime_type:
                content_type = detected_mime_type
                detected_suffix = MEDIA_MIME_EXTENSIONS.get(detected_mime_type)
                if detected_suffix and file_path.suffix.lower() != detected_suffix:
                    target_path = file_path.with_suffix(detected_suffix)
                    if target_path.exists() or len(target_path.name.encode()) > 255:
                        target_path = attachments_dir / unique_attachment_filename(
                            os.path.splitext(filename)[0] + detected_suffix
                        )
                    await asyncio.to_thread(file_path.rename, target_path)
                    file_path = target_path
                    filename = os.path.splitext(filename)[0] + detected_suffix
        attachment = await self.db.insert_attachment(
            path=str(file_path),
            type=attach_type,
            mime_type=content_type,
        )

        if not attachment:
            raise ChatServiceError("Failed to create attachment")

        return {
            "attachment_id": attachment.attachment_id,
            "filename": filename,
            "stored_filename": os.path.basename(attachment.path),
            "type": attach_type,
        }

    async def save_uploaded_file_from_dashboard_files(self, files) -> dict:
        if "file" not in files:
            raise ChatServiceError("Missing key: file")
        return await self.save_uploaded_file(files["file"])

    def upload_init(self, data: object, *, owner: str = "") -> dict:
        """Validate attachment metadata and create an owned upload session.

        Args:
            data: Filename, total size and optional MIME type.
            owner: Authenticated username owning the session.

        Returns:
            Upload ID, chunk size and number of chunks.

        Raises:
            ChatServiceError: Metadata is invalid or exceeds the size limit.
        """
        payload = data if isinstance(data, dict) else {}
        original_filename = str(payload.get("filename") or "")
        total_size = payload.get("total_size", 0)

        if not original_filename:
            raise ChatServiceError("Missing key: filename")
        if not isinstance(total_size, int) or total_size <= 0:
            raise ChatServiceError("Invalid file size")
        if total_size > MAX_UPLOAD_FILE_SIZE_BYTES:
            raise ChatServiceError(
                f"File too large (limit {MAX_UPLOAD_FILE_SIZE_MB} MB)"
            )

        self.chunked_uploads.ensure_cleanup_task_started()
        try:
            session = self.chunked_uploads.init_session(
                owner=owner,
                purpose="chat_attachment",
                filename=sanitize_upload_filename(original_filename),
                original_filename=original_filename,
                total_size=total_size,
                meta={
                    "content_type": payload.get("content_type")
                    or "application/octet-stream"
                },
            )
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

        return {
            "upload_id": session.id,
            "chunk_size": session.chunk_size,
            "total_chunks": session.total_chunks,
        }

    async def upload_chunk(
        self,
        *,
        upload_id: str | None,
        chunk_index_str: str | None,
        chunk_file: Any | None,
        owner: str = "",
    ) -> dict:
        if not upload_id or chunk_index_str is None or not chunk_file:
            raise ChatServiceError("Missing required parameters")

        try:
            chunk_index = int(chunk_index_str)
        except ValueError as exc:
            raise ChatServiceError("Invalid chunk_index") from exc

        try:
            return await self.chunked_uploads.save_chunk(
                upload_id, chunk_index, chunk_file, owner=owner
            )
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

    async def upload_complete(self, data: object, *, owner: str = "") -> dict:
        """Assemble uploaded chunks and use the normal attachment save path.

        Args:
            data: Request payload containing the upload ID.
            owner: Authenticated username owning the session.

        Returns:
            Attachment metadata from the unified save operation.

        Raises:
            ChatServiceError: The session or its chunks cannot be used.
        """
        payload = data if isinstance(data, dict) else {}
        upload_id = payload.get("upload_id")
        if not upload_id:
            raise ChatServiceError("Missing key: upload_id")

        try:
            session = self.chunked_uploads.get_session(upload_id, owner=owner)
            # Merge outside the chunk dir: assemble() removes that dir on success.
            merged_path = self.chunked_uploads.chunks_root / f"{upload_id}.merged"
            await self.chunked_uploads.assemble(upload_id, merged_path, owner=owner)
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

        try:
            upload = LocalUploadFile(
                merged_path,
                session.filename,
                session.meta.get("content_type"),
            )
            result = await self.save_uploaded_file(upload)
        finally:
            merged_path.unlink(missing_ok=True)

        logger.info(
            f"Chunked attachment upload completed: {session.filename}, "
            f"size={session.total_size}, chunks={session.total_chunks}"
        )
        return result

    async def upload_abort(self, data: object, *, owner: str = "") -> None:
        payload = data if isinstance(data, dict) else {}
        upload_id = payload.get("upload_id")
        if not upload_id:
            return

        try:
            if await self.chunked_uploads.abort(upload_id, owner=owner):
                logger.info(f"Aborted chunked attachment upload: {upload_id}")
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

    def upload_status(self, data: object, *, owner: str = "") -> dict:
        payload = data if isinstance(data, dict) else {}
        upload_id = payload.get("upload_id")
        if not upload_id:
            raise ChatServiceError("Missing key: upload_id")

        try:
            return self.chunked_uploads.session_status(upload_id, owner=owner)
        except ChunkedUploadError as exc:
            raise ChatServiceError(str(exc)) from exc

    async def delete_threads_by_ids(self, thread_ids: list[str], creator: str) -> None:
        """Clean up thread state before removing records needed by ownership checks.

        Args:
            thread_ids: Identifiers of threads already authorized for deletion.
            creator: Owner whose thread conversations should be removed.
        """
        for thread_id in thread_ids:
            unified_msg_origin = build_thread_unified_msg_origin(creator, thread_id)
            active_event_registry.request_agent_stop_all(unified_msg_origin)
            tasks = []
            for run_id in list(self.chat_runs_by_session.get(thread_id, set())):
                run = self.chat_runs.get(run_id)
                if run and run.task and not run.task.done():
                    run.task.cancel()
                    tasks.append(run.task)
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await self.conv_mgr.delete_conversations_by_user_id(unified_msg_origin)
            history = await self.platform_history_mgr.get(
                platform_id="webchat_thread",
                user_id=thread_id,
                page=1,
                page_size=100000,
            )
            await self.platform_history_mgr.delete(
                platform_id="webchat_thread",
                user_id=thread_id,
                offset_sec=99999999,
            )
            attachment_ids = extract_attachment_ids(history)
            webchat_queue_mgr.remove_queues(thread_id)
            self.running_convs.pop(thread_id, None)
            from astrbot.core.subagent_manager import SubAgentManager
            from astrbot.core.subagent_progress import subagent_progress

            await SubAgentManager.cleanup_session(unified_msg_origin)
            attachment_ids.extend(
                await subagent_progress.delete_session(thread_id, db=self.db)
            )
            if attachment_ids:
                principal = dashboard_account_context.get()
                await self.delete_attachments(
                    attachment_ids,
                    owner=principal.resource_owner if principal is not None else None,
                )
            await self.db.delete_webchat_thread(thread_id)

    async def load_current_conversation_history(self, session) -> tuple[str, list]:
        unified_msg_origin = build_webchat_unified_msg_origin(session)
        conversation_id = await self.conv_mgr.get_curr_conversation_id(
            unified_msg_origin
        )
        if not conversation_id:
            return "", []

        conversation = await self.conv_mgr.get_conversation(
            unified_msg_origin=unified_msg_origin,
            conversation_id=conversation_id,
        )
        if not conversation:
            return "", []

        try:
            history = json.loads(conversation.history or "[]")
        except json.JSONDecodeError:
            return "", []
        return conversation_id, history if isinstance(history, list) else []

    async def get_sorted_platform_history(self, session) -> list:
        history_list = await self.platform_history_mgr.get(
            platform_id=session.platform_id,
            user_id=session.session_id,
            page=1,
            page_size=100000,
        )
        history_list.sort(key=lambda item: (item.created_at, item.id))
        return history_list

    async def delete_platform_history_after(
        self, session, message_id: int
    ) -> list[int]:
        history_list = await self.get_sorted_platform_history(session)
        should_delete = False
        deleted_ids: list[int] = []
        for item in history_list:
            if should_delete:
                if item.id is not None:
                    deleted_ids.append(item.id)
                    await self.platform_history_mgr.delete_by_id(item.id)
                continue
            if item.id == message_id:
                should_delete = True
        return deleted_ids

    async def save_bot_message(
        self,
        webchat_conv_id: str,
        message_parts: list[dict],
        agent_stats: dict,
        refs: dict,
        llm_checkpoint_id: str | None = None,
        platform_history_id: str = "webchat",
        file_changes: dict | None = None,
        llm_request_injections: dict | None = None,
    ):
        return await self.platform_history_mgr.insert(
            platform_id=platform_history_id,
            user_id=webchat_conv_id,
            content=build_bot_history_content(
                message_parts,
                agent_stats=agent_stats,
                file_changes=file_changes,
                llm_request_injections=llm_request_injections,
                refs=refs,
            ),
            sender_id="bot",
            sender_name="bot",
            llm_checkpoint_id=llm_checkpoint_id,
        )

    def get_active_chat_runs(self, username: str, session_id: str) -> list[dict]:
        """Return resumable runs owned by a user in one chat session.

        Args:
            username: Authenticated run owner.
            session_id: WebChat session or thread identifier.

        Returns:
            Active run snapshots in creation order.
        """
        snapshots = []
        for run in self.chat_runs.values():
            if run.username != username or run.session_id != session_id:
                continue
            snapshots.append(
                {
                    "run_id": run.run_id,
                    "session_id": run.session_id,
                    "llm_checkpoint_id": run.llm_checkpoint_id,
                    "status": run.status,
                    "revision": run.revision,
                    "segment_id": run.segment_id,
                    "preceding_plain_text": run.preceding_plain_text,
                    "history_record_id": run.history_record.id
                    if run.history_record
                    else None,
                    "content": build_bot_history_content(
                        deepcopy(run.message_parts),
                        agent_stats=deepcopy(run.agent_stats),
                        file_changes=deepcopy(run.file_changes),
                        llm_request_injections=deepcopy(run.llm_request_injections),
                        refs=deepcopy(run.refs),
                    ),
                }
            )
        # Orphan runs (goal-loop / collab synthetic turns) register in the
        # webchat queue manager; expose them so the frontend recovery
        # snapshot works for them too.
        from astrbot.core.platform.sources.webchat.webchat_queue_mgr import (
            orphan_run_registry,
        )

        for orphan in orphan_run_registry.active_for_conversation(session_id):
            snapshots.append(
                {
                    "run_id": orphan.run_id,
                    "session_id": session_id,
                    "llm_checkpoint_id": None,
                    "status": "running",
                    "revision": len(orphan.message_parts),
                    "content": build_bot_history_content(
                        deepcopy(orphan.message_parts),
                    ),
                }
            )
        return snapshots

    @staticmethod
    def _publish_chat_run(run: ChatRunState, payload: dict) -> None:
        """Publish one output event without coupling the run to subscribers.

        Args:
            run: Chat run producing the event.
            payload: Existing WebChat event payload.
        """
        run.revision += 1
        item = (run.revision, payload)
        for subscriber in list(run.subscribers):
            try:
                subscriber.put_nowait(item)
            except asyncio.QueueFull:
                # Slow consumer (the SSE socket drains slower than the LLM
                # produces per-character chunks, and the frontend re-renders
                # markdown per chunk). Drop the OLDEST buffered events to fit
                # the new one and KEEP the subscriber attached — evicting it
                # (the old behavior) killed the SSE connection permanently,
                # freezing the bubble on 思考中 with no way to recover short
                # of a manual refresh.
                dropped = 0
                while True:
                    try:
                        subscriber.put_nowait(item)
                        break
                    except asyncio.QueueFull:
                        try:
                            subscriber.get_nowait()
                            dropped += 1
                        except asyncio.QueueEmpty:
                            subscriber.put_nowait(item)
                            break
                if dropped:
                    logger.debug(
                        "chat run %s: dropped %d oldest events for a slow subscriber",
                        run.run_id,
                        dropped,
                    )

    def _build_run_snapshot(
        self,
        run: ChatRunState,
        input_message: dict | None,
    ) -> dict:
        """Build the shared run snapshot payload.

        Args:
            run: Run to snapshot.
            input_message: User message embedded in the snapshot.

        Returns:
            Snapshot payload consumed by the legacy and unified streams.
        """
        return {
            "run_id": run.run_id,
            "session_id": run.session_id,
            "llm_checkpoint_id": run.llm_checkpoint_id,
            "status": run.status,
            "revision": run.revision,
            "segment_id": run.segment_id,
            "preceding_plain_text": run.preceding_plain_text,
            "input_message": input_message,
            "history_record_id": run.history_record.id if run.history_record else None,
            "content": build_bot_history_content(
                deepcopy(run.message_parts),
                agent_stats=deepcopy(run.agent_stats),
                file_changes=deepcopy(run.file_changes),
                llm_request_injections=deepcopy(run.llm_request_injections),
                refs=deepcopy(run.refs),
            ),
        }

    def _subscribe_chat_run(
        self,
        run: ChatRunState,
        *,
        include_snapshot: bool,
        saved_user_record=None,
    ) -> AsyncIterator[str]:
        """Create an SSE subscriber for a running chat generation.

        Args:
            run: Chat run to observe.
            include_snapshot: Whether to begin with accumulated run state.
            saved_user_record: Newly persisted user record for the legacy stream.

        Returns:
            SSE iterator detached from the generation task lifecycle.
        """
        subscriber: asyncio.Queue = asyncio.Queue(
            maxsize=CHAT_RUN_SUBSCRIBER_QUEUE_SIZE
        )
        run.subscribers.add(subscriber)
        snapshot = None
        if include_snapshot:
            snapshot = self._build_run_snapshot(run, run.input_message)
        snapshot_revision = run.revision

        async def stream():
            try:
                if snapshot is not None:
                    payload = {"type": "run_snapshot", "data": snapshot}
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                else:
                    session_info = {
                        "type": "session_id",
                        "data": None,
                        "session_id": run.session_id,
                        "run_id": run.run_id,
                    }
                    yield f"data: {json.dumps(session_info, ensure_ascii=False)}\n\n"
                    if saved_user_record:
                        user_saved_info = {
                            "type": "user_message_saved",
                            "data": {
                                "id": saved_user_record.id,
                                "created_at": to_utc_isoformat(
                                    saved_user_record.created_at
                                ),
                                "llm_checkpoint_id": run.llm_checkpoint_id,
                            },
                        }
                        yield f"data: {json.dumps(user_saved_info, ensure_ascii=False)}\n\n"

                while True:
                    try:
                        item = await asyncio.wait_for(subscriber.get(), timeout=1)
                    except asyncio.TimeoutError:
                        yield SSE_HEARTBEAT
                        continue
                    if item is None:
                        break
                    revision, payload = item
                    if include_snapshot and revision <= snapshot_revision:
                        continue
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            finally:
                run.subscribers.discard(subscriber)

        return stream()

    async def require_owned_chat_session(
        self, username: str, session_id: str, *, allow_thread: bool = False
    ) -> PlatformSession | WebChatThread:
        """Resolve a chat resource before subscribing or changing its runtime.

        Args:
            username: Trusted resource owner from authentication.
            session_id: Persisted conversation or thread identifier.
            allow_thread: Also accept a thread whose parent has the same owner.

        Returns:
            The owned WebChat session or thread.

        Raises:
            ChatServiceError: The resource or its parent is unavailable.
        """
        session = await self.db.get_platform_session_by_id(session_id)
        if session is not None:
            if session.creator == username and session.platform_id == "webchat":
                return session
        elif allow_thread:
            thread = await self.db.get_webchat_thread_by_id(session_id)
            if thread is not None and thread.creator == username:
                parent = await self.db.get_platform_session_by_id(
                    thread.parent_session_id
                )
                if (
                    parent is not None
                    and parent.creator == username
                    and parent.platform_id == "webchat"
                ):
                    if thread.parent_message_id:
                        message = await self.db.get_platform_message_history_by_id(
                            thread.parent_message_id
                        )
                        if (
                            message is None
                            or message.user_id != parent.session_id
                            or message.platform_id != parent.platform_id
                        ):
                            raise ChatServiceError("Permission denied")
                    return thread
        raise ChatServiceError("Permission denied")

    async def build_chat_run_stream(
        self,
        username: str,
        run_id: str,
    ) -> AsyncIterator[str]:
        """Attach a new SSE subscriber to an active chat run.

        Args:
            username: Authenticated run owner.
            run_id: Active run identifier.

        Returns:
            SSE iterator beginning with a full accumulated snapshot.

        Raises:
            ChatServiceError: If the run is absent or owned by another user.
        """
        run = self.chat_runs.get(run_id)
        if run is None:
            # Orphan runs (goal-loop / collab synthetic turns) live in the
            # webchat queue manager's registry; attach to their event fan-out.
            from astrbot.core.platform.sources.webchat.webchat_queue_mgr import (
                orphan_run_registry,
            )

            orphan = orphan_run_registry.get(run_id)
            if orphan is None:
                raise ChatServiceError(f"Chat run {run_id} not found")
            await self.require_owned_chat_session(
                username, orphan.conversation_id, allow_thread=True
            )
            return self._subscribe_orphan_run(orphan_run_registry, orphan)
        if run.username != username:
            raise ChatServiceError("Permission denied")
        await self.require_owned_chat_session(
            username, run.session_id, allow_thread=True
        )
        return self._subscribe_chat_run(run, include_snapshot=True)

    def _subscribe_orphan_run(self, registry, orphan) -> AsyncIterator[str]:
        """SSE over an orphan run's mirrored event fan-out.

        The recovery snapshot (accumulated message parts) is delivered by
        get_active_chat_runs; this stream serves the subsequent chunks and
        the terminal end event.
        """

        async def stream():
            import json as _json

            queue = registry.subscribe(orphan.run_id)
            if queue is None:
                return
            try:
                while True:
                    payload = await queue.get()
                    yield f"data: {_json.dumps(payload, ensure_ascii=False)}\n\n"
                    if payload.get("type") == "end":
                        return
            finally:
                registry.unsubscribe(orphan.run_id, queue)

        return stream()

    async def _consume_chat_run(self, run: ChatRunState) -> None:
        """Drain runner output, persist it, and fan it out to subscribers.

        Args:
            run: Chat run owning the producer queue and durable state.
        """
        # ask_user_choice renders exclusively as an `interactive_choice` part,
        # so the run suppresses its `tool_call` / `tool_call_result` events.
        # The id must live as long as the run, not as long as one accumulator:
        # the `interactive_choice` event flushes the record it lands in (which
        # retires `pending_accumulator`), and the tool result only arrives
        # after the user answers the box. Both accumulators share the set, and
        # the SSE fan-out below reads it too.
        suppressed_tool_call_ids: set[str] = set()
        pending_accumulator = BotMessageAccumulator(
            filtered_tool_call_ids=suppressed_tool_call_ids
        )
        display_accumulator = BotMessageAccumulator(
            filtered_tool_call_ids=suppressed_tool_call_ids
        )
        pending_agent_stats = {}
        pending_file_changes = {}
        pending_refs = {}

        async def flush_pending_bot_message(*, freeze_pending_tool_calls: bool):
            """Persist the pending segment and start the next one.

            Args:
                freeze_pending_tool_calls: Whether calls still waiting for a
                    result belong in the saved record. A mid-turn save (the
                    `interactive_choice` event) must not freeze them: the
                    agent may never run a sibling call of a paused turn, so
                    freezing leaves a permanently result-less card. They are
                    handed to the next accumulator instead, where the result
                    can still match them.
            """
            nonlocal pending_accumulator, pending_agent_stats, pending_refs
            nonlocal pending_file_changes
            if not (
                pending_accumulator.has_content()
                or pending_refs
                or pending_agent_stats
                or pending_file_changes
            ):
                return None

            message_parts_to_save = pending_accumulator.build_message_parts(
                include_pending_tool_calls=freeze_pending_tool_calls
            )
            if freeze_pending_tool_calls:
                for part in message_parts_to_save:
                    if part.get("type") == "tool_call":
                        for call in part.get("tool_calls", []):
                            if not call.get("finished_ts") and "result" not in call:
                                call["status"] = "interrupted"
                                call["finished_ts"] = time.time()
            plain_text = collect_plain_text_from_message_parts(message_parts_to_save)
            try:
                extracted_refs = extract_web_search_refs(
                    plain_text,
                    message_parts_to_save,
                )
            except Exception as exc:
                logger.exception(
                    f"Failed to extract web search refs: {exc}",
                    exc_info=True,
                )
                extracted_refs = pending_refs

            run.refs = extracted_refs
            # Mid-segment saves, including interactive choices, rewrite the
            # existing row. Only a user message starts a chronological segment.
            run.history_parts.extend(message_parts_to_save)
            if run.history_record is None:
                # First save of the turn: create the row this turn owns.
                run.history_record = await self.save_bot_message(
                    run.session_id,
                    run.history_parts,
                    run.agent_stats,
                    run.refs,
                    run.llm_checkpoint_id,
                    run.platform_history_id,
                    file_changes=run.file_changes,
                    llm_request_injections=run.llm_request_injections,
                )
            else:
                await self.platform_history_mgr.update(
                    message_id=run.history_record.id,
                    content=build_bot_history_content(
                        run.history_parts,
                        agent_stats=run.agent_stats,
                        file_changes=run.file_changes,
                        llm_request_injections=run.llm_request_injections,
                        refs=run.refs,
                    ),
                    llm_checkpoint_id=run.llm_checkpoint_id,
                )
            saved_record = run.history_record
            # Bind the row to the run's developer-mode turn, so the inspector
            # can load the snapshots behind this reply after a reload.
            self._bind_snapshot_message(run)
            pending_accumulator = BotMessageAccumulator(
                filtered_tool_call_ids=suppressed_tool_call_ids,
                # `build_message_parts(include_pending_tool_calls=True)` clears
                # the dict it froze into the saved parts, so this is empty
                # exactly when the calls were persisted.
                pending_tool_calls=pending_accumulator.pending_tool_calls,
            )
            pending_agent_stats = {}
            pending_file_changes = {}
            pending_refs = {}
            return saved_record

        self.running_convs[run.session_id] = True
        try:
            while True:
                result = await run.back_queue.get()
                if not result:
                    continue
                if result.get("message_id") and str(result["message_id"]) != run.run_id:
                    logger.warning("webchat stream message_id mismatch")
                    continue

                if result.get("type") == "_user_message_boundary":
                    completion = result["completion"]
                    admission = result.get("_agent_input_admission")
                    try:
                        if (
                            admission is not None
                            and admission.done()
                            and not admission.result()
                        ):
                            if not completion.done():
                                completion.set_result(None)
                            continue
                        # 2026-11-08 (elecvoid243): only a segment that already
                        # carries a visible reply is closed by a user boundary.
                        # Work-only output (thinking / tool calls) is carried
                        # into the turn's final record instead of becoming a
                        # bot row of its own — otherwise a follow-up leaves an
                        # empty or work-only bubble that is not an answer.
                        # A segment that was already saved mid-turn (e.g. an
                        # interactive choice) is a reply too, even when the
                        # pending accumulator has been reset since.
                        segment_has_reply = run.history_record is not None or any(
                            part.get("type") not in ("think", "tool_call")
                            for part in pending_accumulator.build_message_parts(
                                include_pending_tool_calls=False
                            )
                        )
                        saved = None
                        previous = None
                        if segment_has_reply:
                            saved = await flush_pending_bot_message(
                                freeze_pending_tool_calls=False
                            )
                            saved = saved or run.history_record
                            previous = serialize_history_entry(saved) if saved else None
                            if previous is not None:
                                # Updates persist through a separate DB session;
                                # the original row object still contains its
                                # first save.
                                previous["content"] = build_bot_history_content(
                                    deepcopy(run.history_parts),
                                    agent_stats=deepcopy(run.agent_stats),
                                    file_changes=deepcopy(run.file_changes),
                                    llm_request_injections=deepcopy(
                                        run.llm_request_injections
                                    ),
                                    refs=deepcopy(run.refs),
                                )
                        user = await self.platform_history_mgr.insert(
                            **result["history"]
                        )
                        if admission is not None:
                            if admission.done() and not admission.result():
                                await self.platform_history_mgr.delete_by_id(user.id)
                                if not completion.done():
                                    completion.set_result(None)
                                continue
                            # Transfer the provisional row to the sender, but keep
                            # the current output segment until input is accepted.
                            if not completion.done():
                                completion.set_result(user)
                            if not await admission:
                                continue
                        if not segment_has_reply:
                            # Keep accumulating: the pending parts, stats and
                            # injections roll into the next segment, and the
                            # live client keeps its single bot record (it moves
                            # that record below this user message).
                            if not completion.done():
                                completion.set_result(user)
                            continue
                        run.history_record = None
                        run.preceding_plain_text += (
                            collect_plain_text_from_message_parts(run.history_parts)
                        )
                        run.history_parts = []
                        run.segment_id = str(uuid.uuid4())
                        display_accumulator = BotMessageAccumulator(
                            filtered_tool_call_ids=suppressed_tool_call_ids,
                            pending_tool_calls=pending_accumulator.pending_tool_calls.copy(),
                        )
                        # The result event carries only an id and result. Keep
                        # pending call metadata in both live and resume state.
                        run.message_parts = _sanitize_ask_user_choice_tool_call_parts(
                            deepcopy(display_accumulator).build_message_parts(
                                include_pending_tool_calls=True
                            )
                        )
                        self._publish_chat_run(
                            run,
                            {
                                "type": "message_segment",
                                "data": {
                                    "previous": previous,
                                    "segment_id": run.segment_id,
                                    "preceding_plain_text": run.preceding_plain_text,
                                    "content": build_bot_history_content(
                                        deepcopy(run.message_parts)
                                    ),
                                    "user": serialize_history_entry(user),
                                    "client_message_id": result.get(
                                        "client_message_id"
                                    ),
                                },
                            },
                        )
                        if not completion.done():
                            completion.set_result(user)
                    except Exception as exc:
                        if not completion.done():
                            completion.set_exception(exc)
                        raise
                    continue

                result_text = result.get("data", "")
                msg_type = result.get("type")
                streaming = result.get("streaming", False)
                chain_type = result.get("chain_type")

                if msg_type == "follow_up_captured" and isinstance(result_text, dict):
                    # A history boundary can also precede a new turn. Persist
                    # membership only once the running agent consumes the input.
                    checkpoint_id = result_text.get("target_checkpoint_id")
                    user_message = run.unified_input_message
                    if (
                        isinstance(checkpoint_id, str)
                        and checkpoint_id
                        and user_message is not None
                    ):
                        content = {
                            **user_message["content"],
                            "follow_up_checkpoint_id": checkpoint_id,
                        }
                        await self.platform_history_mgr.update(
                            message_id=user_message["id"], content=content
                        )
                        user_message["content"] = content
                        if run.input_message is not None:
                            run.input_message["content"] = content
                        result = {
                            **result,
                            "data": {
                                **result_text,
                                "user_message_id": user_message["id"],
                            },
                        }
                    self._publish_chat_run(run, result)
                    continue

                if chain_type == "agent_stats":
                    try:
                        run.agent_stats = json.loads(result_text)
                    except (TypeError, json.JSONDecodeError):
                        run.agent_stats = {}
                    pending_agent_stats = run.agent_stats
                    self._publish_chat_run(
                        run,
                        {"type": "agent_stats", "data": run.agent_stats},
                    )
                    continue

                if chain_type == "file_changes":
                    try:
                        run.file_changes = json.loads(result_text)
                    except (TypeError, json.JSONDecodeError):
                        run.file_changes = {}
                    if not isinstance(run.file_changes, dict):
                        run.file_changes = {}
                    files = run.file_changes.get("files")
                    for item in files if isinstance(files, list) else []:
                        if isinstance(item, dict) and isinstance(item.get("path"), str):
                            item["_canonical_path"] = str(Path(item["path"]).resolve())
                    pending_file_changes = run.file_changes
                    self._publish_chat_run(
                        run,
                        {"type": "file_changes", "data": run.file_changes},
                    )
                    continue

                if chain_type == "llm_request_injections":
                    try:
                        run.llm_request_injections = json.loads(result_text)
                    except (TypeError, json.JSONDecodeError):
                        run.llm_request_injections = {}
                    self._publish_chat_run(
                        run,
                        {
                            "type": "llm_request_injections",
                            "data": run.llm_request_injections,
                        },
                    )
                    continue

                if chain_type == "llm_request_snapshots":
                    # Developer-mode telemetry: keep it in the run state and
                    # out of the persisted record. A malformed payload reads
                    # as an empty batch and never breaks the turn.
                    self._merge_snapshot_event(
                        run,
                        _parse_snapshot_event_items(result_text),
                    )
                    self._bind_snapshot_message(run)
                    continue

                attachment_saved_payload = None
                if msg_type == "subagent_event":
                    # Structured subagent progress: not plain text, so it
                    # bypasses add_plain and folds into a dedicated part.
                    # The payload is still published verbatim below.
                    event_data = result.get("data")
                    if isinstance(event_data, dict):
                        for accumulator in (pending_accumulator, display_accumulator):
                            accumulator.add_subagent_event(event_data)
                elif msg_type == "assistant_file_comments":
                    for accumulator in (pending_accumulator, display_accumulator):
                        accumulator.add_part(result_text)
                elif msg_type == "plain":
                    for accumulator in (pending_accumulator, display_accumulator):
                        accumulator.add_plain(
                            result_text,
                            chain_type=chain_type,
                            streaming=streaming,
                        )
                elif msg_type in {"image", "record", "file", "video"}:
                    prefix = {
                        "image": "[IMAGE]",
                        "record": "[RECORD]",
                        "file": "[FILE]",
                        "video": "[VIDEO]",
                    }[msg_type]
                    filename = str(result_text).replace(prefix, "", 1)
                    display_name = None
                    if msg_type in {"file", "video"} and "|" in filename:
                        filename, display_name = filename.split("|", 1)
                    part = await self.create_attachment_from_file(
                        filename,
                        msg_type,
                        display_name=display_name,
                    )
                    for accumulator in (pending_accumulator, display_accumulator):
                        accumulator.add_part(part)
                    if part and part.get("attachment_id") and part.get("type"):
                        attachment_saved_payload = {
                            "type": "attachment_saved",
                            "data": {
                                "id": part["attachment_id"],
                                "type": part["type"],
                            },
                        }

                # ask_user_choice renders exclusively as an `interactive_choice`
                # part, so its result must not reach the frontend either: the
                # frontend recognises it by the call id it remembered from the
                # `tool_call` event, and that memory lives in the SSE
                # connection — a page reloaded while the choice waits would
                # synthesise the same name-less "tool" card from it. The
                # accumulators above already dropped it from the parts.
                if chain_type == "tool_call_result":
                    parsed_result = BotMessageAccumulator._parse_json_object(
                        result_text
                    )
                    if (
                        parsed_result
                        and str(parsed_result.get("id") or "")
                        in suppressed_tool_call_ids
                    ):
                        continue

                # Spec §4.5: ask_user_choice pushes its choice payloads
                # straight onto the run's back_queue, but Agent Teams
                # runners collect through the system stream — mirror the
                # choice events to that stream verbatim. Additive only:
                # the run stream and the chat page's own choice flow are
                # untouched.
                if (
                    chain_type == "interactive_choice"
                    or msg_type == "interactive_choice_resolved"
                ):
                    await webchat_queue_mgr.put_system_event(run.session_id, result)

                # Stamp the answer / cancellation verdict onto the part this
                # turn already persisted. A successful submit always happens
                # while the run is alive (the tool is blocked awaiting the
                # future), so the part is already in `run.history_parts` and
                # the row is rewritten in place — the turn stays one record.
                if msg_type == "interactive_choice_resolved" and (
                    stamp_choice_resolution(run.history_parts, result.get("data"))
                ):
                    if run.history_record is not None:
                        await self.platform_history_mgr.update(
                            message_id=run.history_record.id,
                            content=build_bot_history_content(
                                run.history_parts,
                                agent_stats=run.agent_stats,
                                file_changes=run.file_changes,
                                llm_request_injections=run.llm_request_injections,
                                refs=run.refs,
                            ),
                            llm_checkpoint_id=run.llm_checkpoint_id,
                        )

                snapshot_accumulator = deepcopy(display_accumulator)
                # Read-path defence for the live/`run_snapshot` consumers: the
                # accumulator already suppresses ask_user_choice results, this
                # keeps a stale half (e.g. a result arriving before its
                # `tool_call` event) out of the reattach payload too.
                run.message_parts = _sanitize_ask_user_choice_tool_call_parts(
                    snapshot_accumulator.build_message_parts(
                        include_pending_tool_calls=True
                    )
                )
                self._publish_chat_run(run, result)
                if attachment_saved_payload:
                    self._publish_chat_run(run, attachment_saved_payload)

                should_save = False
                if msg_type == "end":
                    should_save = bool(
                        pending_accumulator.has_content()
                        or pending_refs
                        or pending_agent_stats
                        or pending_file_changes
                    )
                elif (streaming and msg_type == "complete") or not streaming:
                    if chain_type not in ("tool_call", "tool_call_result"):
                        should_save = True

                if should_save:
                    saved_record = await flush_pending_bot_message(
                        # A mid-turn save (the `interactive_choice` event lands
                        # here) must not freeze calls that are still waiting for
                        # a result — see `flush_pending_bot_message`.
                        freeze_pending_tool_calls=msg_type == "end",
                    )
                    if saved_record:
                        self._publish_chat_run(
                            run,
                            {
                                "type": "message_saved",
                                "data": {
                                    "id": saved_record.id,
                                    "created_at": to_utc_isoformat(
                                        saved_record.created_at
                                    ),
                                    "llm_checkpoint_id": run.llm_checkpoint_id,
                                },
                            },
                        )
                if msg_type == "end":
                    run.status = "completed"
                    break
        except asyncio.CancelledError:
            run.status = "stopped"
        except Exception as exc:
            run.status = "failed"
            logger.exception(f"WebChat run unexpected error: {exc}", exc_info=True)
            self._publish_chat_run(
                run,
                {"type": "error", "data": "WebChat run failed"},
            )
        finally:
            try:
                # Run teardown: the run is over, so a call still waiting for a
                # result will never get one — keep it visible in the record.
                saved_record = await asyncio.shield(
                    flush_pending_bot_message(freeze_pending_tool_calls=True)
                )
                if saved_record:
                    self._publish_chat_run(
                        run,
                        {
                            "type": "message_saved",
                            "data": {
                                "id": saved_record.id,
                                "created_at": to_utc_isoformat(saved_record.created_at),
                                "llm_checkpoint_id": run.llm_checkpoint_id,
                            },
                        },
                    )
            except Exception as exc:
                logger.exception(
                    f"Failed to persist pending webchat message: {exc}",
                    exc_info=True,
                )

            webchat_queue_mgr.remove_back_queue(run.run_id)
            if self.chat_runs.get(run.run_id) is run:
                self.chat_runs.pop(run.run_id, None)
            run_ids = self.chat_runs_by_session.get(run.session_id)
            if run_ids is not None:
                run_ids.discard(run.run_id)
                if not run_ids:
                    self.chat_runs_by_session.pop(run.session_id, None)
                    self.running_convs.pop(run.session_id, None)
            for subscriber in list(run.subscribers):
                # Keep terminal events available to a slow reader. Only make
                # room for the close marker when the bounded buffer is full.
                if subscriber.full():
                    subscriber.get_nowait()
                subscriber.put_nowait(None)
            run.subscribers.clear()

    def system_stream_enabled(self) -> bool:
        """Return whether the conversation-level system event stream is on."""
        return bool(
            self.core_lifecycle.astrbot_config.get("dashboard", {}).get(
                "system_stream_enabled", True
            )
        )

    async def build_system_stream(
        self,
        username: str,
        session_id: str,
    ) -> AsyncIterator[str]:
        """Stream system-driven (non-user-initiated) webchat events.

        Consumes the conversation-level system event queue mirrored by the
        webchat platform adapter. Payloads whose ``message_id`` belongs to an
        active primary chat run are skipped (the primary SSE already serves
        and persists them). Orphan turns (goal-loop synthetic turns and
        future system flows) are streamed live and persisted with the same
        accumulate-then-flush policy as ``_consume_chat_run``.

        Args:
            username: Dashboard username owning the connection.
            session_id: Raw webchat conversation id.

        Returns:
            SSE iterator yielding ``data: {json}\\n\\n`` chunks.
        """
        await self.require_owned_chat_session(username, session_id, allow_thread=True)
        queue = webchat_queue_mgr.subscribe_system(session_id)
        from astrbot.core.platform.sources.webchat.webchat_queue_mgr import (
            orphan_run_registry,
        )

        accumulators: dict[str, BotMessageAccumulator] = {}

        async def flush(message_id: str) -> None:
            acc = accumulators.pop(message_id, None)
            if acc is None or not acc.has_content():
                return
            # Orphan turns are persisted by the webchat event layer on
            # stream completion (_persist_bot_reply_if_orphan); persisting
            # here as well would duplicate the bot record.
            from astrbot.core.platform.sources.webchat.webchat_queue_mgr import (
                orphan_run_registry,
            )

            # The live consumer or the core orphan fallback owns persistence.
            if orphan_run_registry.get(
                str(message_id)
            ) is not None or orphan_run_registry.was_finished_orphan(str(message_id)):
                return
            parts = acc.build_message_parts(include_pending_tool_calls=True)
            # Author: elecvoid243
            # Date: 2026-07-25
            # Plan: orphan goal-loop turn agent_stats persistence fix.
            # Forward the per-accumulator `pending_agent_stats` (captured
            # by `BotMessageAccumulator.add_plain(chain_type="agent_stats")`)
            # to `save_bot_message` instead of the previous hard-coded
            # `{}`. The frontend `normalizeHistoryRecord` reads this
            # exact field as `content.agent_stats` to drive the hover
            # token-usage card, so a missing value here means the card
            # disappears after a hard refresh.
            #
            # The primary `_consume_chat_run` path is unaffected: it
            # never instantiates a `BotMessageAccumulator` inside
            # `build_system_stream` (different function, different
            # queue, different persistence call). Normal turn goes
            # through `save_bot_message(..., pending_agent_stats, ...)`
            # with the outer variable, completely separate.
            try:
                await self.save_bot_message(
                    session_id,
                    parts,
                    acc.pending_agent_stats,
                    {},
                    None,
                    "webchat",
                    file_changes=acc.pending_file_changes,
                )
            except Exception as exc:
                logger.error(
                    f"Failed to persist system event turn {message_id}: {exc}",
                    exc_info=True,
                )

        async def stream():
            try:
                # 2026-08-27 switch-back catch-up: seed (re)subscribers with
                # the accumulated state of in-flight orphan turns (goal-loop
                # / collab synthetic turns). The system stream is a live-tail
                # channel — without this snapshot, switching back to a
                # session mid-turn only showed output from the switch moment
                # onward; everything streamed while another session was open
                # was dropped.
                for orphan in orphan_run_registry.active_for_conversation(session_id):
                    if not orphan.message_parts:
                        continue
                    snapshot = {
                        "type": "run_snapshot",
                        "message_id": orphan.run_id,
                        "streaming": True,
                        "data": {"message": deepcopy(orphan.message_parts)},
                    }
                    yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
                while True:
                    payload = await queue.get()
                    if not isinstance(payload, dict):
                        continue
                    # Session-scoped payloads (goal_state_changed,
                    # shell_sessions_changed) carry no message_id by design;
                    # pass them through verbatim before the message_id gate
                    # and keep them out of the accumulator/persistence path.
                    if payload.get("type") in (
                        "goal_state_changed",
                        "shell_sessions_changed",
                        "chat_session_created",
                    ):
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        continue
                    message_id = payload.get("message_id")
                    if not message_id:
                        continue
                    if message_id in self.chat_runs:
                        # Primary run stream owns this message_id — its
                        # payloads are served by the run stream. The only
                        # exception is the synthetic-run registration
                        # announcement (flagged by the sender): a page that
                        # did not initiate the run needs it in order to
                        # attach to the run stream. The adapter's own
                        # run_started mirror for user-initiated runs stays
                        # filtered — that page renders via its
                        # request-scoped stream.
                        if not (
                            payload.get("type") == "run_started"
                            and payload.get("synthetic")
                        ):
                            continue
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

                    msg_type = payload.get("type")
                    streaming = bool(payload.get("streaming"))
                    chain_type = payload.get("chain_type")
                    acc = accumulators.setdefault(message_id, BotMessageAccumulator())
                    if msg_type == "plain":
                        acc.add_plain(
                            payload.get("data", ""),
                            chain_type=chain_type,
                            streaming=streaming,
                        )
                    elif msg_type == "assistant_file_comments":
                        acc.add_part(payload.get("data"))
                    elif msg_type in ("complete", "end"):
                        if (
                            msg_type == "complete"
                            and not streaming
                            and payload.get("data")
                        ):
                            acc.add_plain(
                                payload["data"],
                                chain_type=chain_type,
                                streaming=False,
                            )
                        await flush(message_id)
            finally:
                for pending_id in list(accumulators):
                    await flush(pending_id)
                webchat_queue_mgr.unsubscribe_system(session_id, queue)

        return stream()

    async def register_synthetic_chat_run(
        self,
        session_id: str,
        message_id: str,
        username: str,
        llm_checkpoint_id: str | None = None,
    ) -> None:
        """Register a first-class chat run for a synthetic (non-POST /chat) turn.

        Agent-collab injections do not originate from a dashboard request, so
        nothing would own their back_queue: the webchat adapter would treat
        the turn as an orphan and it would render through the lossy
        system-mirror channel instead of the primary pipeline. Registering
        the run here puts it on the exact primary path — the standard
        consumer accumulates and persists the reply, `active_runs` exposes it
        for switch-back recovery, and the run stream serves snapshot + live
        chunks like any user-initiated turn.

        Args:
            session_id: Raw webchat conversation id.
            message_id: The injected turn's message id (becomes the run id).
              MUST be registered before the input item is queued so the
              pipeline's first chunk already has a back_queue to land in.
            username: Run owner (the discussion's dashboard user).
            llm_checkpoint_id: Checkpoint carried by the injected payload;
              a fresh one is generated when omitted.
        """
        back_queue = webchat_queue_mgr.get_or_create_back_queue(message_id, session_id)
        principal = dashboard_account_context.get()
        dev_mode_visible = bool(
            principal.role == "admin"
            if principal is not None
            else webchat_account_role.get() == "admin"
        )
        run = ChatRunState(
            run_id=message_id,
            username=username,
            session_id=session_id,
            llm_checkpoint_id=llm_checkpoint_id or str(uuid.uuid4()),
            platform_history_id="webchat",
            back_queue=back_queue,
            dev_mode_visible=dev_mode_visible,
        )
        self.chat_runs[message_id] = run
        self.chat_runs_by_session.setdefault(session_id, set()).add(message_id)
        run.task = asyncio.create_task(
            self._consume_chat_run(run),
            name=f"webchat_run_{message_id}",
        )
        # Synthetic runs have no request-scoped browser stream, so the hub
        # receives only their announcement unless a forwarder mirrors the
        # frames and the terminal end. Subscribe before announcing: the client
        # opens its connection on run_started, and frames published earlier
        # would have nowhere to attach.
        self._start_unified_run_forwarder(run)
        self._publish_unified_run_started(run)
        # Announce to system-stream subscribers so a page with the session
        # open attaches to the run stream. The payload is flagged
        # `synthetic`: build_system_stream passes ONLY flagged announcements
        # through its run-ownership filter — the adapter's send_typing also
        # mirrors a run_started for this message id, and that copy must stay
        # filtered (the initiating page of a user-owned run already renders
        # via its request-scoped stream; attaching again would duplicate the
        # reply).
        await webchat_queue_mgr.put_system_event(
            session_id,
            {
                "type": "run_started",
                "data": {"run_id": message_id},
                "streaming": False,
                "message_id": message_id,
                "synthetic": True,
            },
        )

    async def inject_cron_turn(
        self,
        *,
        cid: str,
        username: str,
        message_id: str,
        text: str,
    ) -> None:
        """Deliver a scheduled task as a user-authored webchat turn.

        The run is registered BEFORE the input item is queued: the turn must
        own a back queue from its very first chunk, otherwise the adapter
        treats it as an orphan and the reply persists through the lossy
        system-mirror channel (plain text and reasoning only — no tool calls,
        no stats).

        Args:
            cid: Raw webchat conversation id (the queue manager's key).
            username: Session owner, used as the injected message's sender.
            message_id: Run id for the injected turn.
            text: Message text, taken from the job's note.

        Raises:
            ChatServiceError: A turn is already running on this conversation.
        """
        if self.chat_runs_by_session.get(cid):
            raise ChatServiceError(
                f"Conversation {cid} is busy; skipping the scheduled turn"
            )

        selection = await self.validate_chat_selection(username, cid, {})
        llm_checkpoint_id = str(uuid.uuid4())
        await self.register_synthetic_chat_run(
            cid, message_id, username, llm_checkpoint_id
        )

        chat_queue = webchat_queue_mgr.get_or_create_queue(cid)
        await chat_queue.put(
            (
                username,
                cid,
                {
                    "message": [{"type": "plain", "text": text}],
                    **selection,
                    "thinking_effort": selection["thinking_effort"]
                    or selection.get("default_thinking_effort"),
                    "flags": resolve_webchat_request_flags({}),
                    "message_id": message_id,
                    "llm_checkpoint_id": llm_checkpoint_id,
                    "thread_selected_text": None,
                    # Core-path messages are not persisted by the webchat
                    # adapter, so the history record must be requested here.
                    "persist_user_history": True,
                },
            )
        )

    async def session_selection(
        self, owner: str, session_id: str, selection: dict | None = None
    ) -> dict:
        """Read or replace the model preferences of an owned ordinary session.

        Args:
            owner: Trusted account resource identity.
            session_id: Existing ordinary WebChat session.
            selection: Complete replacement; None reads the stored preference.

        Returns:
            Validated nullable provider, model and effort choices.

        Raises:
            ChatServiceError: The session or selected resource is unavailable.
        """
        await self.require_owned_chat_session(owner, session_id)
        resolved = await self.validate_chat_selection(
            owner, session_id, selection or {}, use_saved=selection is None
        )
        if selection is not None:
            await self.db.insert_preference_or_update(
                "webchat_session",
                session_id,
                "model_selection",
                {
                    "val": {
                        key: value
                        for key, value in resolved.items()
                        if not key.startswith("default_")
                    }
                },
            )
        return resolved

    async def validate_chat_selection(
        self,
        owner: str,
        session_id: str,
        payload: dict,
        *,
        allow_thread: bool = False,
        use_saved: bool = True,
    ) -> dict:
        """Resolve one-turn overrides over persistent session model choices.

        Args:
            owner: Trusted account resource identity.
            session_id: Persisted target conversation.
            payload: Public config, model and effort selections.
            allow_thread: Accept a validated thread send as well as a main session.
            use_saved: Merge stored choices; False validates a replacement only.

        Returns:
            Resolved provider, model, effort and effort-preset selections. Omitted
            values remain None so existing provider/config defaults still apply.

        Raises:
            ChatServiceError: A selection or target conversation is unavailable.
        """
        session = await self.require_owned_chat_session(
            owner, session_id, allow_thread=allow_thread
        )
        saved = {}
        if use_saved and isinstance(session, PlatformSession):
            preference = await self.db.get_preference(
                "webchat_session", session_id, "model_selection"
            )
            if preference is not None:
                saved = preference.value["val"]
        selection = {
            key: saved.get(key)
            for key in (
                "selected_provider",
                "selected_model",
                "thinking_effort",
                "effort_preset",
            )
        }
        # Empty/null request fields historically mean no one-turn override.
        # A different explicit provider must not inherit the saved model name.
        if payload.get("selected_provider"):
            selection["selected_provider"] = payload["selected_provider"]
            selection["selected_model"] = payload.get("selected_model")
        for key in ("selected_model", "thinking_effort", "effort_preset"):
            if payload.get(key) is not None and payload[key] != "":
                selection[key] = payload[key]
        effort = selection["thinking_effort"]
        if effort is not None:
            try:
                selection["thinking_effort"] = normalize_thinking_effort_value(effort)
            except ValueError as exc:
                raise ChatServiceError(str(exc)) from exc
        account = None
        if isinstance(session, PlatformSession):
            # Background inputs have no request role. Resolve both model access
            # and effort defaults from the session's immutable resource owner.
            async with self.db.get_db() as connection:
                account = (
                    await connection.execute(
                        select(DashboardAccount).where(
                            (DashboardAccount.account_id == owner)
                            | (DashboardAccount.legacy_owner == owner)
                        )
                    )
                ).scalar_one_or_none()
        owner_role = account.role if account is not None else webchat_account_role.get()
        provider_id = selection["selected_provider"]
        model = selection["selected_model"]
        if model and not provider_id and owner_role == "user":
            raise ChatServiceError("Chat model is unavailable")
        if provider_id:
            manager = self.core_lifecycle.provider_manager
            sources = {
                source["id"]: source.get("provider_type", "chat_completion")
                for source in manager.provider_sources_config
            }
            provider = next(
                (
                    config
                    for config in manager.providers_config
                    if config.get("id") == provider_id
                    and config.get("enable", False)
                    and config.get(
                        "provider_type", sources.get(config.get("provider_source_id"))
                    )
                    == "chat_completion"
                ),
                None,
            )
            if provider is None or provider_id not in manager.inst_map:
                raise ChatServiceError("Chat model is unavailable")
            # Preserve the existing administrator model-override semantics.
            # Members may only consume the model advertised by this config.
            if model and model != provider.get("model") and owner_role == "user":
                raise ChatServiceError("Chat model is unavailable")
        if isinstance(session, PlatformSession):
            defaults = self.get_chatui_thinking_effort()
            if account is not None:
                preference = await self.db.get_preference(
                    "dashboard_account", account.account_id, "thinking_effort"
                )
                if preference is not None:
                    value = preference.value["val"]
                    if isinstance(value, str):
                        defaults["value"] = value
                    elif isinstance(value, dict):
                        defaults["value"] = value["value"]
                        defaults["active_preset"] = value.get(
                            "active_preset", defaults["active_preset"]
                        )
            selection["default_thinking_effort"] = defaults["value"]
            selection["default_effort_preset"] = defaults["active_preset"]
        if dashboard_account_context.get() is not None:
            await self.session_config(owner, session_id, payload.get("config_id"))
        return selection

    def require_session_message_limit(self) -> int:
        """Check instance policy for new Agent session operations and deliveries.

        Returns:
            The positive send limit from the instance's default configuration.

        Raises:
            ChatServiceError: Agent session access is disabled or misconfigured.
        """
        settings = self.core_lifecycle.astrbot_config_mgr.confs["default"].get(
            "session_messages", {}
        )
        if not isinstance(settings, dict) or settings.get("enable", True) is not True:
            raise ChatServiceError("Agent cross-session access is disabled")
        limit = settings.get("max_chain_sends", 15)
        if type(limit) is not int or limit < 1:
            raise ChatServiceError(
                "Agent message chain limit must be a positive integer"
            )
        return limit

    async def list_message_sessions(self, event) -> list[dict]:
        """Discover supported sessions for an authenticated ordinary execution.

        Args:
            event: Server-created event of the sending main Agent.

        Returns:
            Existing, unarchived ordinary sessions including project membership.

        Raises:
            ChatServiceError: The execution has no current trusted account or source.
        """
        from astrbot.core.cron.webchat_turn import parse_webchat_turn_session

        self.require_session_message_limit()
        account = event.get_extra("_dashboard_account")
        if not isinstance(account, DashboardPrincipal) or event.get_extra(
            "agent_team_execution"
        ):
            raise ChatServiceError("A trusted ordinary ChatUI execution is required")
        async with self.db.get_db() as connection:
            current = await connection.get(DashboardAccount, account.account_id)
        if (
            current is None
            or not current.enabled
            or current.resource_owner != account.resource_owner
        ):
            raise ChatServiceError("Account is unavailable")
        sid, owner = parse_webchat_turn_session(event.unified_msg_origin)
        if owner != account.resource_owner or event.get_sender_id() != owner:
            raise ChatServiceError("Source session is unavailable")
        source = await self.require_owned_chat_session(owner, sid)
        if source.archived or source.is_group:
            raise ChatServiceError("Source session is unavailable")
        result = []
        page = 1
        while True:
            rows, total = await self.db.get_platform_sessions_by_creator_paginated(
                owner, "webchat", page=page, page_size=100, archived=False
            )
            for item in rows:
                session = item["session"]
                if session.session_id != sid and not session.is_group:
                    result.append(
                        {
                            "session_id": session.session_id,
                            "display_name": session.display_name,
                            "project_id": item["project_id"],
                            "project_name": item["project_title"],
                        }
                    )
            if page * 100 >= total:
                return result
            page += 1

    async def message_source(self, event) -> dict:
        """Describe the executing Agent's own session for discovery output.

        Args:
            event: Server-created event of the sending main Agent.

        Returns:
            The caller's own local session descriptor, keyed like a discovery row.

        Raises:
            ChatServiceError: The execution has no current trusted account or source.
        """
        from astrbot.core.cron.webchat_turn import parse_webchat_turn_session

        # Reuse the ordinary-execution identity and account revalidation boundary.
        await self.list_message_sessions(event)
        source_id, owner = parse_webchat_turn_session(event.unified_msg_origin)
        source = await self.require_owned_chat_session(owner, source_id)
        project = await self.db.get_project_by_session(source_id, owner)
        return {
            "session_id": source_id,
            "display_name": source.display_name,
            "project_id": project.project_id if project is not None else None,
            "project_name": project.title if project is not None else None,
            "connection_id": None,
            "connection_name": "This instance",
            "target_id": "local:" + source_id,
        }

    async def create_session_from_agent(
        self, event, payload: dict, effective_selection: dict
    ) -> dict:
        """Create and configure an empty ordinary session before optionally sending.

        Args:
            event: Trusted source main Agent event, including its shared send budget.
            payload: Public creation arguments, with absence distinct from null project.
            effective_selection: Server-owned runner's current model and thinking values.

        Returns:
            Created session descriptor and separate first-message acceptance outcome.

        Raises:
            ChatServiceError: Source, project, title or configuration is unavailable.
        """
        from astrbot.core.cron.webchat_turn import parse_webchat_turn_session
        from astrbot.dashboard.services.chatui_project_service import (
            ChatUIProjectService,
            ChatUIProjectServiceError,
        )

        # Reuse the ordinary-execution identity and account revalidation boundary.
        await self.list_message_sessions(event)
        account = event.get_extra("_dashboard_account")
        owner = account.resource_owner
        source_id, _ = parse_webchat_turn_session(event.unified_msg_origin)
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > 255:
            raise ChatServiceError(
                "A nonempty title of at most 255 characters is required"
            )
        for key in (
            "selected_provider",
            "selected_model",
            "thinking_effort",
            "config_profile",
            "text",
        ):
            if key in payload and (
                not isinstance(payload[key], str) or not payload[key].strip()
            ):
                raise ChatServiceError(f"{key} must be a nonempty string")
        projects = ChatUIProjectService(self.db)
        project_id = payload.get("project_id")
        if "project_name" in payload:
            if "project_id" in payload:
                raise ChatServiceError(
                    "project_id and project_name are mutually exclusive"
                )
            project_name = payload["project_name"]
            if not isinstance(project_name, str) or not project_name.strip():
                raise ChatServiceError("project_name must be a nonempty string")
            matches = []
            page = 1
            while True:
                owned_projects = await self.db.get_chatui_projects_by_creator(
                    owner, page=page, page_size=100
                )
                matches.extend(
                    project.project_id
                    for project in owned_projects
                    if project.title == project_name
                )
                if len(owned_projects) < 100:
                    break
                page += 1
            if not matches:
                raise ChatServiceError("Project name not found for the current account")
            if len(matches) > 1:
                raise ChatServiceError(
                    "Project name is ambiguous; use project_id from: "
                    + json.dumps(sorted(matches), ensure_ascii=False)
                )
            project_id = matches[0]
        elif "project_id" not in payload:
            project = await self.db.get_project_by_session(source_id, owner)
            project_id = project.project_id if project else None
        if project_id is not None and (
            not isinstance(project_id, str) or not project_id
        ):
            raise ChatServiceError("project_id must be an existing project ID or null")
        project_name = None
        try:
            if project_id is not None:
                project_name = (await projects.get_project(owner, project_id))["title"]
        except ChatUIProjectServiceError as exc:
            raise ChatServiceError(str(exc)) from exc
        manager = self.core_lifecycle.astrbot_config_mgr
        profiles = [
            {"id": info["id"], "name": info.get("name") or info["id"]}
            for info in manager.get_conf_list()
            if info["id"] in manager.confs
        ]
        if "config_profile" in payload:
            # Display names are not unique: match exactly and report both failure modes.
            matches = [
                info["id"]
                for info in profiles
                if info["name"] == payload["config_profile"]
            ]
            if not matches:
                raise ChatServiceError(
                    "Config profile not found; available display names: "
                    + json.dumps(
                        [info["name"] for info in profiles], ensure_ascii=False
                    )
                )
            if len(matches) > 1:
                raise ChatServiceError(
                    "Config profile name is ambiguous; use one of these IDs: "
                    + json.dumps(sorted(matches), ensure_ascii=False)
                )
            config_id = matches[0]
        else:
            # Absent keeps the existing inheritance from the source session.
            config_id = (await self.session_config(owner, source_id))["config_id"]
        selection = dict(effective_selection)
        if "selected_provider" in payload:
            selection["selected_provider"] = payload["selected_provider"]
            # A changed provider chooses its own model unless explicitly overridden.
            selection["selected_model"] = payload.get("selected_model")
        for key in ("selected_model", "thinking_effort"):
            if key in payload:
                selection[key] = payload[key]
        # Validate resources before allocating a session; validate again on write.
        if config_id not in self.core_lifecycle.astrbot_config_mgr.confs:
            raise ChatServiceError("Config profile is unavailable")
        await self.validate_chat_selection(owner, source_id, selection, use_saved=False)
        self.require_session_message_limit()
        created = await self.new_session(owner, "webchat")
        session_id = created["session_id"]
        try:
            await self.update_session_display_name(owner, session_id, title.strip())
            await self.session_config(owner, session_id, config_id)
            saved_selection = await self.session_selection(owner, session_id, selection)
            if project_id is not None:
                await projects.add_session_to_project(
                    owner, {"session_id": session_id, "project_id": project_id}
                )
            async with self.db.get_db() as connection:
                connection.add(
                    ChatSessionCreation(
                        session_id=session_id,
                        owner=owner,
                        kind="local_agent",
                        source_session_id=source_id,
                    )
                )
                await connection.commit()
        except BaseException as exc:
            session = await self.db.get_platform_session_by_id(session_id)
            if session is not None:
                await self.delete_session_internal(session, owner)
            if isinstance(exc, ChatUIProjectServiceError):
                raise ChatServiceError(str(exc)) from exc
            raise
        result = {
            "status": "created",
            "session_id": session_id,
            "display_name": title.strip(),
            "project_id": project_id,
            "project_name": project_name,
            "config_id": config_id,
            "config_name": next(
                (info["name"] for info in profiles if info["id"] == config_id),
                config_id,
            ),
            "selection": saved_selection,
            "detail_path": f"/#/chat/{session_id}",
        }
        try:
            await self.publish_session_event(
                source_id,
                {
                    "type": "chat_session_created",
                    "data": {"session_id": session_id, "project_id": project_id},
                },
            )
        except Exception:
            logger.warning("Failed to publish created ChatUI session", exc_info=True)
        if "text" in payload:
            try:
                result["send"] = await self.send_session_message(
                    event, session_id, payload["text"]
                )
            except Exception as exc:
                result["status"] = "created_send_failed"
                result["send_error"] = str(exc)
        return result

    async def session_creation_relations(
        self,
        owner: str,
        session_id: str,
        *,
        remote_credential_id: str | None = None,
        exposed_session_ids: set[str] | None = None,
    ) -> dict:
        """Return the creation source and destinations visible to the caller.

        Args:
            owner: Authenticated stable session owner.
            session_id: Current ordinary session.
            remote_credential_id: Credential used for a direct remote view, if any.
            exposed_session_ids: Allowlist for a selected-sessions remote grant.

        Returns:
            Authorized origin and direct destinations, with current local titles.

        Raises:
            ChatServiceError: The current session is unavailable to the owner.
        """
        await self.require_owned_chat_session(owner, session_id)
        async with self.db.get_db() as connection:
            records = (
                (
                    await connection.execute(
                        select(ChatSessionCreation)
                        .where(
                            ChatSessionCreation.owner == owner,
                            or_(
                                ChatSessionCreation.source_session_id == session_id,
                                (ChatSessionCreation.session_id == session_id)
                                & (ChatSessionCreation.connection_id == ""),
                            ),
                        )
                        .order_by(col(ChatSessionCreation.created_at).desc())
                    )
                )
                .scalars()
                .all()
            )
        local_ids = {
            related_id
            for record in records
            if not record.connection_id
            for related_id in (record.source_session_id, record.session_id)
            if related_id
            and related_id != session_id
            and (exposed_session_ids is None or related_id in exposed_session_ids)
        }
        names = {}
        ids = list(local_ids)
        for offset in range(0, len(ids), MAX_SESSION_PAGE_SIZE):
            sessions = await self.db.get_platform_sessions_by_ids(
                ids[offset : offset + MAX_SESSION_PAGE_SIZE]
            )
            names.update(
                (session.session_id, session.display_name)
                for session in sessions
                if session.creator == owner and session.platform_id == "webchat"
            )
        source = None
        created = []
        for record in records:
            if record.source_session_id == session_id:
                if record.connection_id and remote_credential_id is None:
                    created.append(
                        {
                            "session_id": record.session_id,
                            "display_name": record.display_name,
                            "connection_id": record.connection_id,
                            "connection_revision": record.connection_revision,
                            "connection_name": record.connection_name,
                        }
                    )
                elif not record.connection_id and record.session_id in names:
                    created.append(
                        {
                            "session_id": record.session_id,
                            "display_name": names[record.session_id],
                        }
                    )
            elif record.source_session_id in names:
                source = {
                    "kind": record.kind,
                    "session_id": record.source_session_id,
                    "display_name": names[record.source_session_id],
                }
            elif record.credential_id:
                source = {"kind": record.kind}
                if remote_credential_id in (None, record.credential_id):
                    source["credential_name"] = record.credential_name
            elif remote_credential_id is not None:
                source = {"kind": record.kind}
        return {"source": source, "created": created}

    async def send_session_message(self, event, session_id: str, text: str) -> dict:
        """Accept Agent text through the ordinary chat admission and collector.

        Args:
            event: Executing sender; models cannot supply its identity or chain.
            session_id: Existing recipient session ID.
            text: Agent-authored text, never a human command or choice answer.

        Returns:
            Input acceptance state and message/run location without waiting for output.

        Raises:
            ChatServiceError: The recipient, chain or current admission is unavailable.
        """
        from astrbot.core.cron.webchat_turn import parse_webchat_turn_session
        from astrbot.core.pipeline.process_stage.follow_up import _ACTIVE_AGENT_RUNNERS
        from astrbot.core.tools.interactive_choice_registry import registry

        if (
            not isinstance(session_id, str)
            or not isinstance(text, str)
            or not text.strip()
        ):
            raise ChatServiceError("A target session ID and nonempty text are required")
        stop_revision = self.session_message_stop_revisions.get(session_id, 0)
        sessions = await self.list_message_sessions(event)
        source_id, _ = parse_webchat_turn_session(event.unified_msg_origin)
        # Discovery never lists the source session, so self-send also fails the
        # membership check below; compare IDs first to name the actual reason.
        if session_id == source_id:
            raise ChatServiceError("An Agent cannot send a message to its own session")
        if not any(item["session_id"] == session_id for item in sessions):
            raise ChatServiceError(
                "Target session is unavailable (archived or unsupported)"
            )
        account = event.get_extra("_dashboard_account")
        source = await self.require_owned_chat_session(
            account.resource_owner, source_id
        )
        target = await self.require_owned_chat_session(
            account.resource_owner, session_id
        )
        umo = build_webchat_unified_msg_origin(target)
        chain = event.get_extra("_session_message_chain")
        if not isinstance(chain, SessionMessageChain):
            chain = SessionMessageChain(sessions={source_id})
            event.set_extra("_session_message_chain", chain)
            self.session_message_chains.add(chain)
        limit = self.require_session_message_limit()
        chain.max_sends = (
            min(chain.max_sends, limit) if chain.max_sends is not None else limit
        )
        if (
            event.get_extra("agent_stop_requested")
            or source_id in chain.stopped
            or session_id in chain.stopped
        ):
            raise ChatServiceError(
                "This automatic message chain was stopped by the user"
            )
        if chain.count >= chain.max_sends:
            raise ChatServiceError(
                f"Automatic message chain limit reached ({chain.max_sends} sends)"
            )
        if registry.find_pending_by_umo(umo) is not None:
            raise ChatServiceError(
                "Target is waiting for a user answer; Agent messages cannot answer it"
            )
        runner = _ACTIVE_AGENT_RUNNERS.get(umo)
        if self.chat_runs_by_session.get(session_id):
            runner_event = getattr(
                getattr(getattr(runner, "run_context", None), "context", None),
                "event",
                None,
            )
            if (
                runner_event is None
                or runner.done()
                or runner_event.get_extra("agent_stop_requested")
            ):
                raise ChatServiceError(
                    "Target is busy and cannot currently accept a safe follow-up"
                )
            existing = runner_event.get_extra("_session_message_chain")
            if existing is not None and existing is not chain:
                raise ChatServiceError(
                    "Target is busy with another automatic message chain"
                )
        message_id = str(uuid.uuid4())
        provenance = AgentMessageSource(
            account,
            source_id,
            source.display_name or source_id,
            chain,
            target_stop_revision=stop_revision,
        )
        # No sender model/profile/project parameters enter the recipient payload.
        try:
            await self.build_chat_stream(
                account.resource_owner,
                {"session_id": session_id, "message": text},
                agent_source=provenance,
                message_id=message_id,
            )
        finally:
            # A stop during preparation also forbids this chain's next attempt,
            # including when preparation itself failed before queue admission.
            if self.session_message_stop_revisions.get(session_id, 0) != stop_revision:
                chain.stopped.add(session_id)
        # The saved input row is the chronological baseline for later reads:
        # any newer saved record was produced after this delivery.
        run = self.chat_runs.get(message_id)
        input_message = run.input_message if run is not None else None
        input_message_id = None
        if isinstance(input_message, dict):
            candidate = input_message.get("id")
            if type(candidate) is int and candidate > 0:
                input_message_id = candidate
        return {
            "status": "accepted_follow_up" if runner is not None else "accepted",
            "session_id": session_id,
            "message_id": message_id,
            "run_id": message_id,
            "input_message_id": input_message_id,
            "detail_path": f"/#/chat/{session_id}",
        }

    async def build_chat_stream(
        self,
        username: str,
        post_data: dict,
        *,
        agent_source: AgentMessageSource | None = None,
        message_id: str | None = None,
        admission_check: Callable[[], Awaitable[None]] | None = None,
    ) -> AsyncIterator[str]:
        """Admit ordinary WebChat input and return its independent subscriber.

        Args:
            username: Trusted resource owner of the local session.
            post_data: Ordinary message and saved-selection overrides.
            agent_source: Trusted provenance for an Agent-originated message.
            message_id: Server-assigned run identity, or None to generate one.
            admission_check: Optional live remote grant check immediately before
                nonblocking input admission; failures discard provisional history.

        Returns:
            SSE subscriber whose closure does not cancel accepted execution.

        Raises:
            ChatServiceError: Input, ownership, configuration or admission failed.
        """
        if "message" not in post_data and "files" not in post_data:
            raise ChatServiceError("Missing key: message or files")
        if agent_source is not None:
            self.require_session_message_limit()
        if "session_id" not in post_data and "conversation_id" not in post_data:
            raise ChatServiceError("Missing key: session_id or conversation_id")

        message = post_data.get("message", post_data.get("files", []))
        session_id = post_data.get("session_id", post_data.get("conversation_id"))
        selected_provider = post_data.get("selected_provider")
        selected_model = post_data.get("selected_model")
        thinking_effort = post_data.get("thinking_effort")
        flags = resolve_webchat_request_flags(post_data)
        platform_history_id = post_data.get("_platform_history_id") or "webchat"
        thread_selected_text = post_data.get("_thread_selected_text")

        if not session_id:
            raise ChatServiceError("session_id is empty")

        webchat_conv_id = session_id
        message_parts = await self.build_user_message_parts(message)
        if not webchat_message_parts_have_content(message_parts):
            raise ChatServiceError(
                "Message content is empty (reply only is not allowed)"
            )

        platform_session = (
            await self.db.get_platform_session_by_id(webchat_conv_id)
            if platform_history_id == "webchat"
            else None
        )
        if (
            platform_session is None
            and isinstance(session_id, str)
            and is_run_conversation_id(session_id)
        ):
            raise ChatServiceError("Run conversations do not accept chat messages")

        if platform_history_id == "webchat":
            if agent_source is not None and (
                platform_session is None
                or platform_session.archived
                or platform_session.is_group
                or platform_session.platform_id != "webchat"
            ):
                raise ChatServiceError("Target session is unavailable")
            if platform_session is not None and platform_session.creator != username:
                raise ChatServiceError("Permission denied")
            if platform_session is None:
                try:
                    await self.db.create_platform_session(
                        creator=username,
                        platform_id="webchat",
                        session_id=webchat_conv_id,
                        is_group=0,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to create WebChat platform session %s: %s",
                        webchat_conv_id,
                        exc,
                    )

        if dashboard_account_context.get() is not None:
            # A quote is a child resource, even when paired with an owned session.
            for part in message_parts:
                if part.get("type") != "reply":
                    continue
                try:
                    record = await self.db.get_platform_message_history_by_id(
                        int(part.get("message_id"))
                    )
                except (TypeError, ValueError) as exc:
                    raise ChatServiceError("Invalid reply message") from exc
                if (
                    record is None
                    or record.platform_id != platform_history_id
                    or record.user_id != webchat_conv_id
                ):
                    raise ChatServiceError("Message does not belong to the session")

        selection = await self.validate_chat_selection(
            username,
            webchat_conv_id,
            post_data,
            allow_thread=platform_history_id == "webchat_thread",
        )
        selected_provider = selection["selected_provider"]
        selected_model = selection["selected_model"]
        thinking_effort = selection["thinking_effort"] or selection.get(
            "default_thinking_effort"
        )
        if webchat_account_role.get() == "user":
            post_data = {**post_data, "_api_key_allow_admin_role": False}

        message_id = message_id or str(uuid.uuid4())
        llm_checkpoint_id = post_data.get("_llm_checkpoint_id") or str(uuid.uuid4())
        skip_user_history = bool(post_data.get("_skip_user_history"))
        saved_user_record = None

        message_parts_for_storage = strip_message_parts_path_fields(message_parts)
        input_admission = (
            asyncio.get_running_loop().create_future()
            if agent_source is not None
            else None
        )
        input_accepted = False
        history_completion = None
        history_write_task = None
        active_run = None
        if dashboard_account_context.get() is not None and (
            skip_user_history or post_data.get("_llm_checkpoint_id") is not None
        ):
            # An edited continuation reuses only the latest saved user turn;
            # client flags cannot suppress arbitrary history or select another
            # session's checkpoint. Regeneration also prepares this record.
            session = await self.db.get_platform_session_by_id(webchat_conv_id)
            if (
                post_data.get("_skip_user_history") is not True
                or session is None
                or session.creator != username
                or session.platform_id != "webchat"
            ):
                raise ChatServiceError("Invalid edited continuation")
            platform_history = await self.get_sorted_platform_history(session)
            source = next(
                (
                    record
                    for record in reversed(platform_history)
                    if isinstance(record.content, dict)
                    and record.content.get("type") == "user"
                ),
                None,
            )
            if (
                source is None
                or not source.llm_checkpoint_id
                or source.llm_checkpoint_id != post_data.get("_llm_checkpoint_id")
            ):
                raise ChatServiceError("Invalid edited continuation")
            if source.content.get("agent_source"):
                raise ChatServiceError(
                    "Agent messages cannot be continued as human input"
                )
            saved_parts = await self.build_user_message_parts(
                source.content.get("message", [])
            )
            if (
                strip_message_parts_path_fields(saved_parts)
                != message_parts_for_storage
            ):
                raise ChatServiceError("Invalid edited continuation")
            message_parts = saved_parts
            llm_checkpoint_id = source.llm_checkpoint_id
        try:
            if not skip_user_history:
                history = {
                    "platform_id": platform_history_id,
                    "user_id": webchat_conv_id,
                    "content": {"type": "user", "message": message_parts_for_storage},
                    "sender_id": username,
                    "sender_name": username,
                    "llm_checkpoint_id": llm_checkpoint_id,
                }
                if agent_source is not None:
                    history["content"]["agent_source"] = agent_source.public_data()
                    history["sender_name"] = "Agent: " + agent_source.display_name
                # Serialize the user row with output, preserving database order.
                active_run = next(
                    (
                        candidate
                        for candidate in self.chat_runs.values()
                        if candidate.session_id == webchat_conv_id
                        and candidate.username == username
                        and candidate.task is not None
                        and not candidate.task.done()
                    ),
                    None,
                )
                if active_run is not None:
                    completion = asyncio.get_running_loop().create_future()
                    try:
                        active_run.back_queue.put_nowait(
                            {
                                "type": "_user_message_boundary",
                                "history": history,
                                "client_message_id": post_data.get(
                                    "_client_message_id", post_data.get("message_id")
                                ),
                                "completion": completion,
                                "_agent_input_admission": input_admission,
                            }
                        )
                    except asyncio.QueueFull as exc:
                        if agent_source is None:
                            raise
                        raise ChatServiceError(
                            "Target output collector is busy; message was not accepted"
                        ) from exc
                    # Only wait for cleanup when the boundary actually entered
                    # the collector queue; a rejected enqueue has no consumer.
                    history_completion = completion
                    await asyncio.wait(
                        {completion, active_run.task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if completion.done():
                        saved_user_record = completion.result()
                if saved_user_record is None:
                    if agent_source is not None:
                        # Keep ownership through transaction commit and session
                        # close, even if the sender is cancelled before return.
                        history_write_task = asyncio.create_task(
                            self.platform_history_mgr.insert(**history),
                            name=f"webchat_input_history_{message_id}",
                        )
                        saved_user_record = await asyncio.shield(history_write_task)
                    else:
                        saved_user_record = await self.platform_history_mgr.insert(
                            **history
                        )

            recipient_event = None
            chat_queue = webchat_queue_mgr.get_or_create_queue(webchat_conv_id)
            if agent_source is not None:
                from astrbot.core.pipeline.process_stage.follow_up import (
                    _ACTIVE_AGENT_RUNNERS,
                )
                from astrbot.core.tools.interactive_choice_registry import registry

                # Prepare target checks before requesting the sole authority.
                # Recheck local gates after the asynchronous reservation below.
                chain = agent_source.chain
                limit = self.require_session_message_limit()
                chain.max_sends = (
                    min(chain.max_sends, limit)
                    if chain.max_sends is not None
                    else limit
                )
                if (
                    agent_source.session_id in chain.stopped
                    or webchat_conv_id in chain.stopped
                    or self.session_message_stop_revisions.get(webchat_conv_id, 0)
                    != agent_source.target_stop_revision
                ):
                    raise ChatServiceError(
                        "This automatic message chain was stopped by the user"
                    )
                if chain.count >= chain.max_sends:
                    raise ChatServiceError(
                        f"Automatic message chain limit reached ({chain.max_sends} sends)"
                    )
                if registry.find_pending_by_umo(
                    umo := build_webchat_unified_msg_origin(platform_session)
                ):
                    raise ChatServiceError(
                        "Target is waiting for a user answer; Agent messages cannot answer it"
                    )
                if self.chat_runs_by_session.get(webchat_conv_id):
                    recipient_runner = _ACTIVE_AGENT_RUNNERS.get(umo)
                    recipient_event = getattr(
                        getattr(
                            getattr(recipient_runner, "run_context", None),
                            "context",
                            None,
                        ),
                        "event",
                        None,
                    )
                    if (
                        recipient_event is None
                        or recipient_runner.done()
                        or recipient_event.get_extra("agent_stop_requested")
                    ):
                        raise ChatServiceError(
                            "Target is busy and cannot currently accept a safe follow-up"
                        )
                    existing = recipient_event.get_extra("_session_message_chain")
                    if existing is not None and existing is not chain:
                        raise ChatServiceError(
                            "Target is busy with another automatic message chain"
                        )
                if chat_queue.full():
                    raise ChatServiceError(
                        "Target input queue is full; message was not accepted"
                    )

            back_queue = webchat_queue_mgr.get_or_create_back_queue(
                message_id,
                webchat_conv_id,
            )
            principal = dashboard_account_context.get()
            dev_mode_visible = bool(
                principal.role == "admin"
                if principal is not None
                else webchat_account_role.get() == "admin"
            )
            run = ChatRunState(
                run_id=message_id,
                username=username,
                session_id=webchat_conv_id,
                llm_checkpoint_id=llm_checkpoint_id,
                platform_history_id=platform_history_id,
                back_queue=back_queue,
                dev_mode_visible=dev_mode_visible,
                input_message=serialize_history_entry(saved_user_record)
                if agent_source is not None and saved_user_record
                else None,
                unified_input_message=serialize_history_entry(saved_user_record)
                if saved_user_record
                else None,
                user_message_id=saved_user_record.id if saved_user_record else None,
            )
            self.chat_runs[message_id] = run
            self.chat_runs_by_session.setdefault(webchat_conv_id, set()).add(message_id)
            stream = self._subscribe_chat_run(
                run,
                include_snapshot=False,
                saved_user_record=saved_user_record,
            )
            if agent_source is not None:
                # The recipient has no request-scoped browser subscriber. Its collector
                # still owns the complete output; open pages attach via run_started.
                run.subscribers.clear()
            run.task = asyncio.create_task(
                self._consume_chat_run(run),
                name=f"webchat_run_{message_id}",
            )

            try:
                if admission_check is not None:
                    # Remote admission is live through asynchronous preparation.
                    # This check does not affect already accepted execution.
                    await admission_check()
                if agent_source is not None:
                    decision = await chain.reserve(
                        self.require_session_message_limit(), message_id
                    )
                    if decision.get("error"):
                        raise ChatServiceError(decision["error"])
                    if admission_check is not None:
                        await admission_check()
                    while self.require_session_message_limit() < decision["limit"]:
                        # Tighten centrally if this host changed policy while a
                        # reservation or the live grant recheck was in flight.
                        decision = await chain.reserve(
                            self.require_session_message_limit(),
                            str(uuid.uuid4()),
                            False,
                        )
                        if decision.get("error"):
                            raise ChatServiceError(decision["error"])
                        if admission_check is not None:
                            await admission_check()
                    if decision["count"] > decision["limit"]:
                        raise ChatServiceError(
                            f"Automatic message chain limit reached ({decision['limit']} sends)"
                        )
                    # A relayed decision yields. Recheck local nonblocking gates
                    # immediately before enqueue; unknown reservations stay spent.
                    self.require_session_message_limit()
                    if (
                        webchat_conv_id in chain.stopped
                        or agent_source.session_id in chain.stopped
                        or self.session_message_stop_revisions.get(webchat_conv_id, 0)
                        != agent_source.target_stop_revision
                    ):
                        raise ChatServiceError(
                            "This automatic message chain was stopped by the user"
                        )
                    if registry.find_pending_by_umo(umo) is not None:
                        raise ChatServiceError(
                            "Target is waiting for a user answer; Agent messages cannot answer it"
                        )
                    if chat_queue.full():
                        raise ChatServiceError(
                            "Target input queue is full; message was not accepted"
                        )
                    if recipient_event is not None and (
                        recipient_runner.done()
                        or recipient_event.get_extra("agent_stop_requested")
                        or recipient_event.get_extra("_session_message_chain")
                        not in (None, chain)
                    ):
                        raise ChatServiceError(
                            "Target can no longer accept this automatic follow-up"
                        )
                queue_item = (
                    username,
                    webchat_conv_id,
                    {
                        "message": message_parts,
                        "selected_provider": selected_provider,
                        "selected_model": selected_model,
                        "thinking_effort": thinking_effort,
                        "selected_stt_provider": post_data.get("selected_stt_provider"),
                        "selected_tts_provider": post_data.get("selected_tts_provider"),
                        "persona_prompt": post_data.get("persona_prompt"),
                        "show_reasoning": post_data.get("show_reasoning"),
                        "flags": flags,
                        "message_id": message_id,
                        "llm_checkpoint_id": llm_checkpoint_id,
                        "thread_selected_text": thread_selected_text,
                        "_dashboard_account": dashboard_account_context.get(),
                        "_agent_message_source": agent_source,
                        **(
                            {
                                "internal_turn": "session_message",
                                "_dashboard_account": agent_source.account,
                            }
                            if agent_source is not None
                            else {}
                        ),
                        "_api_key_allow_admin_role": False
                        if agent_source is not None
                        and agent_source.account.role == "user"
                        else post_data.get("_api_key_allow_admin_role"),
                    },
                )
                if agent_source is not None:
                    chat_queue.put_nowait(queue_item)
                    input_accepted = True
                    if input_admission is not None and not input_admission.done():
                        input_admission.set_result(True)
                    # Publish ownership only after the real queue accepts input.
                    # Its authoritative budget reservation already happened above.
                    chain.sessions.add(webchat_conv_id)
                    self.session_message_chains.add(chain)
                    if recipient_event is not None:
                        recipient_event.set_extra("_session_message_chain", chain)
                else:
                    if admission_check is not None:
                        try:
                            chat_queue.put_nowait(queue_item)
                        except asyncio.QueueFull as exc:
                            raise ChatServiceError(
                                "Target input queue is full"
                            ) from exc
                    else:
                        await chat_queue.put(queue_item)
                    input_accepted = True
            except BaseException:
                if (
                    agent_source is not None
                    and chain.control is None
                    and admission_check is None
                    and not input_accepted
                ):
                    reserved = chain.decisions.get(message_id)
                    if reserved is not None and not reserved.get("error"):
                        # A local synchronous enqueue failure proves no delivery.
                        # Remote/uncertain admissions never take this refund path.
                        chain.count -= 1
                        reserved["error"] = (
                            "Message was rejected before queue acceptance"
                        )
                run.task.cancel()
                await asyncio.gather(run.task, return_exceptions=True)
                # A task cancelled before its first step never enters its finally.
                webchat_queue_mgr.remove_back_queue(message_id)
                if self.chat_runs.get(message_id) is run:
                    self.chat_runs.pop(message_id)
                run_ids = self.chat_runs_by_session.get(webchat_conv_id)
                if run_ids is not None:
                    run_ids.discard(message_id)
                    if not run_ids:
                        self.chat_runs_by_session.pop(webchat_conv_id, None)
                raise

            if agent_source is not None:
                try:
                    await webchat_queue_mgr.put_system_event(
                        webchat_conv_id,
                        {
                            "type": "run_started",
                            "data": {
                                "run_id": message_id,
                                "input_message": run.input_message,
                            },
                            "message_id": message_id,
                            "synthetic": True,
                        },
                    )
                except Exception:
                    logger.warning(
                        "Failed to announce an accepted Agent message run",
                        exc_info=True,
                    )
                # Agent/cross-session messages hand their per-run stream back
                # to the caller, so start_unified_chat_run never creates a
                # unified publisher for them. Mirror the run onto the hub here;
                # otherwise every tab gets run_started and never an end, and
                # the sidebar keeps spinning after the run has finished.
                self._start_unified_run_forwarder(run)

            self._publish_unified_run_started(run)
            return stream
        except BaseException:
            if (
                agent_source is not None or admission_check is not None
            ) and not input_accepted:
                if input_admission is not None and not input_admission.done():
                    input_admission.set_result(False)
                # The ordinary history writer may have saved a provisional row
                # while the final input gate was still pending. Delete only this
                # rejected input; earlier accepted messages and output stay intact.
                if saved_user_record is None and history_write_task is not None:
                    (outcome,) = await asyncio.shield(
                        asyncio.gather(history_write_task, return_exceptions=True)
                    )
                    if not isinstance(outcome, BaseException):
                        saved_user_record = outcome
                if saved_user_record is None and history_completion is not None:
                    await asyncio.wait(
                        {history_completion, active_run.task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if (
                        history_completion.done()
                        and not history_completion.cancelled()
                        and history_completion.exception() is None
                    ):
                        saved_user_record = history_completion.result()
                if saved_user_record is not None:
                    await self.platform_history_mgr.delete_by_id(saved_user_record.id)
            raise

    def _publish_unified_run_started(self, run: ChatRunState) -> None:
        """Announce an accepted run to every unified stream of its owner.

        Args:
            run: Run whose input has just been accepted.
        """
        # Tests and partial service instances may not construct the hub.
        hub = getattr(self, "unified_stream_hub", None)
        if hub is None:
            return
        hub.publish(
            run.username,
            run.session_id,
            {
                "type": "run_started",
                "data": {
                    "run_id": run.run_id,
                    "input_message": run.unified_input_message,
                },
                "message_id": run.run_id,
            },
        )

    def _store_unified_large_frame(self, key: str, entry: dict) -> None:
        """Store one out-of-band payload for authenticated reads.

        Args:
            key: Stable lookup key, for example ``tool:<run>:<call>``.
            entry: Payload metadata including ``username`` and ``bytes``.
        """
        if not hasattr(self, "unified_large_frames"):
            self.unified_large_frames = {}
            self.unified_large_frame_bytes = 0
        entry["created_at"] = time.time()
        previous = self.unified_large_frames.pop(key, None)
        if previous is not None:
            self.unified_large_frame_bytes -= int(previous.get("bytes") or 0)
        self.unified_large_frames[key] = entry
        self.unified_large_frame_bytes += int(entry.get("bytes") or 0)

        now = entry["created_at"]
        for old_key, old_entry in list(self.unified_large_frames.items()):
            if old_key == key:
                continue
            if (
                now - float(old_entry.get("created_at") or 0)
                > UNIFIED_LARGE_FRAME_TTL_SECONDS
            ):
                self.unified_large_frames.pop(old_key, None)
                self.unified_large_frame_bytes -= int(old_entry.get("bytes") or 0)

        while (
            self.unified_large_frame_bytes > UNIFIED_LARGE_FRAME_STORE_LIMIT_BYTES
            and len(self.unified_large_frames) > 1
        ):
            oldest_key = next(iter(self.unified_large_frames))
            if oldest_key == key:
                oldest_key = next(
                    candidate
                    for candidate in self.unified_large_frames
                    if candidate != key
                )
            oldest = self.unified_large_frames.pop(oldest_key)
            self.unified_large_frame_bytes -= int(oldest.get("bytes") or 0)

    def _get_unified_large_frame(self, key: str, username: str) -> dict | None:
        """Return a live out-of-band payload owned by ``username``.

        Args:
            key: Stable lookup key used by the ref.
            username: Authenticated account requesting the payload.

        Returns:
            The stored entry, or ``None`` when missing, expired, or foreign.
        """
        frames = getattr(self, "unified_large_frames", None)
        if not frames:
            return None
        entry = frames.get(key)
        if entry is None:
            return None
        if (
            time.time() - float(entry.get("created_at") or 0)
            > UNIFIED_LARGE_FRAME_TTL_SECONDS
        ):
            frames.pop(key, None)
            self.unified_large_frame_bytes -= int(entry.get("bytes") or 0)
            return None
        if entry.get("username") != username:
            return None
        return entry

    def _out_of_band_payload(self, run: ChatRunState, payload: dict) -> dict:
        """Replace oversized unified-stream fields with authenticated refs.

        Args:
            run: Run that owns the frame.
            payload: Serialized SSE payload about to enter the unified hub.

        Returns:
            The original payload when its serialized form is at most 64KB;
            otherwise a ref stub with a short preview where applicable.
        """
        try:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return payload
        if len(encoded) <= UNIFIED_LARGE_FRAME_THRESHOLD_BYTES:
            return payload

        frame_type = payload.get("type")
        data = payload.get("data")
        message_id = run.history_record.id if run.history_record else None

        if frame_type == "run_snapshot" and isinstance(data, dict):
            content = data.get("content")
            if content is None:
                return payload
            content_bytes = len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
            self._store_unified_large_frame(
                f"snapshot:{run.run_id}",
                {
                    "kind": "snapshot",
                    "username": run.username,
                    "run_id": run.run_id,
                    "message_id": message_id,
                    "value": content,
                    "bytes": content_bytes,
                },
            )
            return {
                **payload,
                "data": {
                    **data,
                    "content": {
                        "snapshot_ref": {
                            "run_id": run.run_id,
                            "bytes": content_bytes,
                        }
                    },
                },
            }

        if frame_type == "complete":
            text = data if isinstance(data, str) else None
            if text is None and isinstance(data, dict):
                text = data.get("text")
            if not isinstance(text, str):
                return payload
            text_bytes = len(text.encode("utf-8"))
            self._store_unified_large_frame(
                f"text:{run.run_id}",
                {
                    "kind": "text",
                    "username": run.username,
                    "run_id": run.run_id,
                    "message_id": message_id,
                    "value": text,
                    "bytes": text_bytes,
                },
            )
            return {
                **payload,
                "data": {
                    "text_ref": {
                        "run_id": run.run_id,
                        "message_id": message_id or run.run_id,
                        "bytes": text_bytes,
                    }
                },
            }

        if frame_type == "plain" and payload.get("chain_type") in (
            "tool_call",
            "tool_call_result",
        ):
            raw = data if isinstance(data, str) else None
            if raw is None:
                return payload
            try:
                tool_payload = json.loads(raw)
            except json.JSONDecodeError:
                return payload
            if not isinstance(tool_payload, dict):
                return payload
            result = tool_payload.get("result")
            if result is None:
                return payload
            result_text = (
                result
                if isinstance(result, str)
                else json.dumps(result, ensure_ascii=False)
            )
            result_bytes = len(result_text.encode("utf-8"))
            tool_call_id = str(tool_payload.get("id") or "")
            self._store_unified_large_frame(
                f"tool:{run.run_id}:{tool_call_id}",
                {
                    "kind": "tool",
                    "username": run.username,
                    "run_id": run.run_id,
                    "message_id": message_id,
                    "tool_call_id": tool_call_id,
                    "value": result,
                    "bytes": result_bytes,
                },
            )
            tool_payload.pop("result", None)
            tool_payload["result_ref"] = {
                "run_id": run.run_id,
                "tool_call_id": tool_call_id,
                "bytes": result_bytes,
            }
            tool_payload["result_preview"] = result_text[
                :UNIFIED_LARGE_FRAME_PREVIEW_CHARS
            ]
            return {
                **payload,
                "data": json.dumps(tool_payload, ensure_ascii=False),
            }

        return payload

    @staticmethod
    def _find_tool_result(
        message_parts: list[dict],
        tool_call_id: str,
    ) -> Any:
        """Find one tool result in display/history message parts.

        Args:
            message_parts: Display parts containing ``tool_call`` entries.
            tool_call_id: Provider tool call identifier.

        Returns:
            The stored result, or ``None`` when the call is absent.
        """
        for part in message_parts:
            if not isinstance(part, dict) or part.get("type") != "tool_call":
                continue
            for call in part.get("tool_calls") or []:
                if isinstance(call, dict) and str(call.get("id")) == str(tool_call_id):
                    return call.get("result")
        return None

    async def get_unified_tool_result(
        self,
        username: str,
        run_id: str,
        tool_call_id: str,
    ) -> dict:
        """Read one large tool result referenced by the unified stream.

        Args:
            username: Authenticated account requesting the result.
            run_id: Run that produced the tool call.
            tool_call_id: Provider tool call identifier.

        Returns:
            ``{"result": ...}`` for the requested call.

        Raises:
            ChatServiceError: If the run is foreign or the result is missing.
        """
        entry = self._get_unified_large_frame(f"tool:{run_id}:{tool_call_id}", username)
        if entry is not None:
            return {"result": entry["value"], "bytes": entry["bytes"]}
        run = self.chat_runs.get(run_id)
        if run is not None:
            if run.username != username:
                raise ChatServiceError("Permission denied")
            result = self._find_tool_result(run.message_parts, tool_call_id)
            if result is not None:
                return {"result": result}
        raise ChatServiceError("Tool result not found")

    async def get_message_tool_result(
        self,
        username: str,
        message_id: int,
        tool_call_id: str,
    ) -> dict:
        """Read one tool result from a persisted bot message.

        Args:
            username: Authenticated account requesting the result.
            message_id: Persisted platform message row identifier.
            tool_call_id: Provider tool call identifier.

        Returns:
            ``{"result": ...}`` for the requested call.

        Raises:
            ChatServiceError: If the message is foreign or the call is missing.
        """
        record = await self.db.get_platform_message_history_by_id(message_id)
        if record is None or record.platform_id != "webchat":
            raise ChatServiceError("Message not found")
        await self.require_owned_chat_session(
            username, record.user_id, allow_thread=True
        )
        content = record.content if isinstance(record.content, dict) else {}
        result = self._find_tool_result(content.get("message") or [], tool_call_id)
        if result is None:
            raise ChatServiceError("Tool result not found")
        return {"result": result}

    async def get_unified_snapshot(self, username: str, run_id: str) -> dict:
        """Read the full snapshot referenced by ``snapshot_ref``/``text_ref``.

        Args:
            username: Authenticated account requesting the snapshot.
            run_id: Run whose accumulated content is requested.

        Returns:
            ``{"content": ..., "run_id": ..., "message_id": ...}``.

        Raises:
            ChatServiceError: If the run is foreign or no snapshot is stored.
        """
        run = self.chat_runs.get(run_id)
        if run is not None:
            if run.username != username:
                raise ChatServiceError("Permission denied")
            snapshot = self._build_run_snapshot(run, run.unified_input_message)
            return {
                "content": snapshot.get("content"),
                "run_id": run.run_id,
                "message_id": run.run_id,
                "status": run.status,
            }
        entry = self._get_unified_large_frame(f"snapshot:{run_id}", username)
        if entry is not None:
            return {
                "content": entry["value"],
                "run_id": run_id,
                "message_id": entry.get("message_id"),
            }
        text_entry = self._get_unified_large_frame(f"text:{run_id}", username)
        if text_entry is not None:
            return {
                "content": {
                    "type": "bot",
                    "message": [{"type": "plain", "text": text_entry["value"]}],
                },
                "run_id": run_id,
                "message_id": text_entry.get("message_id"),
            }
        raise ChatServiceError("Snapshot not found")

    def unified_initial_frames(self, username: str) -> list[tuple[str, dict]]:
        """Build replay frames for every running chat of one account.

        Args:
            username: Trusted account whose runs should be replayed.

        Returns:
            ``(session_id, payload)`` pairs: one run_started and one
            run_snapshot per running run, in registration order.
        """
        frames: list[tuple[str, dict]] = []
        for run in list(self.chat_runs.values()):
            if run.username != username or run.status != "running":
                continue
            frames.append(
                (
                    run.session_id,
                    self._out_of_band_payload(
                        run,
                        {
                            "type": "run_started",
                            "data": {
                                "run_id": run.run_id,
                                "input_message": run.unified_input_message,
                            },
                            "message_id": run.run_id,
                        },
                    ),
                )
            )
            frames.append(
                (
                    run.session_id,
                    self._out_of_band_payload(
                        run,
                        {
                            "type": "run_snapshot",
                            "data": self._build_run_snapshot(
                                run, run.unified_input_message
                            ),
                            "message_id": run.run_id,
                        },
                    ),
                )
            )
        return frames

    async def unified_session_state(
        self,
        username: str,
        session_id: str,
    ) -> dict:
        """Build the goal/shell state used by a reconnect snapshot.

        Args:
            username: Trusted account that owns the session.
            session_id: Chat session identifier.

        Returns:
            A ``session_state`` frame payload.
        """
        goal = await self.get_session_goal(username, session_id)
        shell = await self.get_session_shell_sessions(username, session_id)
        return {
            "type": "session_state",
            "data": {
                "goal": goal.get("goal"),
                "sessions": shell.get("sessions", []),
            },
        }

    async def publish_session_event(
        self,
        session_id: str,
        payload: dict[str, Any],
        *,
        owner: str | None = None,
    ) -> None:
        """Fan a session-scoped event out to every watching transport.

        The per-session system stream and the unified stream are separate
        transports: the first only reaches explicit system-stream subscribers,
        the second only frames published to the hub. The ChatUI defaults to
        the unified stream and opens no system stream, so a push delivered to
        one transport alone leaves the other client silently stale (shell
        indicator, goal bar, cross-tab session list).

        Args:
            session_id: WebChat conversation the event belongs to.
            payload: Existing system-event payload.
            owner: Resource owner watching the conversation. Callers holding a
                unified message origin pass it directly, because side-chat
                threads have no platform-session row to resolve.
        """
        await webchat_queue_mgr.put_system_event(session_id, payload)
        if not self.unified_stream_hub.connections:
            return
        if owner is None:
            session = await self.db.get_platform_session_by_id(session_id)
            owner = session.creator if session is not None else None
        if not owner:
            return
        # Hub fan-out is keyed by the account that owns the conversation.
        self.unified_stream_hub.publish(owner, session_id, payload)

    async def start_unified_chat_run(
        self,
        username: str,
        post_data: dict,
    ) -> ChatRunState:
        """Start a chat run and publish its frames to the unified stream.

        Args:
            username: Trusted resource owner.
            post_data: Chat payload. A client ``run_id`` wins over
                ``message_id`` so callers (regenerate) can pre-register the
                optimistic record under the id the frames will carry.

        Returns:
            The started run.

        Raises:
            ChatServiceError: Input admission failed.
        """
        message_id = str(
            post_data.get("run_id") or post_data.get("message_id") or uuid.uuid4()
        )
        payload = {**post_data, "message_id": message_id}
        payload.setdefault("_client_message_id", message_id)
        stream = await self.build_chat_stream(
            username,
            payload,
            message_id=message_id,
        )
        run = self.chat_runs.get(message_id)
        if run is None:
            raise ChatServiceError("Chat run was not created")
        task = asyncio.create_task(
            self._publish_run_to_unified_stream(username, run, stream),
            name=f"unified_run_{message_id}",
        )
        self._unified_publish_tasks.add(task)
        task.add_done_callback(self._unified_publish_tasks.discard)
        return run

    async def _publish_run_to_unified_stream(
        self,
        username: str,
        run: ChatRunState,
        stream: AsyncIterator[str],
    ) -> None:
        """Forward one run's SSE payloads to the unified stream hub.

        Args:
            username: Trusted resource owner.
            run: Run whose frames are being forwarded.
            stream: Existing per-run SSE iterator.
        """
        saw_end = False
        try:
            async for chunk in stream:
                if not chunk.startswith("data: "):
                    continue
                try:
                    payload = json.loads(chunk[6:].strip())
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("type") == "session_id":
                    continue
                payload.setdefault("message_id", run.run_id)
                payload = self._out_of_band_payload(run, payload)
                if payload.get("type") == "end":
                    saw_end = True
                self.unified_stream_hub.publish(username, run.session_id, payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Unified run publisher failed for %s",
                run.run_id,
                exc_info=True,
            )
            self.unified_stream_hub.publish(
                username,
                run.session_id,
                {"type": "error", "data": str(exc), "message_id": run.run_id},
            )
        finally:
            if not saw_end:
                self.unified_stream_hub.publish(
                    username,
                    run.session_id,
                    {"type": "end", "data": None, "message_id": run.run_id},
                )

    def _start_unified_run_forwarder(self, run: ChatRunState) -> None:
        """Mirror an agent-started run onto the unified stream.

        Cross-session Agent messages return their per-run SSE stream to the
        caller, so they never go through ``start_unified_chat_run`` and have
        no unified publisher. The hub still announces ``run_started`` for
        them, which leaves every dashboard tab with a running marker that
        never clears; this forwarder supplies the frames and the terminal
        ``end``.

        Args:
            run: Run accepted by the agent-message path.
        """
        hub = getattr(self, "unified_stream_hub", None)
        if hub is None or run.unified_forwarded:
            return
        run.unified_forwarded = True
        # Subscribe synchronously so no frame produced between here and the
        # task's first step is lost.
        subscriber: asyncio.Queue = asyncio.Queue(
            maxsize=CHAT_RUN_SUBSCRIBER_QUEUE_SIZE
        )
        run.subscribers.add(subscriber)
        task = asyncio.create_task(
            self._forward_run_to_unified(run, subscriber),
            name=f"unified_agent_run_{run.run_id}",
        )
        self._unified_publish_tasks.add(task)
        task.add_done_callback(self._unified_publish_tasks.discard)

    async def _forward_run_to_unified(
        self,
        run: ChatRunState,
        subscriber: asyncio.Queue,
    ) -> None:
        """Forward one agent run's frames to the unified hub.

        Args:
            run: Run whose frames should be mirrored.
            subscriber: Queue already registered on ``run.subscribers``.
        """
        saw_end = False
        try:
            while True:
                item = await subscriber.get()
                # _publish_chat_run enqueues (revision, payload) tuples so SSE
                # consumers can report a cursor; unwrap before forwarding.
                payload = item[1] if isinstance(item, tuple) else item
                if not isinstance(payload, dict):
                    continue
                if payload.get("type") == "session_id":
                    continue
                forwarded = {**payload}
                forwarded.setdefault("message_id", run.run_id)
                forwarded = self._out_of_band_payload(run, forwarded)
                if forwarded.get("type") == "end":
                    saw_end = True
                self.unified_stream_hub.publish(
                    run.username,
                    run.session_id,
                    forwarded,
                )
                if saw_end:
                    return
        except asyncio.CancelledError:
            raise
        finally:
            run.subscribers.discard(subscriber)
            if not saw_end:
                self.unified_stream_hub.publish(
                    run.username,
                    run.session_id,
                    {"type": "end", "data": None, "message_id": run.run_id},
                )

    async def stop_session(self, username: str, session_id: str) -> dict:
        session = await self.require_owned_chat_session(username, session_id)

        unified_msg_origin = build_webchat_unified_msg_origin(session)
        self.session_message_stop_revisions[session_id] = (
            self.session_message_stop_revisions.get(session_id, 0) + 1
        )
        for chain in self.session_message_chains:
            if session_id in chain.sessions:
                chain.stopped.add(session_id)
        stopped_count = active_event_registry.request_agent_stop_all(unified_msg_origin)
        return {"stopped_count": stopped_count}

    async def stop_session_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        data = self._dashboard_payload(payload)
        session_id = data.get("session_id")
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        return await self.stop_session(username, session_id)

    async def delete_session_internal(self, session, username: str) -> None:
        session_id = session.session_id
        message_type = "GroupMessage" if session.is_group else "FriendMessage"
        unified_msg_origin = (
            f"{session.platform_id}:{message_type}:"
            f"{session.platform_id}!{username}!{session_id}"
        )
        active_event_registry.request_agent_stop_all(unified_msg_origin)
        tasks = []
        for run_id in list(self.chat_runs_by_session.get(session_id, set())):
            run = self.chat_runs.get(run_id)
            if run and run.task and not run.task.done():
                run.task.cancel()
                tasks.append(run.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.conv_mgr.delete_conversations_by_user_id(unified_msg_origin)

        history_list = await self.platform_history_mgr.get(
            platform_id=session.platform_id,
            user_id=session_id,
            page=1,
            page_size=100000,
        )
        attachment_ids = extract_attachment_ids(history_list)
        await self.platform_history_mgr.delete(
            platform_id=session.platform_id,
            user_id=session_id,
            offset_sec=99999999,
        )
        threads = await self.db.get_webchat_threads_by_parent_session(
            session_id, creator=username
        )
        await self.delete_threads_by_ids(
            [thread.thread_id for thread in threads], username
        )

        try:
            await self.umop_config_router.delete_route(unified_msg_origin)
        except ValueError as exc:
            logger.warning(
                "Failed to delete UMO route %s during session cleanup: %s",
                unified_msg_origin,
                exc,
            )

        if session.platform_id == "webchat":
            webchat_queue_mgr.remove_queues(session_id)
            from astrbot.core.subagent_manager import SubAgentManager
            from astrbot.core.subagent_progress import subagent_progress

            await SubAgentManager.cleanup_session(unified_msg_origin)
            attachment_ids.extend(
                await subagent_progress.delete_session(session_id, db=self.db)
            )

        if attachment_ids:
            principal = dashboard_account_context.get()
            await self.delete_attachments(
                attachment_ids,
                owner=principal.resource_owner if principal is not None else None,
            )

        await self.db.remove_preference(
            "webchat_session", session_id, "model_selection"
        )
        await self.db.delete_platform_session(session_id)

    async def delete_webchat_session(self, username: str, session_id: str) -> None:
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        await self.delete_session_internal(session, username)

    async def delete_webchat_session_from_dashboard_query(
        self,
        username: str,
        session_id: str | None,
    ) -> None:
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        await self.delete_webchat_session(username, session_id)

    async def batch_delete_sessions(
        self,
        username: str,
        session_ids: list,
        delete_session=None,
    ) -> dict:
        delete_session = delete_session or self.delete_session_internal
        sessions = await self.db.get_platform_sessions_by_ids(session_ids)
        sessions_by_id = {session.session_id: session for session in sessions}
        deleted_count = 0
        failed_items = []

        for session_id in session_ids:
            session = sessions_by_id.get(session_id)
            if not session:
                failed_items.append({"session_id": session_id, "reason": "not found"})
                continue
            if session.creator != username or (
                webchat_account_role.get() == "user"
                and session.platform_id != "webchat"
            ):
                failed_items.append(
                    {"session_id": session_id, "reason": "permission denied"}
                )
                continue

            try:
                await delete_session(session, username)
                deleted_count += 1
                sessions_by_id.pop(session_id, None)
            except Exception:
                logger.warning("Failed to delete session %s", session_id)
                failed_items.append(
                    {"session_id": session_id, "reason": "internal_error"}
                )

        return {
            "deleted_count": deleted_count,
            "failed_count": len(failed_items),
            "failed_items": failed_items,
        }

    async def batch_delete_sessions_from_dashboard_payload(
        self,
        username: str,
        payload: object,
        delete_session=None,
    ) -> dict:
        data = self._dashboard_payload(payload)
        session_ids = data.get("session_ids")
        if not session_ids or not isinstance(session_ids, list):
            raise ChatServiceError("Missing or invalid key: session_ids")
        return await self.batch_delete_sessions(username, session_ids, delete_session)

    async def batch_archive_sessions_from_dashboard_payload(
        self,
        username: str,
        payload: object,
        *,
        allow_run_conversations: bool = False,
    ) -> dict:
        """Archive multiple sessions owned by the user in one request.

        Mirrors ``batch_delete_sessions_from_dashboard_payload``: failures
        are collected per session instead of aborting the whole batch.

        Args:
            username: Dashboard username; must own every session.
            payload: Ordinary session IDs and optional root run IDs.
            allow_run_conversations: Whether the caller can open Dashboard runs.

        Returns:
            Counts and failed items identified by session ID or root run ID.
        """
        data = self._dashboard_payload(payload)
        session_ids = data.get("session_ids")
        run_ids = data.get("run_ids", [])
        if (
            not isinstance(session_ids, list)
            or not isinstance(run_ids, list)
            or not (session_ids or run_ids)
        ):
            raise ChatServiceError("Missing or invalid key: session_ids")

        archived_count = 0
        failed_items: list[dict] = []
        for session_id in session_ids:
            try:
                await self.set_session_archived(username, session_id, True)
                archived_count += 1
            except ChatServiceError as exc:
                failed_items.append({"session_id": session_id, "reason": str(exc)})

        for run_id in run_ids:
            if allow_run_conversations and await self.db.set_run_conversation_archived(
                username, run_id, True
            ):
                archived_count += 1
            else:
                failed_items.append({"run_id": run_id, "reason": "Run not found"})

        return {
            "archived_count": archived_count,
            "failed_count": len(failed_items),
            "failed_items": failed_items,
        }

    async def batch_unarchive_sessions_from_dashboard_payload(
        self,
        username: str,
        payload: object,
        *,
        allow_run_conversations: bool = False,
    ) -> dict:
        """Restore multiple archived sessions owned by the user in one request.

        Mirror of ``batch_archive_sessions_from_dashboard_payload`` for the
        archived-conversations dialog's batch restore action.

        Args:
            username: Dashboard username; must own every session.
            payload: Ordinary session IDs and optional root run IDs.
            allow_run_conversations: Whether the caller can open Dashboard runs.

        Returns:
            Counts and failed items identified by session ID or root run ID.
        """
        data = self._dashboard_payload(payload)
        session_ids = data.get("session_ids")
        run_ids = data.get("run_ids", [])
        if (
            not isinstance(session_ids, list)
            or not isinstance(run_ids, list)
            or not (session_ids or run_ids)
        ):
            raise ChatServiceError("Missing or invalid key: session_ids")

        unarchived_count = 0
        failed_items: list[dict] = []
        for session_id in session_ids:
            try:
                await self.set_session_archived(username, session_id, False)
                unarchived_count += 1
            except ChatServiceError as exc:
                failed_items.append({"session_id": session_id, "reason": str(exc)})

        for run_id in run_ids:
            if allow_run_conversations and await self.db.set_run_conversation_archived(
                username, run_id, False
            ):
                unarchived_count += 1
            else:
                failed_items.append({"run_id": run_id, "reason": "Run not found"})

        return {
            "unarchived_count": unarchived_count,
            "failed_count": len(failed_items),
            "failed_items": failed_items,
        }

    async def delete_attachments(
        self, attachment_ids: list[str], *, owner: str | None = None
    ) -> None:
        """Remove authorized files only after their last live chat reference is gone.

        Args:
            attachment_ids: Candidate references from chat history.
            owner: Explicit server-resolved owner, or the current runtime owner.
        """
        owner = owner if owner is not None else webchat_resource_owner.get()
        attachments = await self.db.get_attachments(
            attachment_ids, owner=owner, unreferenced_only=True
        )
        authorized_ids = [attachment.attachment_id for attachment in attachments]
        for attachment in attachments:
            path = Path(attachment.path).resolve()
            if not any(
                path.is_relative_to(Path(root).resolve())
                for root in (self.attachments_dir, self.webchat_img_dir)
            ):
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Failed to delete attachment file %s: %s", path, exc)
        await self.db.delete_attachments(authorized_ids, owner=owner)

    async def new_session(self, username: str, platform_id: str) -> dict:
        session = await self.db.create_platform_session(
            creator=username,
            platform_id=platform_id,
            is_group=0,
        )
        return {
            "session_id": session.session_id,
            "platform_id": session.platform_id,
        }

    async def new_session_from_dashboard_query(
        self,
        username: str,
        platform_id: str | None,
    ) -> dict:
        return await self.new_session(username, platform_id or "webchat")

    async def get_sessions(
        self,
        username: str,
        platform_id: str | None,
        page: int = 1,
        page_size: int = 100,
        *,
        session_ids: list[str] | None = None,
    ) -> list[dict]:
        """List the caller's unarchived, non-project sessions.

        Args:
            username: Dashboard username owning the sessions.
            platform_id: Optional platform filter.
            page: 1-based page number; the ChatUI sidebar pages through it
                as the user scrolls.
            page_size: Sessions per page, from 1 through the public limit.
            session_ids: Optional snapshot page in its original order.

        Returns:
            Session dicts in snapshot order, or newest first for numbered pages.

        Raises:
            ChatServiceError: The numbered page is outside the supported range.
        """
        if (
            not 1 <= page_size <= MAX_SESSION_PAGE_SIZE
            or not 1 <= page <= (2**63 - 1) // page_size
        ):
            raise ChatServiceError("Invalid page or page_size")
        if session_ids == []:
            return []
        sessions, _ = await self.db.get_platform_sessions_by_creator_paginated(
            creator=username,
            platform_id=platform_id,
            page=page,
            page_size=page_size,
            exclude_project_sessions=True,
            archived=False,
            # The sidebar only needs the page; skip the unused count scan.
            count_total=False,
            **({"session_ids": session_ids} if session_ids is not None else {}),
        )
        if session_ids is not None:
            position = {sid: index for index, sid in enumerate(session_ids)}
            sessions.sort(key=lambda item: position[item["session"].session_id])

        sessions_data = []
        for item in sessions:
            session = item["session"]
            sessions_data.append(
                {
                    "session_id": session.session_id,
                    "platform_id": session.platform_id,
                    "creator": session.creator,
                    "display_name": session.display_name,
                    "is_group": session.is_group,
                    "created_at": to_utc_isoformat(session.created_at),
                    "updated_at": to_utc_isoformat(session.updated_at),
                    # 2026-09-18 (elecvoid243): sidebar star marker; persisted
                    # in `platform_sessions.starred`.
                    "starred": bool(session.starred),
                    # 2026-12-09: the color of the sidebar mark.
                    "star_color": getattr(session, "star_color", None),
                }
            )

        # Read edges touching this page, including children on other pages.
        page_ids = {item["session_id"] for item in sessions_data}
        if not page_ids:
            return sessions_data
        name_by_id = {
            item["session_id"]: item["display_name"] for item in sessions_data
        }
        relations = await self.db.get_branch_relations(
            session_ids=page_ids, creator=username
        )
        children: dict[str, list[str]] = {}
        for child_id, relation in relations.items():
            source_id = relation["source_session_id"]
            if source_id in page_ids:
                children.setdefault(source_id, []).append(child_id)
        other_child_ids = [
            child for ids in children.values() for child in ids if child not in page_ids
        ]
        # Bound the SQLite parameter count for parents with many children.
        for offset in range(0, len(other_child_ids), MAX_SESSION_PAGE_SIZE):
            other_children = await self.db.get_platform_sessions_by_ids(
                other_child_ids[offset : offset + MAX_SESSION_PAGE_SIZE]
            )
            name_by_id.update(
                (child.session_id, child.display_name)
                for child in other_children
                if child.creator == username
                and child.platform_id == "webchat"
                and not child.archived
            )

        for item in sessions_data:
            sid = item["session_id"]
            relation = relations.get(sid)
            item["branch_source"] = (
                {
                    "session_id": relation["source_session_id"],
                    "message_id": relation["source_message_id"],
                }
                if relation
                else None
            )
            item["branches"] = [
                {"session_id": child_id, "display_name": name_by_id.get(child_id)}
                for child_id in children.get(sid, [])
                if child_id in name_by_id
            ]

        # 2026-12-09 "parents only" sidebar mode. A row only needs to name the
        # session it came from: the tree nests a child under a parent once
        # both are loaded, so the reverse direction is derived on the client.
        # Two edges qualify — a branch fork (attached above) and a session the
        # agent created. Remote creations have no source session, so they keep
        # `parent_session` null and stay top level.
        agent_parents: dict[str, str] = {}
        async with self.db.get_db() as connection:
            edges = (
                (
                    await connection.execute(
                        select(ChatSessionCreation).where(
                            ChatSessionCreation.owner == username,
                            ChatSessionCreation.kind == "local_agent",
                            col(ChatSessionCreation.session_id).in_(
                                sorted(page_ids)
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
        for edge in edges:
            if edge.source_session_id:
                agent_parents[edge.session_id] = edge.source_session_id

        for item in sessions_data:
            sid = item["session_id"]
            branch_parent = item.get("branch_source")
            agent_parent = agent_parents.get(sid)
            if branch_parent:
                # A branch edge wins: it also carries the fork message.
                item["parent_session"] = {
                    "session_id": branch_parent["session_id"],
                    "kind": "branch",
                }
            elif agent_parent:
                item["parent_session"] = {
                    "session_id": agent_parent,
                    "kind": "agent",
                }
            else:
                item["parent_session"] = None
        return sessions_data

    @staticmethod
    def _run_conversation_metadata(run: dict) -> dict:
        """Serialize an authorized root summary as a typed Chat session.

        Args:
            run: Root summary and archive state loaded from the database.

        Returns:
            Public session metadata without inputs, history or artifacts.
        """
        summary = {
            field: run[field]
            for field in ("run_id", "asset_id", "asset_version", "status")
        }
        if run["draft_revision"] is not None:
            summary["draft_revision"] = run["draft_revision"]
        return {
            "session_id": RUN_CONVERSATION_PREFIX + run["run_id"],
            "session_type": "workflow_run",
            "platform_id": "workflow_run",
            "display_name": run["display_name"],
            "creator": run["owner_username"],
            "is_group": 0,
            "created_at": to_utc_isoformat(run["created_at"]),
            "updated_at": to_utc_isoformat(run["updated_at"]),
            "starred": False,
            "branch_source": None,
            "branches": [],
            "archived": run["archived"],
            "run_conversation": summary,
        }

    async def get_run_conversation(self, username: str, run_id: str) -> dict:
        """Read the session summary without loading normal Chat or run history.

        Args:
            username: Authenticated Dashboard owner.
            run_id: Root run from the run conversation route.

        Returns:
            Typed session metadata and an empty ordinary message history.

        Raises:
            ChatServiceError: The root run does not exist or belongs to another owner.
        """
        rows = await self.db.get_run_conversations(username, [run_id])
        if not rows:
            raise ChatServiceError("Session not found")
        return {"session": self._run_conversation_metadata(rows[0]), "history": []}

    async def get_sidebar_session_page(
        self,
        username: str,
        platform_id: str | None,
        page_size: int,
        cursor: str,
        *,
        include_run_conversations: bool = False,
    ) -> dict:
        """Page over a stable ordering while reading current session metadata.

        Args:
            username: Authenticated session owner.
            platform_id: Optional platform filter.
            page_size: Maximum number of sessions in the response.
            cursor: ``start`` or an opaque cursor from this owner's previous page.
            include_run_conversations: Include owned root runs in the snapshot.

        Returns:
            Current rows, the next cursor, or an expired flag to restart.
        """
        if not 1 <= page_size <= MAX_SESSION_PAGE_SIZE:
            raise ChatServiceError("Invalid page_size")
        snapshots = self.session_list_snapshots
        scope = (username, platform_id, include_run_conversations)
        if cursor == "start":
            if include_run_conversations:
                ids, _ = await self.db.get_mixed_chat_session_ids(username, platform_id)
            else:
                ids = await self.db.get_sidebar_session_ids(username, platform_id)
            token = uuid.uuid4().hex
            offset = 0
        else:
            token, _, raw_offset = cursor.partition(":")
            snapshot = snapshots.get(token)
            if (
                snapshot is None
                or snapshot[0] <= time.monotonic()
                or snapshot[1:4] != scope
                or not raw_offset.isascii()
                or not raw_offset.isdecimal()
                or len(raw_offset) > 18
            ):
                return {"items": [], "next_cursor": None, "expired": True}
            ids = snapshot[4]
            offset = int(raw_offset)
            if not 0 < offset < len(ids):
                return {"items": [], "next_cursor": None, "expired": True}

        end = offset + page_size
        if end < len(ids):
            snapshots.pop(token, None)
            snapshots[token] = (
                time.monotonic() + SESSION_LIST_SNAPSHOT_TTL_SECONDS,
                *scope,
                ids,
            )
            if len(snapshots) > MAX_SESSION_LIST_SNAPSHOTS:
                del snapshots[next(iter(snapshots))]
        page_ids = ids[offset:end]
        chat_ids = (
            [sid.removeprefix("chat:") for sid in page_ids if sid.startswith("chat:")]
            if include_run_conversations
            else page_ids
        )
        items = await self.get_sessions(
            username, platform_id, page_size=page_size, session_ids=chat_ids
        )
        if include_run_conversations:
            runs = await self.db.get_run_conversations(
                username,
                [
                    sid.removeprefix("run:")
                    for sid in page_ids
                    if sid.startswith("run:")
                ],
                archived=False,
            )
            by_key = {"chat:" + item["session_id"]: item for item in items}
            by_key.update(
                ("run:" + run["run_id"], self._run_conversation_metadata(run))
                for run in runs
            )
            items = [by_key[sid] for sid in page_ids if sid in by_key]
        return {
            "items": items,
            "next_cursor": f"{token}:{end}" if end < len(ids) else None,
        }

    async def get_archived_sessions(
        self,
        username: str,
        platform_id: str | None,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
        *,
        include_run_conversations: bool = False,
    ) -> dict:
        """List archived sessions with title search and pagination.

        Mirrors ``get_sessions`` but returns only archived sessions; project
        membership is kept so the frontend can show a project label and
        restore into the right project. ``search`` filters by display name
        (case-insensitive substring), and results are paginated for the
        archived-conversations dialog.

        Args:
            username: Dashboard username owning the sessions.
            platform_id: Optional platform filter.
            page: 1-based page number.
            page_size: Items per page (clamped to 1..100).
            search: Optional display-name substring filter.
            include_run_conversations: Include owned archived root runs.

        Returns:
            Dict with ``items`` (session dicts with branch relations) and
            ``pagination`` metadata.
        """
        page = max(page, 1)
        page_size = max(1, min(page_size, 100))
        # Normalize to None so an empty search is not passed to the DB query.
        search = (search or "").strip() or None

        # Pagination and the display-name search are both applied at the
        # database layer; only the requested page is loaded instead of the
        # full archived set (see get_platform_sessions_by_creator_paginated).
        page_ids = None
        paging = {"page": page}
        if include_run_conversations:
            page_ids, mixed_total = await self.db.get_mixed_chat_session_ids(
                username,
                platform_id,
                archived=True,
                search=search,
                offset=min((page - 1) * page_size, 2**63 - 1),
                limit=page_size,
            )
            paging = {
                "page": 1,
                "session_ids": [
                    sid.removeprefix("chat:")
                    for sid in page_ids
                    if sid.startswith("chat:")
                ],
                "count_total": False,
            }
        sessions, total = await self.db.get_platform_sessions_by_creator_paginated(
            creator=username,
            platform_id=platform_id,
            page_size=page_size,
            exclude_project_sessions=False,
            archived=True,
            search=search,
            **paging,
        )

        items = []
        for item in sessions:
            session = item["session"]
            items.append(
                {
                    "session_id": session.session_id,
                    "platform_id": session.platform_id,
                    "creator": session.creator,
                    "display_name": session.display_name,
                    "is_group": session.is_group,
                    "created_at": to_utc_isoformat(session.created_at),
                    "updated_at": to_utc_isoformat(session.updated_at),
                    "project_id": item["project_id"],
                    "project_title": item["project_title"],
                    "project_emoji": item["project_emoji"],
                    "starred": bool(session.starred),
                    "star_color": getattr(session, "star_color", None),
                }
            )

        session_ids = {item["session_id"] for item in items}
        relations = await self.get_branch_relations(username)
        for item in items:
            relation = relations.get(item["session_id"])
            item["branch_source"] = (
                {
                    "session_id": relation["source_session_id"],
                    "message_id": relation["source_message_id"],
                }
                if relation
                else None
            )
            item["branches"] = [
                {"session_id": child_id, "display_name": None}
                for child_id, rel in relations.items()
                if rel["source_session_id"] == item["session_id"]
                and child_id in session_ids
            ]

        if page_ids is not None:
            runs = await self.db.get_run_conversations(
                username,
                [
                    sid.removeprefix("run:")
                    for sid in page_ids
                    if sid.startswith("run:")
                ],
                archived=True,
            )
            by_key = {"chat:" + item["session_id"]: item for item in items}
            by_key.update(
                (
                    "run:" + run["run_id"],
                    {
                        **self._run_conversation_metadata(run),
                        "project_id": None,
                        "project_title": None,
                        "project_emoji": None,
                    },
                )
                for run in runs
            )
            items = [by_key[sid] for sid in page_ids if sid in by_key]
            total = mixed_total
        total_pages = (total + page_size - 1) // page_size if total else 1
        return {
            "items": items,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": total_pages,
            },
        }

    async def set_session_archived(
        self, username: str, session_id: str, archived: bool
    ) -> None:
        """Archive or restore an ordinary Chat session owned by the user.

        Args:
            username: Dashboard username; must own the session.
            session_id: Ordinary Chat session to update.
            archived: True to archive, False to restore.

        Raises:
            ChatServiceError: The session is unavailable to the caller.
        """
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        if webchat_account_role.get() == "user" and session.platform_id != "webchat":
            raise ChatServiceError("Permission denied")
        await self.db.update_platform_session(session_id, archived=1 if archived else 0)

    async def set_session_star(
        self,
        username: str,
        session_id: str,
        starred: bool | None = None,
        star_color: str | None = None,
    ) -> None:
        """Mark or unmark a webchat session owned by the user.

        A mark is a pure marker: it must not reorder the ChatUI sidebar
        (sorted by ``updated_at DESC``), so the writes go through
        ``db.set_platform_session_starred`` and
        ``db.set_platform_session_star_color`` instead of
        ``db.update_platform_session``, which bumps ``updated_at``.

        Args:
            username: Dashboard username; must own the session.
            session_id: Session to update.
            starred: True to mark, False to unmark, None to keep the flag.
            star_color: Hex color of the mark (see
                ``dashboard.schemas.SESSION_STAR_COLORS``). An empty string
                clears the color, None keeps the current color.

        Raises:
            ChatServiceError: Session missing, owned by another user, or an
                unsupported mark color.
        """
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        if star_color and star_color.lower() not in SESSION_STAR_COLORS:
            raise ChatServiceError(f"Unsupported star color: {star_color}")
        if starred is not None:
            await self.db.set_platform_session_starred(session_id, 1 if starred else 0)
        if star_color is not None:
            await self.db.set_platform_session_star_color(
                session_id, star_color.lower() or None
            )
        elif starred is False:
            # Unmarking drops the color with it, so a later re-mark starts
            # from the default color instead of a stale one.
            await self.db.set_platform_session_star_color(session_id, None)

    async def get_sessions_from_dashboard_query(
        self,
        username: str,
        platform_id: str | None,
    ) -> list[dict]:
        return await self.get_sessions(username, platform_id)

    async def get_session(
        self,
        username: str,
        session_id: str,
        limit: int | None = None,
    ) -> dict:
        """Get one session together with its newest history window.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: Session identifier.
            limit: Newest-window size. ``None`` keeps the legacy page size so
                callers that do not page stay complete; the ChatUI passes
                ``HISTORY_WINDOW_SIZE`` and cursors the rest through
                ``get_history_before``.

        Returns:
            Session metadata, the newest history window, and the
            ``total_messages`` / ``has_more`` cursor state.

        Raises:
            ChatServiceError: If the session is missing or owned by another
                user.
        """
        # `None` keeps the legacy page so non-paging callers (the v1 dashboard
        # query route, the archived-session preview) are not truncated.
        window_size = (
            LEGACY_HISTORY_PAGE_SIZE
            if limit is None
            else max(1, min(limit, MAX_HISTORY_WINDOW_SIZE))
        )
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        platform_id = session.platform_id

        project_info = await self.db.get_project_by_session(
            session_id=session_id, creator=username
        )
        # Only the newest window is loaded; older history is paged via
        # get_history_before triggered by the ChatUI scroll-to-top or button.
        history_ls = await self.platform_history_mgr.get(
            platform_id=platform_id,
            user_id=session_id,
            page=1,
            page_size=window_size,
        )
        threads = await self.db.get_webchat_threads_by_parent_session(
            parent_session_id=session_id,
            creator=username,
        )
        # 2026-10-22 side-chat: temporary threads (parent_message_id 0) are
        # not attached to any message; keep them out of branch menus.
        threads = [thread for thread in threads if thread.parent_message_id > 0]

        # Author: elecvoid243
        # Date: 2026-07-05
        # Read-path defence: strip stale ask_user_choice `tool_call` parts
        # from bot records before sending to the dashboard (see
        # `_sanitize_ask_user_choice_tool_call_parts` for the rationale).
        # Timestamps are normalized to UTC ISO via `to_utc_isoformat` so the
        # payload matches what `serialize_history_entry` would have produced.
        history_payload = await asyncio.to_thread(
            _sanitize_history_bot_records,
            [history.model_dump() for history in history_ls],
        )
        history_payload = [
            {
                **entry,
                "created_at": to_utc_isoformat(entry.get("created_at")),
                "updated_at": to_utc_isoformat(entry.get("updated_at")),
            }
            for entry in history_payload
        ]

        total_messages = await self.db.count_platform_message_history(
            platform_id=platform_id,
            user_id=session_id,
        )

        response_data = {
            "session": {
                "session_id": session_id,
                "platform_id": platform_id,
                "creator": username,
                "display_name": session.display_name,
                "is_group": int(bool(getattr(session, "is_group", 0))),
                "created_at": to_utc_isoformat(getattr(session, "created_at", None)),
                "updated_at": to_utc_isoformat(getattr(session, "updated_at", None)),
                "starred": bool(getattr(session, "starred", 0)),
                "star_color": getattr(session, "star_color", None),
            },
            "history": history_payload,
            "threads": [serialize_thread(thread) for thread in threads],
            "total_messages": total_messages,
            "has_more": total_messages > len(history_ls),
            "is_running": self.running_convs.get(session_id, False),
            "active_runs": self.get_active_chat_runs(username, session_id),
            # 2026-08-13: lets the frontend render archived sessions in a
            # read-only mode.
            "archived": bool(getattr(session, "archived", 0)),
        }
        if project_info:
            response_data["project"] = {
                "project_id": project_info.project_id,
                "title": project_info.title,
                "emoji": project_info.emoji,
            }
        return response_data

    async def get_history_before(
        self,
        username: str,
        session_id: str,
        before_id: int | None,
        limit: int = 50,
    ) -> dict:
        """Return one page of history older than ``before_id`` for a session.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.
            before_id: Exclusive cursor; records with a smaller id are returned.
            limit: Page size, capped at ``MAX_HISTORY_PAGE_SIZE``.

        Returns:
            History records (ascending) plus the next cursor and thread rows.

        Raises:
            ChatServiceError: If the session is missing or owned by another
                user, or when ``before_id`` is not provided.
        """
        if before_id is None:
            raise ChatServiceError("Missing key: before_id")
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        platform_id = session.platform_id
        page_size = max(1, min(limit, MAX_HISTORY_PAGE_SIZE))

        history_ls = await self.platform_history_mgr.get(
            platform_id=platform_id,
            user_id=session_id,
            page=1,
            page_size=page_size,
            before_id=before_id,
        )
        history_payload = await asyncio.to_thread(
            _sanitize_history_bot_records,
            [history.model_dump() for history in history_ls],
        )
        history_payload = [
            {
                **entry,
                "created_at": to_utc_isoformat(entry.get("created_at")),
                "updated_at": to_utc_isoformat(entry.get("updated_at")),
            }
            for entry in history_payload
        ]

        threads = await self.db.get_webchat_threads_by_parent_session(
            parent_session_id=session_id,
            creator=username,
        )
        parent_ids = {history.id for history in history_ls}
        page_threads = [
            thread for thread in threads if thread.parent_message_id in parent_ids
        ]

        oldest_id = history_ls[0].id if history_ls else None
        older_count = (
            await self.db.count_platform_message_history(
                platform_id=platform_id,
                user_id=session_id,
                before_id=oldest_id,
            )
            if oldest_id is not None
            else 0
        )
        return {
            "history": history_payload,
            "threads": [serialize_thread(thread) for thread in page_threads],
            "has_more": older_count > 0,
            "next_before_id": oldest_id,
        }

    async def get_session_goal(self, username: str, session_id: str) -> dict:
        """Return the standing-goal state for a ChatUI session.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.

        Returns:
            ``{"goal": None}`` when the session has no goal record (never
            set, or removed via /goal clear); otherwise the serialized
            GoalState for the session's UMO.
        """
        session = await self.require_owned_chat_session(username, session_id)

        # Function-local import matching app.py: the goal module binds the
        # kernel Context at star startup and is not needed at module load.
        from astrbot.core.goal.goal_service import goal_service

        umo = build_webchat_unified_msg_origin(session)
        state = await goal_service.goals.get(umo)
        return {"goal": state.to_public_dict() if state else None}

    async def require_file_change_source(
        self, username: str, source: object, files: list[dict], *, removed: bool = False
    ) -> list[dict]:
        """Authorize every file against an owned, server-produced chat result.

        Args:
            username: Trusted account resource owner.
            source: Request identifying a conversation and message or active run.
            files: Requested paths and optional backup/checksum identifiers.
            removed: Require a recorded deletion before accessing the recycle bin.

        Returns:
            Trusted recorded descriptors, in the requested order.

        Raises:
            ChatServiceError: The source or any requested file is unavailable.
        """
        session_id = source.session_id
        resource = await self.require_owned_chat_session(
            username, session_id, allow_thread=True
        )
        platform_id = (
            "webchat_thread" if isinstance(resource, WebChatThread) else "webchat"
        )
        changes = None
        if source.run_id:
            run = self.chat_runs.get(source.run_id)
            if run and run.username == username and run.session_id == session_id:
                changes = run.file_changes
        elif source.message_id is not None:
            try:
                record = await self.db.get_platform_message_history_by_id(
                    int(source.message_id)
                )
            except (TypeError, ValueError) as exc:
                raise ChatServiceError("File change is unavailable") from exc
            if (
                record
                and record.platform_id == platform_id
                and record.user_id == session_id
                and isinstance(record.content, dict)
                and record.content.get("type") == "bot"
                and not record.content.get("_imported")
            ):
                changes = record.content.get("file_changes")
        if not isinstance(changes, dict) or not isinstance(changes.get("files"), list):
            raise ChatServiceError("File change is unavailable")
        authorized = []
        for requested in files:
            raw_path = str(requested.get("path") or "").strip()
            entry = next(
                (
                    item
                    for item in changes["files"]
                    if isinstance(item, dict) and item.get("path") == raw_path
                ),
                None,
            )
            if entry is None or entry.get("runtime") != "local":
                raise ChatServiceError("File change is unavailable")
            target = Path(raw_path)
            # Bind the canonical target at publication. Later symlink changes
            # cannot redirect a card to an unrelated server file.
            canonical = entry.get("_canonical_path")
            if not target.is_absolute() or (
                canonical and str(target.resolve()) != canonical
            ):
                raise ChatServiceError("File change is unavailable")
            if not canonical:
                for item in [target, *target.parents]:
                    try:
                        attributes = item.lstat()
                    except FileNotFoundError:
                        continue
                    if (
                        item.is_symlink()
                        or getattr(attributes, "st_file_attributes", 0) & 0x400
                    ):
                        raise ChatServiceError("File change is unavailable")
            if removed and entry.get("kind") != "remove":
                raise ChatServiceError("File change is unavailable")
            for key, recorded_key in (
                ("backup_id", "backup_id"),
                ("expect_sha256", "sha256"),
            ):
                if key in requested and requested[key] != (
                    entry.get(recorded_key) or ""
                ):
                    raise ChatServiceError("File change is unavailable")
            authorized.append(entry)
        return authorized

    async def shell_resource_origin(self, username: str, session_id: str) -> str:
        """Resolve the shell's real conversation before accessing task IDs.

        Args:
            username: Authenticated resource identity.
            session_id: Conversation or owned side-thread identifier.

        Returns:
            Origin constructed from the persisted resource. Independent API
            keys retain their previous non-WebChat platform-session behavior.

        Raises:
            ChatServiceError: The resource or its parent is unavailable.
        """
        if dashboard_account_context.get() is not None:
            resource = await self.require_owned_chat_session(
                username, session_id, allow_thread=True
            )
        else:
            resource = await self.db.get_platform_session_by_id(session_id)
            if resource is None or resource.creator != username:
                raise ChatServiceError("Permission denied")
        return (
            build_thread_unified_msg_origin(username, session_id)
            if isinstance(resource, WebChatThread)
            else build_webchat_unified_msg_origin(resource)
        )

    async def get_session_shell_sessions(self, username: str, session_id: str) -> dict:
        """Return managed local shell sessions for a ChatUI session.

        This is the cold-start path for the header indicator; live updates
        arrive via the ``shell_sessions_changed`` system-stream push.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.

        Returns:
            ``{"sessions": [...]}`` in the verbatim ``list_sessions`` item
            shape; empty list when no local shell runtime is active.

        Raises:
            ChatServiceError: Session missing or owned by another user.
        """
        umo = await self.shell_resource_origin(username, session_id)

        # Function-local imports: the computer runtime is only reachable once
        # the core lifecycle created the local booter.
        from astrbot.core.computer import computer_client
        from astrbot.core.computer.booters.local import LocalShellComponent

        booter = computer_client.local_booter
        if booter is None or not isinstance(booter.shell, LocalShellComponent):
            return {"sessions": []}
        return await booter.shell.list_sessions(
            owner_id=umo,
            requester_id=username,
            # Dashboard session owners see the full conversation view; the
            # creator check above is the authorization boundary.
            requester_is_admin=True,
        )

    async def get_shell_session_output(
        self,
        username: str,
        session_id: str,
        shell_session_id: str,
        cursor: int = 0,
        max_chars: int = 50_000,
        yield_time_ms: int = 0,
    ) -> dict:
        """Peek at a managed shell session's output (non-destructive).

        Wraps ``LocalShellComponent.peek_session_output``: never advances the
        agent's incremental cursor and never reaps the session.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.
            shell_session_id: Managed shell session identifier.
            cursor: Byte offset to read from.
            max_chars: Maximum output bytes returned.
            yield_time_ms: Long-poll wait for new output.

        Returns:
            The peek result dict (same shape as poll results).

        Raises:
            ChatServiceError: Session missing/foreign, runtime unavailable,
                or the shell session is gone (reaped by an agent poll).
        """
        umo = await self.shell_resource_origin(username, session_id)

        from astrbot.core.computer import computer_client
        from astrbot.core.computer.booters.local import LocalShellComponent

        booter = computer_client.local_booter
        if booter is None or not isinstance(booter.shell, LocalShellComponent):
            raise ChatServiceError("Shell session runtime is unavailable")
        try:
            return await booter.shell.peek_session_output(
                owner_id=umo,
                requester_id=username,
                requester_is_admin=True,
                session_id=shell_session_id,
                cursor=cursor,
                yield_time_ms=yield_time_ms,
                max_output_chars=max_chars,
            )
        except ValueError as exc:
            raise ChatServiceError(str(exc)) from exc

    async def terminate_shell_session(
        self,
        username: str,
        session_id: str,
        shell_session_id: str,
    ) -> dict:
        """Terminate a managed shell session on the user's behalf.

        On success, an active agent run in the same conversation is told via
        a [SYSTEM NOTICE] so it stops waiting for the terminated process.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.
            shell_session_id: Managed shell session identifier.

        Returns:
            The terminate result dict (final status + remaining output).

        Raises:
            ChatServiceError: Session missing/foreign, runtime unavailable,
                or the shell session is gone.
        """
        umo = await self.shell_resource_origin(username, session_id)

        from astrbot.core.computer import computer_client
        from astrbot.core.computer.booters.local import LocalShellComponent

        booter = computer_client.local_booter
        if booter is None or not isinstance(booter.shell, LocalShellComponent):
            raise ChatServiceError("Shell session runtime is unavailable")
        try:
            result = await booter.shell.terminate_session(
                owner_id=umo,
                requester_id=username,
                requester_is_admin=True,
                session_id=shell_session_id,
                consume_output=False,
            )
        except ValueError as exc:
            raise ChatServiceError(str(exc)) from exc

        # Best-effort: the notice is transient by design — when no run is
        # active there is nothing to warn, and the agent observes the state
        # directly on its next poll.
        from astrbot.core.pipeline.process_stage.follow_up import (
            inject_system_notice_to_active_run,
        )

        inject_system_notice_to_active_run(
            umo,
            f"User terminated managed shell session {shell_session_id} "
            f"(pid {result.get('pid')}). Do not restart it or keep waiting for it. "
            "Collect any remaining output if needed; if the session is already "
            "gone, do not retry it.",
        )
        return result

    async def discard_shell_session(
        self,
        username: str,
        session_id: str,
        shell_session_id: str,
    ) -> dict:
        """Remove a finished managed shell session's record (early reap).

        Deletes the session from the runtime registry and its temporary
        output file. Running sessions are refused — cleanup never kills.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.
            shell_session_id: Managed shell session identifier.

        Returns:
            ``{"session_id": ..., "removed": True}``.

        Raises:
            ChatServiceError: Session missing/foreign, runtime unavailable,
                or the shell session is gone/still running.
        """
        umo = await self.shell_resource_origin(username, session_id)

        from astrbot.core.computer import computer_client
        from astrbot.core.computer.booters.local import LocalShellComponent

        booter = computer_client.local_booter
        if booter is None or not isinstance(booter.shell, LocalShellComponent):
            raise ChatServiceError("Shell session runtime is unavailable")
        try:
            return await booter.shell.discard_session(
                owner_id=umo,
                requester_id=username,
                requester_is_admin=True,
                session_id=shell_session_id,
            )
        except ValueError as exc:
            raise ChatServiceError(str(exc)) from exc

    async def apply_goal_action(
        self, username: str, session_id: str, action: str
    ) -> dict:
        """Apply a goal-loop control action (pause/resume/clear) for a session.

        Authorized by session ownership (same as get_session_goal); the
        ``goal.admin_only`` config gates platform commands, not dashboard
        owners. ``resume`` queues an internal goal kickoff turn through the
        webchat session queue (register-then-inject, mirroring
        agent_team_ports.deliver).

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.
            action: One of "pause" | "resume" | "clear".

        Returns:
            ``{"goal": ...}`` with the post-action serialized state (or None).

        Raises:
            ChatServiceError: Session missing, not owned, or unknown action.
        """
        session = await self.require_owned_chat_session(username, session_id)

        from astrbot.core.goal.goal_service import goal_service

        umo = build_webchat_unified_msg_origin(session)
        if action == "pause":
            await goal_service.pause_goal(umo)
        elif action == "clear":
            await goal_service.clear_goal(umo)
        elif action == "resume":
            state = await goal_service.goals.resume(umo)
            if state is not None:
                await self._queue_goal_kickoff_turn(
                    session,
                    username,
                    f"请继续完成目标：{state.goal}",
                    state.goal_id,
                    state.epoch,
                )
        else:
            raise ChatServiceError(f"Unknown goal action: {action}")

        state = await goal_service.goals.get(umo)
        return {"goal": state.to_public_dict() if state else None}

    async def set_session_goal(
        self,
        username: str,
        session_id: str,
        goal_text: str,
        max_turns: int | None = None,
    ) -> dict:
        """Set a session's standing goal, or edit the one it already has.

        Authorized by session ownership (same as apply_goal_action). A new
        goal's text becomes the loop's first turn, queued through the same
        register-then-inject channel the resume action uses. Editing an
        existing goal updates text/budget in place and deliberately queues
        nothing: an edit must not re-run the goal, which used to duplicate
        the turn. The resulting state reaches the UI through the
        ``goal_state_changed`` push.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.
            goal_text: The goal description; becomes the first turn text.
            max_turns: Optional turn-budget override; ``None`` follows the
                ``goal.max_turns`` config.

        Returns:
            ``{"goal": ...}`` with the freshly created serialized state.

        Raises:
            ChatServiceError: Session missing, not owned, or empty goal text.
        """
        session = await self.require_owned_chat_session(username, session_id)

        goal_text = (goal_text or "").strip()
        if not goal_text:
            raise ChatServiceError("Goal text cannot be empty")
        if max_turns is not None:
            max_turns = max(1, min(1000, int(max_turns)))

        from astrbot.core.goal.goal_service import goal_service

        umo = build_webchat_unified_msg_origin(session)
        existing = await goal_service.goals.get(umo)
        if existing is not None:
            try:
                edited = await goal_service.update_goal(
                    umo, goal_text, max_turns=max_turns
                )
            except ValueError as e:
                raise ChatServiceError(str(e))
            if edited is not None:
                return {"goal": edited.to_public_dict()}
            # Cleared between the read and the write: fall through to the
            # create path so the user's edit is not silently dropped.
        try:
            state = await goal_service.set_goal(umo, goal_text, max_turns=max_turns)
        except ValueError as e:
            raise ChatServiceError(str(e))
        await self._queue_goal_kickoff_turn(
            session, username, goal_text, state.goal_id, state.epoch
        )
        return {"goal": state.to_public_dict()}

    async def _queue_goal_kickoff_turn(
        self,
        session: SimpleNamespace,
        username: str,
        goal_text: str,
        goal_id: str,
        goal_epoch: int = 1,
    ) -> None:
        """Queue the internal goal kickoff turn (register-then-inject).

        Mirrors agent_team_ports.deliver: the synthetic turn is registered
        as a first-class chat run before it enters the webchat session
        queue, so it renders and recovers through the primary-run pipeline.

        Args:
            session: The platform session row (provides ``session_id``).
            username: Dashboard user the run is attributed to.
            goal_text: User-role text of the synthetic turn.
            goal_id: Goal the turn belongs to.
            goal_epoch: Goal revision at kickoff.
        """
        selection = await self.validate_chat_selection(username, session.session_id, {})
        message_id = str(uuid.uuid4().hex)
        checkpoint = str(uuid.uuid4().hex)
        await self.register_synthetic_chat_run(
            session_id=session.session_id,
            message_id=message_id,
            username=username,
            llm_checkpoint_id=checkpoint,
        )
        queue = webchat_queue_mgr.get_or_create_queue(session.session_id)
        await queue.put(
            (
                username,
                session.session_id,
                {
                    "message": [{"type": "plain", "text": goal_text}],
                    **selection,
                    "thinking_effort": selection["thinking_effort"]
                    or selection.get("default_thinking_effort"),
                    "flags": resolve_webchat_request_flags({}),
                    "message_id": message_id,
                    "llm_checkpoint_id": checkpoint,
                    "thread_selected_text": None,
                    "_api_key_allow_admin_role": False
                    if webchat_account_role.get() == "user"
                    else None,
                    "_dashboard_account": dashboard_account_context.get(),
                    "internal_turn": "goal",
                    "goal_id": goal_id,
                    "goal_epoch": goal_epoch,
                    "persist_user_history": True,
                },
            )
        )

    async def get_message_markers(
        self,
        username: str,
        session_id: str,
        limit: int | None = None,
    ) -> dict:
        """Scan the session history and index user messages for the ChatUI.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: WebChat session identifier.
            limit: Max markers to index; capped at ``MAX_MESSAGE_MARKERS``.

        Returns:
            Ascending marker list plus the total record count and a
            truncation flag. Indices are 1:1 positions in the full ascending
            history, matching the absolute index space the ChatUI renders.
            Markers older than a ``branch_info`` divider carry
            ``inherited=True`` so the ChatUI can distinguish them and hide
            them while the inherited history is collapsed. Each marker also
            includes a bounded plain-text reply preview for its turn.
        """
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        platform_id = session.platform_id

        cap = max(1, min(limit or MAX_MESSAGE_MARKERS, MAX_MESSAGE_MARKERS))
        total = await self.db.count_platform_message_history(
            platform_id=platform_id,
            user_id=session_id,
        )
        markers: list[dict] = []
        truncated = False
        cursor = None
        position_from_newest = 0
        inherited = False
        reply_snippet = ""
        while True:
            page = await self.platform_history_mgr.get(
                platform_id=platform_id,
                user_id=session_id,
                page=1,
                page_size=MESSAGE_MARKER_PAGE_SIZE,
                before_id=cursor,
            )
            if not page:
                break
            # The page is ascending (oldest first); walk it from the newest
            # end so a record's position-from-newest maps to its absolute
            # index (total - 1 - position) in the rendered history.
            finished = False
            for record in reversed(page):
                content = record.content
                if isinstance(content, dict):
                    # The branch divider sits between the inherited records
                    # and the session's own ones, so in this newest-first
                    # walk everything below it belongs to the source
                    # conversation.
                    if content.get("type") == "branch_info":
                        inherited = True
                        reply_snippet = ""
                    elif content.get("type") == "bot":
                        # Walking backwards lets us associate replies across
                        # scan pages without fetching each turn separately.
                        text = " ".join(extract_platform_message_text(content).split())
                        if text:
                            reply_snippet = f"{text} {reply_snippet}".strip()[:160]
                    elif content.get("type") == "user":
                        if len(markers) >= cap:
                            truncated = True
                            finished = True
                            break
                        markers.append(
                            {
                                "id": record.id,
                                "index": total - 1 - position_from_newest,
                                "snippet": extract_platform_message_text(content)[:40],
                                "reply_snippet": reply_snippet,
                                "inherited": inherited,
                            }
                        )
                        reply_snippet = ""
                position_from_newest += 1
            if finished:
                break
            if len(page) < MESSAGE_MARKER_PAGE_SIZE:
                break
            cursor = page[0].id
        markers.reverse()
        return {
            "markers": markers,
            "total_messages": total,
            "truncated": truncated,
        }

    async def get_session_from_dashboard_query(
        self,
        username: str,
        session_id: str | None,
    ) -> dict:
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        return await self.get_session(username, session_id)

    def _parent_session_umo(self, creator: str, session_id: str) -> str:
        """Build the UMO of a main webchat session (used by side chats)."""
        return (
            f"webchat:{MessageType.FRIEND_MESSAGE.value}:webchat!{creator}!{session_id}"
        )

    async def _inherit_side_chat_config(
        self,
        creator: str,
        parent_session_id: str,
        thread_id: str,
    ) -> None:
        """Give a new side thread the parent session's config profile.

        The side chat is a separate UMO, so without this it would fall back to
        the default config profile. Only the creation path copies it; later
        sends must not overwrite a profile the user picked for the side chat.

        Args:
            creator: Dashboard username that owns both records.
            parent_session_id: ChatUI session the side chat belongs to.
            thread_id: Side thread identifier.
        """
        parent_umo = self._parent_session_umo(creator, parent_session_id)
        thread_umo = build_thread_unified_msg_origin(creator, thread_id)

        try:
            router = self.core_lifecycle.umop_config_router
            conf_id = router.get_conf_id_for_umop(parent_umo)
            if conf_id:
                await router.update_route(thread_umo, conf_id)
        except Exception as exc:
            logger.warning(
                "Failed to inherit config profile for side thread %s: %s",
                thread_id,
                exc,
            )

    async def _inherit_side_chat_permissions(
        self,
        creator: str,
        parent_session_id: str,
        thread_id: str,
    ) -> None:
        """Mirror the parent session's file-access mode onto a side thread.

        Runs on every send: the user may flip the main composer's mode while
        the side chat is open. It deliberately does not touch the config route.

        Args:
            creator: Dashboard username that owns both records.
            parent_session_id: ChatUI session the side chat belongs to.
            thread_id: Side thread identifier.
        """
        parent_umo = self._parent_session_umo(creator, parent_session_id)
        thread_umo = build_thread_unified_msg_origin(creator, thread_id)

        try:
            parent_cfg = self.core_lifecycle.astrbot_config_mgr.get_conf(parent_umo)
            default_mode = resolve_file_access_default(parent_cfg)
        except Exception:
            default_mode = FileAccessMode.FULL
        await load_mode_for_umo(parent_umo)
        previous_mode = get_mode_for_umo(thread_umo, default=default_mode)
        new_mode = get_mode_for_umo(parent_umo, default=default_mode)
        set_mode_for_umo(thread_umo, new_mode)
        if is_tightening(previous_mode, new_mode):
            try:
                from astrbot.core.computer import computer_client

                await computer_client.shutdown_local_execution_for_owner(thread_umo)
            except Exception as exc:
                logger.warning(
                    "Failed to terminate side-thread shell sessions after "
                    "tightening %s: %s",
                    thread_umo,
                    exc,
                )
        try:
            roots = await get_custom_roots(parent_umo)
            if roots:
                await set_custom_roots(thread_umo, roots)
        except Exception as exc:
            logger.warning(
                "Failed to inherit file-access roots for side thread %s: %s",
                thread_id,
                exc,
            )

    async def _side_thread_title(self, thread_id: str) -> str:
        """Derive a list label from the first user message of a side thread."""
        try:
            history = await self.platform_history_mgr.get(
                platform_id="webchat_thread",
                user_id=thread_id,
                page=1,
                page_size=200,
            )
        except Exception:
            return ""
        # History is newest-first; walk backwards to the first user message.
        for record in reversed(history):
            content = record.content or {}
            if content.get("type") != "user":
                continue
            parts = content.get("message") or []
            text = " ".join(
                str(part.get("text", ""))
                for part in parts
                if isinstance(part, dict) and part.get("type") == "plain"
            ).strip()
            if text:
                return text[:60]
        return ""

    async def create_thread(self, username: str, data: dict) -> dict:
        session_id = data.get("session_id")
        side_chat = bool(data.get("side_chat"))
        if not session_id:
            raise ChatServiceError("Missing key: session_id")

        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        if dashboard_account_context.get() is not None:
            await self.require_owned_chat_session(username, session_id)

        # 2026-10-22 side-chat: a temporary thread with zero inherited
        # context. The table columns are NOT NULL, so 0 / "" are sentinels
        # rather than a schema change; the conversation is seeded empty.
        if side_chat:
            thread = await self.db.create_webchat_thread(
                creator=username,
                parent_session_id=session_id,
                parent_message_id=0,
                base_checkpoint_id="",
                selected_text="",
            )
            await self.conv_mgr.new_conversation(
                unified_msg_origin=build_thread_unified_msg_origin(
                    username,
                    thread.thread_id,
                ),
                platform_id="webchat",
                content=[],
            )
            await self._inherit_side_chat_config(
                username,
                session_id,
                thread.thread_id,
            )
            await self._inherit_side_chat_permissions(
                username,
                session_id,
                thread.thread_id,
            )
            return serialize_thread(thread)

        parent_message_id = data.get("parent_message_id")
        selected_text = str(data.get("selected_text") or "").strip()
        if parent_message_id is None:
            raise ChatServiceError("Missing key: parent_message_id")
        if not selected_text:
            raise ChatServiceError("Missing key: selected_text")

        try:
            parent_message_id = int(parent_message_id)
        except (TypeError, ValueError) as exc:
            raise ChatServiceError("Invalid key: parent_message_id") from exc

        parent_record = await self.db.get_platform_message_history_by_id(
            parent_message_id
        )
        if (
            not parent_record
            or parent_record.platform_id != session.platform_id
            or parent_record.user_id != session_id
        ):
            raise ChatServiceError("Parent message not found")
        if not isinstance(parent_record.content, dict):
            raise ChatServiceError("Invalid parent message content")
        if parent_record.content.get("type") != "bot":
            raise ChatServiceError("Only bot messages can create threads")

        checkpoint_id = parent_record.llm_checkpoint_id
        if not checkpoint_id:
            raise ChatServiceError("Parent message is not linked to LLM history")

        existing = await self.db.get_webchat_thread_by_parent_message_and_text(
            parent_session_id=session_id,
            parent_message_id=parent_message_id,
            selected_text=selected_text,
            creator=username,
        )
        if existing:
            return serialize_thread(existing)

        conversation_id, history = await self.load_current_conversation_history(session)
        turn_range = find_turn_range(history, checkpoint_id)
        if not conversation_id or not turn_range:
            raise ChatServiceError("Linked checkpoint not found")

        _start, end = turn_range
        base_history = history[: end + 1]
        thread = await self.db.create_webchat_thread(
            creator=username,
            parent_session_id=session_id,
            parent_message_id=parent_message_id,
            base_checkpoint_id=checkpoint_id,
            selected_text=selected_text,
        )
        await self.conv_mgr.new_conversation(
            unified_msg_origin=build_thread_unified_msg_origin(
                username,
                thread.thread_id,
            ),
            platform_id="webchat",
            content=base_history,
        )
        await self._inherit_side_chat_config(username, session_id, thread.thread_id)
        await self._inherit_side_chat_permissions(
            username, session_id, thread.thread_id
        )
        return serialize_thread(thread)

    async def create_thread_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        return await self.create_thread(username, self._dashboard_payload(payload))

    async def get_thread(self, username: str, thread_id: str) -> dict:
        thread = await self.db.get_webchat_thread_by_id(thread_id)
        if not thread:
            raise ChatServiceError(f"Thread {thread_id} not found")
        if thread.creator != username:
            raise ChatServiceError("Permission denied")
        if dashboard_account_context.get() is not None:
            await self.require_owned_chat_session(
                username, thread_id, allow_thread=True
            )

        history_ls = await self.platform_history_mgr.get(
            platform_id="webchat_thread",
            user_id=thread_id,
            page=1,
            page_size=1000,
        )
        # See `get_session` — same read-path defence for stale
        # ask_user_choice `tool_call` parts. Timestamps are normalized
        # to UTC ISO to match the rest of the read paths.
        history_payload = await asyncio.to_thread(
            _sanitize_history_bot_records,
            [history.model_dump() for history in history_ls],
        )
        history_payload = [
            {
                **entry,
                "created_at": to_utc_isoformat(entry.get("created_at")),
                "updated_at": to_utc_isoformat(entry.get("updated_at")),
            }
            for entry in history_payload
        ]
        return {
            "thread": serialize_thread(thread),
            "history": history_payload,
            "is_running": self.running_convs.get(thread_id, False),
            "active_runs": self.get_active_chat_runs(username, thread_id),
        }

    async def get_thread_from_dashboard_query(
        self,
        username: str,
        thread_id: str | None,
    ) -> dict:
        if not thread_id:
            raise ChatServiceError("Missing key: thread_id")
        return await self.get_thread(username, thread_id)

    async def prepare_thread_chat_payload(self, username: str, data: dict) -> dict:
        thread_id = data.get("thread_id")
        if not thread_id:
            raise ChatServiceError("Missing key: thread_id")

        thread = await self.db.get_webchat_thread_by_id(thread_id)
        if not thread:
            raise ChatServiceError(f"Thread {thread_id} not found")
        if thread.creator != username:
            raise ChatServiceError("Permission denied")
        if dashboard_account_context.get() is not None:
            await self.require_owned_chat_session(
                username, thread_id, allow_thread=True
            )

        # Both empty and quoted side chats follow the parent's current permissions.
        await self._inherit_side_chat_permissions(
            username,
            thread.parent_session_id,
            thread_id,
        )

        return {
            "session_id": thread.thread_id,
            "message": data.get("message", []),
            "flags": resolve_webchat_request_flags(data),
            "selected_provider": data.get("selected_provider"),
            "selected_model": data.get("selected_model"),
            "thinking_effort": data.get("thinking_effort"),
            "config_id": data.get("config_id"),
            "_platform_history_id": "webchat_thread",
            "_thread_selected_text": thread.selected_text,
        }

    async def prepare_thread_chat_payload_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        return await self.prepare_thread_chat_payload(
            username,
            self._dashboard_payload(payload),
        )

    async def delete_thread(self, username: str, thread_id: str) -> dict:
        thread = await self.db.get_webchat_thread_by_id(thread_id)
        if not thread:
            raise ChatServiceError(f"Thread {thread_id} not found")
        if thread.creator != username:
            raise ChatServiceError("Permission denied")
        if dashboard_account_context.get() is not None:
            await self.require_owned_chat_session(
                username, thread_id, allow_thread=True
            )

        await self.delete_threads_by_ids([thread_id], username)
        # Drop the config-profile route copied for the side chat (if any).
        try:
            await self.core_lifecycle.umop_config_router.delete_route(
                build_thread_unified_msg_origin(username, thread_id)
            )
        except Exception as exc:
            logger.warning(
                "Failed to delete config route for thread %s: %s",
                thread_id,
                exc,
            )
        return {"thread_id": thread_id}

    async def delete_thread_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        data = self._dashboard_payload(payload)
        thread_id = data.get("thread_id")
        if not thread_id:
            raise ChatServiceError("Missing key: thread_id")
        return await self.delete_thread(username, thread_id)

    async def stop_thread(self, username: str, thread_id: str) -> dict:
        """Ask the agent run of a thread to stop.

        Args:
            username: Authenticated dashboard user; must own the thread.
            thread_id: Thread whose active run should stop.

        Returns:
            Dict with the thread id and how many runs received the stop.
        """
        thread = await self.db.get_webchat_thread_by_id(thread_id)
        if not thread:
            raise ChatServiceError(f"Thread {thread_id} not found")
        if thread.creator != username:
            raise ChatServiceError("Permission denied")
        if dashboard_account_context.get() is not None:
            await self.require_owned_chat_session(
                username, thread_id, allow_thread=True
            )

        umo = build_thread_unified_msg_origin(username, thread_id)
        stopped_count = active_event_registry.request_agent_stop_all(umo)
        return {"thread_id": thread_id, "stopped_count": stopped_count}

    async def list_side_threads(self, username: str, session_id: str) -> dict:
        """List the persistent side chats that belong to a main session.

        Args:
            username: Authenticated dashboard user; must own the session.
            session_id: Main ChatUI session id.

        Returns:
            Dict with ``threads`` sorted newest-first, each carrying a derived
            ``title`` (first user message or quoted text) for the side-chat menu.
        """
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        if dashboard_account_context.get() is not None:
            await self.require_owned_chat_session(username, session_id)

        threads = await self.db.get_webchat_threads_by_parent_session(
            parent_session_id=session_id,
            creator=username,
        )
        threads.sort(
            key=lambda thread: thread.updated_at or thread.created_at,
            reverse=True,
        )

        items = []
        for thread in threads:
            item = serialize_thread(thread)
            item["title"] = (
                await self._side_thread_title(thread.thread_id)
                or thread.selected_text[:60]
            )
            items.append(item)
        return {"threads": items}

    async def update_message(self, username: str, data: dict) -> dict:
        session_id = data.get("session_id")
        message_id = data.get("message_id")
        content = data.get("content")
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        if message_id is None:
            raise ChatServiceError("Missing key: message_id")

        try:
            message_id = int(message_id)
            if not isinstance(content, dict):
                raise ValueError("Missing key: content")
            content = sanitize_message_content(content)
        except (TypeError, ValueError) as exc:
            raise ChatServiceError(str(exc)) from exc

        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")

        record = await self.db.get_platform_message_history_by_id(message_id)
        if not record:
            raise ChatServiceError(f"Message {message_id} not found")
        if record.platform_id != session.platform_id or record.user_id != session_id:
            raise ChatServiceError("Message does not belong to the session")
        if not isinstance(record.content, dict):
            raise ChatServiceError("Invalid message content")
        if record.content.get("type") != content.get("type"):
            raise ChatServiceError("Message type cannot be changed")
        if content.get("type") != "user":
            raise ChatServiceError("Only user messages can be edited")
        if record.content.get("agent_source") or content.get("agent_source"):
            raise ChatServiceError(
                "Agent provenance cannot be edited or supplied by the client"
            )
        message_parts = await self.build_user_message_parts(content.get("message", []))
        if not webchat_message_parts_have_content(message_parts):
            raise ChatServiceError(
                "Message content is empty (reply only is not allowed)"
            )
        quoted_message_ids = set()
        if dashboard_account_context.get() is not None:
            for part in message_parts:
                if not isinstance(part, dict) or part.get("type") != "reply":
                    continue
                try:
                    quoted = await self.db.get_platform_message_history_by_id(
                        int(part.get("message_id"))
                    )
                except (TypeError, ValueError) as exc:
                    raise ChatServiceError("Invalid reply message") from exc
                if (
                    quoted is None
                    or quoted.platform_id != session.platform_id
                    or quoted.user_id != session_id
                ):
                    raise ChatServiceError("Message does not belong to the session")
                quoted_message_ids.add(quoted.id)

        platform_history = await self.get_sorted_platform_history(session)
        latest_user_record = next(
            (
                item
                for item in reversed(platform_history)
                if isinstance(item.content, dict) and item.content.get("type") == "user"
            ),
            None,
        )
        if not latest_user_record or latest_user_record.id != message_id:
            raise ChatServiceError("Only the latest user message can be edited")
        source_index = platform_history.index(latest_user_record)
        if any(
            item.id in quoted_message_ids
            for item in platform_history[source_index + 1 :]
        ):
            raise ChatServiceError("Referenced message would be removed by edit")

        checkpoint_id = record.llm_checkpoint_id
        if not checkpoint_id:
            raise ChatServiceError(
                "This message is not linked to LLM history and cannot be edited"
            )

        conversation_id, history = await self.load_current_conversation_history(session)
        turn_range = find_turn_range(history, checkpoint_id)
        if not conversation_id or not turn_range:
            raise ChatServiceError("Linked checkpoint not found")
        if not is_latest_checkpoint(history, checkpoint_id):
            raise ChatServiceError("Only the latest turn can be edited")

        start, end = turn_range
        target_index = find_turn_user_index(history, start, end)
        if target_index is None:
            raise ChatServiceError("Linked user message not found")

        new_checkpoint_id = str(uuid.uuid4())
        truncated_history = history[:start]
        await self.platform_history_mgr.update(
            message_id=message_id,
            content=content,
            llm_checkpoint_id=new_checkpoint_id,
        )
        deleted_message_ids = await self.delete_platform_history_after(
            session, message_id
        )
        threads = await self.db.get_webchat_threads_by_parent_session(
            session_id, creator=username
        )
        await self.delete_threads_by_ids(
            [
                thread.thread_id
                for thread in threads
                if thread.parent_message_id in deleted_message_ids
            ],
            username,
        )
        await self.conv_mgr.update_conversation(
            unified_msg_origin=build_webchat_unified_msg_origin(session),
            conversation_id=conversation_id,
            history=truncated_history,
        )
        await self.db.update_platform_session(session_id=session_id)
        updated = await self.db.get_platform_message_history_by_id(message_id)
        return {
            "message": serialize_history_entry(updated) if updated else None,
            "needs_regenerate": True,
            "truncated_after_message": True,
        }

    async def update_message_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        return await self.update_message(username, self._dashboard_payload(payload))

    async def prepare_regenerate_message_payload(
        self,
        username: str,
        data: dict,
    ) -> dict:
        session_id = data.get("session_id")
        message_id = data.get("message_id")
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        if message_id is None:
            raise ChatServiceError("Missing key: message_id")

        try:
            message_id = int(message_id)
        except (TypeError, ValueError) as exc:
            raise ChatServiceError("Invalid key: message_id") from exc

        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")

        target_record = await self.db.get_platform_message_history_by_id(message_id)
        if not target_record:
            raise ChatServiceError(f"Message {message_id} not found")
        if (
            target_record.platform_id != session.platform_id
            or target_record.user_id != session_id
        ):
            raise ChatServiceError("Message does not belong to the session")
        if not isinstance(target_record.content, dict):
            raise ChatServiceError("Invalid message content")
        if target_record.content.get("type") != "bot":
            raise ChatServiceError("Only bot messages can be regenerated")

        checkpoint_id = target_record.llm_checkpoint_id
        if not checkpoint_id:
            raise ChatServiceError("Message is not linked to LLM history")

        conversation_id, history = await self.load_current_conversation_history(session)
        turn_range = find_turn_range(history, checkpoint_id)
        if not conversation_id or not turn_range:
            raise ChatServiceError("Linked checkpoint not found")
        if not is_latest_checkpoint(history, checkpoint_id):
            raise ChatServiceError("Regenerating older turns requires branching")

        start, end = turn_range
        user_index = find_turn_user_index(history, start, end)
        if user_index is None:
            raise ChatServiceError("Linked user message not found")

        platform_history = await self.get_sorted_platform_history(session)
        source_user_record = next(
            (
                item
                for item in reversed(platform_history)
                if item.llm_checkpoint_id == checkpoint_id
                and isinstance(item.content, dict)
                and item.content.get("type") == "user"
            ),
            None,
        )
        if not source_user_record:
            raise ChatServiceError("Linked user display message not found")
        if source_user_record.content.get("agent_source"):
            raise ChatServiceError(
                "Agent messages cannot be regenerated as human input; send a new user message"
            )
        latest_user_record = next(
            (
                item
                for item in reversed(platform_history)
                if isinstance(item.content, dict) and item.content.get("type") == "user"
            ),
            None,
        )
        if latest_user_record is None or latest_user_record.id != source_user_record.id:
            raise ChatServiceError("Only the latest user turn can be regenerated")

        old_bot_record_ids = [
            item.id
            for item in platform_history
            if item.id is not None
            and item.llm_checkpoint_id == checkpoint_id
            and isinstance(item.content, dict)
            and item.content.get("type") == "bot"
        ]
        if not old_bot_record_ids:
            raise ChatServiceError("Linked bot display message not found")

        message_parts = await self.build_user_message_parts(
            source_user_record.content.get("message", [])
        )
        if not webchat_message_parts_have_content(message_parts):
            raise ChatServiceError(
                "Message content is empty (reply only is not allowed)"
            )
        if dashboard_account_context.get() is not None:
            for part in message_parts:
                if part.get("type") != "reply":
                    continue
                try:
                    quoted = await self.db.get_platform_message_history_by_id(
                        int(part.get("message_id"))
                    )
                except (TypeError, ValueError) as exc:
                    raise ChatServiceError("Invalid reply message") from exc
                if (
                    quoted is None
                    or quoted.platform_id != session.platform_id
                    or quoted.user_id != session_id
                ):
                    raise ChatServiceError("Message does not belong to the session")
                # The retry cannot quote a reply that it is about to remove.
                if quoted.id in old_bot_record_ids:
                    raise ChatServiceError(
                        "Referenced message would be removed by retry"
                    )
        selected_provider = data.get("selected_provider")
        selected_model = data.get("selected_model")
        selection = await self.validate_chat_selection(username, session_id, data)
        selected_provider = selection["selected_provider"]
        selected_model = selection["selected_model"]
        thinking_effort = selection["thinking_effort"] or selection.get(
            "default_thinking_effort"
        )

        new_checkpoint_id = str(uuid.uuid4())
        new_history = history[:start] + history[end + 1 :]
        await self.conv_mgr.update_conversation(
            unified_msg_origin=build_webchat_unified_msg_origin(session),
            conversation_id=conversation_id,
            history=new_history,
        )
        threads = await self.db.get_webchat_threads_by_parent_session(
            session_id, creator=username
        )
        await self.delete_threads_by_ids(
            [
                thread.thread_id
                for thread in threads
                if thread.parent_message_id in old_bot_record_ids
            ],
            username,
        )
        for old_bot_record_id in old_bot_record_ids:
            await self.platform_history_mgr.delete_by_id(old_bot_record_id)
        await self.platform_history_mgr.update(
            message_id=source_user_record.id,
            llm_checkpoint_id=new_checkpoint_id,
        )

        return {
            "session_id": session_id,
            "message": source_user_record.content.get("message", []),
            "flags": resolve_webchat_request_flags(data),
            "config_id": data.get("config_id"),
            "selected_provider": selected_provider,
            "selected_model": selected_model,
            "thinking_effort": thinking_effort,
            "_skip_user_history": True,
            "_llm_checkpoint_id": new_checkpoint_id,
        }

    async def prepare_regenerate_message_payload_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        return await self.prepare_regenerate_message_payload(
            username,
            self._dashboard_payload(payload),
        )

    async def branch_session(
        self,
        username: str,
        session_id: str,
        message_id: int | str,
    ) -> dict:
        """Create a new session inheriting context up to a given bot message.

        Snapshots the source session: truncates the LLM conversation history
        at the message's checkpoint (inclusive), copies platform display
        history up to the message, and appends a ``branch_info`` divider
        record so the dashboard can render the inherited part collapsible.

        Args:
            username: Dashboard username; must own the source session.
            session_id: Source webchat session ID.
            message_id: Platform message history ID of the bot message to
                branch at.

        Returns:
            Dict with ``session_id``, ``display_name`` and ``inherited_count``
            of the newly created session.

        Raises:
            ChatServiceError: On validation failures (missing session or
                message, wrong owner, non-bot message, missing checkpoint).
        """
        try:
            message_id = int(message_id)
        except (TypeError, ValueError) as exc:
            raise ChatServiceError("Invalid key: message_id") from exc

        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")
        if dashboard_account_context.get() is not None:
            await self.require_owned_chat_session(username, session_id)

        target_record = await self.db.get_platform_message_history_by_id(message_id)
        if not target_record:
            raise ChatServiceError(f"Message {message_id} not found")
        if (
            target_record.platform_id != session.platform_id
            or target_record.user_id != session_id
        ):
            raise ChatServiceError("Message does not belong to the session")
        if not isinstance(target_record.content, dict):
            raise ChatServiceError("Invalid message content")
        if target_record.content.get("type") != "bot":
            raise ChatServiceError("Only bot messages can be branched")

        checkpoint_id = target_record.llm_checkpoint_id
        if not checkpoint_id:
            raise ChatServiceError("Message is not linked to LLM history")

        conversation_id, history = await self.load_current_conversation_history(session)
        checkpoint_index = find_checkpoint_index(history, checkpoint_id)
        if not conversation_id or checkpoint_index is None:
            raise ChatServiceError("Linked checkpoint not found")

        source_conversation = await self.conv_mgr.get_conversation(
            unified_msg_origin=build_webchat_unified_msg_origin(session),
            conversation_id=conversation_id,
        )

        source_title = (
            session.display_name
            or (source_conversation.title if source_conversation else None)
            or "新对话"
        )
        new_session = await self.db.create_platform_session(
            creator=username,
            platform_id=session.platform_id,
            is_group=session.is_group,
            display_name=f"分支 · {source_title}",
        )

        # 2026-08-13 fix: 分支会话继承源会话的项目归属。源会话属于
        # ChatUI 项目时，为新会话建立相同的 SessionProjectRelation，
        # 否则前端项目视图会把新分支会话渲染到项目外。
        source_project = await self.db.get_project_by_session(session_id, username)
        if source_project is not None:
            await self.db.add_session_to_project(
                new_session.session_id, source_project.project_id
            )

        await self.conv_mgr.new_conversation(
            build_webchat_unified_msg_origin(new_session),
            platform_id=session.platform_id,
            content=deepcopy(history[: checkpoint_index + 1]),
            title=source_conversation.title if source_conversation else None,
            persona_id=source_conversation.persona_id if source_conversation else None,
        )

        await self._inherit_side_chat_config(
            username, session_id, new_session.session_id
        )

        platform_history = await self.get_sorted_platform_history(session)
        inherited_count = 0
        copied_message_ids = {}
        copied_quotes = []
        for item in platform_history:
            if item.id is None or item.id > target_record.id:
                break
            content = deepcopy(item.content)
            copied = await self.platform_history_mgr.insert(
                platform_id=session.platform_id,
                user_id=new_session.session_id,
                content=content,
                sender_id=item.sender_id,
                sender_name=item.sender_name,
                llm_checkpoint_id=item.llm_checkpoint_id,
            )
            copied_message_ids[item.id] = copied.id
            if (
                isinstance(content, dict)
                and isinstance(content.get("message"), list)
                and any(
                    isinstance(part, dict) and part.get("type") == "reply"
                    for part in content["message"]
                )
            ):
                copied_quotes.append((copied.id, content))
            inherited_count += 1

        # Quotes must point at the copied records, never at another conversation
        # or an uncopied source record. Other content and provenance stay intact.
        for copied_id, content in copied_quotes:
            parts = []
            for part in content["message"]:
                if not isinstance(part, dict) or part.get("type") != "reply":
                    parts.append(part)
                    continue
                try:
                    source_id = int(part.get("message_id"))
                except (TypeError, ValueError):
                    continue
                if source_id in copied_message_ids:
                    parts.append({**part, "message_id": copied_message_ids[source_id]})
            content["message"] = parts
            await self.platform_history_mgr.update(
                message_id=copied_id, content=content
            )

        await self.platform_history_mgr.insert(
            platform_id=session.platform_id,
            user_id=new_session.session_id,
            content={
                "type": "branch_info",
                "source_session_id": session_id,
                "source_message_id": message_id,
                "inherited_count": inherited_count,
            },
            sender_id="bot",
            sender_name="bot",
        )

        # Session metadata carries the edge so list reads never scan messages.
        await self.db.upsert_session_branch_relation(
            new_session.session_id, session_id, message_id
        )

        return {
            "session_id": new_session.session_id,
            "display_name": new_session.display_name,
            "inherited_count": inherited_count,
        }

    async def update_session_display_name(
        self,
        username: str,
        session_id: str,
        display_name,
    ) -> dict:
        session = await self.db.get_platform_session_by_id(session_id)
        if not session:
            raise ChatServiceError(f"Session {session_id} not found")
        if session.creator != username:
            raise ChatServiceError("Permission denied")

        await self.db.update_platform_session(
            session_id=session_id,
            display_name=display_name,
        )
        return {}

    async def update_session_display_name_from_dashboard_payload(
        self,
        username: str,
        payload: object,
    ) -> dict:
        data = self._dashboard_payload(payload)
        session_id = data.get("session_id")
        display_name = data.get("display_name")
        if not session_id:
            raise ChatServiceError("Missing key: session_id")
        if display_name is None:
            raise ChatServiceError("Missing key: display_name")
        return await self.update_session_display_name(
            username, session_id, display_name
        )

    @staticmethod
    def _dashboard_payload(payload: object) -> dict:
        if payload is None:
            raise ChatServiceError("Missing JSON body")
        if not isinstance(payload, dict):
            raise ChatServiceError("Invalid JSON body: expected object")
        return payload
