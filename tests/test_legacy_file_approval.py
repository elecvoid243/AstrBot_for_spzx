"""Traditional file tools reviewed through a real ChatUI session."""

import sys

import pytest

from astrbot.core.provider.entities import LLMResponse
from astrbot.core.tools.computer_tools.edit_history import get_history_manager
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
    ("operation", "action"),
    [
        ("create", "outside"),
        ("overwrite", "outside"),
        ("overwrite", "deny"),
        ("edit", "once"),
        ("edit", "changed"),
        ("edit", "replaced"),
        ("rollback", "once"),
        ("rollback", "deny"),
    ],
)
async def test_legacy_review(messaging, operation, action):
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
    history = get_history_manager()
    original = b"old\r\n"
    if operation != "create":
        target.write_bytes(original)
    args = {"path": str(target), "reason": "update"}
    if operation == "rollback":
        args["backup_id"] = history.save_backup(str(target), b"new\r\n").id
    elif operation == "edit":
        args.update(old="old", new="new")
    else:
        args["content"] = "new\r\n"
    name = "edit" if operation in ("edit", "rollback") else "write"
    previous = history.list_backups(str(target))

    async def respond(kwargs):
        if len(provider.calls) == 1:
            return tool_call(f"astrbot_file_{name}_tool", args)
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "Update the file.")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        assert registry.pending, str(provider.calls)[-1300:]
        item = next(iter(registry.pending.values()))
        assert item.card["operation"] == operation
        assert item.card["details"]["path"] == str(target)
        assert history.list_backups(str(target)) == previous
        if operation != "create":
            diff = item.card["details"]["diff"]
            assert "old" in diff and "new" in diff
            assert target.read_bytes() == original
        else:
            assert not target.exists()
        if action == "changed":
            target.write_bytes(b"changed")
        if action == "replaced":
            other = target.with_suffix(".tmp")
            other.write_bytes(original)
            other.replace(target)
        reply = await m.client.post(
            "/api/chat/file-approval/" + item.card["request_id"],
            headers=m.headers,
            json={"decision": "deny" if action == "deny" else "once"},
        )
        assert reply.status_code == (409 if action in ("changed", "replaced") else 200)
        frames = await read_run_timeline(live, sid, run)
        cards = [frame["data"] for frame in frames if frame["type"] == "file_approval"]
        if action in ("once", "outside"):
            assert cards[-1]["execution"] == "succeeded", str(provider.calls)[-1300:]
            assert target.read_bytes() == b"new\r\n"
            if operation != "create":
                backup = history.list_backups(str(target))[0]
                assert history.read_backup(str(target), backup.id)[1] == original
        else:
            assert target.read_bytes() == (
                b"changed" if action == "changed" else original
            )
            assert history.list_backups(str(target)) == previous
    finally:
        await live.aclose()
