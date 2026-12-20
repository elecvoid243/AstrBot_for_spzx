"""Exercise cross-turn grants through ChatUI, ordinary calls and real V8 programs."""

import json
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


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["edit_file", "shell", "python"])
async def test_ptc_session_grants(messaging, tmp_path, name):
    if name != "edit_file" and sys.platform != "win32":
        pytest.skip("Directory approvals require Windows")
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
        file_access_default_mode="workspace",
        file_tool_mode="legacy",
    )
    misc = (
        cfg.setdefault("agent_runner", {})
        .setdefault("config", {})
        .setdefault("misc", {})
    )
    misc.update(ptc_enabled=False, tool_schema_mode="full")
    cwd = (await resolve_run_workspace(umo, m.db)).cwd
    folder = tmp_path / "external"
    folder.mkdir()
    marker = folder / "count.txt"
    other = folder / "other.txt"
    marker.write_bytes(b"a")
    other.write_bytes(b"ab")
    tool = f"astrbot_execute_{name}"
    args = {
        "writable_roots": [str(folder)],
        "justification": "Append a marker",
        "timeout": 20,
    }
    if name == "edit_file":
        tool = "astrbot_file_edit_tool"
        args = {"path": str(marker), "old": "a", "new": "ab"}
        change = {"path": str(other)}
    elif name == "shell":
        args.update(
            command=f"Add-Content -LiteralPath '{marker}' -Encoding ascii -NoNewline -Value b",
            yield_time_ms=10000,
        )
        change = {"command": args["command"] + "; echo different"}
    else:
        args.update(code=f"with open({str(marker)!r},'a') as f: f.write('b')")
        change = {"code": args["code"] + "\nprint('different')"}

    async def respond(kwargs):
        if len(provider.calls) % 2 == 0:
            return LLMResponse(role="assistant", completion_text="done")
        if not misc["ptc_enabled"]:
            return tool_call(tool, args.copy())
        code = f"await tools.{name}({json.dumps(params)}); return 'matched';"
        if "grant_id" in params:
            code = "try {" + code + "} catch(e){return 'forged-'+e.code}"
        return tool_call("run_code", {"description": "Append a marker", "code": code})

    provider = ControlledProvider("gpt-mini", respond)
    m.providers["gpt-mini"] = provider
    m.core.provider_manager.inst_map.update(m.providers)
    hub = m.service.unified_stream_hub
    live = hub.stream(hub.connect(owner))
    query = {"params": {"umo": umo}, "headers": m.headers}

    async def grants():
        return (await m.client.get("/api/chat/file-grants", **query)).json()["data"]

    async def turn(decision=None, **overrides):
        """Submit a new turn and check both the live card and exact side effects.

        Args:
            decision: Expected card decision, or None if no card should appear.
            **overrides: Changes to the PTC subcall arguments.

        Returns:
            Request ID of the reviewed card, if any.
        """
        nonlocal params
        params = {**args, **overrides}
        before = marker.read_bytes()
        count = len(provider.calls)
        run = await start_chat(m, sid, "Append a marker")
        await wait_until(lambda: registry.pending or len(provider.calls) >= count + 2)
        response = await m.client.get("/api/chat/file-approval", headers=m.headers)
        cards = response.json()["data"]["cards"]
        nonce = None
        if decision:
            assert len(cards) == 1, str(provider.calls)[-1200:]
            card = cards[0]
            assert card["run_id"] == run and card["tool"] == tool and card["reusable"]
            assert bool(card.get("ptc_subcall_id")) == misc["ptc_enabled"]
            assert marker.read_bytes() == before and other.read_bytes() == b"ab"
            nonce = card["request_id"]
            reply = await m.client.post(
                "/api/chat/file-approval/" + nonce,
                headers=m.headers,
                json={"decision": decision},
            )
            assert reply.status_code == 200, reply.text
        else:
            assert not cards
        await read_run_timeline(live, sid, run)
        assert len(provider.calls) == count + 2
        result = str(provider.calls[-1]["contexts"][-1])
        if "grant_id" in params:
            assert "forged-INVALID_ARGUMENT" in result, result[-1000:]
        elif decision is None and misc["ptc_enabled"]:
            assert "matched" in result, result[-1000:]
        wrote = decision != "deny" and "grant_id" not in params
        assert marker.read_bytes() == before + (b"b" if wrote else b""), result[-1200:]
        assert other.read_bytes() == b"ab"
        return nonce

    params = {}
    try:
        assert cwd not in marker.parents
        await turn("session")
        (grant,) = await grants()
        if name == "edit_file":
            args.update(old="ab", new="abb")
        misc["ptc_enabled"] = True
        await turn()
        await turn("deny", **change)
        if name != "edit_file":
            await turn("deny", timeout=21)
            extra = tmp_path / "extra"
            extra.mkdir()
            await turn("deny", writable_roots=[str(folder), str(extra)])
        await turn(grant_id=grant["grant_id"], **change)
        reply = await m.client.delete(
            "/api/chat/file-grants/" + grant["grant_id"], **query
        )
        assert reply.status_code == 200 and not await grants()
        once = await turn("once")
        assert not await grants()
        # A reviewed request ID cannot act as a grant for a later subcall.
        await turn(grant_id=once)
        await turn("session")
        misc["ptc_enabled"] = False
        await turn()
        misc["ptc_enabled"] = True
        assert len(await grants()) == 1
        reply = await m.client.post(
            "/api/v1/chat/file-access-mode",
            headers=m.headers,
            json={"umo": umo, "mode": "readonly"},
        )
        assert reply.status_code == 200, reply.text
        assert not await grants()
        await turn("deny")
    finally:
        registry.invalidate(session_id=sid, reason="test cleanup")
        await live.aclose()
        await shutdown_local_booter()
