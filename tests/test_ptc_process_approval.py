"""Verify PTC process approvals through WebChat, V8 and native Windows execution."""

import json
import re
import sys

import pytest

from astrbot.core.computer.computer_client import shutdown_local_booter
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
    ("name", "host", "changed"),
    [
        ("shell", False, False),
        ("shell", True, False),
        ("python", False, False),
        ("python", True, False),
        ("python", True, True),
    ],
)
async def test_ptc_process_approval(messaging, tmp_path, name, host, changed):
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
        file_access_default_mode="readonly",
    )
    cfg.setdefault("agent_runner", {}).setdefault("config", {}).setdefault(
        "misc", {}
    ).update(ptc_enabled=True, tool_schema_mode="full")
    cwd = (await resolve_run_workspace(umo, m.db)).cwd
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    marker = allowed / "count"
    args = {
        "justification": "Export",
        **({"full_access": True} if host else {"writable_roots": [str(allowed)]}),
    }
    background = name == "shell" and host
    if name == "shell":
        command = f"Add-Content -LiteralPath '{marker}' -Encoding ascii -Value mark; Write-Output ready; "
        command += "Start-Sleep -Seconds 30" if background else "exit 7"
        args.update(command=command, yield_time_ms=0 if background else 10000)
    else:
        command = (
            f"with open({str(marker)!r},'a') as f: f.write('mark\\n')\nprint('ready')"
        )
        args.update(code=command, timeout=20)

    async def respond(kwargs):
        if len(provider.calls) == 1 or (
            name == "python" and not host and len(provider.calls) == 2
        ):
            code = f"await Promise.all([tools.{name}({json.dumps(args)}),tools.{name}({json.dumps(args)})]);"
        elif background and len(provider.calls) == 2:
            session = re.search(
                r'"session_id": "([^"]+)"', str(provider.calls[-1])
            ).group(1)
            code = f"""
            const session_id={json.dumps(session)};
            const poll=await tools.shell_session({{action:"poll",session_id,yield_time_ms:2000}});
            const errors=[];
            for(const action of ["write","write_line"]){{
              try{{await tools.shell_session({{action,session_id,chars:"echo no"}})}}catch(e){{errors.push(e.code)}}
            }}
            const stop=await tools.shell_session({{action:"terminate",session_id}});
            return [poll.status, poll.stdout, errors,stop.session_closed ? "terminated-ok" : "open"];
            """
        else:
            return LLMResponse(role="assistant", completion_text="done")
        response = tool_call("run_code", {"description": "test", "code": code})
        response.tools_call_ids = [f"program-{len(provider.calls)}"]
        return response

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "export")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        assert len(registry.pending) == 1, str(provider.calls)[-1300:]
        assert not marker.exists()
        card = next(iter(registry.pending.values())).card
        assert card["run_id"] == run and card["ptc_subcall_id"].endswith(":1")
        assert card["cwd"] == str(cwd) and card["operation"] == name
        assert card["tool"] == f"astrbot_execute_{name}"
        assert card["reusable"] == (not host)
        details = card["details"]
        assert details["command"] == command and details["timeout"] == args.get(
            "timeout"
        )
        assert details["full_access"] == host and details["writable_roots"] == args.get(
            "writable_roots", []
        )
        if changed:
            cfg["provider_settings"]["computer_use_runtime"] = "sandbox"
        reply = await m.client.post(
            "/api/chat/file-approval/" + card["request_id"],
            headers=m.headers,
            json={"decision": "once"},
        )
        assert reply.status_code == (409 if changed else 200), reply.text
        if name == "python" and not host:
            await wait_until(
                lambda: (
                    any(k != card["request_id"] for k in registry.pending)
                    or len(provider.calls) > 2
                )
            )
            followup = next(iter(registry.pending.values())).card
            assert followup["ptc_subcall_id"] != card["ptc_subcall_id"]
            reply = await m.client.post(
                "/api/chat/file-approval/" + followup["request_id"],
                headers=m.headers,
                json={"decision": "deny"},
            )
            assert reply.status_code == 200
        frames = await read_run_timeline(live, sid, run)
        result = str(provider.calls[1])
        assert (
            "run_code interrupted" in result and "Reviewed operation result:" in result
        ), result[-1500:]
        if changed:
            assert not marker.exists() and "decision=invalid" in result
            return
        assert marker.read_text().splitlines() == ["mark"], result[-1500:]
        if background:
            later = str(provider.calls[2])
            assert (
                "running" in later
                and "ready" in later
                and "terminated-ok" in later
                and later.count("PERMISSION_DENIED") >= 2
            ), later[-1500:]
        elif name == "shell":
            assert '"exit_code": 7' in result and "ready" in result
            assert "execution=failed" in result
        else:
            assert "ready" in result and '"success": true' in result, result[-1500:]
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
        assert traces[0]["status"] == "interrupted"
        reviewed, queued = traces[0]["subcalls"]
        assert reviewed["approval"] == "once" and queued["status"] == "not_started"
        assert reviewed["status"] == (
            "failed" if name == "shell" and not background else "completed"
        )
        assert not registry.pending
    finally:
        registry.invalidate(session_id=sid, reason="test cleanup")
        await live.aclose()
        await shutdown_local_booter()
