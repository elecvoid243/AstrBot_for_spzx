"""Tests for the workspace-path injection placement in build_main_agent.

The workspace root is session identity: it must NOT live in the system
prompt (which is part of the provider prefix-cache payload), but in a temp
system-reminder attached to the current user message.
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from astrbot.core.agent.message import Message, dump_messages_with_checkpoints
from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent

CONFIG = {
    "provider_settings": {
        "datetime_system_prompt": True,
        "identifier": False,
        "group_name_display": False,
        "web_search": False,
        "wake_prefix": "",
        "computer_use_runtime": "local",
        "default_personality": "default",
    },
    "agent_runner": {
        "config": {
            "persona": {"safety_mode": True, "safety_mode_strategy": "system_prompt"},
            "misc": {"tool_schema_mode": "full", "max_steps": 30},
            "compression": {},
            "model": {},
        }
    },
    "subagent_orchestrator": {"main_enable": False},
    "kb_agentic_mode": False,
    "timezone": None,
    "provider_ltm_settings": {},
    "proactive_capability": {"add_cron_tools": False},
}


def _make_fake_context():
    from astrbot.core.agent.tool import FunctionTool, ToolSet
    from astrbot.core.star.context import Context

    class FakeContext(Context):
        def __init__(self):
            self._cfg = CONFIG

            tool_mgr = MagicMock()

            def _full_tool_set():
                ts = ToolSet()
                ts.add_tool(
                    FunctionTool(
                        name="astrweb_search",
                        description="Search the web.",
                        parameters={"type": "object", "properties": {}},
                    )
                )
                return ts

            tool_mgr.get_full_tool_set.side_effect = _full_tool_set
            tool_mgr.get_builtin_tool.side_effect = lambda cls: FunctionTool(
                name=getattr(cls, "name", cls.__name__.lower()),
                description="builtin",
                parameters={"type": "object", "properties": {}},
            )
            self._tool_mgr = tool_mgr

            persona_manager = MagicMock()
            persona_manager.resolve_selected_persona = AsyncMock(
                return_value=(
                    "default",
                    {"prompt": "You are a tester.", "_begin_dialogs_processed": []},
                    None,
                    False,
                )
            )
            self.persona_manager = persona_manager

            conv_mgr = MagicMock()
            conv_mgr.get_curr_conversation_id = AsyncMock(return_value="cid-1")
            conv = MagicMock()
            conv.history = "[]"
            conv.persona_id = ""
            conv_mgr.get_conversation = AsyncMock(return_value=conv)
            self.conversation_manager = conv_mgr

            self.subagent_orchestrator = None

        def get_config(self, umo=None):
            return self._cfg

        def get_llm_tool_manager(self):
            return self._tool_mgr

    return FakeContext()


def _make_fake_event(umo="test_platform:FriendMessage:u1"):
    from astrbot.core.platform.astr_message_event import AstrMessageEvent
    from astrbot.core.platform.message_type import MessageType

    class FakeEvent(AstrMessageEvent):
        def __init__(self, message_str: str):
            message_obj = MagicMock()
            message_obj.message = []
            message_obj.type = MessageType.FRIEND_MESSAGE
            platform_meta = MagicMock()
            platform_meta.name = "test_platform"
            platform_meta.support_proactive_message = False
            super().__init__(
                message_str=message_str,
                message_obj=message_obj,
                platform_meta=platform_meta,
                session_id="webchat!u1",
            )

        @property
        def unified_msg_origin(self) -> str:
            return umo

        def get_platform_name(self):
            return "test_platform"

        def get_sender_name(self) -> str:
            return "tester"

    return FakeEvent("hello")


def _build_request():
    """Run the real build_main_agent with the local computer-use runtime."""
    from unittest.mock import MagicMock as _M

    async def _run():
        with (
            patch(
                "astrbot.core.astr_main_agent._select_provider",
                new=AsyncMock(
                    return_value=_M(
                        provider_config={
                            "id": "p1",
                            "modalities": ["text", "image", "tool_use"],
                        }
                    )
                ),
            ),
            patch(
                "astrbot.core.astr_main_agent.retrieve_knowledge_base",
                new=AsyncMock(return_value=None),
            ),
            patch("astrbot.core.astr_main_agent.SkillManager") as _sm,
        ):
            _sm.return_value.list_skills.return_value = []
            _sm.return_value.list_workspace_skills.return_value = []
            result = await build_main_agent(
                event=_make_fake_event(),
                plugin_context=_make_fake_context(),
                config=MainAgentBuildConfig(
                    tool_call_timeout=120,
                    tool_schema_mode="full",
                    computer_use_runtime="local",
                    llm_safety_mode=True,
                    provider_settings={**CONFIG["provider_settings"]},
                ),
                apply_reset=False,
            )
        result.reset_coro.close()
        return result.provider_request

    return asyncio.run(_run())


def test_workspace_path_not_in_system_prompt():
    req = _build_request()
    assert "Current workspace" not in (req.system_prompt or "")


def test_workspace_path_injected_as_persistent_system_reminder():
    req = _build_request()
    reminder_parts = [
        part
        for part in req.extra_user_content_parts
        if getattr(part, "text", "").startswith("<system_reminder>")
        and "Current workspace" in getattr(part, "text", "")
    ]
    assert len(reminder_parts) == 1
    # Persisted with the message (like the datetime reminder): later requests
    # re-send the exact bytes the provider already cached, so the cross-turn
    # prefix cache stays intact.
    assert reminder_parts[0]._no_save is False


def test_workspace_reminder_persists_into_history():
    """The assembled request carries the reminder in the current user
    message, and the persisted history keeps it so later requests re-send
    the same bytes."""
    req = _build_request()
    assembled = asyncio.run(req.assemble_context())
    message = Message.model_validate(assembled)
    flat = str(message.model_dump())
    assert "Current workspace" in flat

    persisted = dump_messages_with_checkpoints([message])
    assert "Current workspace" in str(persisted)


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "none"])
async def test_project_instructions_follow_selected_directory(tmp_path, runtime):
    """Only expose the selected project's existing root instructions.

    Args:
        tmp_path: Isolated database and project roots.
        runtime: Local tools enabled or disabled.
    """
    from astrbot.core.db.sqlite import SQLiteDatabase

    context = _make_fake_context()
    db = SQLiteDatabase(str(tmp_path / "workspace.db"))
    context._db = db
    try:
        await db.initialize()
        session = await db.create_platform_session(
            creator="alice", platform_id="webchat"
        )
        umo = f"webchat:FriendMessage:webchat!alice!{session.session_id}"
        first, second = tmp_path / "module", tmp_path / "other"
        first.mkdir()
        second.mkdir()
        (tmp_path / "AGENTS.md").write_text("outside rules", encoding="utf-8")
        rules = first / "AGENTS.md"
        text = "  保留原文\r\n  * Keep formatting.  \r\n"
        rules.write_bytes(text.encode())
        (first / "EXTRA_PROMPT.md").write_text("Project reminders.", encoding="utf-8")
        provider = MagicMock(
            provider_config={"id": "p1", "modalities": ["text", "tool_use"]}
        )
        for root in (first, second):
            project = await db.create_chatui_project(
                creator="alice",
                title=root.name,
                workspace_type="custom",
                workspace_path=str(root),
            )
            await db.add_session_to_project(session.session_id, project.project_id)
            result = await build_main_agent(
                event=_make_fake_event(umo),
                plugin_context=context,
                provider=provider,
                config=MainAgentBuildConfig(
                    tool_call_timeout=120,
                    computer_use_runtime=runtime,
                    kb_agentic_mode=True,
                    provider_settings={
                        **CONFIG["provider_settings"],
                        "computer_use_runtime": runtime,
                    },
                ),
                apply_reset=False,
            )
            result.reset_coro.close()
            req = result.provider_request
            if runtime == "local":
                assert any(
                    f"Current workspace: `{root}`" in part.text
                    for part in req.extra_user_content_parts
                )
            assert "separately for each target file" in req.system_prompt
            assert "closest applicable directory" in req.system_prompt
            assert "outside rules" not in req.system_prompt
            if root == first:
                assert req.system_prompt.count(text) == 1
                assert str(rules) in req.system_prompt
                assert "Project reminders." in req.system_prompt
            else:
                assert text not in req.system_prompt
                assert "Project reminders." not in req.system_prompt
                assert not list(second.iterdir())
        assert rules.read_bytes() == text.encode()
    finally:
        await db.engine.dispose()


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_linked_instructions_cannot_expose_outside_files(tmp_path, monkeypatch, link):
    """Reject indirect reads of files outside the selected workspace.

    Args:
        tmp_path: Temporary storage for the session and unrelated text.
        monkeypatch: Redirect the session workspace.
        link: Filesystem link type to exercise.
    """
    monkeypatch.setattr(
        "astrbot.core.workspace.get_astrbot_workspaces_path", lambda: str(tmp_path)
    )
    root = tmp_path / "test_platform_FriendMessage_u1"
    root.mkdir()
    outside = tmp_path / "other.txt"
    outside.write_text("unrelated private text", encoding="utf-8")
    for name in ("AGENTS.md", "EXTRA_PROMPT.md"):
        path = root / name
        try:
            if link == "symlink":
                path.symlink_to(outside)
            else:
                path.hardlink_to(outside)
        except OSError as exc:
            pytest.skip(f"Cannot create {link}: {exc}")
    req = _build_request()
    assert "unrelated private text" not in req.system_prompt
    assert any(str(root) in part.text for part in req.extra_user_content_parts)


def test_root_instruction_cache_retries_and_rejects_redirects(monkeypatch, tmp_path):
    """Only use the previous root rules after a safe, transient read failure.

    Args:
        monkeypatch: Redirect session storage.
        tmp_path: Temporary session and unrelated file.
    """
    monkeypatch.setattr(
        "astrbot.core.workspace.get_astrbot_workspaces_path", lambda: str(tmp_path)
    )
    root = tmp_path / "test_platform_FriendMessage_u1"
    root.mkdir()
    source = root / "AGENTS.md"
    source.write_text("Valid root.", encoding="utf-8")
    assert "Valid root." in _build_request().system_prompt
    source.write_bytes(b"\xff")
    stale = _build_request().system_prompt
    assert "Valid root." in stale and "stale" in stale
    source.unlink()
    outside = tmp_path / "unrelated"
    outside.write_text("Different project.", encoding="utf-8")
    source.hardlink_to(outside)
    redirected = _build_request().system_prompt
    assert "Valid root." not in redirected
    assert "Different project." not in redirected
    assert "Warning" in redirected
    source.unlink()
    source.write_text("Refreshed.", encoding="utf-8")
    assert "Refreshed." in _build_request().system_prompt
    source.unlink()
    deleted = _build_request().system_prompt
    assert "no longer applies" in deleted
    assert "Refreshed." not in deleted


@pytest.mark.asyncio
async def test_instructions_compaction_preserves_root_and_reloads_child(
    monkeypatch, tmp_path
):
    """Retain a real system prompt and reload truncated child guidance on demand.

    Args:
        monkeypatch: Redirect session storage.
        tmp_path: Isolated session workspace.
    """
    from types import SimpleNamespace

    from astrbot.core.agent.context.truncator import ContextTruncator
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.tools.computer_tools.fs import FileReadTool, FileWriteTool

    monkeypatch.setattr(
        "astrbot.core.workspace.get_astrbot_workspaces_path", lambda: str(tmp_path)
    )
    root = tmp_path / "test_platform_FriendMessage_u1"
    folder = root / "app"
    folder.mkdir(parents=True)
    (root / "AGENTS.md").write_text("Root conventions.", encoding="utf-8")
    (folder / "AGENTS.md").write_text("Child conventions.", encoding="utf-8")
    (folder / "a").write_text("before", encoding="utf-8")
    req = await asyncio.to_thread(_build_request)
    event = _make_fake_event()
    event.role = "admin"
    context = ContextWrapper(
        context=SimpleNamespace(event=event, context=_make_fake_context(), extra={})
    )
    context.messages = [
        Message(role="system", content=req.system_prompt),
        Message(role="user", content="read"),
    ]
    read = await FileReadTool().call(context, path="app/a")
    assert "Child conventions." in read and "Root conventions." not in read
    context.messages.extend(
        [
            Message(role="assistant", content="reading"),
            Message(role="tool", content=read, tool_call_id="read"),
            Message(role="assistant", content="done"),
            Message(role="user", content="write"),
        ]
    )
    context.messages = ContextTruncator().truncate_by_turns(
        context.messages, keep_most_recent_turns=1
    )
    assert "Root conventions." in context.messages[0].content
    assert not any(
        "Child conventions." in str(item.content) for item in context.messages
    )
    context.messages.insert(
        1,
        Message(
            role="user", content="Summary: Child conventions.", _compaction_id="summary"
        ),
    )
    result = await FileWriteTool().call(context, path="app/a", content="after")
    assert "not executed" in result and "Child conventions." in result
    assert "Root conventions." not in result
    assert (folder / "a").read_text(encoding="utf-8") == "before"
