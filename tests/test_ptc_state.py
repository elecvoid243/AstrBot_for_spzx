"""Validate committed PTC shared state through subsequent programs."""

import asyncio

import pytest

from astrbot.core.ptc.runtime import PtcRuntime


@pytest.mark.asyncio
async def test_atomic_state_and_agent_isolation():
    runtime = PtcRuntime()
    other = PtcRuntime()
    effects = []

    async def dispatch(name, args):
        effects.append(args)
        if args["step"] == 3:
            runtime.process.kill()
            await runtime.process.wait()
        return {"error": "TEST", "message": "after side effect"}

    async def run(code):
        return await runtime.execute(code, ["shell"], dispatch, 30000)

    try:
        assert (
            await run("""
            let local = 42;
            globalThis.saved = local;
            state.items = [{n: 1, data: [null, true, "好"]}];
            try { await tools.shell({step:1}) } catch(e) { state.progress = e.code }
        """)
            == ""
        )
        assert (
            await run("return [typeof local, typeof saved]")
            == '["undefined","undefined"]'
        )
        original = '{"items":[{"n":1,"data":[null,true,"好"]}],"progress":"TEST"}'
        assert "failed" in await run("""
            state.items[0].data.pop();
            delete state.progress;
            await tools.shell({step:2})
        """)
        assert effects == [{"step": 1}, {"step": 2}]
        assert "failed" in await run("state={newValue:1}")
        assert await run("return state") == original
        for invalid in (
            "NaN",
            "Infinity",
            "-Infinity",
            "undefined",
            "1n",
            "Symbol()",
            "new Date()",
            "new Map()",
            "new Set()",
            "new Uint8Array(1)",
            "state",
            "tools",
            "tools.shell",
            "()=>1",
            "[,1]",
            "[1,,]",
            "{toJSON(){return 1}}",
            "{[Symbol()]:1}",
            "{get value(){return 1}}",
        ):
            assert "failed" in await run(
                f"state.items[0].n=2; state.bad=({invalid})"
            ), invalid
            assert await run("return state") == original
        assert await other.execute("return state", [], dispatch, 30000) == "{}"
        assert "timed out" in await runtime.execute(
            "state.items=[]; while(true){}", [], dispatch, 150
        )
        assert await run("return state") == original
        assert "failed" in await run("state.items=[]; await tools.shell({step:3})")
        assert await run("return state") == original
        assert effects == [{"step": 1}, {"step": 2}, {"step": 3}]
        await runtime.close()
        assert await run("return state") == "{}"
    finally:
        await runtime.close()
        await other.close()


@pytest.mark.asyncio
async def test_state_byte_limit():
    runtime = PtcRuntime()

    async def run(code):
        return await runtime.execute(code, [], None, 60000)

    try:
        # {"x":""} takes 8 bytes. Each supplementary character takes four.
        assert await run("""
            const tmp = "A".repeat(17*1024*1024);
            state.x = "🌍".repeat((16*1024*1024-8)/4);
            return tmp.length
        """) == str(17 * 1024 * 1024)
        assert "16 MiB" in await run("state.x += 'a'")
        assert (
            await run("return [state.x.length,state.x.endsWith('🌍')]")
            == "[8388604,true]"
        )
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_cancelled_agent_discards_state():
    runtime = PtcRuntime()
    started = asyncio.Event()

    async def dispatch(name, args):
        started.set()
        await asyncio.Event().wait()

    try:
        assert await runtime.execute("state.n=1", [], dispatch, 30000) == ""
        task = asyncio.create_task(
            runtime.execute(
                "state.n=2; await tools.shell({})", ["shell"], dispatch, 30000
            )
        )
        await asyncio.wait_for(started.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await runtime.execute("return state", [], dispatch, 30000) == '{"n":1}'
        await runtime.close()
        assert await runtime.execute("return state", [], dispatch, 30000) == "{}"
    finally:
        await runtime.close()
