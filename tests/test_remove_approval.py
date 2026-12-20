"""Traditional file tools reviewed through a real ChatUI session."""

import sys
from unittest.mock import Mock

import pytest

from astrbot.core.provider.entities import LLMResponse
from astrbot.core.tools.computer_tools import fs
from astrbot.core.tools.computer_tools.recycle_restore import restore_from_recycle_bin
from astrbot.core.tools.file_approval import registry
from astrbot.core.workspace import resolve_run_workspace
from tests.test_chat_session_messages import (
    ControlledProvider,
    read_run_timeline,
    start_chat,
    tool_call,
    wait_until,
)
from tests.test_chat_session_messages import (
    account_dashboard as account_dashboard,
)
from tests.test_chat_session_messages import (
    fake_core_lifecycle as fake_core_lifecycle,
)
from tests.test_chat_session_messages import (
    messaging as messaging,
)
from tests.test_chat_session_messages import (
    ordinary_chat as ordinary_chat,
)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only approvals")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        "once",
        "outside",
        "deny",
        "changed",
        "directory",
        "batch",
        "unconfirmed",
        "protected",
        "nested",
    ],
)
async def test_remove_review(messaging, action, monkeypatch):
    record = Mock(wraps=fs._record_changed_file)
    monkeypatch.setattr(fs, "_record_changed_file", record)
    m = messaging
    m.headers = {"Authorization": f"Bearer {m.admin['token']}"}
    owner = m.admin["resource_owner"]
    sid = (await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{owner}!{sid}"
    cfg = m.core.astrbot_config
    cfg["admins_id"] = [owner]
    cfg["provider_settings"].update(
        computer_use_runtime="local",
        file_tool_mode="legacy",
        file_access_default_mode="workspace" if action == "outside" else "readonly",
    )

    cwd = (await resolve_run_workspace(umo, m.db)).cwd
    target = (cwd.parent if action == "outside" else cwd) / f"{sid}.txt"
    directory = action in ("directory", "batch", "unconfirmed", "nested")
    args = {"path": str(target), "reason": "clean up"}
    if directory:
        target.mkdir()
        (target / "a").write_bytes(b"a")
        (target / "b").write_bytes(b"b")
        args.update(
            confirm=action != "unconfirmed", max_items=1 if action == "batch" else 2
        )
    else:
        target.write_bytes(b"old")
    if action == "protected":
        cfg["provider_settings"]["file_remove_blacklist"] = [str(target)]

    async def respond(kwargs):
        if len(provider.calls) == 1:
            return tool_call("astrbot_file_remove", args)
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "Remove the file.")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        assert target.exists()
        if action in ("batch", "unconfirmed", "protected"):
            assert not registry.pending
            await read_run_timeline(live, sid, run)
            assert target.exists()
            return
        assert registry.pending, str(provider.calls)[-1300:]
        item = next(iter(registry.pending.values()))
        assert item.card["operation"] == "delete"
        assert item.card["details"]["changes"][0]["path"] == str(target)
        if action == "changed":
            target.write_bytes(b"new")
        if action == "nested":
            (target / "a").write_bytes(b"new")
        reply = await m.client.post(
            "/api/chat/file-approval/" + item.card["request_id"],
            headers=m.headers,
            json={"decision": "deny" if action == "deny" else "once"},
        )
        assert reply.status_code == (409 if action in ("changed", "nested") else 200)
        frames = await read_run_timeline(live, sid, run)
        cards = [frame["data"] for frame in frames if frame["type"] == "file_approval"]
        if action in ("once", "outside", "directory"):
            assert cards[-1]["execution"] == "succeeded", str(provider.calls)[-1300:]
            assert not target.exists()
            record.assert_called_once()
            evidence = record.call_args.kwargs
            assert evidence["recycle_entry"] and evidence["removed_sha256"]
            restored = restore_from_recycle_bin(
                str(target),
                expected_entry=evidence["recycle_entry"],
                expected_sha256=evidence["removed_sha256"],
            )
            assert restored["ok"], restored
            assert (
                (target / "a").read_bytes() == b"a"
                if directory
                else target.read_bytes() == b"old"
            )
        else:
            assert target.exists()
    finally:
        await live.aclose()
