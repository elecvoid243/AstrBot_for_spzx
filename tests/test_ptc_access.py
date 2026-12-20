"""PTC access checks with live file policy changes during a V8 program."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools import computer_tools, fs_access
from astrbot.core.tools.computer_tools import python, shell
from tests.test_apply_patch_tool import _context, workspace  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("readonly", [False, True])
async def test_recheck_access_after_write(workspace, monkeypatch, readonly):  # noqa: F811
    context = _context(mode="workspace")
    agent = context.context
    agent.extra = {}
    agent.event.get_extra = lambda key: None
    agent.event.send = AsyncMock()
    umo = agent.event.unified_msg_origin
    config = agent.context.get_config()
    config["provider_settings"].update(
        file_tool_mode="legacy",
        file_access_readonly_blocked_tools=[
            computer_tools.LocalExecuteShellTool.name,
            computer_tools.LocalPythonTool.name,
        ],
    )
    agent.context.get_config = lambda umo=None: config
    entry = RunCodeTool(
        {
            "write_file": computer_tools.FileWriteTool(),
            "remove_file": computer_tools.FileRemoveTool(),
            "python": computer_tools.LocalPythonTool(),
            "shell": computer_tools.LocalExecuteShellTool(),
        }
    )
    entry.request = SimpleNamespace(denied_tools=[])
    entry.runtime = PtcRuntime()
    other = workspace.parent / "other"
    other.mkdir()
    outside = workspace.parent / "unrelated"
    outside.mkdir()
    target = other / "first.txt"
    # Isolate the existing workspace whitelist and session mode caches.
    monkeypatch.setattr(fs_access, "_dynamic_roots", {})
    monkeypatch.setattr(fs_access, "_mode_overrides", {})
    fs_access.set_dynamic_roots(umo, [other])
    fs_access.set_dynamic_roots("another-session", [outside])
    original = computer_tools.FileWriteTool.call

    async def write_then_restrict(self, context, **kwargs):
        result = await original(self, context, **kwargs)
        if readonly:
            fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.READONLY)
        else:
            fs_access.set_dynamic_roots(umo, None)
        return result

    monkeypatch.setattr(computer_tools.FileWriteTool, "call", write_then_restrict)
    # Denied commands must never reach either execution backend.
    monkeypatch.setattr(shell, "get_booter", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(python, "get_local_booter", Mock(side_effect=AssertionError))
    try:
        output = await entry.call(
            context,
            description="Check current access",
            code=f"const [path,dir,other,readonly]={json.dumps([str(target), str(other), str(outside), readonly])};"
            + """
            const attempt = async promise => {
                try { return (await promise).kind }
                catch (e) { return e.code }
            };
            const first = await attempt(tools.write_file({path,content:"first"}));
            const results = await Promise.all([
                attempt(tools.write_file({path,content:"second"})),
                attempt(tools.remove_file({path:dir,confirm:true})),
                attempt(tools.remove_file({path:other,confirm:true})),
                attempt(tools.write_file({path:"local.txt",content:"ok"})),
                attempt(tools.write_file({path,content:"x",grant_id:"another-call"})),
                ...(readonly ? [
                    attempt(tools.shell({command:"echo denied"})),
                    attempt(tools.python({code:"print(1)"}))
                ] : [
                    attempt(tools.shell({command:"echo denied",confirm:true})),
                    attempt(tools.python({code:"print(1)",grant_id:"another-call"}))
                ])
            ]);
            return [first,...results];
            """,
        )
        denied = "PERMISSION_DENIED"
        invalid = "INVALID_ARGUMENT"
        assert json.loads(output.content[0].text.splitlines()[-1]) == [
            "created",
            denied,
            denied,
            denied,
            denied if readonly else "created",
            invalid,
            *([denied if readonly else invalid] * 2),
        ]
        assert target.read_text() == "first"
        assert outside.exists()
        assert (workspace / "local.txt").exists() is not readonly
        agent.event.send.assert_not_called()
        shell.get_booter.assert_not_called()
        python.get_local_booter.assert_not_called()
    finally:
        await entry.runtime.close()
