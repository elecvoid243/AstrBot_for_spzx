"""Host directory selection through the Dashboard before a session exists."""

import pytest

from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

URL = "/api/v1/chat/host-directories"


@pytest.mark.asyncio
async def test_admin_browses_directories_before_creating_a_session(
    ordinary_chat, tmp_path
):
    client, _, _, _, admin, _ = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    root = tmp_path / "project"
    folder = root / "nested folder"
    folder.mkdir(parents=True)
    (root / "private.txt").write_text("secret")

    response = await client.get(URL, headers=headers, params={"path": str(root)})
    assert response.status_code == 200
    assert response.json()["data"] == {
        "path": str(root.resolve()),
        "entries": [{"name": folder.name, "path": str(folder.resolve())}],
        "truncated": False,
    }


@pytest.mark.asyncio
async def test_host_picker_home_drives_and_invalid_paths(
    ordinary_chat, tmp_path, monkeypatch
):
    client, _, _, _, admin, _ = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    home = await client.get(URL, headers=headers)
    assert home.json()["data"]["path"] == str(tmp_path.resolve())
    roots = await client.get(URL, headers=headers, params={"drives": True})
    assert tmp_path.anchor in roots.json()["data"]["drives"]
    for path in ("relative", str(tmp_path / "missing"), str(tmp_path / "accounts.db")):
        response = await client.get(URL, headers=headers, params={"path": path})
        assert response.json()["message"] == "path_not_found"


@pytest.mark.asyncio
async def test_host_picker_refuses_users_and_chat_api_keys(ordinary_chat, tmp_path):
    client, _, _, _, admin, users = ordinary_chat
    created = await client.post(
        "/api/v1/api-keys",
        headers={"Authorization": f"Bearer {admin['token']}"},
        json={"name": "picker", "scopes": ["chat"]},
    )
    key = created.json()["data"]["api_key"]
    for headers in (
        {"Authorization": f"Bearer {users[0]['token']}"},
        {"X-API-Key": key},
    ):
        for params in ({}, {"drives": True}, {"path": str(tmp_path)}):
            response = await client.get(URL, headers=headers, params=params)
            assert response.status_code == (401 if "X-API-Key" in headers else 403)
            assert str(tmp_path) not in response.text
