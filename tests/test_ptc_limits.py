"""Program budget, deadlines and cancellation at the worker boundary."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools import ApplyPatchTool, FileReadTool
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def entry(workspace):  # noqa: F811
    context = _context(mode="workspace")
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    tool = RunCodeTool({"read_file": FileReadTool(), "apply_patch": ApplyPatchTool()})
    tool.request = SimpleNamespace(denied_tools=[])
    tool.runtime = PtcRuntime()

    async def run(code, **options):
        return await tool.call(
            context, description="Check limits", code=code, **options
        )

    try:
        yield workspace, context, tool.runtime, run
    finally:
        await tool.runtime.close()


async def test_budget_including_failed_and_queued_requests(entry):
    root, _, _, run = entry
    (root / "a").write_bytes(b"ok")
    batch = """
        const results = await Promise.allSettled(Array.from({length:128},
            (_, i) => tools.read_file(i === 0 ? {} : {path:i === 1 ? "missing" : "a"})));
    """
    result = await run(
        batch
        + r"""
        state.n = 1;
        try { await tools.apply_patch({patch:"*** Add File: bad\n+bad"}); }
        catch { return "caught"; }
    """
    )
    assert "Exceeded 128" in result
    assert "Failed (effects possible): #1 read_file, #2 read_file" in result
    assert "Not executed: #129 apply_patch" in result
    assert not (root / "bad").exists()
    assert (
        await run(
            batch
            + """
        return [state.n, results.filter(r => r.status === "fulfilled").length];
    """
        )
        == "[null,126]"
    )

    result = await run(r"""
        await tools.apply_patch({patch:"*** Add File: kept\n+ok"});
        try {
            await Promise.all(Array.from({length:128}, (_,i) =>
                tools.apply_patch({patch:"*** Add File: dropped"+i+"\n+bad"})));
        } catch { return "caught"; }
    """)
    assert "Completed (effects retained): #1 apply_patch" in result
    assert (
        "Not executed: " + ", ".join(f"#{i} apply_patch" for i in range(2, 130))
        in result
    )
    assert (root / "kept").read_bytes().strip() == b"ok"
    assert not list(root.glob("dropped*"))


async def test_simultaneous_overflow_and_unawaited_batch(entry):
    root, _, _, run = entry
    for n in (1, 129):
        result = await run(
            r"""
            for (let i=0; i<COUNT; ++i) tools.apply_patch({patch:"*** Add File: file"+i+"\n+bad"});
            return "success";
        """.replace("COUNT", str(n))
        )
        assert ("unfinished" if n == 1 else "Exceeded 128") in result
        assert (
            "Not executed: " + ", ".join(f"#{i} apply_patch" for i in range(1, n + 1))
            in result
        )
        assert not list(root.glob("file*"))


async def test_deadline_options_and_shorter_subcall(entry, monkeypatch):
    _, context, runtime, run = entry
    execute = AsyncMock(wraps=runtime.execute)
    monkeypatch.setattr(runtime, "execute", execute)
    for options in ({}, {"timeout_ms": 300000}, {"timeout_ms": 600000}):
        assert await run("return 1", **options) == "1"
        assert execute.await_args.args[3] == options.get("timeout_ms", 120000)
    for invalid in (0, 600001, True, 1.5):
        assert "failed" in await run("return 1", timeout_ms=invalid)
    assert execute.await_count == 3

    context.tool_call_timeout = 0.05
    cleaned = asyncio.Event()

    async def slow(self, context, **kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(FileReadTool, "call", slow)
    result = await run(
        """
        try { await tools.read_file({path:"a"}); }
        catch (e) { return e.code; }
    """,
        timeout_ms=300000,
    )
    assert result == "TIMEOUT"
    assert cleaned.is_set()


@pytest.mark.parametrize("end", ["timeout", "cancel", "return", "overflow"])
async def test_pending_write_cleanup(entry, monkeypatch, end):
    root, _, _, run = entry
    await run("state.n = 5")
    started = asyncio.Event()
    cleaned = []
    original = ApplyPatchTool.call

    async def write(self, context, **kwargs):
        await original(self, context, **kwargs)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.01)
            cleaned.append(kwargs["patch"])

    monkeypatch.setattr(ApplyPatchTool, "call", write)
    code = r"""
        state.n = 6;
        tools.apply_patch({patch:"*** Add File: kept\n+ok"});
        tools.apply_patch({patch:"*** Add File: dropped\n+bad"});
        await new Promise(resolve => setTimeout(resolve, 300));
    """
    if end == "overflow":
        code += "for(let i=0;i<127;i++) tools.read_file({});"
    if end in ("timeout", "cancel"):
        code += "await new Promise(() => {});"
    task = asyncio.create_task(run(code, timeout_ms=750 if end == "timeout" else 5000))
    await asyncio.wait_for(started.wait(), 3)
    if end == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert {
            "timeout": "timed out",
            "return": "unfinished",
            "overflow": "Exceeded 128",
        }[end] in result
        assert "Outcome uncertain (effects possible): #1 apply_patch" in result
        assert "Not executed: #2 apply_patch" in result
    assert len(cleaned) == 1
    assert (root / "kept").read_bytes().strip() == b"ok"
    assert not (root / "dropped").exists()
    assert await run("return state.n") == "5"


async def test_queue_does_not_reset_program_timer(entry, monkeypatch):
    root, _, _, run = entry
    await run("state.n = 1")
    original = ApplyPatchTool.call
    started = []

    async def write(self, context, **kwargs):
        started.append(kwargs["patch"])
        await asyncio.sleep(0.45)
        return await original(self, context, **kwargs)

    monkeypatch.setattr(ApplyPatchTool, "call", write)
    result = await run(
        r"""
        state.n = 2;
        await Promise.all(["first","second","third"].map(name =>
            tools.apply_patch({patch:"*** Add File: "+name+"\n+ok"})));
        """,
        timeout_ms=750,
    )
    assert "program timed out" in result
    assert "Completed (effects retained): #1 apply_patch" in result
    assert "Outcome uncertain (effects possible): #2 apply_patch" in result
    assert "Not executed: #3 apply_patch" in result
    assert len(started) == 2
    assert (root / "first").is_file()
    assert not (root / "second").exists() and not (root / "third").exists()
    assert await run("return state.n") == "1"
