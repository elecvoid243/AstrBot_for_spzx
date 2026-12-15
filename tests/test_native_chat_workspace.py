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


@pytest.mark.asyncio
async def test_pending_directory_belongs_to_the_next_run(ordinary_chat, tmp_path):
    from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
    from astrbot.core.pipeline.process_stage.follow_up import (
        register_active_runner,
        unregister_active_runner,
    )
    from tests.test_tool_loop_agent_runner import MockProvider
    from tests.unit.test_build_main_agent_workspace_injection import (
        CONFIG,
        _make_fake_context,
        _make_fake_event,
    )

    client, _, _, db, admin, _ = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    await client.post(URL, headers=headers, json={"umo": umo, "directory": str(first)})
    context = _make_fake_context()
    context._db = db
    provider = MockProvider()
    provider.provider_config.update({"id": "p1", "modalities": ["text", "tool_use"]})
    config = MainAgentBuildConfig(
        tool_call_timeout=120,
        computer_use_runtime="local",
        kb_agentic_mode=True,
        provider_settings=CONFIG["provider_settings"],
    )
    active = await build_main_agent(
        event=_make_fake_event(umo),
        plugin_context=context,
        provider=provider,
        config=config,
    )
    register_active_runner(umo, active.agent_runner)
    try:
        change = await client.post(
            URL, headers=headers, json={"umo": umo, "directory": str(second)}
        )
        assert change.json()["data"]["running_cwd"] == str(first)
        assert change.json()["data"]["cwd"] == str(second)
        state = (await client.get(URL, headers=headers, params={"umo": umo})).json()[
            "data"
        ]
        assert state["running_cwd"] == str(first)
        assert state["cwd"] == str(second)
    finally:
        unregister_active_runner(umo, active.agent_runner)
    state = (await client.get(URL, headers=headers, params={"umo": umo})).json()["data"]
    assert state["running_cwd"] is None and state["cwd"] == str(second)


@pytest.mark.asyncio
async def test_native_workspace_detects_git_only_for_loaded_projects(
    ordinary_chat, tmp_path, monkeypatch
):
    """Detect a repository separately from Git availability without creating one.

    Args:
        ordinary_chat: Authenticated Dashboard and database.
        tmp_path: Isolated project and Git repository.
        monkeypatch: Temporarily remove Git from the backend PATH.
    """
    import asyncio
    import shutil
    import subprocess

    client, _, _, _, admin, _ = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
    root = tmp_path / "new project"
    module = root / "docs"
    module.mkdir(parents=True)
    git = shutil.which("git")
    with monkeypatch.context() as env:
        env.setenv("PATH", str(tmp_path / "empty"))
        initial = await client.get(URL, headers=headers, params={"umo": umo})
        assert initial.json()["data"]["git_status"] is None
        loaded = await client.post(
            URL, headers=headers, json={"umo": umo, "directory": str(module)}
        )
        assert loaded.json()["data"]["git_status"] == "missing"
        assert loaded.json()["data"]["cwd"] == str(module)
        restored = await client.get(URL, headers=headers, params={"umo": umo})
        assert restored.json()["data"]["git_status"] == "missing"
        assert not list(module.iterdir())
    if not git:
        pytest.skip("Git unavailable for the real repository case")
    ordinary = await client.get(URL, headers=headers, params={"umo": umo})
    assert ordinary.json()["data"]["git_status"] == "not_repository"
    assert not list(module.iterdir())
    await asyncio.to_thread(
        subprocess.run, [git, "init", "--quiet", str(root)], check=True
    )
    repo = await client.get(URL, headers=headers, params={"umo": umo})
    assert repo.json()["data"]["git_status"] == "repository"
    assert repo.json()["data"]["cwd"] == str(module)
    exited = await client.post(
        URL, headers=headers, json={"umo": umo, "directory": None}
    )
    assert exited.json()["data"]["git_status"] is None
