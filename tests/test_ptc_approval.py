"""End-to-end one-time file approval through an owned ChatUI session."""

import json
import sys

import pytest

from astrbot.core.provider.entities import LLMResponse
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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only approvals")
@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["once", "deny", "changed", "session"])
async def test_ptc_approval(messaging, decision, monkeypatch):
    from astrbot.core.ptc.runtime import PtcRuntime

    m = messaging
    m.headers = {"Authorization": f"Bearer {m.admin['token']}"}
    owner = m.admin["resource_owner"]
    sid = (await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{owner}!{sid}"
    cfg = m.core.astrbot_config
    cfg["admins_id"] = [owner]
    cfg["provider_settings"].update(
        computer_use_runtime="local",
        file_tool_mode="legacy",
        file_access_default_mode="readonly" if decision == "session" else "workspace",
    )
    cfg.setdefault("agent_runner", {}).setdefault("config", {}).setdefault(
        "misc", {}
    ).update(ptc_enabled=True, tool_schema_mode="full")
    cwd = (await resolve_run_workspace(umo, m.db)).cwd
    target = (cwd if decision == "session" else cwd.parent) / f"{sid}.txt"
    path = json.dumps(str(target))
    before = (
        ""
        if decision == "session"
        else """
        for (let n=1;n<=5;n++) await tools.write_file({path:n+'.txt',content:'kept'});
    """
    )
    programs = [
        "state.n=1;",
        before
        + """
        state.n=2;
        try {
            await Promise.all([
                tools.write_file({path:TARGET,content:'reviewed'}),
                tools.write_file({path:'queued.txt',content:'bad'})
            ]);
        } catch(e) {await tools.write_file({path:'caught.txt',content:'bad'});}
        """.replace("TARGET", path),
        (
            "await tools.write_file({path:TARGET,content:'reuse'});".replace(
                "TARGET", path
            )
            if decision == "session"
            else ""
        )
        + "return 'previous='+state.n;",
    ]
    stopped = []
    stop = PtcRuntime._stop_worker

    async def observe(self):
        process = self.process
        await stop(self)
        if process:
            stopped.append(process.returncode)

    monkeypatch.setattr(PtcRuntime, "_stop_worker", observe)

    async def respond(kwargs):
        if decision == "session" and len(provider.calls) == 3:
            # Recreate the same absent file. Overwrites cannot reuse a create grant.
            assert target.read_text() == "reviewed"
            target.unlink()
        if programs:
            response = tool_call(
                "run_code", {"description": "test", "code": programs.pop(0)}
            )
            response.tools_call_ids = [f"program-{len(provider.calls)}"]
            return response
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "write")
        await wait_until(lambda: registry.pending or len(provider.calls) > 2)
        assert registry.pending, str(provider.calls)[-2000:]
        item = next(iter(registry.pending.values()))
        assert stopped and stopped[-1] is not None
        assert item.card["run_id"] == run
        assert item.card["ptc_subcall_id"].endswith(
            ":1" if decision == "session" else ":6"
        )
        assert not target.exists()
        if decision != "session":
            assert all((cwd / f"{n}.txt").read_text() == "kept" for n in range(1, 6))
            # A replay would overwrite this independent change.
            (cwd / "1.txt").write_text("changed after interruption")
        if decision == "changed":
            target.write_text("unrelated")
        reply = await m.client.post(
            "/api/chat/file-approval/" + item.card["request_id"],
            headers=m.headers,
            json={"decision": "once" if decision == "changed" else decision},
        )
        assert reply.status_code == (409 if decision == "changed" else 200), reply.text
        frames = await read_run_timeline(live, sid, run)
        assert not (cwd / "queued.txt").exists()
        assert not (cwd / "caught.txt").exists()
        if decision != "session":
            assert (cwd / "1.txt").read_text() == "changed after interruption"
        if decision == "deny":
            assert not target.exists()
        else:
            assert (
                target.read_text()
                == {"once": "reviewed", "session": "reuse", "changed": "unrelated"}[
                    decision
                ]
            )
        assert "previous=1" in str(provider.calls[-1]), str(provider.calls[-1])[-1500:]
        assert "run_code interrupted" in str(provider.calls[2])
        assert "decision=" + item.card["decision"] in str(provider.calls[2])
        assert "Reviewed operation result:" in str(provider.calls[2])
        if decision in ("once", "session"):
            assert '"kind": "created"' in str(provider.calls[2])
        history = [
            await m.db.get_platform_message_history_by_id(f["data"]["id"])
            for f in frames
            if f["type"] == "message_saved"
        ]
        traces = [
            tool["ptc"]
            for row in history
            for part in row.content["message"]
            for tool in part.get("tool_calls", [])
            if "ptc" in tool
        ]
        assert [trace["status"] for trace in traces] == [
            "completed",
            "interrupted",
            "completed",
        ]
        calls = {call["id"]: call for call in traces[1]["subcalls"]}
        reviewed = calls[item.card["ptc_subcall_id"]]
        assert reviewed["approval"] == item.card["decision"]
        assert reviewed["status"] == (
            "completed" if decision in ("once", "session") else "not_started"
        )
        assert any(
            call["status"] == "not_started" and call["args"]["path"] == "queued.txt"
            for call in calls.values()
        )
    finally:
        await live.aclose()
        registry.grants.clear()
