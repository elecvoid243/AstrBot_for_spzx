"""Live PTC traces travel through WebChat without changing provider input."""

import asyncio
import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_run_util import run_agent
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.platform.sources.webchat.webchat_event import WebChatMessageEvent
from astrbot.core.platform.sources.webchat.webchat_queue_mgr import webchat_queue_mgr
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools.fs import FileReadTool
from astrbot.dashboard.services.chat_service import BotMessageAccumulator
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401
from tests.test_plugin_tool_discovery import RecordingProvider


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", [False, True])
async def test_ptc_trace(workspace, monkeypatch, interrupt):  # noqa: F811
    paths = ["a", "b", "c", "d", "e"]
    for name in paths:
        (workspace / name).write_text(f"hidden-{name}", encoding="utf8")
    code = """
    await Promise.all(["a","b","c","d","e"].map(path => tools.read_file({path})));
    return "run_code failed: intentional text";
    """
    provider = RecordingProvider(
        [
            ("run_code", {"code": code, "description": "检查"}),
            (
                "run_code",
                {
                    "code": "await tools.read_file({path:'missing'})",
                    "description": "核对",
                },
            ),
            ("run_code", {"code": "return 123", "description": " "}),
            None,
        ]
    )
    context = _context()
    context.context.extra = {}
    event = context.context.event
    event.get_extra = lambda key: None
    event.get_platform_name = event.get_platform_id = lambda: "webchat"
    event.is_stopped = lambda: False
    event.set_result = event.clear_result = Mock()
    acc = BotMessageAccumulator()
    blocked = asyncio.Event()
    release = asyncio.Event()
    original = FileReadTool.call

    async def read(self, context, **kwargs):
        if interrupt or kwargs["path"] == "a":
            await release.wait()
        return await original(self, context, **kwargs)

    monkeypatch.setattr(FileReadTool, "call", read)

    request_id = uuid4().hex
    queue = webchat_queue_mgr.get_or_create_back_queue(request_id, "ptc-test")

    async def send(chain):
        if chain.type not in ("tool_call", "tool_call_result", "ptc_trace"):
            return
        await WebChatMessageEvent._send(request_id, chain, "ptc-test")
        payload = queue.get_nowait()
        assert payload["type"] == "plain"
        acc.add_plain(
            payload["data"],
            chain_type=payload["chain_type"],
            streaming=payload["streaming"],
        )
        data = json.loads(payload["data"])
        call = data.get("subcall") or {}
        if call.get("status") == "running" and call["args"]["path"] == "d":
            blocked.set()
        if call.get("status") == "completed" and call["args"]["path"] == "b":
            release.set()

    event.send = send
    runner = ToolLoopAgentRunner()
    await runner.reset(
        provider=provider,
        request=ProviderRequest(
            prompt="Read",
            func_tool=ToolSet([RunCodeTool({"read_file": FileReadTool()})]),
        ),
        run_context=context,
        tool_executor=FunctionToolExecutor(),
        agent_hooks=BaseAgentRunHooks(),
        streaming=False,
    )

    async def execute():
        async for _ in run_agent(runner, 5):
            pass

    task = asyncio.create_task(execute())
    try:
        await asyncio.wait_for(blocked.wait(), 8)
        if interrupt:
            parent = next(iter(acc.pending_tool_calls.values()))
            assert parent["args"]["description"] == "检查"
            assert parent["ptc"]["subcalls"][-1]["status"] == "queued"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            assert parent["ptc"]["status"] == "interrupted"
            assert [c["status"] for c in parent["ptc"]["subcalls"]] == [
                "uncertain"
            ] * 4 + ["not_started"]
            return
        await asyncio.wait_for(task, 8)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        webchat_queue_mgr.remove_back_queue(request_id)
    first, second, invalid = [part["tool_calls"][0] for part in acc.parts]
    assert first["ptc"]["status"] == "completed"
    assert first["result"] == "run_code failed: intentional text"
    assert "hidden-" not in str(provider.requests)
    calls = first["ptc"]["subcalls"]
    assert len(calls) == len(paths)
    for name, call in zip(paths, calls, strict=True):
        assert call["name"] == FileReadTool.name
        assert call["args"] == {"path": name}
        assert call["status"] == "completed"
        assert f"hidden-{name}" in call["result"]
    assert second["ptc"]["status"] == "failed"
    assert second["ptc"]["subcalls"][0]["status"] == "failed"
    assert invalid["ptc"] == {"status": "failed", "subcalls": []}
