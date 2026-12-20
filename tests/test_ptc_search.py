"""Structured Grep and FIFO execution across PTC subcalls."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.computer.booters.shipyard_search_file_util import (
    search_files_via_shell,
)
from astrbot.core.ptc.result import SubcallResult, current_subcall
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools.fs import FileReadTool, GrepTool
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401

pytestmark = pytest.mark.asyncio


async def test_structured_search(workspace):  # noqa: F811
    path = workspace / "a-12-file.txt"
    body = "hit:12:" + "x" * 1200
    path.write_text(f"start\n{body}\nend\nskip\nskip\nhit\n", encoding="utf-8")
    grep = GrepTool()
    context = _context()
    result = SubcallResult([])
    token = current_subcall.set(result)
    try:
        await grep.call(context, "hit", glob="*.txt", result_limit=1, **{"-C": 1})
        assert result.value["truncated"]
        assert result.value["matches"] == [
            {"path": str(path), "line": i, "text": line, "context": i != 2}
            for i, line in enumerate(("start", body, "end"), 1)
        ]
        await grep.call(context, "missing", path=path.name)
        assert result.value == {"matches": [], "truncated": False}
        path.write_bytes("中文\n".encode("gbk"))
        await grep.call(context, "中文", path=path.name)
        assert result.value["matches"][0]["text"] == "中文"
    finally:
        current_subcall.reset(token)
    assert await grep.call(context, "missing", path=path.name) == "No matches found."


async def test_sandbox_search():
    shell = SimpleNamespace(
        exec=AsyncMock(
            side_effect=[
                {"exit_code": 0, "stdout": "a:2:b\0003:hit:7:\na:2:b\0004-context\n"},
                {"exit_code": 1},
            ]
        )
    )
    result = await search_files_via_shell(
        shell, pattern="hit", after_context=1, structured=True
    )
    command = shell.exec.await_args.args[0]
    assert "-H -0" in command and "-Z -I" in command and "--max-columns" not in command
    assert result["matches"] == [
        {"path": "a:2:b", "line": 3, "text": "hit:7:", "context": False},
        {"path": "a:2:b", "line": 4, "text": "context", "context": True},
    ]
    assert (await search_files_via_shell(shell, pattern="missing", structured=True))[
        "matches"
    ] == []


async def test_fifo_with_barriers():
    names = ["grep", "read_file"] * 3 + [
        "edit_file",
        "read_file",
        "shell",
        "upload_file",
        "grep",
    ]
    started = []
    gates = [asyncio.Event() for _ in names]
    ready = [asyncio.Event() for _ in names]
    version = 0

    async def dispatch(name, args):
        nonlocal version
        i = args["i"]
        started.append(i)
        ready[i].set()
        await gates[i].wait()
        if name == "edit_file":
            version += 1
        return {"value": version}

    runtime = PtcRuntime()
    code = (
        f"return await Promise.all({json.dumps(names)}.map((n,i) => tools[n]({{i}})))"
    )
    task = asyncio.create_task(runtime.execute(code, list(set(names)), dispatch, 15000))
    try:
        await asyncio.wait_for(ready[3].wait(), 5)
        for i in (1, 3):
            assert started == list(range(4 if i == 1 else 5))
            gates[i].set()
            await asyncio.wait_for(ready[4 if i == 1 else 5].wait(), 3)
        for i in (4, 5, 0, 2):
            assert started == list(range(6))
            gates[i].set()
        for i in range(6, len(names)):
            await asyncio.wait_for(ready[i].wait(), 3)
            assert started == list(range(i + 1))
            gates[i].set()
        assert json.loads(await task) == [0] * 6 + [1] * 5
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.close()


async def test_search_and_read_program(workspace):  # noqa: F811
    context = _context()
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    tool = RunCodeTool({"read_file": FileReadTool(), "grep": GrepTool()})
    tool.request = SimpleNamespace(denied_tools=[])
    tool.runtime = PtcRuntime()
    for folder in ("src", "lib"):
        (workspace / folder).mkdir()
        (workspace / folder / "AGENTS.md").write_text(
            "Guide for " + folder, encoding="utf-8"
        )
        (workspace / folder / "data.txt").write_text("hit\n" * 250, encoding="utf-8")
    try:
        result = await tool.call(
            context,
            description="Search",
            code="""
            const batches = await Promise.all(["src","lib"].map(path => tools.grep({path, pattern:"hit", result_limit:250})));
            state.rows = batches.flatMap(b=>b.matches);
            await Promise.all(batches.map(b=>tools.read_file({path:b.matches[0].path})));
            console.log(state.rows.length);
            return state.rows.slice(0,3).map(x=>x.line);
        """,
        )
        output = result.content[0].text
        assert "Guide for src" in output and "Guide for lib" in output
        assert output.endswith("500\n[1,2,3]")
        assert (
            await tool.call(
                context, description="Reuse", code="return state.rows[499].line"
            )
            == "250"
        )
        result = await tool.call(
            context,
            description="Handle expected errors",
            code="""
            try { await tools.read_file({path:"missing"}) }
            catch(error) { state.progress = error.code; }
            return (await tools.grep({pattern:"absent"})).matches;
            """,
        )
        assert result == "[]"
        assert (
            await tool.call(
                context, description="Progress", code="return state.progress"
            )
            == "FILE_NOT_FOUND"
        )
    finally:
        await tool.runtime.close()


@pytest.mark.parametrize("end", ["return 0", "throw Error('abort')"])
async def test_unfinished_reads_cancelled_before_queued_write(end):
    runtime = PtcRuntime()
    started, cleaned = [], []
    all_started = asyncio.Event()

    async def dispatch(name, args):
        started.append(args["i"])
        if len(started) == 4:
            all_started.set()
        if args["i"] == 0:
            await all_started.wait()
            return {"value": 1}
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.append(args["i"])

    try:
        result = await runtime.execute(
            """
            const first = tools.read_file({i:0});
            for(let i=1; i<4; i++) tools.grep({i});
            tools.edit_file({i:4});
            await first;
            """
            + end,
            ["read_file", "grep", "edit_file"],
            dispatch,
            5000,
        )
        assert "failed" in result and "timed out" not in result
        assert started == [0, 1, 2, 3]
        assert sorted(cleaned) == [1, 2, 3]
        assert await runtime.execute("return 2", [], dispatch, 5000) == "2"
    finally:
        await runtime.close()


async def test_sandbox_program(monkeypatch):
    from astrbot.core.computer.booters.shipyard import ShipyardFileSystemWrapper

    shell = SimpleNamespace(
        exec=AsyncMock(
            return_value={
                "exit_code": 0,
                "stdout": "folder/a:2.txt\0007:hit\n",
            }
        )
    )
    python = SimpleNamespace(
        exec=AsyncMock(
            side_effect=[
                {"data": {"output": {"text": json.dumps(payload)}}}
                for payload in (
                    {"size_bytes": 3, "sample_b64": "aGl0"},
                    {"content": "hit"},
                )
            ]
        )
    )
    booter = SimpleNamespace(fs=ShipyardFileSystemWrapper(None, shell), python=python)
    monkeypatch.setattr(
        "astrbot.core.tools.computer_tools.fs.get_booter",
        AsyncMock(return_value=booter),
    )
    context = _context(runtime="sandbox")
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    tool = RunCodeTool({"read_file": FileReadTool(), "grep": GrepTool()})
    tool.request = SimpleNamespace(denied_tools=[])
    tool.runtime = PtcRuntime()
    try:
        result = await tool.call(
            context,
            description="Search",
            code="""
            const {matches:[m]} = await tools.grep({pattern:"hit"});
            return (await tools.read_file({path:m.path,offset:m.line-1,limit:1})).content;
        """,
        )
        assert result == "hit"
        assert python.exec.await_count == 2
    finally:
        await tool.runtime.close()


async def test_timer_can_issue_call_while_read_is_pending():
    runtime = PtcRuntime()
    release = asyncio.Event()

    async def dispatch(name, args):
        if name == "grep":
            release.set()
        await release.wait()
        return {"value": name}

    try:
        result = await runtime.execute(
            """
            const read = tools.read_file({});
            await new Promise(resolve => setTimeout(resolve, 10));
            return Promise.all([read, tools.grep({})]);
        """,
            ["read_file", "grep"],
            dispatch,
            5000,
        )
        assert json.loads(result) == ["read_file", "grep"]
    finally:
        await runtime.close()
