"""Platform workspace commands and local tools through authenticated messages."""

from unittest.mock import MagicMock

import pytest

from astrbot.builtin_stars.builtin_commands.main import Main
from astrbot.core import conversation_mgr
from astrbot.core.agent.message import Message
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.message.components import Plain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.tools.computer_tools.fs import FileReadTool, FileWriteTool
from astrbot.core.utils.shared_preferences import SharedPreferences
from tests.unit.test_build_main_agent_workspace_injection import (
    CONFIG,
    _make_fake_context,
)
from tests.unit.test_conversation_restart import restart_handlers as restart_handlers


def message(text, sender="owner", session="group"):
    raw = AstrBotMessage()
    raw.type = MessageType.GROUP_MESSAGE
    raw.group_id = session
    raw.self_id = "bot"
    raw.sender = MessageMember(user_id=sender)
    raw.message = [Plain(text)]
    event = AstrMessageEvent(
        text, raw, PlatformMetadata("aiocqhttp", "test", "qq"), session
    )
    event.role = "admin" if sender == "owner" else "member"
    event.is_at_or_wake_command = True
    return event


@pytest.mark.asyncio
async def test_admin_load_and_restore_platform_workspace(
    tmp_path, restart_handlers, monkeypatch
):
    context = _make_fake_context()
    context._cfg = CONFIG | {"admins_id": ["owner"]}
    db = SQLiteDatabase(str(tmp_path / "workspace.db"))
    await db.initialize()
    context._db = db
    plugin = Main(context)
    preferences = SharedPreferences(db)
    monkeypatch.setattr(conversation_mgr, "sp", preferences)
    context.conversation_manager = conversation_mgr.ConversationManager(db)

    async def command(text, session="group"):
        event = message(f"project {text}", session=session)
        handler = restart_handlers["project"]
        for check in handler.event_filters:
            assert check.filter(event, context.get_config())
        await handler.handler(plugin, event, **event.get_extra("parsed_params"))
        return event.get_result().get_plain_text()

    root = tmp_path / "my  module"
    root.mkdir()
    (root / "AGENTS.md").write_text("platform rules", encoding="utf-8")
    (root / "EXTRA_PROMPT.md").write_text("extra rules", encoding="utf-8")
    skills = root / "skills" / "platform-skill"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text(
        "---\nname: platform-skill\ndescription: bound skill\n---\nTest",
        encoding="utf-8",
    )
    try:
        assert str(root) in await command(f"load {root}")
        assert str(root) not in await command("status", session="elsewhere")
        umo = message("new").unified_msg_origin
        first = await context.conversation_manager.new_conversation(umo)
        await context.conversation_manager.new_conversation(umo)
        assert str(root) in await command("status")
        await context.conversation_manager.switch_conversation(umo, first)
        assert str(root) in await command("status")
        assert str(root) not in await command(f"load {root / 'missing'}")
        await preferences.close()
        await db.engine.dispose()
        db = SQLiteDatabase(str(tmp_path / "workspace.db"))
        context._db = db
        preferences = SharedPreferences(db)
        monkeypatch.setattr(conversation_mgr, "sp", preferences)
        context.conversation_manager = conversation_mgr.ConversationManager(db)
        assert str(root) in await command("status")
        assert not await db.get_chatui_projects_by_creator("owner")
        event = message("write a file")
        result = await build_main_agent(
            event=event,
            plugin_context=context,
            provider=MagicMock(
                provider_config={"id": "p1", "modalities": ["text", "tool_use"]}
            ),
            config=MainAgentBuildConfig(
                tool_call_timeout=120,
                computer_use_runtime="local",
                kb_agentic_mode=True,
                provider_settings=CONFIG["provider_settings"],
            ),
            apply_reset=False,
        )
        result.reset_coro.close()
        req = result.provider_request
        assert "platform rules" in req.system_prompt
        assert "extra rules" in req.system_prompt
        assert "platform-skill" in req.system_prompt
        tools = ContextWrapper(
            context=AstrAgentContext(context=context, event=event),
            messages=[Message(role="system", content=req.system_prompt)],
        )
        assert "platform rules" in str(
            await FileReadTool().call(tools, path="AGENTS.md")
        )
        written = await FileWriteTool().call(tools, path="output", content="private")
        assert "success" in str(written), written
        assert (root / "output").read_text(encoding="utf-8") == "private"
        assert "private" in str(await FileReadTool().call(tools, path="output"))
        for action in ("unload", "status", f"load {tmp_path}"):
            member = message(f"project {action}", sender="member")
            member.role = "admin"
            await plugin.project(member, action)
            assert str(root) not in member.get_result().get_plain_text()
        assert str(root) in await command("status")
        member = message("read file", sender="member")
        member_tools = ContextWrapper(
            context=AstrAgentContext(context=context, event=member)
        )
        assert "private" not in str(
            await FileReadTool().call(member_tools, path="output")
        )
        context._cfg["admins_id"] = []
        blocked = await FileWriteTool().call(tools, path="after", content="blocked")
        assert "denied" in str(blocked)
        assert not (root / "after").exists()
        context._cfg["admins_id"] = ["owner"]
        root.rename(tmp_path / "offline")
        assert "不可用" in await command("status")
        missing = message("write")
        attempted = await FileWriteTool().call(
            ContextWrapper(context=AstrAgentContext(context=context, event=missing)),
            path="offline",
            content="blocked",
        )
        assert "unavailable" in str(attempted)
        assert not root.exists()
        await command("unload")
        assert str(root) not in await command("status")
    finally:
        await preferences.close()
        await db.engine.dispose()
