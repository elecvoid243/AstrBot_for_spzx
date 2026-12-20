"""Verify PTC process approvals through WebChat, V8 and native Windows execution."""

import asyncio
import json
import re
import sys
import time

import pytest

from astrbot.core.computer.computer_client import (
    get_local_booter,
    shutdown_local_booter,
)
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
@pytest.mark.parametrize(
    "case",
    [
        "early",
        "limit",
        "timeout",
        "cancel",
        "stop",
        "expire",
        "python",
        "python_timeout",
        "shell",
    ],
)
async def test_ptc_approval_limits(messaging, tmp_path, monkeypatch, case):
    from astrbot.core.ptc.runtime import PtcRuntime
    from astrbot.core.tools import file_approval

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
        computer_use_local_shell="powershell",
        file_tool_mode="legacy",
        file_access_default_mode="readonly",
    )
    cfg.setdefault("agent_runner", {}).setdefault("config", {}).setdefault(
        "misc", {}
    ).update(ptc_enabled=True, tool_schema_mode="full")
    cwd = (await resolve_run_workspace(umo, m.db)).cwd
    marker = tmp_path / "finished"
    write = "tools.write_file({path:'queued.txt',content:'bad'})"
    operation = write
    if case.startswith("python"):
        args = {
            "code": f"import time;time.sleep(2);open({str(marker)!r},'w').close();print('finished-ok')",
            "timeout": 1 if case == "python_timeout" else 6,
            "full_access": True,
            "justification": "test",
        }
        operation = f"tools.python({json.dumps(args)})"
    if case == "shell":
        args = {
            "command": "Write-Output ready; Start-Sleep -Seconds 30",
            "timeout": 4,
            "yield_time_ms": 0,
            "full_access": True,
            "justification": "test",
        }
        operation = f"tools.shell({json.dumps(args)})"
    code = f"await Promise.all([{operation},{write}]);"
    if case in ("early", "limit"):
        from astrbot.core.ptc import tool

        check = tool._denial_reason

        async def slow_check(*args):
            await asyncio.sleep(0.025)
            return await check(*args)

        monkeypatch.setattr(tool, "_denial_reason", slow_check)
        code = f"{write}; await new Promise(resolve => setTimeout(resolve, 5));"
        if case == "limit":
            code += f"for(let i=0;i<128;i++) {write};"
    if case == "expire":
        monkeypatch.setattr(file_approval, "APPROVAL_SECONDS", 0.3)
    if case == "python":
        from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor

        execute = FunctionToolExecutor._execute_local

        def timed(tool, run_context, **kwargs):
            # Two seconds of work fit only if teardown is not charged.
            kwargs["tool_call_timeout"] = 2.7
            return execute(tool, run_context, **kwargs)

        monkeypatch.setattr(FunctionToolExecutor, "_execute_local", staticmethod(timed))

    # Hold the worker teardown at the point where the operation is still parked.
    parked = asyncio.Event()
    stop = PtcRuntime._stop_worker
    workers = []

    async def observe(self):
        process = self.process
        await stop(self)
        if process:
            workers.append(process)
            if case == "python":
                await asyncio.sleep(1)
            if case in ("timeout", "cancel") and not parked.is_set():
                parked.set()
                await asyncio.Event().wait()

    monkeypatch.setattr(PtcRuntime, "_stop_worker", observe)

    async def respond(kwargs):
        if len(provider.calls) == 1:
            return tool_call(
                "run_code", {"description": "test", "code": code, "timeout_ms": 2000}
            )
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "test")
        if case in ("timeout", "cancel"):
            await asyncio.wait_for(parked.wait(), 3)
            if case == "cancel":
                await m.service.stop_session(owner, sid)
        discarded = case in ("early", "limit", "timeout", "cancel")
        if case in ("early", "limit"):
            await wait_until(lambda: registry.pending or len(provider.calls) > 1)
            assert not registry.pending
        if not discarded:
            await wait_until(lambda: registry.pending or len(provider.calls) > 1)
            assert workers and workers[0].returncode is not None
            item = next(iter(registry.pending.values()))
            if case == "stop":
                await m.service.stop_session(owner, sid)
            if case in ("expire", "stop"):
                await wait_until(lambda: not registry.pending)
            else:
                assert 1795 < item.card["expires_at"] - time.time() <= 1800
                await asyncio.sleep(2.2)
            reply = await m.client.post(
                "/api/chat/file-approval/" + item.card["request_id"],
                headers=m.headers,
                json={"decision": "once"},
            )
            assert reply.status_code == (409 if case in ("expire", "stop") else 200)
        frames = await read_run_timeline(live, sid, run)
        cards = [f["data"] for f in frames if f["type"] == "file_approval"]
        assert not registry.pending and not (cwd / "queued.txt").exists()
        assert marker.exists() == (case == "python")
        assert not any(
            "PtcRuntime._exchange.<locals>.run_call" in t.get_coro().__qualname__
            for t in asyncio.all_tasks()
        )
        if discarded:
            assert not cards
        if case in ("cancel", "stop"):
            return
        result = str(provider.calls[1])
        expected = {
            "early": "unfinished",
            "limit": "Exceeded 128",
            "timeout": "program timed out",
            "expire": "decision=expired",
            "python": "finished-ok",
            "python_timeout": "Execution timed out",
            "shell": "session_id",
        }
        assert expected[case] in result, result[-1300:]
        if case == "shell":
            session = re.search(r'"session_id": "([^"]+)"', result).group(1)
            shell = get_local_booter().shell
            params = {
                "owner_id": umo,
                "requester_id": owner,
                "requester_is_admin": True,
                "session_id": session,
            }
            await asyncio.sleep(1.4)
            assert (await shell.poll_session(**params))["status"] == "running"
            await asyncio.sleep(3)
            assert (await shell.poll_session(**params))["status"] == "timed_out"
    finally:
        registry.invalidate(session_id=sid, reason="test cleanup")
        await live.aclose()
        await shutdown_local_booter()
