"""Sandbox transfers through real PTC dispatch and isolated file targets."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot.core.agent.tool import ToolSet
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import project_ptc_tools
from astrbot.core.tools.computer_tools import fs
from tests.test_apply_patch_tool import _context

pytestmark = pytest.mark.asyncio


async def test_transfer_projection():
    upload, download = fs.FileUploadTool(), fs.FileDownloadTool()
    assert await project_ptc_tools(ToolSet([upload, download]), _context(), []) is None
    context = _context(runtime="sandbox", role="member")
    entry = await project_ptc_tools(
        ToolSet([upload, download]), context, [download.name]
    )
    assert entry.tools == {"upload_file": upload}
    assert "download_file" not in entry.description
    cfg = context.context.context.get_config()
    cfg["provider_settings"]["computer_use_require_admin"] = True
    context.context.context.get_config = lambda umo: cfg
    assert await project_ptc_tools(ToolSet([upload, download]), context, []) is None


async def test_isolated_transfer(tmp_path, monkeypatch):
    source = tmp_path / "input.bin"
    source.write_bytes(bytes(range(256)))
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    host = tmp_path / "downloads"
    host.mkdir()
    order = []

    async def upload(path, name):
        assert name == source.name
        order.append("upload")
        await asyncio.sleep(0.02)
        (sandbox / name).write_bytes(Path(path).read_bytes())
        order.append("complete")
        return {"success": True, "file_path": f"work/{name}"}

    async def download(remote, local):
        order.append("download")
        assert Path(local).parent == host
        Path(local).write_bytes((sandbox / Path(remote).name).read_bytes())

    booter = SimpleNamespace(upload_file=upload, download_file=download)
    monkeypatch.setattr(fs, "get_booter", AsyncMock(return_value=booter))
    monkeypatch.setattr(fs, "get_astrbot_temp_path", lambda: str(host))
    context = _context(runtime="sandbox")
    context.context.extra = {}
    context.context.event.get_extra = lambda key: None
    send = context.context.event.send = AsyncMock()
    up, down = fs.FileUploadTool(), fs.FileDownloadTool()
    entry = await project_ptc_tools(ToolSet([up, down]), context, [])
    entry.request = SimpleNamespace(denied_tools=[])
    entry.runtime = PtcRuntime()
    try:
        output = await entry.call(
            context,
            description="Transfer",
            code=f"""
        return Promise.all([
          tools.upload_file({{local_path:{json.dumps(str(source))}}}),
          tools.download_file({{remote_path:"work/input.bin",also_send_to_user:false}})
        ])""",
        )
        uploaded, downloaded = json.loads(output)
        assert order == ["upload", "complete", "download"]
        assert uploaded == {"local_path": str(source), "remote_path": "work/input.bin"}
        assert downloaded["remote_path"] == uploaded["remote_path"]
        assert downloaded["sent_as"] is None
        assert Path(downloaded["local_path"]).read_bytes() == source.read_bytes()
        send.assert_not_awaited()
        assert (
            await entry.call(
                context,
                description="Send",
                code='return (await tools.download_file({remote_path:"work/input.bin"})).sent_as',
            )
            == "file"
        )
        send.assert_awaited_once()
        send.side_effect = RuntimeError("offline")
        output = await entry.call(
            context,
            description="Handle errors",
            code=f"""
        const errors = [];
        try {{await tools.upload_file({{local_path:{json.dumps(str(tmp_path / "missing"))}}})}} catch(e) {{errors.push(e.code)}}
        for (const remote_path of ["missing","work/input.bin"]) {{
          try {{await tools.download_file({{remote_path}})}} catch(e) {{errors.push(e.code)}}
        }}
        return errors""",
        )
        assert json.loads(output) == [
            "FILE_NOT_FOUND",
            "DOWNLOAD_FAILED",
            "SEND_FAILED",
        ]
    finally:
        await entry.runtime.close()

    assert (
        await up.call(context, str(source))
        == "File uploaded successfully to work/input.bin"
    )
    host = tmp_path / "ordinary"
    host.mkdir()
    display = await down.call(context, "work/input.bin", False)
    (target,) = host.iterdir()
    assert display == f"File downloaded successfully to {target}"
