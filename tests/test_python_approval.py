"""End-to-end one-time file approval through an owned ChatUI session."""

import sys
from types import SimpleNamespace

import psutil
import pytest

from astrbot.builtin_stars.builtin_commands.commands.file_access import (
    FileAccessCommands,
)
from astrbot.core.computer.process_sandbox.base import (
    SandboxSpec,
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
    "action",
    [
        "readonly",
        "host-deny",
        "host-tighten",
        "reuse",
        "revoke",
        "host-failure",
        "host-readonly",
        "workspace",
        "deny",
        "replace",
        "failure",
        "tighten",
        "ordinary",
        "full",
    ],
)
async def test_python_approval(messaging, tmp_path, action):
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
        file_access_default_mode="workspace"
        if not host and action in ("workspace", "tighten", "ordinary")
        else "full"
        if action == "full"
        else "readonly",
    )
    cwd = (await resolve_run_workspace(umo, m.db)).cwd
    output = tmp_path / "export"
    output.mkdir()
    from astrbot.core.computer.process_sandbox.windows_acl_temporary import _security

    before = _security(output)
    target = (cwd if action == "ordinary" else output) / "report"
    other = tmp_path / "unexpected"
    code = f"from pathlib import Path\nwith Path({str(target)!r}).open('a') as f: f.write('ok')\n"
    if action in ("tighten", "revoke"):
        code = f"""import time, subprocess, sys, pathlib
p=subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(15)'])
pathlib.Path({str(target)!r}).write_text(str(p.pid))
time.sleep(15)
"""
    elif host and action == "failure":
        code += "raise PermissionError(5)"
    elif action in ("failure", "ordinary"):
        code += f"print('export completed')\nPath({str(other)!r}).touch()"
    elif action != "full":
        code += f"""for path in [Path({str(other)!r}), Path('workspace-result')]:
    try:
        path.touch()
    except PermissionError:
        pass
"""

    async def respond(kwargs):
        if len(provider.calls) == 1 or (
            ((host and action == "readonly") or action == "reuse")
            and len(provider.calls) == 2
        ):
            return tool_call(
                "astrbot_execute_python",
                {"code": code}
                if action == "ordinary"
                else {
                    "code": code,
                    **(
                        {"full_access": True}
                        if host
                        else {"writable_roots": [str(output)]}
                    ),
                    "justification": "Export report",
                },
            )
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "Export")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        if action in ("ordinary", "full"):
            assert not registry.pending
            await read_run_timeline(live, sid, run)
            assert target.read_text() == "ok"
            assert not other.exists()
            if action == "ordinary":
                for marker in (
                    "export completed",
                    "PermissionError",
                    "Exit code 1",
                    "writable_roots",
                ):
                    assert marker in str(provider.calls[-1])
            return
        assert registry.pending, str(provider.calls)[-1500:]
        item = next(iter(registry.pending.values()))
        assert not target.exists()
        assert item.card["details"]["command"] == code
        assert item.card["details"]["writable_roots"] == ([] if host else [str(output)])
        if host:
            assert item.card["details"]["full_access"] and not item.card["reusable"]
            response = await m.client.post(
                "/api/chat/file-approval/" + item.card["request_id"],
                headers=m.headers,
                json={"decision": "session"},
            )
            assert response.status_code != 200
        if action == "replace":
            output.rename(tmp_path / "old")
            output.mkdir()
        decision = await m.client.post(
            "/api/chat/file-approval/" + item.card["request_id"],
            headers=m.headers,
            json={
                "decision": "deny"
                if action == "deny"
                else "session"
                if action in ("reuse", "revoke")
                else "once"
            },
        )
        if action != "replace":
            assert decision.status_code == 200, decision.text
        if action == "revoke":
            await wait_until(lambda: target.exists() and target.stat().st_size)
            pid = int(target.read_text())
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
            assert response.status_code == 200, response.text
            assert not psutil.pid_exists(pid)
        if action == "tighten":
            await wait_until(lambda: target.exists() and target.stat().st_size)
            pid = int(target.read_text())
            assert psutil.pid_exists(pid)
            if host:
                from astrbot.core.tools import fs_access

                fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.FULL)
            await FileAccessCommands(m.context).set_mode(
                SimpleNamespace(unified_msg_origin=umo, set_result=lambda result: None),
                "workspace" if host else "readonly",
            )
            await wait_until(lambda: not psutil.pid_exists(pid))
        if host and action == "readonly":
            await wait_until(
                lambda: any(key != item.card["request_id"] for key in registry.pending)
            )
            second = next(iter(registry.pending.values()))
            assert second.card["details"] == item.card["details"]
            assert target.read_text() == "ok"
            decision = await m.client.post(
                "/api/chat/file-approval/" + second.card["request_id"],
                headers=m.headers,
                json={"decision": "deny"},
            )
            assert decision.status_code == 200
        await read_run_timeline(live, sid, run)
        if action != "replace":
            assert _security(output) == before
        if action in ("tighten", "revoke"):
            assert item.card["execution"] == "failed"
            return
        assert other.exists() == (host and action == "readonly")
        assert (cwd / "workspace-result").exists() == (
            action == "workspace" or (host and action == "readonly")
        )
        if action in ("deny", "replace"):
            assert not target.exists()
        else:
            assert target.exists(), str(provider.calls)[-1600:]
            assert target.read_text() == ("okok" if action == "reuse" else "ok")
            if action == "failure":
                assert item.card["execution"] == "failed"
                assert "Exit code 1" in str(provider.calls[-1])
                if not host:
                    assert "writable_roots" in str(provider.calls[-1])
                assert "PermissionError" in str(provider.calls[-1])
    finally:
        registry.invalidate(session_id=sid, reason="test cleanup")
        await live.aclose()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only approvals")
def test_directory_replaced_before_native_pin(tmp_path):
    from astrbot.core.computer.process_sandbox.windows_acl import (
        SandboxUnavailableError,
    )
    from astrbot.core.computer.process_sandbox.windows_acl_temporary import (
        temporary_access,
    )

    root = tmp_path / "export"
    root.mkdir()
    info = root.stat()
    spec = SandboxSpec(
        workspace=tmp_path,
        workspace_writable=False,
        temporary_writable_roots=(root,),
        temporary_root_identities=((info.st_dev, info.st_ino),),
    )
    root.rename(tmp_path / "old")
    root.mkdir()
    with (
        pytest.raises(SandboxUnavailableError, match="Temporary root changed"),
        temporary_access(spec, "1234567890abcdef1234567890abcdef"),
    ):
        pytest.fail("Replaced directory granted")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "roots,reason", [([], "export"), (["logs"], "export"), (None, " ")]
)
async def test_invalid_full_access_request(roots, reason):
    from astrbot.core.tools.computer_tools.process_approval import approve_process

    with pytest.raises(PermissionError):
        async with approve_process(
            None,
            None,
            None,
            cwd=None,
            command="print(1)",
            parameters={},
            timeout=30,
            writable_roots=roots,
            justification=reason,
            full_access=True,
        ):
            pytest.fail("Invalid request reached the launcher")
