"""Core btw one-shot model requests through the production Dashboard."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.conversation_mgr import ConversationManager
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

BTW = "/api/v1/chat/btw"


class RecordingProvider:
    """Controllable chat provider double recording every text_chat call."""

    def __init__(self, reply: str = "  BTW reply  ") -> None:
        self.reply = reply
        self.error: Exception | None = None
        self.calls: list[dict] = []

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(completion_text=self.reply)


def auth(account: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {account['token']}"}


async def prepare_chat(client, server, core, db, account: dict) -> dict:
    """Create an owned session with real persisted conversation context."""
    response = await client.get("/api/v1/chat/sessions/new", headers=auth(account))
    assert response.status_code == 200, response.text
    session_id = response.json()["data"]["session_id"]
    owner = account["resource_owner"]
    umo = f"webchat:FriendMessage:webchat!{owner}!{session_id}"

    conv_mgr = core.conversation_manager
    assert isinstance(conv_mgr, ConversationManager)
    services = server.asgi_app.state.services
    services.chat.conv_mgr = conv_mgr
    services.conversations.conv_mgr = conv_mgr
    history = [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
    ]
    conversation_id = await conv_mgr.new_conversation(
        umo,
        platform_id="webchat",
        content=history,
        persona_id="persona/foo",
    )

    providers = {
        "gpt-mini": RecordingProvider("  BTW reply  "),
        "btw-alt": RecordingProvider("Alt BTW reply"),
        "tts-only": RecordingProvider("TTS reply"),
    }
    configs = core.provider_manager.providers_config
    if not any(cfg.get("id") == "btw-alt" for cfg in configs):
        configs.append(
            {
                "id": "btw-alt",
                "enable": True,
                "provider_source_id": "openai-source",
                "model": "alt-model",
            }
        )
    if not any(cfg.get("id") == "tts-only" for cfg in configs):
        configs.append(
            {
                "id": "tts-only",
                "enable": True,
                "provider_type": "text_to_speech",
                "model": "tts-model",
            }
        )
    core.provider_manager.inst_map.update(providers)
    core.provider_manager.get_provider_by_id = AsyncMock(
        side_effect=lambda provider_id: providers.get(provider_id)
    )
    core.provider_manager.get_using_provider_async = AsyncMock(
        return_value=providers["gpt-mini"]
    )
    core.persona_mgr.resolve_selected_persona = AsyncMock(
        return_value=("persona/foo", {"prompt": "BTW persona"}, None, False)
    )
    return {
        "session_id": session_id,
        "umo": umo,
        "cid": conversation_id,
        "history": history,
        "conv_mgr": conv_mgr,
        "providers": providers,
    }


@pytest.mark.asyncio
async def test_btw_uses_history_and_persona_without_tools_or_writeback(ordinary_chat):
    client, server, core, db, _admin, users = ordinary_chat
    ctx = await prepare_chat(client, server, core, db, users[0])

    response = await client.post(
        BTW,
        headers=auth(users[0]),
        json={"umo": ctx["umo"], "prompt": "one-off question"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    data = body["data"]
    assert data["success"] is True
    assert data["reason"] is None
    assert data["reply"] == "BTW reply"
    assert data["has_context"] is True
    provider = ctx["providers"]["gpt-mini"]
    assert len(provider.calls) == 1
    call = provider.calls[0]
    assert call["prompt"] == "one-off question"
    assert call["contexts"] == ctx["history"]
    assert call["system_prompt"] == "BTW persona"
    assert call["func_tool"] is None
    assert call["model"] is None
    conversation = await ctx["conv_mgr"].get_conversation(ctx["umo"], ctx["cid"])
    assert json.loads(conversation.history) == ctx["history"]


@pytest.mark.asyncio
async def test_btw_validates_explicit_provider_against_session_selection(ordinary_chat):
    client, server, core, db, _admin, users = ordinary_chat
    ctx = await prepare_chat(client, server, core, db, users[0])
    headers = auth(users[0])

    allowed = await client.post(
        BTW,
        headers=headers,
        json={
            "umo": ctx["umo"],
            "prompt": "generate message",
            "provider_id": "btw-alt",
        },
    )
    assert allowed.status_code == 200, allowed.text
    allowed_data = allowed.json()["data"]
    assert allowed_data["success"] is True
    assert allowed_data["reply"] == "Alt BTW reply"
    assert len(ctx["providers"]["btw-alt"].calls) == 1
    assert ctx["providers"]["gpt-mini"].calls == []

    rejected = await client.post(
        BTW,
        headers=headers,
        json={
            "umo": ctx["umo"],
            "prompt": "generate message",
            "provider_id": "tts-only",
        },
    )
    assert rejected.status_code == 200, rejected.text
    rejected_data = rejected.json()["data"]
    assert rejected_data["success"] is False
    assert rejected_data["reason"] == "provider_type_invalid"
    assert ctx["providers"]["tts-only"].calls == []

    missing = await client.post(
        BTW,
        headers=headers,
        json={
            "umo": ctx["umo"],
            "prompt": "generate message",
            "provider_id": "ghost",
        },
    )
    missing_data = missing.json()["data"]
    assert missing_data["success"] is False
    assert missing_data["reason"] == "provider_not_found"


@pytest.mark.asyncio
async def test_btw_rejects_foreign_sessions_and_invalid_origins(ordinary_chat):
    client, server, core, db, admin, users = ordinary_chat
    ctx = await prepare_chat(client, server, core, db, users[0])
    other = await prepare_chat(client, server, core, db, users[1])

    foreign = await client.post(
        BTW,
        headers=auth(users[0]),
        json={"umo": other["umo"], "prompt": "steal context"},
    )
    assert foreign.status_code == 403, foreign.text

    admin_foreign = await client.post(
        BTW,
        headers=auth(admin),
        json={"umo": ctx["umo"], "prompt": "admin foreign"},
    )
    assert admin_foreign.status_code == 403, admin_foreign.text

    owner = users[0]["resource_owner"]
    forged = await client.post(
        BTW,
        headers=auth(users[0]),
        json={
            "umo": f"webchat:FriendMessage:webchat!{owner}!missing-session",
            "prompt": "forged",
        },
    )
    assert forged.status_code == 403, forged.text

    missing_umo = await client.post(
        BTW,
        headers=auth(users[0]),
        json={"prompt": "no origin"},
    )
    assert missing_umo.status_code == 403, missing_umo.text
    assert all(
        provider.calls == []
        for provider in (
            *ctx["providers"].values(),
            *other["providers"].values(),
        )
    )


@pytest.mark.asyncio
async def test_btw_returns_existing_failure_reasons(ordinary_chat):
    client, server, core, db, _admin, users = ordinary_chat
    ctx = await prepare_chat(client, server, core, db, users[0])
    headers = auth(users[0])
    provider = ctx["providers"]["gpt-mini"]

    invalid = await client.post(
        BTW,
        headers=headers,
        json={"umo": ctx["umo"], "prompt": "   "},
    )
    assert invalid.json()["data"]["success"] is False
    assert invalid.json()["data"]["reason"] == "invalid_body"

    provider.error = RuntimeError("provider failed")
    failed = await client.post(
        BTW,
        headers=headers,
        json={"umo": ctx["umo"], "prompt": "question"},
    )
    assert failed.json()["data"]["success"] is False
    assert failed.json()["data"]["reason"] == "llm_error"

    provider.error = None
    provider.reply = "   "
    empty = await client.post(
        BTW,
        headers=headers,
        json={"umo": ctx["umo"], "prompt": "question"},
    )
    assert empty.json()["data"]["success"] is False
    assert empty.json()["data"]["reason"] == "empty_response"

    core.provider_manager.get_using_provider_async = AsyncMock(return_value=None)
    no_provider = await client.post(
        BTW,
        headers=headers,
        json={"umo": ctx["umo"], "prompt": "question"},
    )
    assert no_provider.json()["data"]["success"] is False
    assert no_provider.json()["data"]["reason"] == "no_provider"
