"""PTC history through V8, the WebChat accumulator and owned SQLite sessions."""

import json
from unittest.mock import AsyncMock

import pytest

from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.trace import ProgramTrace
from astrbot.core.tools.computer_tools import ApplyPatchTool
from astrbot.dashboard.services.chat_service import (
    BotMessageAccumulator,
    ChatServiceError,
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

pytestmark = pytest.mark.asyncio


async def test_owned_ptc_history(messaging):
    m = messaging
    sid = m.ids[0]
    owner = m.user["resource_owner"]
    trace = ProgramTrace("parent", {"apply_patch": ApplyPatchTool()})
    code = """
    state.privateKey = "private" + "StateOnly";
    for(let n=1;n<=50;n++){
        const ret = await tools.apply_patch({n, patch:n===39?"字".repeat(24000):""});
        if(n===39) console.log(ret.files[0].diff.length);
    }
    """
    exact = "界" * 21845 + "!"
    long = "START" + "界😀" * 12000 + "END"
    results = [exact if n == 1 else long if n == 39 else str(n) for n in range(1, 51)]

    async def dispatch(name, args):
        n = args["n"]
        text = results[n - 1]
        return {
            "value": {
                "mode": "preview" if n == 1 else "applied",
                "files": [{"path": "a", "diff": text}],
            },
            "_display": text,
        }

    runtime = PtcRuntime()
    try:
        output = await runtime.execute(code, ["apply_patch"], dispatch, 10000, trace)
        assert output == "36008"
    finally:
        await runtime.close()

    acc = BotMessageAccumulator()

    def feed(kind, **fields):
        acc.add_plain(
            json.dumps({"id": "parent", **fields}), chain_type=kind, streaming=False
        )

    feed(
        "tool_call",
        name="run_code",
        ts=1,
        args={"code": code, "description": "检查"},
        ptc={"status": "running", "subcalls": []},
    )
    while not trace.pending.empty():
        feed("ptc_trace", status="running", subcall=trace.pending.get_nowait())
    feed("ptc_trace", status="completed", finished_ts=11)
    feed("tool_call_result", result=output, ts=12, image_attachment_ids=["picture"])
    changes = {"files": [{"path": "a", "backup_id": "backup"}]}
    await m.service.save_bot_message(sid, acc.parts, {}, {}, file_changes=changes)
    with pytest.raises(ChatServiceError, match="Permission denied"):
        await m.service.get_session(m.foreign["resource_owner"], sid)
    content = (await m.service.get_session(owner, sid))["history"][0]["content"]
    assert "privateStateOnly" not in str(content)
    assert content["file_changes"] == changes
    parent = content["message"][0]["tool_calls"][0]
    assert parent["args"] == {"code": code, "description": "检查"}
    assert parent["result"] == output
    assert parent["image_attachment_ids"] == ["picture"]
    assert (parent["ts"], parent["ptc"]["finished_ts"], parent["finished_ts"]) == (
        1,
        11,
        12,
    )
    assert parent["ptc"]["status"] == "completed"
    calls = parent["ptc"]["subcalls"]
    assert len(calls) == 50
    for n, call in enumerate(calls, 1):
        assert call["id"] == f"{trace.program_id}:{n}"
        assert call["status"] == "completed"
        assert call["name"] == ApplyPatchTool.name
        assert call["args"] == {"n": n, "patch": "字" * 24000 if n == 39 else ""}
        assert call["file_diff"]["mode"] == ("preview" if n == 1 else "applied")
        assert call["file_diff"]["files"][0]["diff"] == results[n - 1]
        if n != 39:
            assert call["result"] == results[n - 1]
            continue
        text = call["result"]
        assert 65528 <= len(text.encode()) <= 65536
        head, tail = text.split("\n… [结果已截断 / result truncated] …\n")
        assert long.startswith(head) and long.endswith(tail)
        assert min(len(head.encode()), len(tail.encode())) > 32000


async def test_over_budget_keeps_arguments():
    trace = ProgramTrace("parent", {})
    runtime = PtcRuntime()
    dispatch = AsyncMock()
    try:
        output = await runtime.execute(
            """
          for(let i=1;i<=128;i++) tools.read_file({i});
          try { await tools.read_file({path:"超限"}); } catch { return "caught"; }
        """,
            ["read_file"],
            dispatch,
            10000,
            trace,
        )
        assert "Exceeded 128" in output
        dispatch.assert_not_awaited()
        while not trace.pending.empty():
            call = trace.pending.get_nowait()
            if call["id"].endswith(":129"):
                assert call["status"] == "not_started"
                assert call["args"] == {"path": "超限"}
                break
        else:
            pytest.fail("Missing rejected request")
    finally:
        await runtime.close()
