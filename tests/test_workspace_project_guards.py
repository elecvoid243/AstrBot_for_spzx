"""Project and platform ownership across worktree operations."""

import pytest

from astrbot.core.workspace import PLATFORM_WORKSPACE_KEY
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat
from tests.test_native_worktrees import WORKSPACE
from tests.test_native_worktrees import trees as trees
from tests.test_worktree_management import MANAGE

PROJECTS = "/api/v1/chat/projects"


@pytest.mark.asyncio
async def test_menu_removal_respects_module_and_platform_owners(ordinary_chat, trees):
    client, _, _, db, admin, users = ordinary_chat
    main, feature, _, _ = trees
    admin_headers = {"Authorization": f"Bearer {admin['token']}"}
    user_headers = {"Authorization": f"Bearer {users[0]['token']}"}
    sid = (await client.get("/api/v1/chat/sessions/new", headers=admin_headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
    await client.post(
        WORKSPACE, headers=admin_headers, json={"umo": umo, "directory": str(main)}
    )
    other = (
        await client.get("/api/v1/chat/sessions/new", headers=user_headers)
    ).json()["data"]["session_id"]
    module = feature / "app"
    project = (
        await client.post(
            PROJECTS,
            headers=user_headers,
            json={
                "title": "module",
                "workspace_type": "custom",
                "workspace_path": str(module),
            },
        )
    ).json()["data"]
    added = await client.post(
        f"{PROJECTS}/{project['project_id']}/sessions/{other}", headers=user_headers
    )
    assert added.json()["status"] == "ok"
    remove = {"umo": umo, "action": "remove", "force": True, "path": str(feature)}
    blocked = await client.post(MANAGE, headers=admin_headers, json=remove)
    assert blocked.json()["message"] == "worktree_in_use"
    assert (module / "name.txt").read_text() == "feature"
    await client.delete(f"{PROJECTS}/{project['project_id']}", headers=user_headers)
    origin = "platform:FriendMessage:owner"
    await db.insert_preference_or_update(
        "umo", origin, PLATFORM_WORKSPACE_KEY, {"val": str(module)}
    )
    blocked = await client.post(MANAGE, headers=admin_headers, json=remove)
    assert blocked.json()["message"] == "worktree_in_use"
    assert module.is_dir()
    await db.remove_preference("umo", origin, PLATFORM_WORKSPACE_KEY)
    removed = await client.post(MANAGE, headers=admin_headers, json=remove)
    assert removed.json()["status"] == "ok"
    assert not feature.exists()


@pytest.mark.asyncio
async def test_linked_project_creation_and_relocation_bind_the_main_root(
    ordinary_chat, trees
):
    client, _, _, db, admin, users = ordinary_chat
    main, feature, _, other = trees
    headers = {"Authorization": f"Bearer {admin['token']}"}
    member = {"Authorization": f"Bearer {users[0]['token']}"}
    linked = {
        "title": "feature",
        "workspace_type": "custom",
        "workspace_path": str(feature),
    }
    created = (await client.post(PROJECTS, headers=headers, json=linked)).json()["data"]
    assert created["resolved_workspace_path"] == str(main)
    reused = (
        await client.post(
            PROJECTS, headers=headers, json={**linked, "workspace_path": str(main)}
        )
    ).json()["data"]
    assert reused["project_id"] == created["project_id"]
    another = (
        await client.post(
            PROJECTS, headers=headers, json={**linked, "workspace_path": str(other)}
        )
    ).json()["data"]
    target = f"{PROJECTS}/{another['project_id']}"
    sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
    await client.post(f"{target}/sessions/{sid}", headers=headers)
    assert (await client.patch(target, headers=headers, json=linked)).json()[
        "status"
    ] == "error"
    assert (await client.get(target, headers=headers)).json()["data"][
        "resolved_workspace_path"
    ] == str(other)
    assert (
        await client.delete(f"{PROJECTS}/{created['project_id']}", headers=headers)
    ).json()["status"] == "ok"
    assert (await client.patch(target, headers=headers, json=linked)).json()[
        "status"
    ] == "ok"
    state = (await client.get(WORKSPACE, headers=headers, params={"umo": umo})).json()[
        "data"
    ]
    assert state["cwd"] == str(main) and state["active_worktree"] is None
    assert (await client.post(PROJECTS, headers=member, json=linked)).json()[
        "status"
    ] == "error"
    module = (
        await client.post(
            PROJECTS,
            headers=member,
            json={**linked, "workspace_path": str(feature / "app")},
        )
    ).json()["data"]
    assert module["resolved_workspace_path"] == str(feature / "app")
    assert (
        await client.patch(
            f"{PROJECTS}/{module['project_id']}", headers=member, json=linked
        )
    ).json()["status"] == "error"


@pytest.mark.asyncio
async def test_deleting_a_project_releases_its_worktree_activations(
    ordinary_chat, trees
):
    client, _, _, _, admin, _ = ordinary_chat
    main, feature, _, _ = trees
    headers = {"Authorization": f"Bearer {admin['token']}"}
    origins = []
    for folder in (feature, main / "app"):
        sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
            "data"
        ]["session_id"]
        umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
        state = (
            await client.post(
                WORKSPACE, headers=headers, json={"umo": umo, "directory": str(folder)}
            )
        ).json()["data"]
        origins.append((umo, state["project"]["project_id"]))
    (first, pid), (second, _) = origins
    remove = {"umo": second, "action": "remove", "force": True, "path": str(feature)}
    assert (await client.post(MANAGE, headers=headers, json=remove)).json()[
        "status"
    ] == "error"
    assert (await client.delete(f"{PROJECTS}/{pid}", headers=headers)).json()[
        "status"
    ] == "ok"
    detached = (
        await client.get(WORKSPACE, headers=headers, params={"umo": first})
    ).json()["data"]
    assert detached["project"] is None and detached["active_worktree"] is None
    assert (await client.post(MANAGE, headers=headers, json=remove)).json()[
        "status"
    ] == "ok"
    assert not feature.exists()
