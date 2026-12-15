"""Chat workspace changes without installed plugin state."""

import pytest

from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.workspace import resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

URL = "/api/v1/chat/workspace"


@pytest.mark.asyncio
async def test_load_switch_restart_and_exit_native_workspace(ordinary_chat, tmp_path):
    client, _, _, db, admin, users = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    origins = []
    for _ in range(2):
        sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
            "data"
        ]["session_id"]
        origins.append(f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}")
    first, second = origins
    original = (await resolve_run_workspace(first, db)).cwd
    root = tmp_path / "repo"
    module = root / "module"
    module.mkdir(parents=True)
    loaded = []
    for umo in [first, first, second]:
        response = await client.post(
            URL, headers=headers, json={"umo": umo, "directory": str(root)}
        )
        assert response.json().get("status") == "ok", response.text
        data = response.json()["data"]
        assert data["directory"] == str(root)
        loaded.append(data["project"]["project_id"])
    assert len(set(loaded)) == 1
    assert list(root.iterdir()) == [module]
    omitted = await client.post(URL, headers=headers, json={"umo": first})
    assert omitted.json().get("status") != "ok"
    assert (await resolve_run_workspace(first, db)).cwd == root
    for path in ["", str(root / "missing"), "../repo"]:
        denied = await client.post(
            URL, headers=headers, json={"umo": first, "directory": path}
        )
        assert denied.json()["status"] == "error"
        assert (await resolve_run_workspace(first, db)).cwd == root
    result = await client.post(
        URL, headers=headers, json={"umo": first, "directory": str(module)}
    )
    assert result.json()["data"]["project"]["project_id"] != loaded[0]
    restarted = SQLiteDatabase(db.db_path)
    try:
        assert (await resolve_run_workspace(first, restarted)).cwd == module
        assert (await resolve_run_workspace(second, restarted)).cwd == root
    finally:
        await restarted.engine.dispose()
    state = (await client.get(URL, headers=headers, params={"umo": first})).json()[
        "data"
    ]
    assert state["loaded"] and state["directory"] == str(module)
    foreign = {"Authorization": f"Bearer {users[0]['token']}"}
    for request in (
        client.get(URL, headers=foreign, params={"umo": first}),
        client.post(URL, headers=foreign, json={"umo": first, "directory": None}),
    ):
        assert (await request).json().get("status") != "ok"
    assert (await resolve_run_workspace(first, db)).cwd == module
    response = await client.post(
        URL, headers=headers, json={"umo": first, "directory": None}
    )
    assert not response.json()["data"]["loaded"]
    assert (await resolve_run_workspace(first, db)).cwd == original
    assert (await resolve_run_workspace(second, db)).cwd == root


@pytest.mark.asyncio
async def test_manual_load_requires_dashboard_admin_and_owned_session(
    ordinary_chat, tmp_path
):
    client, _, _, _, admin, users = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    ordinary = {"Authorization": f"Bearer {users[0]['token']}"}
    sid = (await client.get("/api/v1/chat/sessions/new", headers=ordinary)).json()[
        "data"
    ]["session_id"]
    origin = f"webchat:FriendMessage:webchat!{users[0]['resource_owner']}!{sid}"
    own = await client.get(URL, headers=ordinary, params={"umo": origin})
    assert own.json()["data"]["project"] is None
    key = (
        await client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={"name": "load", "scopes": ["chat"]},
        )
    ).json()["data"]["api_key"]
    for identity in [headers, ordinary, {"X-API-Key": key}]:
        forbidden = await client.post(
            URL, headers=identity, json={"umo": origin, "directory": str(tmp_path)}
        )
        assert forbidden.json().get("status") != "ok"
    assert not (await client.get(URL, headers=ordinary, params={"umo": origin})).json()[
        "data"
    ]["loaded"]
