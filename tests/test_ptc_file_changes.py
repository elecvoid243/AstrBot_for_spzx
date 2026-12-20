"""Committed file changes survive a later program failure."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools import ApplyPatchTool
from astrbot.core.tools.computer_tools.edit_history import (
    build_turn_change_summary,
)
from astrbot.dashboard.api import chat as chat_api
from astrbot.dashboard.services.chat_service import BotMessageAccumulator
from tests.test_apply_patch_tool import _context
from tests.test_apply_patch_tool import workspace as workspace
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
async def test_failed_program_keeps_five_diffs_and_undo_baselines(workspace, messaging):
    for i in range(6):
        (workspace / str(i)).write_bytes(b"old\n")
    context = _context(mode="workspace")
    agent = context.context
    agent.extra = {}
    agent.event.get_extra = lambda key: None
    agent.event.get_platform_name = lambda: "webchat"
    agent.event.send = AsyncMock()
    tool = RunCodeTool({"apply_patch": ApplyPatchTool()})
    tool.call_id = "program"
    tool.request = SimpleNamespace(denied_tools=[])
    tool.runtime = PtcRuntime()
    try:
        output = await tool.call(
            context,
            description="Edit six files",
            code=r"""
        for (let i = 0; i < 6; i++) {
            const before = i === 5 ? "missing" : "old";
            await tools.apply_patch({patch:"*** Update File: "+i+"\n-"+before+"\n+new"+i});
        }
        """,
        )
    finally:
        await tool.runtime.close()
    events = [item.args[0].chain[0].data for item in agent.event.send.await_args_list]
    assert events[-1]["status"] == "failed", str(output)
    assert (workspace / "5").read_bytes() == b"old\n"
    files = await build_turn_change_summary(agent.extra["changed_files"], since_ts=0)
    accumulator = BotMessageAccumulator()
    accumulator.add_plain(
        json.dumps(
            {
                "id": tool.call_id,
                "name": "run_code",
                "args": {},
                "ts": 1,
                "ptc": {"status": "running", "subcalls": []},
            }
        ),
        chain_type="tool_call",
        streaming=False,
    )
    for event in events:
        accumulator.add_plain(
            json.dumps(event), chain_type="ptc_trace", streaming=False
        )
    accumulator.add_plain(
        json.dumps(
            {
                "id": tool.call_id,
                "result": str(output),
                "ts": 2,
            }
        ),
        chain_type="tool_call_result",
        streaming=False,
    )
    sid = messaging.ids[0]
    auth = SimpleNamespace(username=messaging.user["resource_owner"], via="session")
    await messaging.service.save_bot_message(
        sid, accumulator.parts, {}, {}, file_changes={"files": files}
    )
    message = (await messaging.service.get_session(auth.username, sid))["history"][0]
    trace = message["content"]["message"][0]["tool_calls"][0]["ptc"]
    assert trace["status"] == "failed"
    calls = trace["subcalls"]
    assert [c["status"] for c in calls] == ["completed"] * 5 + ["failed"]
    files = message["content"]["file_changes"]["files"]
    assert len(files) == 5
    for i, call in enumerate(calls[:5]):
        path = workspace / str(i)
        assert path.read_bytes() == f"new{i}\n".encode()
        assert f"+new{i}" in call["file_diff"]["files"][0]["diff"]
        file = next(f for f in files if f["path"] == str(path))
        assert file["diff_available"] and file["sha256"]

        await chat_api.chat_file_change_restore(
            chat_api.ChatFileChangeRestoreRequest(
                session_id=sid,
                message_id=message["id"],
                path=str(path),
                backup_id=file["backup_id"],
                expect_sha256=file["sha256"],
            ),
            auth,
            messaging.service,
        )
        assert path.read_bytes() == b"old\n"
