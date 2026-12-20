"""Check pending and running ChatUI calls across a real Git worktree activation."""

import sys

import pytest

from astrbot.core.computer.computer_client import (
    get_local_booter,
    shutdown_local_booter,
)
from astrbot.core.provider.entities import LLMResponse
from astrbot.core.tools import fs_access
from astrbot.core.tools.file_approval import registry
from astrbot.core.workspace import resolve_run_workspace
from tests.test_chat_session_messages import (
    ControlledProvider,
    read_run_timeline,
    start_chat,
    tool_call,
    wait_until,
)
from tests.test_chat_session_messages import account_dashboard as account_dashboard
from tests.test_chat_session_messages import fake_core_lifecycle as fake_core_lifecycle
from tests.test_chat_session_messages import messaging as messaging
from tests.test_chat_session_messages import ordinary_chat as ordinary_chat
from tests.test_native_worktrees import ACTIVATE, WORKSPACE
from tests.test_native_worktrees import trees as trees


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory approval")
@pytest.mark.asyncio
@pytest.mark.parametrize("tighten", [False, True])
async def test_worktree_switch_with_pending_request_and_running_shell(
    messaging, trees, tighten
):
    from astrbot.core.computer.process_sandbox.windows_acl_temporary import _security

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
        file_access_default_mode="workspace" if tighten else "readonly",
    )
    main, feature, _, other = trees
    old, new = main / "app", feature / "app"
    response = await m.client.post(
        WORKSPACE, headers=m.headers, json={"umo": umo, "directory": str(old)}
    )
    assert response.json()["status"] == "ok", response.text
    approved = other / "app" if tighten else old
    acl = _security(approved)
    command = (
        "New-Item started -ItemType File; "
        "while (!(Test-Path resume)) { Start-Sleep -Milliseconds 100 }; "
        "Add-Content finished -Value once -Encoding ascii"
    )

    async def respond(kwargs):
        if len(provider.calls) in (1, 3):
            return tool_call(
                "astrbot_execute_shell",
                {
                    "command": command
                    if len(provider.calls) == 1
                    else "New-Item unexpected -ItemType File",
                    "yield_time_ms": 0,
                    "timeout": 30,
                    "writable_roots": [str(approved)],
                    "justification": "Export",
                },
            )
        return LLMResponse(role="assistant", completion_text="done")

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    try:
        run = await start_chat(m, sid, "Start export")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        assert registry.pending, str(provider.calls)[-1200:]
        url = "/api/chat/file-approval/"
        response = await m.client.post(
            url + next(iter(registry.pending)),
            headers=m.headers,
            json={"decision": "session"},
        )
        assert response.status_code == 200, response.text
        await read_run_timeline(live, sid, run)
        await wait_until((old / "started").exists)
        assert _security(approved) != acl
        assert any(grant.scope.origin == umo for grant in registry.grants.values())
        run = await start_chat(m, sid, "Another operation")
        await wait_until(lambda: registry.pending)
        card = next(iter(registry.pending.values())).card
        response = await m.client.post(
            ACTIVATE, headers=m.headers, json={"umo": umo, "path": str(feature)}
        )
        assert response.json()["status"] == "ok", response.text
        assert (await resolve_run_workspace(umo, m.db)).cwd == new.resolve()
        assert not any(grant.scope.origin == umo for grant in registry.grants.values())
        assert card["decision"] == "invalid"
        late = await m.client.post(
            url + card["request_id"], headers=m.headers, json={"decision": "once"}
        )
        assert late.status_code == 409
        await read_run_timeline(live, sid, run)
        if tighten:
            shell = get_local_booter().shell
            auth = {"owner_id": umo, "requester_id": owner, "requester_is_admin": True}
            assert (await shell.list_sessions(**auth))["sessions"][0][
                "status"
            ] == "running"
            response = await m.client.post(
                "/api/v1/chat/file-access-mode",
                headers=m.headers,
                json={"umo": umo, "mode": "readonly"},
            )
            assert response.json()["status"] == "ok", response.text
            assert not (await shell.list_sessions(**auth))["sessions"]
        (old / "resume").touch()
        if not tighten:
            await wait_until((old / "finished").exists)
        await wait_until(lambda: _security(approved) == acl)
        if tighten:
            assert not (old / "finished").exists()
        else:
            assert (old / "finished").read_text().splitlines() == ["once"]
        assert not (new / "finished").exists()
        assert not any((folder / "unexpected").exists() for folder in (old, new))
    finally:
        registry.invalidate(session_id=sid, reason="test cleanup")
        await live.aclose()
        await shutdown_local_booter()
        fs_access.clear_mode_for_umo(umo)
