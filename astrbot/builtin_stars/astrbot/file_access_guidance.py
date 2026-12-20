"""Turn the per-conversation file access mode into request-time effects.

The mode itself is owned by :mod:`astrbot.core.tools.fs_access` (per-umo,
persisted). This module adds the two things the mode needs at LLM-request time:

- readonly: merge the configured write tools into ``req.denied_tools``. The
  runner rejects them at execution time while the tool schema stays byte
  identical, so provider prefix caches are not invalidated.
- every mode: append the guidance to ``req.extra_user_content_parts``. It is
  stored with the conversation (``mark_as_temp`` is deliberately not called),
  so the model keeps seeing the constraint after history truncation and the
  provider prefix cache stays warm.
- workspace mode: the guidance embeds the concrete writable roots. Dedupe is
  an exact-text match, so an unchanged whitelist is not appended again while an
  edited one produces a new block and takes effect on the next request.
"""

from __future__ import annotations

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.agent.message import TextPart
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.request_snapshot import (
    chatui_session_id_from_umo,
    record_provenance,
)
from astrbot.core.tools import fs_access
from astrbot.core.workspace import (
    RunWorkspace,
    WorkspaceUnavailable,
    resolve_workspace_root_for_umo,
)

_MODE_MARKER = "[File access mode: "


def _iter_text_blocks(content: object):
    """Yield the text blocks of a persisted message content value."""
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for block in content:
            text = (
                block.get("text")
                if isinstance(block, dict)
                else getattr(block, "text", None)
            )
            if isinstance(text, str):
                yield text


def _last_guidance_text(req: ProviderRequest) -> str | None:
    """Return the most recently injected file-access guidance text.

    Guidance is persisted with the conversation, so blocks written for earlier
    modes stay in history. Only the newest block describes the mode in effect
    now; comparing against older ones would suppress a legitimate re-injection
    when the user goes readonly -> workspace -> readonly.

    Args:
        req: Request about to be handed to the agent runner.

    Returns:
        The newest guidance text, or None when nothing was injected yet.
    """
    for part in reversed(req.extra_user_content_parts):
        part_text = (
            part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        )
        if isinstance(part_text, str) and _MODE_MARKER in part_text:
            return part_text
    for message in reversed(req.contexts):
        # Contexts reach this hook either as plain dicts (persisted history) or
        # as Message objects (runner-resumed history); both must be scanned,
        # otherwise the dedupe misses the block already stored in history and
        # appends a second copy on every tool-loop step.
        content = (
            message.get("content")
            if isinstance(message, dict)
            else getattr(message, "content", None)
        )
        for candidate in _iter_text_blocks(content):
            if _MODE_MARKER in candidate:
                return candidate
    return None


def _already_injected(req: ProviderRequest, text: str) -> bool:
    """Return whether the newest injected guidance already equals ``text``.

    Args:
        req: Request about to be handed to the agent runner.
        text: Guidance generated for the current mode and whitelist.

    Returns:
        True when the most recent guidance block is this text.
    """
    last = _last_guidance_text(req)
    if last is None:
        return False
    return last == text or text in last


async def _workspace_writable_roots(
    cfg: dict, umo: str, selected: RunWorkspace | WorkspaceUnavailable | None = None
) -> tuple[str, ...]:
    """Resolve the effective writable roots for workspace mode.

    Mirrors :func:`astrbot.core.tools.fs_access.write_roots` but starts from a
    plain umo instead of a tool context. Custom roots come from the same
    in-memory cache the dashboard updates via
    ``POST /chat/file-access-mode/roots``, so a whitelist edit applies on the
    next request.

    Args:
        cfg: Effective config for the conversation.
        umo: Unified message origin.
        selected: Current directory selection when running inside an agent.

    Returns:
        Absolute roots, deduplicated case-insensitively, in display order.
    """
    if isinstance(selected, WorkspaceUnavailable):
        return ()
    try:
        workspace = (
            selected.cwd
            if isinstance(selected, RunWorkspace)
            else await resolve_workspace_root_for_umo(umo)
        )
    except Exception:
        logger.warning(
            "[fs_access] failed to resolve workspace root for %s", umo, exc_info=True
        )
        return ()

    extra = (
        *((selected.project_root,) if isinstance(selected, RunWorkspace) else ()),
        *fs_access.configured_extra_roots(cfg),
        *fs_access.get_dynamic_roots(umo),
        *(await fs_access.get_custom_roots(umo)),
    )
    return tuple(
        str(root) for root in fs_access.compose_workspace_roots(workspace, extra=extra)
    )


async def inject_file_access_guidance(
    context, event: AstrMessageEvent, req: ProviderRequest
) -> None:
    """Apply readonly tool denials and mode guidance to one LLM request.

    Args:
        context: Star context used to read the effective config.
        event: Message event carrying the unified message origin.
        req: Request about to be handed to the agent runner.
    """
    selected = getattr(event, "run_workspace", None)
    umo = (
        selected.permission_umo
        if isinstance(selected, RunWorkspace) and selected.permission_umo
        else event.unified_msg_origin
    )
    try:
        cfg = context.get_config(umo=umo)
    except Exception:
        # Failing to read config must not break the request. The tool layer and
        # the OS sandbox still enforce the mode; only the prompt hint is lost.
        logger.warning("[fs_access] failed to read config for %s", umo, exc_info=True)
        return

    await fs_access.load_mode_for_umo(umo)
    mode = fs_access.get_mode_for_umo(umo, default=fs_access.resolve_default(cfg))

    from astrbot.core.tools.file_approval import eligible
    from astrbot.core.tools.file_tool_mode import (
        file_tool_names,
        resolve_file_tool_mode,
    )

    candidates = set()
    if mode is not fs_access.FileAccessMode.FULL and eligible(event, cfg):
        group = resolve_file_tool_mode(cfg.get("provider_settings"))
        candidates = {*file_tool_names(group), "astrbot_file_remove"} - set(
            req.denied_tools or ()
        )
    if mode is fs_access.FileAccessMode.READONLY:
        blocked = set(fs_access.readonly_blocked_tools(cfg)) - candidates
        if blocked:
            req.denied_tools = set(req.denied_tools or ()) | blocked

    roots: tuple[str, ...] = ()
    if mode is fs_access.FileAccessMode.WORKSPACE:
        roots = await _workspace_writable_roots(cfg, umo, selected)

    guidance = fs_access.mode_guidance(mode, writable_roots=roots)
    if candidates:
        if mode is fs_access.FileAccessMode.READONLY:
            guidance = "[File access mode: read-only]\nWrites are blocked by default."
        else:
            guidance = guidance.removesuffix("Writes outside these paths are rejected.")
        guidance += (
            "\nFor a required write outside this scope, available built-in file tools "
            f"({', '.join(sorted(candidates))}) can request one-time approval. "
            "Include a reason. Only Dashboard approval grants access. Do not bypass a denial."
        )
    if mode is not fs_access.FileAccessMode.FULL and eligible(event, cfg):
        guidance += (
            "\nFor local Python or Shell, request additional write/delete access before "
            "execution with writable_roots (existing directories) and justification. "
            "Review prior side effects before retrying. Do not bypass a refusal."
        )
    if not _already_injected(req, guidance):
        req.extra_user_content_parts.append(TextPart(text=guidance))
        session_id = chatui_session_id_from_umo(
            getattr(req, "session_id", None)
            or getattr(event, "unified_msg_origin", None)
        )
        if session_id:
            # Developer-mode attribution only; the recorder ignores empty text
            # and disabled mode, and never raises into the request path.
            record_provenance(str(session_id), "file_access", guidance)
