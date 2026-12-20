"""Check first PTC use with the installed AstrBot interpreter, without a model."""

import asyncio
import os
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4


async def main() -> None:
    """Run ordinary and programmatic reads against a disposable AstrBot root.

    Raises:
        RuntimeError: If tool selection, lazy startup or the file read fails.
    """
    import astrbot
    from astrbot.core import db_helper
    from astrbot.core.agent.hooks import BaseAgentRunHooks
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
    from astrbot.core.agent.tool import ToolSet
    from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
    from astrbot.core.provider.entities import LLMResponse, ProviderRequest
    from astrbot.core.provider.provider import Provider
    from astrbot.core.tools.computer_tools.fs import FileReadTool
    from astrbot.core.tools.computer_tools.util import normalize_umo_for_workspace
    from astrbot.core.utils.astrbot_path import get_astrbot_workspaces_path
    from astrbot.core.utils.runtime_env import is_packaged_desktop_runtime

    class ProbeProvider(Provider):
        result = None
        worker_started = False

        def get_current_key(self):
            return "offline"

        def set_key(self, key):
            pass

        async def get_models(self):
            return ["probe"]

        async def text_chat(self, **kwargs):
            if kwargs["contexts"][-1]["role"] == "tool":
                self.result = kwargs["contexts"][-1]["content"]
                self.worker_started = runner._ptc_runtime.process is not None
                return LLMResponse(role="assistant", completion_text="Done.")
            return LLMResponse(
                role="assistant",
                tools_call_name=[name],
                tools_call_args=[args],
                tools_call_ids=["probe"],
            )

    print(f"AstrBot: {astrbot.__file__}, Python: {sys.executable}")
    print(f"Desktop runtime: {is_packaged_desktop_runtime()}")
    umo = "qq:friend:smoke"
    workspace = Path(get_astrbot_workspaces_path()) / normalize_umo_for_workspace(umo)
    workspace.mkdir(parents=True, exist_ok=True)
    marker = uuid4().hex
    (workspace / "probe.txt").write_text(marker, encoding="utf-8")
    profile = {
        "provider_settings": {
            "computer_use_runtime": "local",
            "file_access_default_mode": "workspace",
        }
    }
    context = ContextWrapper(
        context=SimpleNamespace(
            context=SimpleNamespace(get_config=lambda umo: profile),
            event=SimpleNamespace(
                role="admin",
                unified_msg_origin=umo,
                get_sender_id=lambda: "smoke",
                get_extra=lambda *args: None,
            ),
            extra={},
        )
    )
    runner = ToolLoopAgentRunner()
    try:
        await db_helper.initialize()
        for enabled in (False, True, False):
            tools = ToolSet([FileReadTool()])
            name = "run_code" if enabled else FileReadTool.name
            args = (
                {
                    "description": "Read probe",
                    "code": "return (await tools.read_file({path:'probe.txt'})).content",
                }
                if enabled
                else {"path": "probe.txt"}
            )
            provider = ProbeProvider({"modalities": ["text", "tool_use"]}, {})
            await runner.reset(
                provider=provider,
                request=ProviderRequest(prompt="Read probe.txt", func_tool=tools),
                run_context=context,
                tool_executor=FunctionToolExecutor(),
                agent_hooks=BaseAgentRunHooks(),
                ptc_enabled=enabled,
            )
            if tools.names() != [name]:
                raise RuntimeError(f"Expected {name}, got {tools.names()}")
            if runner._ptc_runtime.process or "py_mini_racer" in sys.modules:
                raise RuntimeError("V8 loaded before program execution")
            async for _ in runner.step_until_done(3):
                pass
            result = provider.result
            if marker not in str(result):
                raise RuntimeError(f"{name} failed: {result}")
            if provider.worker_started != enabled:
                raise RuntimeError(f"Unexpected V8 worker state for {name}")
            print(f"PASS ptc_enabled={enabled} {name}")
        print(f"mini-racer {version('mini-racer')}")
    finally:
        await runner.close_ptc()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="astrbot-ptc-") as root:
        os.environ["ASTRBOT_ROOT"] = root
        asyncio.run(main())
