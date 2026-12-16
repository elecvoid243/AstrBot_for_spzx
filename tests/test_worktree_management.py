"""Native worktree management through authenticated Dashboard routes."""

import asyncio
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from astrbot.core.utils.active_event_registry import active_event_registry
from astrbot.core.workspace import resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat
from tests.test_native_worktrees import ACTIVATE, TREES, WORKSPACE
from tests.test_native_worktrees import trees as trees

MANAGE = f"{TREES}/manage"


@pytest.mark.asyncio
async def test_manage_worktrees_from_active_module(ordinary_chat, trees, tmp_path):
    main, feature, empty, other = trees
    client, _, _, db, admin, users = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
    result = await client.post(
        WORKSPACE, headers=headers, json={"umo": umo, "directory": str(main / "app")}
    )
    assert result.json()["status"] == "ok"
    await asyncio.to_thread(
        subprocess.run,
        [
            "git",
            "-C",
            str(feature),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-am",
            "feature",
        ],
        check=True,
        capture_output=True,
    )
    result = await client.post(
        ACTIVATE, headers=headers, json={"umo": umo, "path": str(feature)}
    )
    assert result.json()["status"] == "ok"

    async def manage(action, **params):
        response = await client.post(
            MANAGE, headers=headers, json={"umo": umo, "action": action, **params}
        )
        assert response.status_code == 200, response.text
        return response.json()

    branch = "team/test"
    expected = tmp_path / "main repo.worktrees" / "team-test"
    member = {"Authorization": f"Bearer {users[0]['token']}"}
    denied = await client.post(
        MANAGE, headers=member, json={"umo": umo, "action": "add", "branch": branch}
    )
    assert denied.status_code == 403
    assert not expected.exists()
    created = await manage("add", branch=branch)
    assert created["status"] == "ok", created
    assert created["data"]["active_worktree"] == str(feature)
    assert any(Path(t["path"]) == expected for t in created["data"]["worktrees"])
    assert (expected / "app/name.txt").read_text(encoding="utf-8") == "feature"
    custom = tmp_path / "自定义 user chosen"
    custom.mkdir()
    assert (await manage("add", branch="another", path=str(custom)))["status"] == "ok"
    assert (custom / "app/name.txt").is_file()
    for bad in ["relative", str(main), str(expected)]:
        assert (await manage("add", branch="blocked", path=bad))["status"] == "error"
    assert (await manage("add", branch="-h"))["status"] == "error"
    assert (await manage("add", branch=branch, path=str(tmp_path / "duplicate")))[
        "status"
    ] == "error"

    for protected in (main, feature, other, empty, expected / "app"):
        assert (await manage("remove", path=str(protected), force=True))[
            "status"
        ] == "error"
        assert protected.is_dir()
    running = MagicMock()
    running.unified_msg_origin = umo
    running.run_workspace = await resolve_run_workspace(umo, db)
    active_event_registry.register(running)
    try:
        result = await client.post(
            ACTIVATE, headers=headers, json={"umo": umo, "path": None}
        )
        assert result.json()["status"] == "ok"
        assert (await manage("remove", path=str(feature), force=True))[
            "status"
        ] == "error"
        assert feature.exists()
    finally:
        active_event_registry.unregister(running)
    locked = await manage("lock", path=str(expected), reason="review")
    assert locked["status"] == "ok", locked
    assert (
        next(t for t in locked["data"]["worktrees"] if t["path"] == str(expected))[
            "locked"
        ]
        == "review"
    )
    assert (await manage("remove", path=str(expected), force=True))["status"] == "error"
    assert (await manage("unlock", path=str(expected)))["status"] == "ok"
    dirty = expected / "outside.txt"
    dirty.write_text("keep", encoding="utf-8")
    assert (await manage("remove", path=str(expected)))["status"] == "error"
    assert dirty.read_text(encoding="utf-8") == "keep"
    dirty.unlink()
    removed = await manage("remove", path=str(expected))
    assert removed["status"] == "ok", removed
    assert all(t["path"] != str(expected) for t in removed["data"]["worktrees"])
    assert not expected.exists()
    assert (await manage("add", branch=branch, existing=True))["status"] == "ok"
    assert expected.is_dir()
