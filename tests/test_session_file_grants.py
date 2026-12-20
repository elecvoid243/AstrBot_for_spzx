"""Reusable file grants through the owned ChatUI session and the real runner."""

import sys

import pytest

from astrbot.core.db.po import DashboardAccount
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.tools import fs_access
from astrbot.core.tools.computer_tools import fs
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
        "revoke",
        "archive",
        "route",
        "worktree",
        "mode",
        "roots",
        "project",
        "account",
        "config",
        "patch",
        "patch_revoke",
        "create",
    ],
)
async def test_session_file_grants(messaging, action, tmp_path, monkeypatch):
    m = messaging
    m.headers = {"Authorization": f"Bearer {m.admin['token']}"}
    owner = m.admin["resource_owner"]
    sid = (await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{owner}!{sid}"
    m.context.astrbot_config_mgr = m.core.astrbot_config_mgr
    cfg = m.core.astrbot_config
    cfg["admins_id"] = [owner]
    cfg["provider_settings"].update(
        computer_use_runtime="local",
        file_tool_mode="patch" if action.startswith("patch") else "legacy",
        file_access_default_mode="workspace",
    )
    root = (await resolve_run_workspace(umo, m.db)).cwd
    monkeypatch.setattr(fs, "get_astrbot_system_tmp_path", lambda: str(root))
    monkeypatch.setattr(fs, "get_astrbot_temp_path", lambda: str(root))
    target = tmp_path / "report.txt"
    other = tmp_path / "other.txt"
    internal = root / "internal.txt"
    for path in (target, other, internal):
        if action != "create":
            path.write_bytes(b"old\n")

    async def respond(kwargs):
        if len(provider.calls) % 2:
            return tool_call(name, args)
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    url = "/api/chat/file-grants"
    delete_url = ""
    params = {"umo": umo}
    try:
        for turn, (old, new) in enumerate(
            [("old", "one"), ("one", "two"), ("two", "three")]
        ):
            name = "astrbot_file_edit_tool"
            args = {"path": str(target), "old": old, "new": new}
            if action.startswith("patch"):
                name = "astrbot_apply_patch"
                args = {
                    "patch": (
                        f"*** Update File: {target}\n-{old}\n+{new}\n"
                        f"*** Update File: internal.txt\n-{old}\n+{new}\n"
                    )
                }
                if turn == 2:
                    args["patch"] += f"*** Update File: {other}\n-old\n+three\n"
            elif action == "create":
                name = "astrbot_file_write_tool"
                args = {"path": str(target), "content": new + "\n"}
            run = await start_chat(m, sid, "Update report.")
            await wait_until(
                lambda: registry.pending or len(provider.calls) >= 2 * turn + 2
            )
            if turn == 1 and action != "create":
                assert not registry.pending
            else:
                assert registry.pending, str(provider.calls)[-1200:]
                item = next(iter(registry.pending.values()))
                endpoint = "/api/chat/file-approval/" + item.card["request_id"]
                if action == "create" and turn:
                    assert not item.card["reusable"]
                    assert item.card["operation"] == "overwrite"
                    assert (
                        await m.client.post(
                            endpoint, headers=m.headers, json={"decision": "session"}
                        )
                    ).status_code == 403
                else:
                    assert item.card["reusable"]
                revoked = action == "patch_revoke" and turn == 2
                if revoked:
                    assert (
                        await m.client.delete(
                            delete_url, params=params, headers=m.headers
                        )
                    ).status_code == 200
                reply = await m.client.post(
                    endpoint,
                    headers=m.headers,
                    json={"decision": "session" if turn == 0 or revoked else "deny"},
                )
                assert reply.status_code == (409 if revoked else 200), reply.text
            frames = await read_run_timeline(live, sid, run)
            cards = [
                frame["data"] for frame in frames if frame["type"] == "file_approval"
            ]
            if turn == 1 and action != "create":
                assert cards[-1]["decision"] == "reused"
            expected = b"one\n" if turn == 0 or action == "create" else b"two\n"
            assert target.read_bytes() == expected, str(provider.calls)[-1200:]
            if action.startswith("patch"):
                assert internal.read_bytes() == expected
                assert other.read_bytes() == b"old\n"
            if turn == 0:
                grants = (
                    await m.client.get(url, params=params, headers=m.headers)
                ).json()["data"]
                assert len(grants) == 1
                assert grants[0]["path"] == str(target)
                delete_url = url + "/" + grants[0]["grant_id"]
                unauthorized = {"Authorization": f"Bearer {m.user['token']}"}
                assert (
                    await m.client.delete(
                        delete_url, params=params, headers=unauthorized
                    )
                ).status_code == 403
            if turn == 1:
                if action == "create":
                    break
                if action == "revoke":
                    assert (
                        await m.client.delete(
                            delete_url, params=params, headers=m.headers
                        )
                    ).status_code == 200
                elif action == "archive":
                    await m.db.update_platform_session(sid, archived=1)
                    await m.db.update_platform_session(sid, archived=0)
                elif action == "worktree":
                    await m.db.insert_preference_or_update(
                        "chat_workspace", sid, "active_worktree", {"path": "changed"}
                    )
                    await m.db.remove_preference(
                        "chat_workspace", sid, "active_worktree"
                    )
                elif action == "mode":
                    fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.READONLY)
                    fs_access.clear_mode_for_umo(umo)
                elif action == "roots":
                    await fs_access.set_custom_roots(umo, [target.parent])
                    await fs_access.set_custom_roots(umo, [])
                elif action == "project":
                    project = await m.db.create_chatui_project(owner, "temporary")
                    await m.db.add_session_to_project(sid, project.project_id)
                    await m.db.remove_session_from_project(sid)
                elif action == "account":
                    for role in ("user", "admin"):
                        async with m.db.get_db() as db, db.begin():
                            user = await db.get(DashboardAccount, m.admin["account_id"])
                            user.role = role
                elif action == "config":
                    registry.invalidate(config=cfg, reason="policy changed")
                elif action == "route":
                    await m.core.umop_config_router.update_route(umo, "replacement")
                    await m.core.umop_config_router.delete_route(umo)
                if not action.startswith("patch"):
                    assert (
                        await m.client.get(url, params=params, headers=m.headers)
                    ).json()["data"] == []
    finally:
        registry.invalidate(session_id=sid, reason="test complete")
        await live.aclose()
