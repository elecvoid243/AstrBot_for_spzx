"""Explicit PTC image selection, Agent isolation and WebChat history."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.types import ImageContent
from PIL import Image

from astrbot.core.agent.hooks import BaseAgentRunHooks
from astrbot.core.agent.runners.tool_loop_agent_runner import ToolLoopAgentRunner
from astrbot.core.agent.tool import ToolSet
from astrbot.core.astr_agent_run_util import run_agent
from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.ptc.runtime import PtcRuntime
from astrbot.core.ptc.tool import RunCodeTool
from astrbot.core.tools.computer_tools import python
from astrbot.core.tools.computer_tools.fs import FileReadTool
from astrbot.core.utils.webchat_access import webchat_resource_owner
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
from tests.test_plugin_tool_discovery import RecordingProvider

pytestmark = pytest.mark.asyncio


async def test_images_to_provider_and_history(workspace, messaging, monkeypatch):
    m = messaging
    monkeypatch.setattr("astrbot.core.db_helper", m.db)
    owner = m.user["resource_owner"]
    for name in ("red", "green", "blue"):
        Image.new("RGB", (8, 8), name).save(workspace / f"{name}.png")
    blue = base64.b64encode((workspace / "blue.png").read_bytes()).decode()
    execute = AsyncMock(
        return_value={"data": {"output": {"images": [{"image/png": blue}]}}}
    )
    monkeypatch.setattr(
        python,
        "get_local_booter",
        lambda: SimpleNamespace(python=SimpleNamespace(exec=execute)),
    )
    provider = RecordingProvider(
        [
            (
                "run_code",
                {
                    "description": "read",
                    "code": """
        const files = await Promise.all(["red.png","green.png"].map(path => tools.read_file({path})));
        const py = await tools.python({code:"show()"});
        state.refs = [...files, py].map(r => r.images[0]);
        console.log(state.refs[0]); return state.refs;
        """,
                },
            ),
            (
                "run_code",
                {
                    "description": "select",
                    "code": "emit_image(state.refs[1]);emit_image(state.refs[2])",
                },
            ),
            None,
        ]
    )
    provider.provider_config["modalities"].append("image")
    context = _context()
    context.context.extra = {}
    event = context.context.event
    event.get_extra = lambda key: None
    event.get_platform_name = event.get_platform_id = lambda: "webchat"
    event.is_stopped = lambda: False
    event.set_result = event.clear_result = Mock()
    acc = BotMessageAccumulator()

    async def send(chain):
        if chain.type in ("tool_call", "tool_call_result", "ptc_trace"):
            acc.add_plain(
                json.dumps(chain.chain[0].data), chain_type=chain.type, streaming=False
            )

    event.send = send
    runner = ToolLoopAgentRunner()
    tool = RunCodeTool(
        {"read_file": FileReadTool(), "python": python.LocalPythonTool()}
    )
    token = webchat_resource_owner.set(owner)
    try:
        await runner.reset(
            provider=provider,
            request=ProviderRequest(prompt="Read", func_tool=ToolSet([tool])),
            run_context=context,
            tool_executor=FunctionToolExecutor(),
            agent_hooks=BaseAgentRunHooks(),
            streaming=False,
        )
        async for _ in run_agent(runner, 5):
            pass
        assert "data:image/" not in str(provider.requests[1])
        assert str(provider.requests[2]).count("data:image/") == 2, acc.parts
        assert blue in str(provider.requests[2])
        assert blue not in str(acc.parts)
        sid = m.ids[0]
        await m.service.save_bot_message(sid, acc.parts, {}, {})
        content = (await m.service.get_session(owner, sid))["history"][0]["content"]
        parent = content["message"][0]["tool_calls"][0]
        assert len(parent["image_attachment_ids"]) == 3
        for call in parent["ptc"]["subcalls"]:
            (index,) = call["image_indices"]
            attachment = await m.db.get_attachment_by_id(
                parent["image_attachment_ids"][index]
            )
            assert attachment.owner == owner
            with Image.open(attachment.path) as image:
                assert image.size == (8, 8)
            if call["name"] == python.LocalPythonTool.name:
                assert (
                    Path(attachment.path).read_bytes()
                    == (workspace / "blue.png").read_bytes()
                )
    finally:
        webchat_resource_owner.reset(token)


async def test_invalid_image_refs_and_state():
    main, other = PtcRuntime(), PtcRuntime()
    image = ImageContent(type="image", mimeType="image/png", data="Z" * 17000000)

    async def dispatch(name, args):
        return {"value": {}, "_images": [image]}

    selected = []
    try:
        ref = await main.execute(
            "const r=await tools.python({}); state.ref=r.images[0];return state.ref",
            ["python"],
            dispatch,
            10000,
        )
        assert json.loads(main._state) == {"ref": ref}
        assert len(ref) == 32
        cache = main._image_file
        assert cache.seek(0, 2) == len(image.data)
        assert "failed" in await main.execute(
            "await tools.python({});throw Error('rollback')",
            ["python"],
            dispatch,
            10000,
        )
        assert cache.seek(0, 2) == len(image.data)
        emit = f'emit_image("{ref}")'
        assert "invalid" in await other.execute(
            emit, [], None, 10000, selected=selected
        )
        assert "invalid" in await main.execute(
            'state.ref="bad";emit_image("/cache/x.png")',
            [],
            None,
            10000,
            selected=selected,
        )
        assert selected == []
        assert (
            await main.execute(
                "emit_image(state.ref)", [], None, 10000, selected=selected
            )
            == ""
        )
        assert selected == [image]
        await main.close()
        assert cache.closed and not main._images
        assert "invalid" in await main.execute(emit, [], None, 10000)
    finally:
        await main.close()
        await other.close()
