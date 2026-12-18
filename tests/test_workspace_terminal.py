"""Core terminal page APIs through the production Dashboard."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest

from astrbot.core import terminal_session
from astrbot.core.computer import computer_client
from astrbot.core.computer.booters.local import LocalShellComponent
from astrbot.core.terminal_session import TerminalSessionManager
from astrbot.core.workspace import resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat
from tests.test_multi_user_runtime import ASGIStream
from tests.test_native_worktrees import trees as trees

START = "/api/v1/chat/terminal/start"
STREAM = "/api/v1/chat/terminal/stream"
INPUT = "/api/v1/chat/terminal/input"
INTERRUPT = "/api/v1/chat/terminal/interrupt"
STOP = "/api/v1/chat/terminal/stop"
STATUS = "/api/v1/chat/terminal/status"
WORKSPACE = "/api/v1/chat/workspace"


@pytest.fixture(autouse=True)
def python_interactive_shell(monkeypatch, tmp_path):
    """Run the persistent shell as an interactive Python REPL in tests."""
    monkeypatch.setattr(
        terminal_session,
        "get_astrbot_system_tmp_path",
        lambda: str(tmp_path / "system-tmp"),
    )
    monkeypatch.setattr(
        TerminalSessionManager,
        "_resolve_argv",
        staticmethod(lambda shell, override: [sys.executable, "-i"]),
    )


def auth(account: dict) -> dict[str, str]:
    """Build the signed Dashboard header for an account."""
    return {"Authorization": f"Bearer {account['token']}"}


async def new_session(client, account: dict) -> tuple[str, str]:
    """Create an owned session and return its ID and exact ChatUI origin."""
    response = await client.get("/api/v1/chat/sessions/new", headers=auth(account))
    assert response.status_code == 200, response.text
    sid = response.json()["data"]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{account['resource_owner']}!{sid}"
    return sid, umo


async def wait_for_output(
    client, headers: dict[str, str], umo: str, session_id: str, marker: str
) -> dict:
    """Poll the status snapshot until the marker appears in stdout."""
    deadline = time.monotonic() + 15.0
    last = {}
    while time.monotonic() < deadline:
        response = await client.get(
            STATUS,
            headers=headers,
            params={"umo": umo, "session_id": session_id},
        )
        assert response.status_code == 200, response.text
        last = response.json()["data"]
        if marker in (last.get("stdout") or ""):
            return last
        await asyncio.sleep(0.2)
    raise AssertionError(f"marker {marker!r} not observed in {last!r}")


async def stop_terminal(client, headers: dict[str, str], umo: str, sid: str) -> None:
    """Stop an active terminal through the HTTP API if it still exists."""
    await client.post(STOP, headers=headers, json={"umo": umo, "session_id": sid})


@pytest.mark.asyncio
async def test_admin_terminal_lifecycle_stream_and_cleanup(ordinary_chat):
    """Administrators can start, stream, input, interrupt, stop and query."""
    client, server, _core, db, admin, _users = ordinary_chat
    headers = auth(admin)
    _sid, umo = await new_session(client, admin)
    workspace = (await resolve_run_workspace(umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)

    started = await client.post(
        START,
        headers=headers,
        json={"umo": umo, "shell": "powershell", "cwd": str(workspace)},
    )
    assert started.status_code == 200, started.text
    data = started.json()["data"]
    terminal_id = data["session_id"]
    assert terminal_id.startswith("term_")
    assert data["status"] == "running"
    assert Path(data["cwd"]).resolve() == workspace.resolve()
    try:
        empty_status = await client.get(STATUS, headers=headers, params={"umo": umo})
        assert empty_status.status_code == 200, empty_status.text
        assert empty_status.json()["data"]["session_id"] == terminal_id

        sent = await client.post(
            INPUT,
            headers=headers,
            json={
                "umo": umo,
                "session_id": terminal_id,
                "chars": "print('TERMINAL_HTTP_OK', flush=True)\n",
            },
        )
        assert sent.status_code == 200, sent.text
        snapshot = await wait_for_output(
            client, headers, umo, terminal_id, "TERMINAL_HTTP_OK"
        )
        assert snapshot["status"] == "running"

        stream_path = (
            f"{STREAM}?umo={quote(umo)}&session_id={quote(terminal_id)}&cursor=0"
        )
        async with ASGIStream(server.asgi_app, stream_path, admin["token"]) as stream:
            output_event = await stream.event("output")
            assert "TERMINAL_HTTP_OK" in str(output_event["data"])

        interrupted = await client.post(
            INTERRUPT,
            headers=headers,
            json={"umo": umo, "session_id": terminal_id},
        )
        assert interrupted.status_code == 200, interrupted.text
        assert interrupted.json()["data"]["status"] == "running"

        stopped = await client.post(
            STOP,
            headers=headers,
            json={"umo": umo, "session_id": terminal_id},
        )
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["data"]["status"] == "terminated"

        after = await client.get(STATUS, headers=headers, params={"umo": umo})
        assert after.status_code == 200, after.text
        assert after.json()["data"]["error"] == "no_session"
        for route, payload in (
            (INPUT, {"umo": umo, "session_id": terminal_id, "chars": "x\n"}),
            (INTERRUPT, {"umo": umo, "session_id": terminal_id}),
            (STOP, {"umo": umo, "session_id": terminal_id}),
        ):
            denied = await client.post(route, headers=headers, json=payload)
            assert denied.status_code == 403, denied.text
        denied_stream = await client.get(
            STREAM,
            headers=headers,
            params={"umo": umo, "session_id": terminal_id, "cursor": "0"},
        )
        assert denied_stream.status_code == 403, denied_stream.text
    finally:
        await stop_terminal(client, headers, umo, terminal_id)


@pytest.mark.asyncio
async def test_ordinary_account_is_denied_all_terminal_operations_without_spawn(
    ordinary_chat, monkeypatch
):
    """Ordinary accounts cannot use any terminal operation or spawn processes."""
    client, server, _core, db, admin, users = ordinary_chat
    user = users[0]
    user_headers = auth(user)
    _sid, user_umo = await new_session(client, user)
    workspace = (await resolve_run_workspace(user_umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)
    admin_headers = auth(admin)
    _admin_sid, admin_umo = await new_session(client, admin)
    terminal = server.asgi_app.state.services.workspace_terminal
    spawned: list[dict] = []
    original_start = terminal.manager.start

    async def spy_start(**kwargs):
        spawned.append(kwargs)
        return await original_start(**kwargs)

    monkeypatch.setattr(terminal.manager, "start", spy_start)
    # Start an admin terminal so the ordinary account has a real target ID.
    admin_started = await client.post(
        START,
        headers=admin_headers,
        json={"umo": admin_umo, "shell": "powershell"},
    )
    assert admin_started.status_code == 200, admin_started.text
    admin_terminal = admin_started.json()["data"]["session_id"]
    try:
        spawned.clear()
        denied_start = await client.post(
            START,
            headers=user_headers,
            json={"umo": user_umo, "shell": "powershell", "cwd": str(workspace)},
        )
        assert denied_start.status_code == 403, denied_start.text
        assert spawned == []
        assert await terminal.manager.owner_session(user_umo) is None
        for umo in (user_umo, admin_umo):
            for route, method, payload in (
                (
                    INPUT,
                    "post",
                    {
                        "umo": umo,
                        "session_id": admin_terminal,
                        "chars": "x\n",
                    },
                ),
                (INTERRUPT, "post", {"umo": umo, "session_id": admin_terminal}),
                (STOP, "post", {"umo": umo, "session_id": admin_terminal}),
            ):
                response = await getattr(client, method)(
                    route, headers=user_headers, json=payload
                )
                assert response.status_code == 403, response.text
            status = await client.get(STATUS, headers=user_headers, params={"umo": umo})
            assert status.status_code == 403, status.text
            stream = await client.get(
                STREAM,
                headers=user_headers,
                params={"umo": umo, "session_id": admin_terminal, "cursor": "0"},
            )
            assert stream.status_code == 403, stream.text
        assert (await terminal.manager.owner_session(admin_umo))["status"] == "running"
    finally:
        await stop_terminal(client, admin_headers, admin_umo, admin_terminal)


@pytest.mark.asyncio
async def test_terminal_requires_exact_origin_and_terminal_identifier(
    ordinary_chat, tmp_path: Path
):
    """Knowing another terminal ID does not grant cross-session or cross-account access."""
    client, server, _core, _db, admin, users = ordinary_chat
    user = users[0]
    admin_headers = auth(admin)
    user_headers = auth(user)
    _sid_a, umo_a = await new_session(client, admin)
    _sid_b, umo_b = await new_session(client, admin)
    _user_sid, user_umo = await new_session(client, user)
    started = await client.post(
        START,
        headers=admin_headers,
        json={"umo": umo_a, "shell": "powershell"},
    )
    assert started.status_code == 200, started.text
    terminal_id = started.json()["data"]["session_id"]
    terminal = server.asgi_app.state.services.workspace_terminal
    try:
        for headers, umo in (
            (admin_headers, umo_b),
            (admin_headers, user_umo),
            (user_headers, user_umo),
            (user_headers, umo_a),
        ):
            for route, payload in (
                (
                    INPUT,
                    {"umo": umo, "session_id": terminal_id, "chars": "x\n"},
                ),
                (INTERRUPT, {"umo": umo, "session_id": terminal_id}),
                (STOP, {"umo": umo, "session_id": terminal_id}),
            ):
                response = await client.post(route, headers=headers, json=payload)
                assert response.status_code == 403, response.text
            status = await client.get(
                STATUS,
                headers=headers,
                params={"umo": umo, "session_id": terminal_id},
            )
            assert status.status_code == 403, status.text
            stream = await client.get(
                STREAM,
                headers=headers,
                params={"umo": umo, "session_id": terminal_id, "cursor": "0"},
            )
            assert stream.status_code == 403, stream.text
        wrong_id = await client.post(
            STOP,
            headers=admin_headers,
            json={"umo": umo_a, "session_id": "term_missing"},
        )
        assert wrong_id.status_code == 403, wrong_id.text
        assert (await terminal.manager.owner_session(umo_a))["status"] == "running"
        outside = await client.post(
            START,
            headers=admin_headers,
            json={"umo": umo_b, "shell": "powershell", "cwd": str(tmp_path)},
        )
        assert outside.status_code == 403, outside.text
        assert await terminal.manager.owner_session(umo_b) is None
    finally:
        await stop_terminal(client, admin_headers, umo_a, terminal_id)


@pytest.mark.asyncio
async def test_terminal_start_directory_follows_project_and_active_worktree(
    ordinary_chat, trees
):
    """The shell starts only inside the owned project or active worktree directory."""
    client, server, _core, _db, admin, _users = ordinary_chat
    main, feature, _empty, other = trees
    headers = auth(admin)
    _sid, umo = await new_session(client, admin)
    workspace = await client.post(
        WORKSPACE,
        headers=headers,
        json={"umo": umo, "directory": str(main / "app")},
    )
    assert workspace.json()["status"] == "ok", workspace.text
    activated = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=headers,
        json={"umo": umo, "path": str(feature)},
    )
    assert activated.json()["status"] == "ok", activated.text
    feature_app = (feature / "app").resolve()
    main_app = (main / "app").resolve()
    outside = (other / "app").resolve()

    first = await client.post(
        START,
        headers=headers,
        json={"umo": umo, "shell": "powershell", "cwd": str(feature_app)},
    )
    assert first.status_code == 200, first.text
    terminal_id = first.json()["data"]["session_id"]
    assert Path(first.json()["data"]["cwd"]).resolve() == feature_app
    try:
        replaced = await client.post(
            START,
            headers=headers,
            json={"umo": umo, "shell": "powershell", "cwd": str(main_app)},
        )
        assert replaced.status_code == 200, replaced.text
        terminal_id = replaced.json()["data"]["session_id"]
        assert Path(replaced.json()["data"]["cwd"]).resolve() == main_app
        denied = await client.post(
            START,
            headers=headers,
            json={"umo": umo, "shell": "powershell", "cwd": str(outside)},
        )
        assert denied.status_code == 403, denied.text
        traversal = await client.post(
            START,
            headers=headers,
            json={"umo": umo, "shell": "powershell", "cwd": ".."},
        )
        assert traversal.status_code == 403, traversal.text
        terminal = server.asgi_app.state.services.workspace_terminal
        assert (await terminal.manager.owner_session(umo))["session_id"] == terminal_id
    finally:
        await stop_terminal(client, headers, umo, terminal_id)


@pytest.mark.asyncio
async def test_terminal_is_independent_of_agent_shell_and_closed_with_session(
    ordinary_chat, monkeypatch
):
    """Terminal sessions stay separate from Agent shells and die with access checks."""
    client, server, _core, db, admin, _users = ordinary_chat
    headers = auth(admin)
    sid, umo = await new_session(client, admin)
    terminal = server.asgi_app.state.services.workspace_terminal
    shell = LocalShellComponent()
    assert terminal.manager is not shell
    assert not isinstance(terminal.manager, LocalShellComponent)
    started = await client.post(
        START,
        headers=headers,
        json={"umo": umo, "shell": "powershell"},
    )
    assert started.status_code == 200, started.text
    terminal_id = started.json()["data"]["session_id"]
    monkeypatch.setattr(computer_client, "local_booter", None)
    try:
        assert (await terminal.manager.owner_session(umo))["status"] == "running"
        assert shell._sessions == {}
        listed = await shell.list_sessions(
            owner_id=umo, requester_id="", requester_is_admin=True
        )
        assert listed["sessions"] == []
        await db.delete_platform_session(sid)
        denied_status = await client.get(STATUS, headers=headers, params={"umo": umo})
        assert denied_status.status_code == 403, denied_status.text
        denied_input = await client.post(
            INPUT,
            headers=headers,
            json={"umo": umo, "session_id": terminal_id, "chars": "x\n"},
        )
        assert denied_input.status_code == 403, denied_input.text
        denied_stop = await client.post(
            STOP,
            headers=headers,
            json={"umo": umo, "session_id": terminal_id},
        )
        assert denied_stop.status_code == 403, denied_stop.text
        denied_stream = await client.get(
            STREAM,
            headers=headers,
            params={"umo": umo, "session_id": terminal_id, "cursor": "0"},
        )
        assert denied_stream.status_code == 403, denied_stream.text
    finally:
        await terminal.manager.terminate(owner_id=umo, session_id=terminal_id)
