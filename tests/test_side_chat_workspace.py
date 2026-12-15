"""Side chats share their parent workspace without inheriting its reply origin."""

import pytest

from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.tools import fs_access
from astrbot.core.tools.computer_tools.fs import FileReadTool, FileWriteTool
from astrbot.core.workspace import resolve_run_workspace
from astrbot.dashboard.schemas import ChatWorktreeActivation
from astrbot.dashboard.services.chat_service import build_thread_unified_msg_origin
from astrbot.dashboard.services.chatui_project_service import (
    ChatUIProjectService,
    ChatUIProjectServiceError,
)
from tests.test_native_worktrees import trees as trees
from tests.test_tool_loop_agent_runner import MockProvider
from tests.unit.test_build_main_agent_workspace_injection import (
    CONFIG,
    _make_fake_context,
    _make_fake_event,
)


@pytest.mark.asyncio
async def test_reject_side_chat_with_unrelated_quoted_message(tmp_path):
    """Reject invalid parent links even on a background request without a principal.

    Args:
        tmp_path: Temporary database location.
    """
    db = SQLiteDatabase(str(tmp_path / "side.db"))
    try:
        await db.initialize()
        parent = await db.create_platform_session("alice", platform_id="webchat")
        other = await db.create_platform_session("bob", platform_id="webchat")
        message = await db.insert_platform_message_history(
            "webchat", other.session_id, {"type": "bot"}
        )
        thread = await db.create_webchat_thread(
            "alice", parent.session_id, message.id, "checkpoint", "quote"
        )
        origin = build_thread_unified_msg_origin("alice", thread.thread_id)
        with pytest.raises(ValueError, match="Permission denied"):
            await resolve_run_workspace(origin, db)
    finally:
        await db.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True])
async def test_reopened_side_chat_follows_parent_and_live_permissions(
    tmp_path, trees, quoted, monkeypatch
):
    """A reopened side chat follows the latest checkout and immediate revocations.

    Args:
        tmp_path: Isolated storage.
        trees: Project module and matching Git worktree.
        quoted: Whether the side chat references an existing answer.
        monkeypatch: Redirect preferences to this database.
    """
    from astrbot.core import sp

    db = SQLiteDatabase(str(tmp_path / "threads.db"))
    try:
        await db.initialize()
        monkeypatch.setattr(sp, "db_helper", db)
        monkeypatch.setattr(sp, "_cache", {})
        monkeypatch.setattr(sp, "_cache_initialized", True)
        main, feature, _, _ = trees
        base = main / "app"
        active = feature / "app"
        (base / "AGENTS.md").write_text("Base instructions.", encoding="utf-8")
        (active / "AGENTS.md").write_text("Active instructions.", encoding="utf-8")
        parent = await db.create_platform_session("alice", platform_id="webchat")
        origin = f"webchat:FriendMessage:webchat!alice!{parent.session_id}"
        message = await db.insert_platform_message_history(
            "webchat", parent.session_id, {"type": "bot"}
        )
        thread = await db.create_webchat_thread(
            "alice",
            parent.session_id,
            message.id if quoted else 0,
            "checkpoint" if quoted else "",
            "quote" if quoted else "",
        )
        side = build_thread_unified_msg_origin("alice", thread.thread_id)
        project = await db.create_chatui_project(
            creator="alice",
            title="Session",
            workspace_type="custom",
            workspace_path=str(base),
        )
        await db.add_session_to_project(parent.session_id, project.project_id)
        context = _make_fake_context()
        context._db = db
        provider = MockProvider()
        provider.provider_config.update(
            {"id": "p1", "modalities": ["text", "tool_use"]}
        )
        service = ChatUIProjectService(db)

        async def run():
            event = _make_fake_event(side)
            event.message_obj.sender.user_id = "alice"
            event.role = "admin"
            return await build_main_agent(
                event=event,
                plugin_context=context,
                provider=provider,
                config=MainAgentBuildConfig(
                    tool_call_timeout=120,
                    computer_use_runtime="local",
                    kb_agentic_mode=True,
                    provider_settings=CONFIG["provider_settings"],
                ),
            )

        first = await run()
        assert "Base instructions." in first.provider_request.system_prompt
        with pytest.raises(ChatUIProjectServiceError):
            await service.chat_worktrees(
                "alice",
                side,
                change=ChatWorktreeActivation(umo=side, path=str(feature)),
            )
        with pytest.raises(ValueError, match="Permission denied"):
            await resolve_run_workspace(
                build_thread_unified_msg_origin("bob", thread.thread_id), db
            )
        await service.chat_worktrees(
            "alice",
            origin,
            change=ChatWorktreeActivation(umo=origin, path=str(feature)),
        )
        fs_access.set_mode_for_umo(origin, fs_access.FileAccessMode.WORKSPACE)
        second = await run()
        assert "Active instructions." in second.provider_request.system_prompt
        assert "Base instructions." not in second.provider_request.system_prompt
        assert second.provider_request.session_id == side
        ctx = second.agent_runner.run_context
        assert await FileReadTool().call(ctx, path="name.txt") == "feature"
        writer = FileWriteTool()
        extra = tmp_path / "authorized"
        extra.mkdir()
        await fs_access.set_custom_roots(origin, [extra])
        assert "successfully" in await writer.call(
            ctx, path=str(extra / "allowed"), content="ok"
        )
        await fs_access.set_custom_roots(origin, [])
        assert "restricted" in await writer.call(
            ctx, path=str(extra / "denied"), content="blocked"
        )
        fs_access.set_mode_for_umo(origin, fs_access.FileAccessMode.READONLY)
        assert "readonly" in await writer.call(ctx, path="stop.txt", content="blocked")
        assert not (active / "stop.txt").exists()
        assert not (extra / "denied").exists()
        await db.delete_platform_session(parent.session_id)
        orphan = await run()
        assert "Active instructions." not in orphan.provider_request.system_prompt
        assert "unavailable" in await FileReadTool().call(
            orphan.agent_runner.run_context, path="name.txt"
        )
    finally:
        fs_access.reset()
        await db.engine.dispose()
