"""Patch approval through the owned ChatUI session and the real runner."""

import sys
from pathlib import Path

import pytest

from astrbot.core.provider.entities import LLMResponse
from astrbot.core.tools.computer_tools import fs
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
    "action",
    [
        "once",
        "deny",
        "race",
        "changed",
        "unconfirmed",
        "protected",
        "instructions",
        "rollback",
    ],
)
async def test_patch_approval(messaging, action, tmp_path, monkeypatch):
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
        file_tool_mode="patch",
        file_access_default_mode="readonly" if action == "rollback" else "workspace",
    )
    root = (await resolve_run_workspace(umo, m.db)).cwd
    # The system temp tree is normally writable. Keep test files isolated
    # while exercising a target outside all writable roots.
    monkeypatch.setattr(fs, "get_astrbot_system_tmp_path", lambda: str(root))
    monkeypatch.setattr(fs, "get_astrbot_temp_path", lambda: str(root))
    source = root / "a.txt"
    source.write_bytes(b"old\n")
    internal = root / "sub" / "b.txt"
    external = tmp_path / "moved.txt"
    overwrite = tmp_path / "overwrite.txt"
    overwrite.write_bytes(b"previous\n")
    if action == "protected":
        cfg["provider_settings"]["file_remove_blacklist"] = [str(source)]
    if action == "instructions":
        internal.parent.mkdir()
        (internal.parent / "AGENTS.md").write_bytes(b"Read this before writing.")
    args = {
        "patch": (
            "*** Add File: sub/b.txt\n+extra\n"
            "*** Update File: a.txt\n-old\n+new\n"
            f"*** Move to: {external}\n"
            f"*** Add File: {overwrite}\n+replacement\n"
        ),
        "confirm": action != "unconfirmed",
        "reason": "reorganize files",
    }
    if action == "rollback":
        backup = get_history_manager().save_backup(
            str(source), b"earlier\n", runtime="local"
        )
        args = {"path": source.name, "backup_id": backup.id}

    async def respond(kwargs):
        if len(provider.calls) == 1:
            return tool_call("astrbot_apply_patch", args)
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "Apply the requested changes.")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        assert source.read_bytes() == b"old\n"
        assert not internal.exists() and not external.exists()
        assert overwrite.read_bytes() == b"previous\n"
        if action in ("unconfirmed", "protected", "instructions"):
            assert not registry.pending
            assert {
                "unconfirmed": "confirm=true",
                "protected": "not allowed",
                "instructions": "Read this before writing.",
            }[action] in str(provider.calls[-1])
        else:
            assert len(registry.pending) == 1, str(provider.calls)[-1800:]
            item = next(iter(registry.pending.values()))
            assert item.card["run_id"] == run
            changes = item.card["details"]["changes"]
            if action == "rollback":
                assert changes[0]["operation"] == "rollback"
                assert '+"earlier' in changes[0]["diff"]
            else:
                assert [
                    (Path(c["path"]), c["operation"], c["requires_approval"])
                    for c in changes
                ] == [
                    (internal, "create", False),
                    (source, "move_source", False),
                    (external, "move_destination", True),
                    (overwrite, "overwrite", True),
                ]
                assert '-"old' in changes[1]["diff"] and '+"new' in changes[2]["diff"]
                assert '-"previous' in changes[3]["diff"]
            if action == "race":
                external.write_bytes(b"concurrent")
            if action == "changed":
                changes.pop()
            reply = await m.client.post(
                "/api/chat/file-approval/" + item.card["request_id"],
                headers=m.headers,
                json={"decision": "deny" if action == "deny" else "once"},
            )
            assert reply.status_code == (
                409 if action in ("race", "changed") else 200
            ), reply.text
        frames = await read_run_timeline(live, sid, run)
        records = [
            row
            for frame in frames
            if frame["type"] == "file_changes"
            for row in frame["data"]["files"]
        ]
        assert not registry.pending
        if action == "once":
            assert not source.exists()
            assert internal.read_bytes() == b"extra\n"
            assert external.read_bytes() == b"new\n"
            assert overwrite.read_bytes() == b"replacement\n"
            assert {Path(row["path"]) for row in records} == {
                source,
                internal,
                external,
                overwrite,
            }
        else:
            assert source.read_bytes() == (
                b"earlier\n" if action == "rollback" else b"old\n"
            )
            assert not internal.exists()
            assert overwrite.read_bytes() == b"previous\n"
            if action == "race":
                assert external.read_bytes() == b"concurrent"
            else:
                assert not external.exists()
            assert [row["kind"] for row in records] == (
                ["rollback"] if action == "rollback" else []
            )
    finally:
        await live.aclose()
