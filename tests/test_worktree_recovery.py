"""Recover temporarily missing or replaced linked checkouts after restart."""

import pytest

from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.tools.computer_tools.fs import FileWriteTool
from astrbot.core.workspace import WorktreeUnavailable, resolve_run_workspace
from tests.test_computer_fs_tools import _setup_local_fs_tools
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat
from tests.test_native_worktrees import ACTIVATE, WORKSPACE
from tests.test_native_worktrees import trees as trees
from tests.test_tool_loop_agent_runner import MockProvider
from tests.unit.test_build_main_agent_workspace_injection import (
    CONFIG,
    _make_fake_context,
    _make_fake_event,
)


@pytest.mark.asyncio
async def test_restart_requires_explicit_recovery_after_failed_validation(
    ordinary_chat, trees, tmp_path, monkeypatch
):
    client, _, _, db, admin, _ = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    main, feature, empty, other = trees
    _setup_local_fs_tools(monkeypatch, tmp_path)
    sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
    await client.post(
        WORKSPACE, headers=headers, json={"umo": umo, "directory": str(main / "app")}
    )
    active = await client.post(
        ACTIVATE, headers=headers, json={"umo": umo, "path": str(feature)}
    )
    assert active.json()["data"]["cwd"] == str(feature / "app")

    restarted = SQLiteDatabase(db.db_path)
    try:
        assert (await resolve_run_workspace(umo, restarted)).cwd == feature / "app"
        for failure in ("module", "replaced", "missing", "git"):
            moved = tmp_path / "away"
            with monkeypatch.context() as env:
                if failure == "module":
                    (feature / "app").rename(moved)
                elif failure in ("replaced", "missing"):
                    feature.rename(moved)
                    if failure == "replaced":
                        other.rename(feature)
                else:
                    env.setenv("PATH", "")
                with pytest.raises(WorktreeUnavailable):
                    await resolve_run_workspace(umo, restarted)
                response = await client.get(
                    WORKSPACE, headers=headers, params={"umo": umo}
                )
                state = response.json()["data"]
                assert state["unavailable"] == "worktree" and state["cwd"] is None
                assert state["active_worktree"] == str(feature)
                assert state["project"]["resolved_workspace_path"] == str(main / "app")
                if failure == "git":
                    assert state["git_status"] == "missing"
                if failure == "module":
                    context = _make_fake_context()
                    context._db = restarted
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
                        agent.agent_runner.run_context,
                        path="forbidden.txt",
                        content="x",
                    )
                    assert "unavailable" in str(result).lower()
                    assert not (main / "app" / "forbidden.txt").exists()
                    assert not (feature / "app").exists()
                    moved.rename(feature / "app")
                elif failure in ("replaced", "missing"):
                    if failure == "replaced":
                        feature.rename(other)
                    assert not feature.exists()
                    moved.rename(feature)
            with pytest.raises(WorktreeUnavailable):
                await resolve_run_workspace(umo, db)
            failed = await client.post(
                ACTIVATE, headers=headers, json={"umo": umo, "path": str(empty)}
            )
            assert failed.json()["status"] == "error"
            with pytest.raises(WorktreeUnavailable):
                await resolve_run_workspace(umo, db)
            restored = await client.post(
                ACTIVATE, headers=headers, json={"umo": umo, "path": str(feature)}
            )
            assert restored.json()["data"]["cwd"] == str(feature / "app")
        feature.rename(tmp_path / "removed")
        reset = await client.post(
            ACTIVATE, headers=headers, json={"umo": umo, "path": None}
        )
        assert reset.json()["data"]["cwd"] == str(main / "app")
        assert (await resolve_run_workspace(umo, restarted)).active_worktree is None
    finally:
        await restarted.engine.dispose()
