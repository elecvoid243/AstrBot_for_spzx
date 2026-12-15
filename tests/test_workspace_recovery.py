"""Recovery of a disappeared workspace via authenticated Dashboard calls."""

import os
from pathlib import Path

import pytest

from astrbot.core.workspace import WorkspaceUnavailable, resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

URL = "/api/v1/chat/workspace"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["project", "custom"])
async def test_retry_relocate_and_leave_missing_workspace(
    ordinary_chat, tmp_path, monkeypatch, mode
):
    client, _, _, db, admin, users = ordinary_chat
    monkeypatch.setattr(
        "astrbot.core.workspace.get_astrbot_workspaces_path",
        lambda: str(tmp_path / "managed"),
    )
    headers = {"Authorization": f"Bearer {admin['token']}"}
    projects = "/api/v1/chat/projects"
    original = tmp_path / "custom"
    original.mkdir()
    data = {"title": "first", "workspace_type": mode}
    if mode == "custom":
        data["workspace_path"] = str(original)
    created = (await client.post(projects, headers=headers, json=data)).json()["data"]
    root = Path(created["resolved_workspace_path"])
    (root / "sentinel").write_text("original")
    project_id = created["project_id"]
    sessions = {}
    for _ in range(2):
        sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
            "data"
        ]["session_id"]
        sessions[sid] = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
        await client.post(f"{projects}/{project_id}/sessions/{sid}", headers=headers)
    first, second = sessions.values()
    moved = tmp_path / "moved"
    root.rename(moved)
    await db.initialize()
    for sid, umo in sessions.items():
        status = (await client.get(URL, headers=headers, params={"umo": umo})).json()
        assert status["status"] == "ok", status
        assert status["data"]["project"]["project_id"] == project_id
        assert status["data"]["unavailable"] == "project"
        assert not status["data"]["loaded"] and status["data"]["cwd"] is None
        with pytest.raises(WorkspaceUnavailable):
            await resolve_run_workspace(umo, db)
        prepare = await client.post(
            f"/api/v1/chat/sessions/{sid}/workspace", headers=headers
        )
        assert prepare.json()["status"] == "error"
        assert not root.exists()

    moved.rename(root)
    restored = (await client.get(URL, headers=headers, params={"umo": first})).json()[
        "data"
    ]
    assert restored["loaded"] and restored["cwd"] == str(root)
    root.rename(moved)
    other = (
        await client.post(projects, headers=headers, json={"title": "other"})
    ).json()["data"]
    for identity, path in [
        (headers, other["resolved_workspace_path"]),
        (headers, str(tmp_path / "missing")),
        ({"Authorization": f"Bearer {users[0]['token']}"}, str(moved)),
    ]:
        rejected = await client.patch(
            f"{projects}/{project_id}",
            headers=identity,
            json={"workspace_type": "custom", "workspace_path": path},
        )
        assert rejected.json().get("status") != "ok"
        with pytest.raises(WorkspaceUnavailable):
            await resolve_run_workspace(first, db)
    changed = await client.patch(
        f"{projects}/{project_id}",
        headers=headers,
        json={"workspace_type": "custom", "workspace_path": str(moved)},
    )
    assert changed.json()["status"] == "ok", changed.text
    for umo in sessions.values():
        assert (await resolve_run_workspace(umo, db)).cwd == moved

    offline = tmp_path / "offline"
    moved.rename(offline)
    detached = await client.post(
        URL, headers=headers, json={"umo": first, "directory": None}
    )
    assert detached.json()["data"]["project"] is None
    assert (await resolve_run_workspace(first, db)).project_id is None
    assert (await client.get(URL, headers=headers, params={"umo": second})).json()[
        "data"
    ]["project"]["project_id"] == project_id
    assert not moved.exists() and not root.exists()
    assert (offline / "sentinel").read_text() == "original"


@pytest.mark.asyncio
async def test_redirected_alias_blocks_tools_but_not_conversation(
    tmp_path, monkeypatch
):
    from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
    from astrbot.core.db.sqlite import SQLiteDatabase
    from astrbot.core.tools.computer_tools.fs import FileWriteTool
    from tests.test_computer_fs_tools import _setup_local_fs_tools
    from tests.test_tool_loop_agent_runner import MockProvider
    from tests.unit.test_build_main_agent_workspace_injection import (
        CONFIG,
        _make_fake_context,
        _make_fake_event,
    )

    _setup_local_fs_tools(monkeypatch, tmp_path)
    db = SQLiteDatabase(str(tmp_path / "unavailable.db"))
    try:
        session = await db.create_platform_session("alice")
        umo = f"webchat:FriendMessage:webchat!alice!{session.session_id}"
        path, other = tmp_path / "work", tmp_path / "outside"
        path.mkdir()
        other.mkdir()
        project = await db.create_chatui_project(
            creator="alice",
            title="docs",
            workspace_type="custom",
            workspace_path=str(path),
        )
        await db.add_session_to_project(session.session_id, project.project_id)
        path.rename(tmp_path / "moved")
        try:
            path.symlink_to(other, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            import _winapi

            _winapi.CreateJunction(str(other), str(path))
        with pytest.raises(WorkspaceUnavailable):
            await resolve_run_workspace(umo, db)
        context = _make_fake_context()
        context._db = db
        provider = MockProvider()
        provider.provider_config.update(
            {"id": "p1", "modalities": ["text", "tool_use"]}
        )
        provider.should_call_tools = False
        agent = await build_main_agent(
            event=_make_fake_event(umo),
            plugin_context=context,
            provider=provider,
            config=MainAgentBuildConfig(
                tool_call_timeout=120,
                computer_use_runtime="local",
                kb_agentic_mode=True,
                streaming_response=False,
                provider_settings=CONFIG["provider_settings"],
            ),
        )
        async for _ in agent.agent_runner.step():
            pass
        assert agent.agent_runner.get_final_llm_resp().completion_text
        result = await FileWriteTool().call(
            agent.agent_runner.run_context, path="unwanted.txt", content="x"
        )
        assert "unavailable" in str(result).lower()
        assert not list(tmp_path.rglob("unwanted.txt"))
    finally:
        await db.engine.dispose()
