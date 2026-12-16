"""Exercise native worktree selection with real repositories and tools."""

import shutil
import subprocess

import pytest

from astrbot.core.tools import fs_access
from astrbot.core.tools.computer_tools.fs import FileReadTool, FileWriteTool, GrepTool
from astrbot.core.tools.computer_tools.patch_tool import ApplyPatchTool
from astrbot.core.tools.computer_tools.python import LocalPythonTool
from astrbot.core.tools.computer_tools.shell import ExecuteShellTool
from astrbot.core.workspace import resolve_run_workspace
from tests.test_computer_fs_tools import _make_context
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

WORKSPACE = "/api/v1/chat/workspace"
TREES = "/api/v1/chat/worktrees"
ACTIVATE = f"{TREES}/activate"


@pytest.fixture
def trees(tmp_path):
    """Create a project module, a feature checkout and a checkout without it.

    Args:
        tmp_path: Isolated Git repositories.

    Returns:
        Main, feature, incomplete and unrelated repository paths.
    """
    git = shutil.which("git")
    if not git:
        pytest.skip("Git required")
    main, feature, empty, other = [
        tmp_path / name for name in ("main repo", "feature", "empty", "other")
    ]

    def run(*args):
        subprocess.run(
            [
                git,
                "-C",
                str(main),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                *args,
            ],
            check=True,
            capture_output=True,
        )

    main.mkdir()
    run("init")
    run("commit", "--allow-empty", "-m", "empty")
    run("worktree", "add", "-b", "no-module", str(empty))
    (main / "app").mkdir()
    (main / "app/name.txt").write_text("main", encoding="utf-8")
    run("add", "app")
    run("commit", "-m", "add app")
    run("worktree", "add", "-b", "feature", str(feature))
    (feature / "app/name.txt").write_text("feature", encoding="utf-8")
    run("worktree", "lock", str(empty))
    run("init", str(other))
    (other / "app").mkdir()
    return main, feature, empty, other


@pytest.mark.asyncio
async def test_worktree_selection_is_scoped_to_one_session_and_module(
    ordinary_chat, trees
):
    """Allow only the two selected module roots and keep an in-flight selection.

    Args:
        ordinary_chat: Authenticated Dashboard and database.
        trees: Real registered and unrelated worktrees.
    """
    main, feature, empty, other = trees
    client, _, _, db, admin, users = ordinary_chat
    headers = {"Authorization": f"Bearer {admin['token']}"}
    sessions = []
    projects = []
    for _ in range(2):
        sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
            "data"
        ]["session_id"]
        umo = f"webchat:FriendMessage:webchat!{admin['resource_owner']}!{sid}"
        sessions.append(umo)
        result = await client.post(
            WORKSPACE,
            headers=headers,
            json={"umo": umo, "directory": str(main / "app")},
        )
        projects.append(result.json()["data"]["project"]["project_id"])
    first, second = sessions
    assert projects[0] == projects[1]
    listing = await client.get(TREES, headers=headers, params={"umo": first})
    assert listing.json()["status"] == "ok", listing.text
    assert {tree["path"] for tree in listing.json()["data"]["worktrees"]} == {
        str(main),
        str(feature),
        str(empty),
    }
    assert next(
        tree
        for tree in listing.json()["data"]["worktrees"]
        if tree["path"] == str(empty)
    )["locked"]
    selected = await client.post(
        ACTIVATE, headers=headers, json={"umo": first, "path": str(feature)}
    )
    assert selected.json()["status"] == "ok", selected.text
    data = selected.json()["data"]
    assert data["project"]["project_id"] == projects[0]
    assert data["directory"] == str(main / "app")
    assert data["cwd"] == str(feature / "app")
    assert data["active_worktree"] == str(feature)
    for path in [empty, other, main / "app"]:
        failed = await client.post(
            ACTIVATE, headers=headers, json={"umo": first, "path": str(path)}
        )
        assert failed.json()["status"] == "error", failed.text
    assert not (empty / "app").exists()
    await db.add_session_to_project(first.split("!")[-1], projects[0], position=1)
    assert (await resolve_run_workspace(first, db)).cwd == feature / "app"
    member = {"Authorization": f"Bearer {users[0]['token']}"}
    assert (
        await client.get(TREES, headers=member, params={"umo": first})
    ).status_code == 403
    assert (
        await client.post(ACTIVATE, headers=member, json={"umo": first, "path": None})
    ).status_code == 403

    from astrbot.core.astr_main_agent import MainAgentBuildConfig, build_main_agent
    from tests.test_tool_loop_agent_runner import MockProvider
    from tests.unit.test_build_main_agent_workspace_injection import (
        CONFIG,
        _make_fake_context,
        _make_fake_event,
    )

    context = _make_fake_context()
    context._db = db
    event = _make_fake_event(first)
    event.role = "admin"
    event.message_obj.sender.user_id = admin["resource_owner"]
    provider = MockProvider()
    provider.provider_config.update({"id": "p1", "modalities": ["text", "tool_use"]})
    result = await build_main_agent(
        event=event,
        plugin_context=context,
        provider=provider,
        config=MainAgentBuildConfig(
            tool_call_timeout=120,
            computer_use_runtime="local",
            kb_agentic_mode=True,
            provider_settings=CONFIG["provider_settings"],
        ),
    )
    assert any(
        str(feature / "app") in part.text
        for part in result.provider_request.extra_user_content_parts
    )
    first_run = result.agent_runner.run_context
    second_run = _make_context(umo=second)
    second_run.context.context._db = db
    second_run.context.extra = {}
    reader, writer = FileReadTool(), FileWriteTool()
    assert await reader.call(first_run, path="name.txt") == "feature"
    assert await reader.call(second_run, path="name.txt") == "main"
    reset = await client.post(
        ACTIVATE, headers=headers, json={"umo": first, "path": None}
    )
    assert reset.json()["data"]["cwd"] == str(main / "app")
    assert (await resolve_run_workspace(first, db)).cwd == main / "app"
    assert "feature" in await ExecuteShellTool().call(first_run, command="cat name.txt")
    assert "feature" in str(
        await LocalPythonTool().call(first_run, code="print(open('name.txt').read())")
    )
    assert "feature" in await GrepTool().call(first_run, pattern="feature")
    fs_access.set_mode_for_umo(first, fs_access.FileAccessMode.WORKSPACE)
    try:
        await writer.call(first_run, path="local.txt", content="active")
        await writer.call(first_run, path=str(main / "app/shared.txt"), content="base")
        assert (feature / "app/local.txt").read_text() == "active"
        assert (main / "app/shared.txt").read_text() == "base"
        await ApplyPatchTool().call(
            first_run, patch="*** Add File: patch.txt\n+scoped\n"
        )
        assert (feature / "app/patch.txt").read_text().strip() == "scoped"
        assert not (main / "app/patch.txt").exists()
        for root in [main, feature, empty, other]:
            denied = await writer.call(
                first_run, path=str(root / "outside.txt"), content="denied"
            )
            assert "restricted" in denied
            assert not (root / "outside.txt").exists()
    finally:
        fs_access.clear_mode_for_umo(first)

    await client.post(
        ACTIVATE, headers=headers, json={"umo": first, "path": str(feature)}
    )
    await db.remove_session_from_project(first.split("!")[-1])
    await db.add_session_to_project(first.split("!")[-1], projects[0])
    assert (await resolve_run_workspace(first, db)).cwd == main / "app"
