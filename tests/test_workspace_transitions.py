"""Workspace changes across real tool-loop and follow-up boundaries."""

import asyncio
import json

import pytest

from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.pipeline.process_stage.follow_up import (
    finalize_follow_up_capture,
    prepare_follow_up_capture,
    register_active_runner,
    try_capture_follow_up,
    unregister_active_runner,
)
from astrbot.core.tools.computer_tools.fs import FileReadTool
from tests.test_computer_fs_tools import _setup_local_fs_tools
from tests.test_tool_loop_agent_runner import MockProvider
from tests.unit.test_build_main_agent_workspace_injection import (
    CONFIG,
    _make_fake_context,
    _make_fake_event,
)


class ReadingProvider(MockProvider):
    """Read one real relative file before replying."""

    def __init__(self):
        super().__init__()
        self.provider_config.update({"id": "p1", "modalities": ["text", "tool_use"]})
        self.received = []

    async def text_chat(self, **kwargs):
        self.received.append(str(kwargs))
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


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["accepted", "late", "interrupt", "queued"])
async def test_follow_up_uses_directory_of_the_run_that_accepts_it(
    tmp_path, monkeypatch, delivery
):
    _setup_local_fs_tools(monkeypatch, tmp_path)
    db = SQLiteDatabase(str(tmp_path / "followup.db"))
    try:
        session = await db.create_platform_session("alice")
        umo = f"webchat:FriendMessage:webchat!alice!{session.session_id}"
        context = _make_fake_context()
        context._db = db
        config = MainAgentBuildConfig(
            tool_call_timeout=120,
            computer_use_runtime="local",
            kb_agentic_mode=True,
            streaming_response=False,
            provider_settings=CONFIG["provider_settings"],
        )
        projects = []
        for name in ("first", "second"):
            root = tmp_path / name
            root.mkdir()
            (root / "marker.txt").write_text("marker-" + name)
            projects.append(
                await db.create_chatui_project(
                    creator="alice",
                    title=name,
                    workspace_type="custom",
                    workspace_path=str(root),
                )
            )
        await db.add_session_to_project(session.session_id, projects[0].project_id)
        original, follow = _make_fake_event(umo), _make_fake_event(umo)
        original.message_obj.sender.user_id = follow.message_obj.sender.user_id = (
            "alice"
        )
        follow.message_str = "additional input"
        provider = ReadingProvider()
        run = await build_main_agent(
            event=original, plugin_context=context, provider=provider, config=config
        )
        runner = run.agent_runner
        run.provider_request.func_tool = ToolSet(tools=[FileReadTool()])
        register_active_runner(umo, runner)
        try:
            async for _ in runner.step():
                pass
            assert "marker-first" in str(run.provider_request.tool_calls_result)
            await db.add_session_to_project(session.session_id, projects[1].project_id)
            if delivery == "interrupt":
                runner.request_stop()
                assert try_capture_follow_up(follow) is None
            elif delivery != "queued":
                provider.should_call_tools = delivery == "accepted"
                capture = try_capture_follow_up(follow)
                assert capture is not None
                async for _ in runner.step():
                    pass
                consumed, activated = await asyncio.wait_for(
                    prepare_follow_up_capture(capture), 3
                )
                await finalize_follow_up_capture(
                    capture, activated=activated, consumed_marked=consumed
                )
                assert consumed == (delivery == "accepted")
                if consumed:
                    provider.should_call_tools = False
                    async for _ in runner.step():
                        pass
                    assert "additional input" in provider.received[-1]
                    assert "marker-first" in provider.received[-1]
                assert "marker-second" not in provider.received[-1]
                assert "Previous working directory" not in provider.received[-1]
        finally:
            unregister_active_runner(umo, runner)
        next_run = await build_main_agent(
            event=_make_fake_event(umo) if delivery == "accepted" else follow,
            plugin_context=context,
            provider=ReadingProvider(),
            config=config,
        )
        next_run.provider_request.func_tool = ToolSet(tools=[FileReadTool()])
        async for _ in next_run.agent_runner.step():
            pass
        assert "marker-second" in str(next_run.provider_request.tool_calls_result)
        assert "Previous working directory" in next_run.provider.received[-1]
    finally:
        await db.engine.dispose()
