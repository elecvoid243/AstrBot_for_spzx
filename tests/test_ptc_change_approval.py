"""Exercise PTC file changes through the WebChat approval and history routes."""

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
@pytest.mark.parametrize(
    "action",
    [
        "edit",
        "overwrite",
        "rollback",
        "delete",
        "patch",
        "changed",
        "confirm",
        "instructions",
        "failed",
        "patch_rollback",
        "protected",
    ],
)
async def test_ptc_file_changes(messaging, action, monkeypatch):
    from astrbot.core.tools.computer_tools.edit_history import get_history_manager
    from astrbot.core.tools.computer_tools.patch_tool import ApplyPatchTool

    m = messaging
    m.headers = {"Authorization": f"Bearer {m.admin['token']}"}
    owner = m.admin["resource_owner"]
    sid = (await m.client.get("/api/v1/chat/sessions/new", headers=m.headers)).json()[
        "data"
    ]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{owner}!{sid}"
    cfg = m.core.astrbot_config
    cfg["admins_id"] = [owner]
    legacy = action in ("edit", "overwrite", "rollback", "delete")
    cfg["provider_settings"].update(
        computer_use_runtime="local",
        file_tool_mode="legacy" if legacy else "patch",
        file_access_default_mode="readonly",
    )
    cfg.setdefault("agent_runner", {}).setdefault("config", {}).setdefault(
        "misc", {}
    ).update(ptc_enabled=True, tool_schema_mode="full")
    root = (await resolve_run_workspace(umo, m.db)).cwd
    source = root / "a.txt"
    source.write_bytes(b"old\n")
    moved = root / "sub" / "b.txt"
    moved.parent.mkdir()
    other = root / "extra.txt"
    if action == "protected":
        cfg["provider_settings"]["file_remove_blacklist"] = [str(source)]
    if action == "instructions":
        (moved.parent / "AGENTS.md").write_bytes(b"Read this before writing.")
    if action == "failed":

        async def fail(*args, **kwargs):
            return "Error: disk unavailable"

        monkeypatch.setattr(ApplyPatchTool, "_commit", fail)
    args = {"path": source.name}
    name = "edit_file" if legacy else "apply_patch"
    if action in ("rollback", "patch_rollback"):
        args["backup_id"] = (
            get_history_manager().save_backup(str(source), b"new\n", runtime="local").id
        )
    elif action == "edit":
        args.update(old="old", new="new")
    elif action == "overwrite":
        name = "write_file"
        args.update(content="new\n")
    elif action == "delete":
        name = "remove_file"
    elif action == "confirm":
        args = {"patch": "*** Delete File: a.txt\n"}
    else:
        args = {
            "patch": "*** Add File: extra.txt\n+extra\n*** Update File: a.txt\n-old\n+new\n*** Move to: sub/b.txt\n",
            "confirm": True,
        }
    programs = [
        f"await Promise.all([tools.{name}({json.dumps(args)}), tools.remove_file({{path:'a.txt'}})]);"
    ]
    if action == "edit":
        programs.append(
            "await tools.edit_file({path:'a.txt',old:'new',new:'again'});"
            "await tools.write_file({path:'a.txt',content:'overwrite'});"
        )

    async def respond(kwargs):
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
        run = await start_chat(m, sid, "update")
        await wait_until(lambda: registry.pending or len(provider.calls) > 1)
        assert source.read_bytes() == b"old\n"
        assert not moved.exists() and not other.exists()
        if action in ("confirm", "instructions", "protected"):
            assert not registry.pending
            assert {
                "confirm": "confirm=true",
                "instructions": "Read this before writing.",
                "protected": "not allowed",
            }[action] in str(provider.calls[-1]), str(provider.calls[-1])[-1200:]
        else:
            assert len(registry.pending) == 1, str(provider.calls)[-1200:]
            card = next(iter(registry.pending.values())).card
            assert card["run_id"] == run and card["ptc_subcall_id"].endswith(":1")
            assert card["reusable"] == (action == "edit")
            details = card["details"]
            if legacy:
                assert card["operation"] == action
                if action != "delete":
                    assert '-"old' in details["diff"] and '+"new' in details["diff"]
            elif action != "patch_rollback":
                assert [(c["path"], c["operation"]) for c in details["changes"]] == [
                    (str(other), "create"),
                    (str(source), "move_source"),
                    (str(moved), "move_destination"),
                ]
                assert (
                    '-"old' in details["changes"][1]["diff"]
                    and '+"new' in details["changes"][2]["diff"]
                )
            if action == "changed":
                source.write_bytes(b"concurrent")
            reply = await m.client.post(
                "/api/chat/file-approval/" + card["request_id"],
                headers=m.headers,
                json={"decision": "session" if action == "edit" else "once"},
            )
            assert reply.status_code == (409 if action == "changed" else 200), (
                reply.text
            )
            if action == "edit":
                await wait_until(
                    lambda: (
                        any(k != card["request_id"] for k in registry.pending)
                        or len(provider.calls) > 2
                    )
                )
                followup = next(iter(registry.pending.values())).card
                assert followup["operation"] == "overwrite" and not followup["reusable"]
                assert followup["ptc_subcall_id"].endswith(":2")
                assert source.read_text() == "again\n"
                reply = await m.client.post(
                    "/api/chat/file-approval/" + followup["request_id"],
                    headers=m.headers,
                    json={"decision": "deny"},
                )
                assert reply.status_code == 200
        frames = await read_run_timeline(live, sid, run)
        history = [
            await m.db.get_platform_message_history_by_id(frame["data"]["id"])
            for frame in frames
            if frame["type"] == "message_saved"
        ]
        traces = [
            tool["ptc"]
            for row in history
            for part in row.content["message"]
            for tool in part.get("tool_calls", [])
            if "ptc" in tool
        ]
        calls = [call for trace in traces for call in trace["subcalls"]]
        if action in ("confirm", "instructions"):
            assert traces[0]["status"] == "interrupted"
            assert calls[0]["status"] == "not_started"
            assert "run_code interrupted:" in str(provider.calls[-1])
        if action != "protected":
            assert calls[1]["status"] == "not_started"
        if action == "edit":
            assert "again" in calls[2]["file_diff"]["diff"]
            assert calls[3]["approval"] == "deny"
        if action == "failed":
            assert calls[0]["status"] == "failed" and "file_diff" not in calls[0]
        records = [
            row
            for frame in frames
            if frame["type"] == "file_changes"
            for row in frame["data"]["files"]
        ]
        assert not registry.pending
        if action == "patch":
            assert not source.exists()
            assert moved.read_bytes() == b"new\n" and other.read_bytes() == b"extra\n"
            assert {r["path"] for r in records} == {str(source), str(moved), str(other)}
        elif action == "delete":
            assert not source.exists()
            assert records
        elif legacy or action == "patch_rollback":
            assert source.read_text() == ("again\n" if action == "edit" else "new\n")
            assert records
        else:
            assert source.read_bytes() == (
                b"concurrent" if action == "changed" else b"old\n"
            )
            assert not moved.exists() and not other.exists() and not records
            if action == "failed":
                assert card["execution"] == "failed"
                assert "disk unavailable" in str(provider.calls[-1])
    finally:
        await live.aclose()
        registry.grants.clear()
