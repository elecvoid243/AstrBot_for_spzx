"""Workspace changes across real tool-loop and follow-up boundaries."""

import json

import pytest

from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
from astrbot.core.db.sqlite import SQLiteDatabase
from tests.test_computer_fs_tools import _setup_local_fs_tools
from tests.test_tool_loop_agent_runner import MockProvider
from tests.unit.test_build_main_agent_workspace_injection import (
    CONFIG,
    _make_fake_context,
    _make_fake_event,
)


class ReadingProvider(MockProvider):
    """Read one real relative file before replying."""

    async def text_chat(self, **kwargs):
        response = await super().text_chat(**kwargs)
        if response.tools_call_name:
            response.tools_call_name = ["astrbot_file_read_tool"]
            response.tools_call_args = [{"path": "marker.txt"}]
        return response


@pytest.mark.asyncio
async def test_switch_warns_only_the_next_run_and_keeps_history(tmp_path, monkeypatch):
    _setup_local_fs_tools(monkeypatch, tmp_path)
    db = SQLiteDatabase(str(tmp_path / "switch.db"))
    try:
        session = await db.create_platform_session("alice")
        umo = f"webchat:FriendMessage:webchat!alice!{session.session_id}"
        context = _make_fake_context()
        context._db = db
        conv = await context.conversation_manager.get_conversation(umo, "cid-1")
        conv.cid = "cid-1"
        conv.history = json.dumps(
            [{"role": "user", "content": "remember previous analysis"}]
        )
        config = MainAgentBuildConfig(
            tool_call_timeout=120,
            computer_use_runtime="local",
            kb_agentic_mode=True,
            streaming_response=False,
            provider_settings=CONFIG["provider_settings"],
        )
        first, second = tmp_path / "first", tmp_path / "second"
        for index, root in enumerate((first, second, second)):
            root.mkdir(exist_ok=True)
            (root / "marker.txt").write_text("marker-" + root.name)
            project = await db.create_chatui_project(
                creator="alice",
                title=root.name,
                workspace_type="custom",
                workspace_path=str(root),
            )
            await db.add_session_to_project(session.session_id, project.project_id)
            provider = ReadingProvider()
            provider.provider_config.update(
                {"id": "p1", "modalities": ["text", "tool_use"]}
            )
            event = _make_fake_event(umo)
            event.message_obj.sender.user_id = "alice"
            run = await build_main_agent(
                event=event, plugin_context=context, provider=provider, config=config
            )
            request = run.provider_request
            reminder = " ".join(part.text for part in request.extra_user_content_parts)
            assert "remember previous analysis" in str(request.contexts)
            if index == 1:
                assert f"Previous working directory: `{first}`" in reminder
                assert f"Current working directory: `{second}`" in reminder
                assert "may be stale" in reminder
            else:
                assert "Previous working directory" not in reminder
    finally:
        await db.engine.dispose()
