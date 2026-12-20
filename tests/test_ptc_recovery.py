"""Exercise V8 failures only in disposable PTC subprocesses."""

import asyncio
from types import SimpleNamespace

import pytest

from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.tools.computer_tools.fs import FileReadTool
from tests.test_plugin_tool_discovery import (
    RecordingProvider,
    calendar_tools,  # noqa: F401
    run_calendar_turn,
)


@pytest.mark.asyncio
async def test_missing_runtime_preserves_tool_boundary_and_chat(
    monkeypatch,
    calendar_tools,  # noqa: F811
):
    monkeypatch.setattr("astrbot.core.ptc.runtime.find_spec", lambda name: None)
    calendar_tools.profile["provider_settings"] = {"computer_use_runtime": "local"}
    tools = calendar_tools.manager.get_full_tool_set()
    tools.add_tool(FileReadTool())
    monkeypatch.setattr(
        calendar_tools.manager, "get_full_tool_set", lambda **kwargs: tools
    )
    provider = RecordingProvider(
        [
            ("run_code", {"code": "return 1", "description": "Check"}),
            (FileReadTool.name, {"path": "missing"}),
            ("calendar_availability", {"day": 18}),
            None,
        ]
    )
    await run_calendar_turn(
        calendar_tools, provider, mode="full", streaming=False, ptc_enabled=True
    )
    results = [messages[-1]["content"] for _, messages in provider.requests[1:]]
    assert "mini-racer is unavailable" in results[0]
    assert "not found" in results[1]
    assert "Free on day 18." in results[2]
    assert calendar_tools.calls == [18]


@pytest.mark.asyncio
async def test_crash_reports_effects_and_recovers_without_replay():
    runtime = PtcRuntime()
    effects = []
    cancelled = asyncio.Event()

    async def dispatch(name, args):
        effects.append(args["step"])
        if args["step"] == 2:
            runtime.process.kill()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return {"value": "ok"}

    try:
        assert await runtime.execute("state.step=0", [], None, 10000) == ""
        first = runtime.process
        output = await runtime.execute(
            """
            state.step = 1;
            await Promise.all([1,2,3].map(step => tools.shell({step})));
            """,
            ["shell"],
            dispatch,
            10000,
        )
        assert "worker exited unexpectedly" in output
        assert "Completed (effects retained): #1 shell" in output
        assert "Outcome uncertain (effects possible): #2 shell" in output
        assert "Not executed: #3 shell" in output
        assert cancelled.is_set()
        assert runtime.process is None
        assert await runtime.execute("return state.step", [], None, 10000) == "0"
        assert runtime.process is not first
        assert effects == [1, 2]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_hard_heap_limit_discards_worker_and_uncommitted_state():
    runtime = PtcRuntime()
    try:
        assert (
            await runtime.execute(
                """
            state.n=1;
            return await Promise.resolve(Object.getOwnPropertyNames(globalThis)
                .filter(key => /Array$|ArrayBuffer$|^DataView$|^WebAssembly$/.test(key)));
            """,
                [],
                None,
                10000,
            )
            == '["Array"]'
        )
        first = runtime.process
        # Bound the test allocation even if the hard limit regresses.
        output = await runtime.execute(
            """
            state.n=2;
            const chunks=[];
            for (let i=0;i<23;i++) chunks.push(new Array(1000000).fill(1.7));
            return chunks.length;
            """,
            [],
            None,
            10000,
        )
        assert "128 MiB" in output
        assert first.returncode is not None
        assert runtime.process is None
        assert await runtime.execute("return state.n", [], None, 10000) == "1"
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_missing_and_broken_dependency(monkeypatch, tmp_path):
    runtime = PtcRuntime()
    try:
        with monkeypatch.context() as patch:
            patch.setattr("astrbot.core.ptc.runtime.find_spec", lambda name: None)
            assert "mini-racer is unavailable" in await runtime.execute(
                "return 1", [], None, 10000
            )
            module = tmp_path / "py_mini_racer" / "__init__.py"
            module.parent.mkdir()
            module.write_text(
                'raise ImportError("test missing library")', encoding="utf-8"
            )
            patch.setattr(
                "astrbot.core.ptc.runtime.find_spec",
                lambda name: SimpleNamespace(origin=module),
            )
            assert (
                "Cannot load mini-racer: test missing library"
                in await runtime.execute("return 1", [], None, 10000)
            )
            assert runtime.process is None
        assert await runtime.execute("return 2", [], None, 10000) == "2"
    finally:
        await runtime.close()
