"""Branch chat history and workspace selection from different points in time."""

import re
from pathlib import Path

import pytest

from astrbot.core.git_workspace import run_git
from astrbot.core.workspace import resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat
from tests.test_multi_user_chat_config import configured_chat as configured_chat
from tests.test_multi_user_projects import send_reply
from tests.test_native_worktrees import ACTIVATE, WORKSPACE
from tests.test_native_worktrees import trees as trees


@pytest.mark.asyncio
async def test_branch_takes_current_checkout_at_creation(configured_chat, trees):
    client, server, core, db, admin, users = configured_chat
    server.asgi_app.state.services.chat.conv_mgr = core.conversation_manager
    main, feature, _, _ = trees
    headers = {"Authorization": f"Bearer {admin['token']}"}
    sessions = "/api/v1/chat/sessions"
    sid = (await client.get(f"{sessions}/new", headers=headers)).json()["data"][
        "session_id"
    ]
    umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
    await send_reply(client, core, admin, sid)
    rows = await db.get_platform_message_history("webchat", sid)
    bot = next(row for row in rows if row.content["type"] == "bot")
    url = f"{sessions}/{sid}/messages/{bot.id}/branch"
    options = f"{sessions}/{sid}/branch-options"
    assert (await client.get(options, headers=headers)).json()["data"]["git"] is False
    selected = (
        await client.post(
            WORKSPACE,
            headers=headers,
            json={"umo": umo, "directory": str(main / "app")},
        )
    ).json()["data"]
    project_id = selected["project"]["project_id"]
    await client.post(
        ACTIVATE, headers=headers, json={"umo": umo, "path": str(feature)}
    )
    # The source HEAD advances after the message selected for branching.
    assert (
        run_git(
            feature,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "advance",
        ).returncode
        == 0
    )
    expected = run_git(feature, "rev-parse", "HEAD").stdout.strip()
    preview = (await client.get(options, headers=headers)).json()["data"]
    assert preview["git"] is True
    assert re.fullmatch(r"astrbot/feature-[0-9a-f]+", preview["branch"])
    assert Path(preview["path"]).parent == main.with_name(main.name + ".worktrees")
    user = {"Authorization": f"Bearer {users[0]['token']}"}
    assert (await client.get(options, headers=user)).status_code == 403
    assert (await client.post(url, headers=user, json={"mode": "new"})).status_code in {
        400,
        403,
    }
    before = (
        await client.get(
            f"/api/v1/chat/projects/{project_id}/sessions", headers=headers
        )
    ).json()["data"]
    rejected = await client.post(
        url,
        headers=headers,
        json={"mode": "new", "branch": "feature", "path": str(main)},
    )
    assert rejected.json()["status"] == "error"
    assert (
        await client.get(
            f"/api/v1/chat/projects/{project_id}/sessions", headers=headers
        )
    ).json()["data"] == before
    blocked = await client.post(
        url,
        headers=headers,
        json={"mode": "new", "branch": "nested", "path": str(feature / "nested")},
    )
    assert blocked.json()["status"] == "error"
    assert not (feature / "nested").exists()
    inherited = (await client.post(url, headers=headers)).json()["data"]["session_id"]
    new = await client.post(
        url,
        headers=headers,
        json={"mode": "new", "branch": preview["branch"], "automatic": True},
    )
    assert new.json()["status"] == "ok", new.text
    bid = new.json()["data"]["session_id"]
    again = await client.post(
        url,
        headers=headers,
        json={
            "mode": "new",
            "branch": preview["branch"],
            "automatic": True,
            "include_uncommitted": False,
        },
    )
    assert again.json()["status"] == "ok", again.text
    assert again.json()["data"]["worktree_path"] != preview["path"]
    clean = Path(again.json()["data"]["worktree_path"])
    assert (clean / "app/name.txt").read_text(encoding="utf-8") == "main"
    assert (Path(preview["path"]) / "app/name.txt").read_text(
        encoding="utf-8"
    ) == "feature"
    assert (feature / "app/name.txt").read_text(encoding="utf-8") == "feature"
    assert (await resolve_run_workspace(umo, db)).cwd == feature / "app"
    reset = await client.post(
        ACTIVATE, headers=headers, json={"umo": umo, "path": None}
    )
    assert reset.json()["data"]["cwd"] == str(main / "app"), reset.text
    assert (
        await resolve_run_workspace(umo.replace(sid, inherited), db)
    ).cwd == feature / "app"
    branch = await resolve_run_workspace(umo.replace(sid, bid), db)
    assert (
        branch.project_id == project_id and branch.cwd == Path(preview["path"]) / "app"
    )
    assert run_git(branch.cwd, "rev-parse", "HEAD").stdout.strip() == expected
    assert (
        run_git(branch.cwd, "branch", "--show-current").stdout.strip()
        == preview["branch"]
    )
    assert (await client.get(f"{sessions}/{bid}", headers=headers)).json()["data"][
        "history"
    ]

    # A rejected activation must never leave a new session on the main files.
    before_failure = (
        await client.get(
            f"/api/v1/chat/projects/{project_id}/sessions", headers=headers
        )
    ).json()["data"]
    async with db.engine.begin() as connection:
        await connection.exec_driver_sql(
            "CREATE TRIGGER reject_checkout BEFORE INSERT ON preferences "
            "WHEN NEW.key = 'created_worktree' BEGIN SELECT RAISE(ABORT, 'storage offline'); END"
        )
    destination = main.parent / "manual destination"
    failure = await client.post(
        url,
        headers=headers,
        json={"mode": "new", "branch": "failed-storage", "path": str(destination)},
    )
    assert failure.json()["status"] == "error"
    if destination.exists():
        assert str(destination) in failure.json()["message"]
    assert (
        await client.get(
            f"/api/v1/chat/projects/{project_id}/sessions", headers=headers
        )
    ).json()["data"] == before_failure
    assert (await resolve_run_workspace(umo, db)).cwd == main / "app"
