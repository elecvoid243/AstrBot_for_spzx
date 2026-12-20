"""Exercise local Shell approval through ChatUI and the native Windows sandbox."""

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.computer.computer_client import (
    shutdown_local_booter,
    shutdown_local_execution_for_owner,
)
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.tools import fs_access
from astrbot.core.tools.computer_tools.shell import ShellSessionTool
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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory approval")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        "startup-revoke",
        "failed-revoke",
        "session",
        "host-exit",
        "host-timeout",
        "host-terminate",
        "host-tighten",
        "exit",
        "timeout",
        "terminate",
        "interrupt",
        "tighten",
    ],
)
async def test_approved_shell(messaging, tmp_path, action, monkeypatch):
    from astrbot.core.computer.process_sandbox.windows_acl_temporary import _security

    host = action.startswith("host-")
    action = action.removeprefix("host-")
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
        file_access_default_mode="workspace"
        if action == "tighten" and not host
        else "readonly",
    )
    cwd = (await resolve_run_workspace(umo, m.db)).cwd
    allowed = tmp_path / "allowed"
    denied = tmp_path / "denied"
    for folder in (allowed, denied):
        folder.mkdir()
        (folder / "delete.txt").touch()

    original_acl = _security(allowed)
    command = "Start-Sleep -Seconds 30"
    if action == "startup-revoke":
        command = f"Set-Content -LiteralPath '{allowed / 'count'}' -Value unexpected"
    if action == "exit":
        command = (
            f"Start-Sleep -Milliseconds 300; Add-Content -LiteralPath '{allowed / 'count'}' -Encoding ascii -Value $env:MARK; "
            f"Remove-Item -LiteralPath '{allowed / 'delete.txt'}'; "
            f"Set-Content -LiteralPath '{denied / 'count'}' -Value NO; "
            f"Remove-Item -LiteralPath '{denied / 'delete.txt'}'; "
            "Write-Output 'finished'; exit 7"
        )
    args = {
        "command": command,
        "env": {"MARK": "once"},
        "yield_time_ms": 0,
        **({"full_access": True} if host else {"writable_roots": [str(allowed)]}),
        "justification": "Export",
    }
    if action == "timeout":
        args["timeout"] = 1

    async def respond(kwargs):
        if len(provider.calls) == 1 or (
            action == "session" and len(provider.calls) % 2
        ):
            return tool_call("astrbot_execute_shell", args)
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "Run command")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        assert registry.pending, str(provider.calls)[-1300:]
        card = next(iter(registry.pending.values())).card
        details = card["details"]
        assert details["command"] == command and details["timeout"] == args.get(
            "timeout"
        )
        assert details["parameters"]["env"] == args["env"]
        assert details["writable_roots"] == ([] if host else [str(allowed)])
        if host:
            assert details["full_access"] and not card["reusable"]
        assert str(cwd) == card["cwd"]
        if action == "timeout":
            await asyncio.sleep(1.1)
        assert not (allowed / "count").exists()
        if action == "startup-revoke":
            create = asyncio.create_subprocess_exec
            suspended = asyncio.Event()
            release = asyncio.Event()

            async def pause_launch(*argv, **kwargs):
                process = await create(*argv, **kwargs)
                if kwargs.get("creationflags", 0) & 4:
                    suspended.set()
                    await asyncio.wait_for(release.wait(), 10)
                return process

            monkeypatch.setattr(asyncio, "create_subprocess_exec", pause_launch)
        response = await m.client.post(
            "/api/chat/file-approval/" + card["request_id"],
            headers=m.headers,
            json={
                "decision": "session"
                if action in ("startup-revoke", "failed-revoke", "session")
                else "once"
            },
        )
        assert response.status_code == 200, response.text
        if action == "startup-revoke":
            await asyncio.wait_for(suspended.wait(), 10)
            grant_id = next(
                key
                for key, grant in registry.grants.items()
                if grant.scope.origin == umo
            )
            response = await m.client.delete(
                "/api/chat/file-grants/" + grant_id,
                params={"umo": umo},
                headers=m.headers,
            )
            release.set()
            assert response.status_code == 200
            await read_run_timeline(live, sid, run)
            assert not (allowed / "count").exists()
            assert _security(allowed) == original_acl
            assert card["execution"] == "failed"
            return
        await read_run_timeline(live, sid, run)
        context = ContextWrapper(
            context=SimpleNamespace(context=m.context, event=m.events[0]),
            tool_call_timeout=30,
        )
        tool = ShellSessionTool()
        sessions = json.loads(await tool.call(context, "list"))["sessions"]
        assert len(sessions) == 1, str(provider.calls)[-1200:]
        session_id = sessions[0]["session_id"]
        assert session_id in str(provider.calls[-1])
        if action == "failed-revoke":
            from astrbot.core.computer.process_sandbox import windows_job

            grant_id = next(
                key
                for key, grant in registry.grants.items()
                if grant.scope.origin == umo
            )
            with monkeypatch.context() as patch:
                patch.setattr(windows_job, "_TerminateJob", lambda *_: False)
                response = await m.client.delete(
                    "/api/chat/file-grants/" + grant_id,
                    params={"umo": umo},
                    headers=m.headers,
                )
                assert response.status_code == 409, response.text
                assert grant_id not in registry.grants
                assert (
                    json.loads(await tool.call(context, "list"))["sessions"][0][
                        "status"
                    ]
                    == "running"
                )
            action = "terminate"
        if action == "session":
            first = next(
                key
                for key, grant in registry.grants.items()
                if grant.scope.origin == umo
            )
            args["justification"] = "Repeat"
            run = await start_chat(m, sid, "Again")
            await read_run_timeline(live, sid, run)
            assert len(json.loads(await tool.call(context, "list"))["sessions"]) == 2
            for change in [
                {"timeout": 10},
                {"yield_time_ms": 10},
                {"command": command + "; echo changed"},
                {"writable_roots": [str(denied)]},
                {"env": {"MARK": "changed"}},
            ]:
                before = args.copy()
                args.update(change)
                run = await start_chat(m, sid, "Changed")
                await wait_until(lambda: registry.pending)
                request_id = next(iter(registry.pending))
                decision = await m.client.post(
                    "/api/chat/file-approval/" + request_id,
                    headers=m.headers,
                    json={"decision": "session" if "env" in change else "deny"},
                )
                assert decision.status_code == 200
                await read_run_timeline(live, sid, run)
                args.clear()
                args.update(before)
            response = await m.client.get(
                "/api/chat/file-grants", params={"umo": umo}, headers=m.headers
            )
            assert len(response.json()["data"]) == 2
            response = await m.client.delete(
                "/api/chat/file-grants/" + first, params={"umo": umo}, headers=m.headers
            )
            assert response.status_code == 200, response.text
            jobs = json.loads(await tool.call(context, "list"))["sessions"]
            assert len([j for j in jobs if j["status"] == "running"]) == 1, jobs
            assert _security(allowed) != original_acl
            registry.invalidate(session_id=sid, reason="worktree changed")
            run = await start_chat(m, sid, "New workspace")
            await wait_until(lambda: registry.pending)
            response = await m.client.post(
                "/api/chat/file-approval/" + next(iter(registry.pending)),
                headers=m.headers,
                json={"decision": "session"},
            )
            assert response.status_code == 200
            await read_run_timeline(live, sid, run)
            latest = next(
                key
                for key, grant in registry.grants.items()
                if grant.scope.origin == umo
            )
            response = await m.client.delete(
                "/api/chat/file-grants/" + latest,
                params={"umo": umo},
                headers=m.headers,
            )
            assert response.status_code == 200
            jobs = json.loads(await tool.call(context, "list"))["sessions"]
            assert len([j for j in jobs if j["status"] == "running"]) == 1, jobs
            fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.FULL)
            fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.WORKSPACE)
            fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.FULL)
            await shutdown_local_execution_for_owner(umo)
            assert _security(allowed) == original_acl
            return
        if host:
            assert sessions[0]["sandboxed"] is False
            if action == "tighten":
                fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.FULL)
        for operation in ("write", "write_line"):
            assert "do not accept input" in await tool.call(
                context, operation, session_id, chars="echo no"
            )
        if action == "tighten":
            await m.db.insert_preference_or_update(
                "chat_workspace", sid, "active_worktree", {"path": "changed"}
            )
            assert (
                json.loads(await tool.call(context, "list"))["sessions"][0]["status"]
                == "running"
            )
            fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.READONLY)
            await shutdown_local_execution_for_owner(umo)
            assert not json.loads(await tool.call(context, "list"))["sessions"]
            assert _security(allowed) == original_acl
            return
        if host and action == "terminate":
            from astrbot.core.computer.process_sandbox import windows_job

            with monkeypatch.context() as patch:
                patch.setattr(windows_job, "_TerminateJob", lambda *_: False)
                error = await tool.call(context, "terminate", session_id)
                assert "TerminateJobObject" in error
                status = json.loads(await tool.call(context, "list"))["sessions"][0]
                assert status["status"] == "running" and status["exit_code"] is None
        operation = action if action in ("interrupt", "terminate") else "poll"
        output = ""
        for _ in range(6):
            result = json.loads(
                await tool.call(context, operation, session_id, yield_time_ms=2000)
            )
            output += result["stdout"]
            if result["session_closed"]:
                break
            operation = "poll"
        assert result["session_closed"], result
        assert _security(allowed) == original_acl
        if action == "exit":
            assert result["exit_code"] == 7 and "finished" in output
            assert (allowed / "count").read_text().splitlines() == ["once"]
            assert not (allowed / "delete.txt").exists()
            assert (denied / "count").exists() == host
            assert (denied / "delete.txt").exists() != host
        elif action == "timeout":
            assert result["status"] == "timed_out"
    finally:
        registry.invalidate(session_id=sid, reason="test cleanup")
        await live.aclose()
        await shutdown_local_booter()
        fs_access.clear_mode_for_umo(umo)
