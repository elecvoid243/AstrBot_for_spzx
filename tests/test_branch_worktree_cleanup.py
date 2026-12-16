"""Explicitly clean only a branch session's own intact and unused worktree."""

from pathlib import Path

import pytest

from astrbot.core.git_workspace import run_git
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat
from tests.test_multi_user_chat_config import configured_chat as configured_chat
from tests.test_multi_user_projects import send_reply
from tests.test_native_worktrees import ACTIVATE, WORKSPACE
from tests.test_native_worktrees import trees as trees


@pytest.mark.asyncio
async def test_worktree_cleanup_checks_identity_users_and_entire_checkout(
    configured_chat, trees
):
    client, server, core, db, admin, users = configured_chat
    server.asgi_app.state.services.chat.conv_mgr = core.conversation_manager
    main, _, _, _ = trees
    headers = {"Authorization": f"Bearer {admin['token']}"}
    sessions = "/api/v1/chat/sessions"
    sid = (await client.get(f"{sessions}/new", headers=headers)).json()["data"][
        "session_id"
    ]
    umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
    await client.post(
        WORKSPACE, headers=headers, json={"umo": umo, "directory": str(main / "app")}
    )
    await send_reply(client, core, admin, sid)
    rows = await db.get_platform_message_history("webchat", sid)
    bot = next(row for row in rows if row.content["type"] == "bot")
    branch = f"{sessions}/{sid}/messages/{bot.id}/branch"
    created = (
        await client.post(
            branch, headers=headers, json={"mode": "new", "branch": "cleanup"}
        )
    ).json()["data"]
    tree = Path(created["worktree_path"])
    session = f"{sessions}/{created['session_id']}"
    cleanup = {"cleanup_worktree": "true"}
    preview = await client.get(f"{session}/worktree-cleanup", headers=headers)
    assert preview.json()["data"]["worktree_path"] == str(tree)
    foreign = {"Authorization": f"Bearer {users[0]['token']}"}
    assert (
        await client.delete(session, headers=foreign, params=cleanup)
    ).status_code in {400, 403}
    await client.post(f"{session}/archive", headers=headers)
    assert tree.is_dir()
    await client.post(f"{session}/unarchive", headers=headers)
    outside = tree / "unrelated.txt"
    outside.write_text("user data")
    rejected = await client.delete(session, headers=headers, params=cleanup)
    assert rejected.json()["status"] == "error" and outside.read_text() == "user data"
    outside.rename(main.parent / "saved")
    assert run_git(main, "worktree", "lock", str(tree)).returncode == 0
    assert (await client.delete(session, headers=headers, params=cleanup)).json()[
        "status"
    ] == "error"
    assert run_git(main, "worktree", "unlock", str(tree)).returncode == 0
    await client.post(ACTIVATE, headers=headers, json={"umo": umo, "path": str(tree)})
    assert (await client.delete(session, headers=headers, params=cleanup)).json()[
        "status"
    ] == "error"
    assert not (
        await client.get(f"{sessions}/{sid}/worktree-cleanup", headers=headers)
    ).json()["data"]["worktree_path"]
    inherited = (await client.post(branch, headers=headers)).json()["data"][
        "session_id"
    ]
    assert not (
        await client.get(f"{sessions}/{inherited}/worktree-cleanup", headers=headers)
    ).json()["data"]["worktree_path"]
    await client.post(ACTIVATE, headers=headers, json={"umo": umo, "path": None})
    assert (await client.delete(session, headers=headers, params=cleanup)).json()[
        "status"
    ] == "error"
    await client.delete(f"{sessions}/{inherited}", headers=headers)
    assert tree.is_dir()
    removed = await client.delete(session, headers=headers, params=cleanup)
    assert removed.json()["status"] == "ok", removed.text
    assert not tree.exists()
    assert (
        run_git(
            main, "show-ref", "--verify", "--quiet", "refs/heads/cleanup"
        ).returncode
        == 0
    )

    replacement = (
        await client.post(
            branch, headers=headers, json={"mode": "new", "branch": "replacement"}
        )
    ).json()["data"]
    tree = Path(replacement["worktree_path"])
    session = f"{sessions}/{replacement['session_id']}"
    project = (
        await client.get(WORKSPACE, headers=headers, params={"umo": umo})
    ).json()["data"]["project"]
    deleted = await client.delete(
        f"/api/v1/chat/projects/{project['project_id']}", headers=headers
    )
    assert deleted.json()["status"] == "ok"
    preview = await client.get(f"{session}/worktree-cleanup", headers=headers)
    assert preview.json()["data"]["worktree_path"] == str(tree)
    pointer = tree / ".git"
    saved = pointer.rename(main.parent / "saved-pointer")
    pointer.write_bytes(saved.read_bytes())
    assert (await client.delete(session, headers=headers, params=cleanup)).json()[
        "status"
    ] == "error"
    assert tree.is_dir()
    assert (await client.delete(session, headers=headers)).json()["status"] == "ok"
    assert tree.is_dir()
