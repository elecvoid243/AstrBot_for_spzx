"""Resolve an existing linked checkout through the native load dialog API."""

import os
from pathlib import Path

import pytest

from astrbot.core.workspace import resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat
from tests.test_native_worktrees import ACTIVATE, WORKSPACE
from tests.test_native_worktrees import trees as trees


@pytest.mark.asyncio
async def test_direct_checkout_matches_menu_activation(
    ordinary_chat, trees, monkeypatch
):
    client, _, _, db, admin, users = ordinary_chat
    main, feature, _, _ = trees
    headers = {"Authorization": f"Bearer {admin['token']}"}
    other = {"Authorization": f"Bearer {users[0]['token']}"}
    projects = "/api/v1/chat/projects"
    foreign = (
        await client.post(
            projects,
            headers=other,
            json={
                "title": "private",
                "workspace_type": "custom",
                "workspace_path": str(main),
            },
        )
    ).json()["data"]
    origins = []
    for _ in range(2):
        sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
            "data"
        ]["session_id"]
        origins.append(f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}")
    first, second = origins
    direct = (
        await client.post(
            WORKSPACE, headers=headers, json={"umo": first, "directory": str(feature)}
        )
    ).json()
    assert direct["status"] == "ok", direct
    state = direct["data"]
    assert state["directory"] == str(main)
    assert state["cwd"] == state["active_worktree"] == str(feature)
    pid = state["project"]["project_id"]
    assert pid != foreign["project_id"]
    assert (await resolve_run_workspace(first, db)).cwd == feature
    loaded = (
        await client.post(
            WORKSPACE, headers=headers, json={"umo": second, "directory": str(main)}
        )
    ).json()["data"]
    assert loaded["project"]["project_id"] == pid and loaded["cwd"] == str(main)
    again = (
        await client.post(
            WORKSPACE, headers=headers, json={"umo": first, "directory": str(feature)}
        )
    ).json()["data"]
    assert again["project"]["project_id"] == pid
    assert (await resolve_run_workspace(second, db)).cwd == main
    via_menu = (
        await client.post(
            ACTIVATE, headers=headers, json={"umo": second, "path": str(feature)}
        )
    ).json()["data"]
    assert via_menu["project"] == state["project"]
    assert via_menu["cwd"] == state["cwd"]
    assert len((await client.get(projects, headers=headers)).json()["data"]) == 1

    module = feature / "app"
    child = (
        await client.post(
            WORKSPACE, headers=headers, json={"umo": first, "directory": str(module)}
        )
    ).json()["data"]
    assert child["directory"] == child["cwd"] == str(module)
    assert child["project"]["project_id"] != pid and child["active_worktree"] is None
    access = os.access
    for blocked in (main, feature):
        with monkeypatch.context() as scoped:
            scoped.setattr(
                os,
                "access",
                lambda target, *args, **kwargs: (
                    Path(target) != blocked and access(target, *args, **kwargs)
                ),
            )
            denied = await client.post(
                WORKSPACE,
                headers=headers,
                json={"umo": first, "directory": str(feature)},
            )
            assert denied.json()["status"] == "error"
        assert (await resolve_run_workspace(first, db)).cwd == module
        assert (await resolve_run_workspace(second, db)).cwd == feature
