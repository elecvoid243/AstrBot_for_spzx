"""Project instructions and skills selected by a real Git checkout."""

import pytest

from astrbot.core.agent.message import Message
from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
from astrbot.core.db.sqlite import SQLiteDatabase
from astrbot.core.skills.skill_guide import resolve_all_skills
from astrbot.core.tools.computer_tools.fs import FileWriteTool
from astrbot.dashboard.schemas import ChatWorktreeActivation
from astrbot.dashboard.services.chatui_project_service import ChatUIProjectService
from tests.test_native_worktrees import trees as trees
from tests.test_tool_loop_agent_runner import MockProvider
from tests.unit.test_build_main_agent_workspace_injection import (
    CONFIG,
    _make_fake_context,
    _make_fake_event,
)


@pytest.mark.asyncio
async def test_worktree_request_inherits_only_missing_root_instructions(
    trees, tmp_path
):
    """Switch worktrees, then delete or break their local instructions.

    Args:
        trees: Real Git repository and linked checkout.
        tmp_path: Database location.
    """
    main, feature, _, _ = trees
    base = main / "app"
    active = feature / "app"
    (base / "AGENTS.md").write_text("Shared conventions.", encoding="utf-8")
    (base / "EXTRA_PROMPT.md").write_text(
        "Project-wide expectations.", encoding="utf-8"
    )
    (active / "EXTRA_PROMPT.md").write_text("Never override project.", encoding="utf-8")
    rules = active / "AGENTS.md"
    rules.write_text("Feature rules.", encoding="utf-8")
    for folder, name, namespace, description in (
        (base, "shared", "Team", "default skill"),
        (base, "different", "Ops", "independent skill"),
        (active, "changed", "team", "branch override"),
    ):
        skill = folder / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: build\nnamespace: {namespace}\ndescription: {description}\n---\n",
            encoding="utf-8",
        )
    db = SQLiteDatabase(str(tmp_path / "context.db"))
    try:
        await db.initialize()
        service = ChatUIProjectService(db)
        session = await db.create_platform_session("alice", platform_id="webchat")
        umo = f"webchat:FriendMessage:webchat!alice!{session.session_id}"
        project = await db.create_chatui_project(
            creator="alice",
            title="Docs",
            workspace_type="custom",
            workspace_path=str(base),
        )
        await db.add_session_to_project(session.session_id, project.project_id)
        context = _make_fake_context()
        context._db = db
        provider = MockProvider()
        provider.provider_config.update(
            {"id": "p1", "modalities": ["text", "tool_use"]}
        )

        async def run():
            event = _make_fake_event(umo)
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

        assert "Shared conventions." in (await run()).provider_request.system_prompt
        await service.chat_worktrees(
            "alice", umo, change=ChatWorktreeActivation(umo=umo, path=str(feature))
        )
        selected = await run()
        prompt = selected.provider_request.system_prompt
        assert "Feature rules." in prompt and "Shared conventions." not in prompt
        assert (
            "Project-wide expectations." in prompt
            and "Never override project." not in prompt
        )
        notice = " ".join(
            part.text for part in selected.provider_request.extra_user_content_parts
        )
        assert f"Previous working directory: `{base}`" in notice
        assert f"Current working directory: `{active}`" in notice
        rules.write_bytes(b"\xff")
        stale = (await run()).provider_request.system_prompt
        assert "Feature rules." in stale and "stale" in stale
        assert "Shared conventions." not in stale
        rules.unlink()
        writer = FileWriteTool()
        ctx = selected.agent_runner.run_context
        blocked = await writer.call(ctx, path="new.txt", content="after")
        assert "Shared conventions." in blocked and "not executed" in blocked
        assert str(base / "AGENTS.md") in blocked and str(active) in blocked
        assert "no longer applies" in blocked
        assert not (active / "new.txt").exists()
        ctx.messages.append(
            Message(role="tool", content=blocked, tool_call_id="write-1")
        )
        assert "successfully" in await writer.call(ctx, path="new.txt", content="after")
        fallback = await run()
        assert fallback.provider_request.system_prompt.count("Shared conventions.") == 1
        assert "Feature rules." not in fallback.provider_request.system_prompt
        assert "successfully" in await writer.call(
            fallback.agent_runner.run_context, path="next.txt", content="next"
        )
        assert "branch override" in prompt
        assert "default skill" not in prompt
        assert "independent skill" in prompt
        workspace_skills = [
            skill
            for skill in await resolve_all_skills(context, umo)
            if skill.source_type == "workspace"
        ]
        assert {skill.description for skill in workspace_skills} == {
            "branch override",
            "independent skill",
        }
        assert all(skill.skill_id for skill in workspace_skills)
    finally:
        await db.engine.dispose()
