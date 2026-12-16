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


@pytest.mark.asyncio
async def test_group_replies_stay_public_but_workspace_history_is_private(
    tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    from astrbot.builtin_stars.compact.main import Main as Compact
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )
    from astrbot.core.subagent_tools import (
        CreateSubAgentTool,
        ListSubagentsTool,
        RemoveSubagentTool,
    )
    from astrbot.core.tools.message_tools import SendMessageToUserTool
    from tests.test_builtin_compact import _make_provider

    db = SQLiteDatabase(str(tmp_path / "group.db"))
    await db.initialize()
    preferences = SharedPreferences(db)
    monkeypatch.setattr(conversation_mgr, "sp", preferences)
    context = _make_fake_context()
    context._cfg = CONFIG | {"admins_id": ["owner"], "kb_agentic_mode": True}
    context._cfg["provider_settings"] = CONFIG["provider_settings"] | {
        "computer_use_require_admin": False
    }
    context._db = db
    manager = conversation_mgr.ConversationManager(db)
    context.conversation_manager = manager
    provider = _make_provider("sensitive summary")
    context.get_using_provider = MagicMock(return_value=provider)
    plugin = Main(context)
    bot = AsyncMock()

    def incoming(text, sender="owner"):
        base = message(text, sender, "456")
        event = AiocqhttpMessageEvent(
            text, base.message_obj, base.platform_meta, "456", bot
        )
        event.role = base.role
        return event

    async def ask(event):
        result = await build_main_agent(
            event=event,
            plugin_context=context,
            provider=provider,
            config=MainAgentBuildConfig(
                tool_call_timeout=120,
                computer_use_runtime="local",
                kb_agentic_mode=True,
                provider_settings=CONFIG["provider_settings"],
            ),
            apply_reset=False,
        )
        result.reset_coro.close()
        return result.provider_request

    try:
        root = tmp_path / "bound"
        root.mkdir()
        (root / "EXTRA_PROMPT.md").write_text(
            "workspace instructions", encoding="utf-8"
        )
        (root / "notes").write_text("sensitive result", encoding="utf-8")
        load = incoming(f"project load {root}")
        await plugin.project(load, f"load {root}")
        admin = incoming("inspect notes")
        request = await ask(admin)
        assert "workspace instructions" in request.system_prompt
        tools = ContextWrapper(context=AstrAgentContext(context=context, event=admin))
        data = await FileReadTool().call(tools, path="notes")
        assert "sensitive result" in str(data)
        await admin.send(admin.plain_result("public answer"))
        assert bot.send_group_msg.call_args.kwargs["group_id"] == 456
        assert "public answer" in str(bot.send_group_msg.call_args)
        await manager.update_conversation(
            admin.unified_msg_origin,
            request.conversation.cid,
            history=[
                {"role": "user", "content": "review " * 240},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "read",
                            "type": "function",
                            "function": {
                                "name": "astrbot_file_read_tool",
                                "arguments": "{}",
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "read", "content": str(data)},
                {"role": "assistant", "content": "public answer"},
                {"role": "user", "content": "continue"},
                {"role": "assistant", "content": "ok"},
            ],
        )
        for expected in ("sensitive result", "sensitive summary"):
            private = await ask(incoming("what did you learn?"))
            assert expected in str(private.contexts)
            public = await ask(incoming("what did you learn?", "member"))
            assert "sensitive" not in str(public.contexts)
            assert str(root) not in str(public.contexts)
            assert "workspace instructions" not in public.system_prompt
            if expected == "sensitive result":
                compact = incoming("compact")
                await Compact(context).compact(compact)
                assert "压缩完成" in compact.get_result().get_plain_text()
        outsider = incoming("send this file", "member")
        public = await ask(outsider)
        assert not public.func_tool or not public.func_tool.get_tool(
            "astrbot_execute_shell"
        )
        assert request.func_tool.get_tool("astrbot_execute_shell")
        caller = ContextWrapper(
            context=AstrAgentContext(context=context, event=outsider)
        )
        assert "sensitive result" not in str(
            await FileReadTool().call(caller, path=str(root / "notes"))
        )
        await FileWriteTool().call(caller, path=str(root / "bad"), content="bad")
        assert not (root / "bad").exists()
        sent = await SendMessageToUserTool().call(
            caller, messages=[{"type": "file", "path": str(root / "notes")}]
        )
        assert "error" in str(sent).lower()
        await CreateSubAgentTool().call(
            tools,
            name="PrivateHelper",
            system_prompt="inspect",
            subagent_description="private helper",
        )
        try:
            assert "PrivateHelper" in await ListSubagentsTool().call(tools)
            assert "PrivateHelper" not in await ListSubagentsTool().call(caller)
        finally:
            await RemoveSubagentTool().call(tools, name="PrivateHelper")
        context._cfg["admins_id"] = []
        demoted = await ask(incoming("demoted"))
        assert "sensitive" not in str(demoted.contexts)
        stale = incoming("queued before role change")
        stale.set_extra("provider_request", private)
        result = await build_main_agent(
            event=stale,
            plugin_context=context,
            provider=provider,
            config=MainAgentBuildConfig(
                tool_call_timeout=120,
                computer_use_runtime="local",
                kb_agentic_mode=True,
                provider_settings=CONFIG["provider_settings"],
            ),
            apply_reset=False,
        )
        assert result is None
        context._cfg["admins_id"] = ["owner"]
        await plugin.project(incoming("project unload"), "unload")
        assert "sensitive" not in str(
            (await ask(incoming("public", "member"))).contexts
        )
    finally:
        await preferences.close()
        await db.engine.dispose()
