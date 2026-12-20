"""Approval scopes across ChatUI threads, branches and delegated runners."""

import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.tool import ToolSet
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.subagent_manager import (
    SubAgentConfig,
    SubAgentManager,
    SubAgentSession,
)
from astrbot.core.tools import fs_access
from astrbot.core.tools.computer_tools.fs import FileEditTool
from astrbot.core.tools.file_approval import registry
from astrbot.core.workspace import resolve_run_workspace
from tests.test_chat_session_messages import (
    ControlledProvider,
    read_run_timeline,
    start_chat,
    tool_call,
    wait_until,
)
from tests.test_chat_session_messages import (
    account_dashboard as account_dashboard,
)
from tests.test_chat_session_messages import (
    fake_core_lifecycle as fake_core_lifecycle,
)
from tests.test_chat_session_messages import (
    messaging as messaging,
)
from tests.test_chat_session_messages import (
    ordinary_chat as ordinary_chat,
)
from tests.test_subagent_fork_mode import (
    _FakeMainRunner,
    make_handoff_tool,
    make_main_messages,
    make_run_context,
    run_handoff,
)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only approvals")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["normal", "fork", "side", "side_route", "side_delete", "branch"]
)
async def test_approval_isolation(messaging, mode, monkeypatch):
    m = messaging
    m.headers = {"Authorization": f"Bearer {m.admin['token']}"}
    owner = m.admin["resource_owner"]
    sid = (await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{owner}!{sid}"
    m.context.astrbot_config_mgr = m.core.astrbot_config_mgr
    cfg = m.core.astrbot_config
    cfg["admins_id"] = [owner]
    cfg["provider_settings"].update(
        computer_use_runtime="local",
        file_tool_mode="legacy",
        file_access_default_mode="readonly",
        show_subagent_progress=False,
    )
    project = await m.db.create_chatui_project(owner, "shared")
    await m.db.add_session_to_project(sid, project.project_id)
    workspace = await resolve_run_workspace(umo, m.db)
    child = workspace.cwd / "child"
    child.mkdir()
    target = child / "report.txt"
    target.write_bytes(b"old")
    args = {"path": str(target), "old": "old", "new": "one"}
    tool = FileEditTool()

    async def respond(kwargs):
        if len(provider.calls) % 2:
            return tool_call(tool.name, args.copy())
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    url = "/api/chat/file-approval/"
    try:
        run = await start_chat(m, sid, "Update report")
        await wait_until(lambda: registry.pending or len(provider.calls) >= 2)
        item = next(iter(registry.pending.values()))
        assert item.card["subagent_name"] is None
        assert (
            await m.client.post(
                url + item.card["request_id"],
                headers=m.headers,
                json={"decision": "session"},
            )
        ).status_code == 200
        await read_run_timeline(live, sid, run)
        assert target.read_bytes() == b"one"
        args.update(old="one", new="two")
        if mode in ("normal", "fork"):
            handoff = make_handoff_tool()
            handoff.agent.tools = [tool.name]
            session = SubAgentSession(umo)
            session.subagents[handoff.agent.name] = SubAgentConfig(
                handoff.agent.name, workdir=str(child)
            )
            monkeypatch.setitem(SubAgentManager._sessions, umo, session)
            m.context.provider_manager.get_provider_by_id = AsyncMock(
                return_value=provider
            )
            cfg["subagent_policy"] = {
                "main_enable": True,
                "dynamic_agents": {"enabled": True, "tools_blacklist": []},
            }
            main = _FakeMainRunner(ToolSet([tool]), provider=provider)
            main.req.llm_params = {}
            context = make_run_context(
                m.context,
                m.events[0],
                make_main_messages(),
                {"main_agent_runner": main},
            )
            context.context.run_workspace = workspace
            args.update(path="report.txt")
            await asyncio.wait_for(run_handoff(handoff, context, context_mode=mode), 5)
            assert target.read_bytes() == b"two", str(provider.calls)[-1100:]
            assert ("MAIN SYSTEM PROMPT" in str(provider.calls[2])) == (mode == "fork")
            other = child / "another.txt"
            other.write_bytes(b"one")
            args.update(path="another.txt")
            task = asyncio.create_task(run_handoff(handoff, context, context_mode=mode))
            await wait_until(lambda: registry.pending or task.done())
            if task.done():
                await task
            item = next(iter(registry.pending.values()))
            assert item.card["subagent_name"] == "researcher"
            assert item.card["cwd"] == str(child)
            cfg["subagent_policy"]["dynamic_agents"]["tools_blacklist"] = [tool.name]
            assert (
                await m.client.post(
                    url + item.card["request_id"],
                    headers=m.headers,
                    json={"decision": "once"},
                )
            ).status_code == 409
            await task
            assert other.read_bytes() == b"one"
            assert "invalid" in str(provider.calls[-1])
        else:
            side = mode.startswith("side")
            if side:
                result = await m.client.post(
                    "/api/v1/chat/threads",
                    headers=m.headers,
                    json={"session_id": sid, "side_chat": True},
                )
                other_id = result.json()["data"]["thread_id"]
                task = asyncio.create_task(
                    m.client.post(
                        f"/api/v1/chat/threads/{other_id}/messages",
                        headers=m.headers,
                        json={"message": [{"type": "plain", "text": "Update report"}]},
                    )
                )
            else:
                history = await m.db.get_platform_message_history("webchat", sid)
                other_id = (await m.service.branch_session(owner, sid, history[0].id))[
                    "session_id"
                ]
                run = await start_chat(m, other_id, "Update report")
            await wait_until(lambda: registry.pending or len(provider.calls) >= 4)
            item = next(iter(registry.pending.values()))
            assert item.card["session_id"] == other_id
            assert item.card["policy_session_id"] == (sid if side else other_id)
            assert item.card["cwd"] == str(workspace.cwd)
            assert (await m.client.get(url.rstrip("/"), headers=m.headers)).json()[
                "data"
            ]["cards"] == [item.card]
            assert (
                await m.client.post(
                    url + item.card["request_id"],
                    headers=m.headers,
                    json={"decision": "session"},
                )
            ).status_code == 200
            if side:
                response = await task
                assert item.card["run_id"] in response.text
            else:
                await read_run_timeline(live, other_id, run)
            assert target.read_bytes() == b"two"
            assert {g.scope.session_id for g in registry.grants.values()} == {
                sid,
                other_id,
            }
            if mode == "side_delete":
                await m.db.delete_webchat_threads_by_parent_session(sid, creator=owner)
                assert {g.scope.session_id for g in registry.grants.values()} == {sid}
            elif mode == "side_route":
                await m.core.umop_config_router.update_route(umo, "replacement")
                await m.core.umop_config_router.delete_route(umo)
                assert not registry.grants
            else:
                fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.WORKSPACE)
                assert {g.scope.session_id for g in registry.grants.values()} == (
                    set() if side else {other_id}
                )
            registry.invalidate(session_id=other_id, reason="test complete")
    finally:
        registry.invalidate(session_id=sid, reason="test complete")
        fs_access.clear_mode_for_umo(umo)
        await live.aclose()
