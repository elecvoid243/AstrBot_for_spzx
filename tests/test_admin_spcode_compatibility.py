"""Real SPCode consumers of AstrBot workspace selections and Dashboard auth."""

import asyncio
import importlib
import json
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.workspace import RunWorkspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat


@pytest.mark.asyncio
async def test_spcode_follows_native_worktree(ordinary_chat, monkeypatch, tmp_path):
    root = os.environ.get("ASTRBOT_TEST_SPCODE_ROOT")
    if not root:
        pytest.skip("Set ASTRBOT_TEST_SPCODE_ROOT to exercise actual plugin handlers")
    package = types.ModuleType("native_workspace_spcode")
    package.__path__ = [root]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    main = importlib.import_module(f"{package.__name__}.main")
    webapi = importlib.import_module(f"{package.__name__}.tools.webapi")
    client, _, core, _, admin, users = ordinary_chat
    registered = []
    monkeypatch.setattr(
        core.star_context,
        "register_web_api",
        lambda route, view_handler, methods, desc: registered.append(
            (route, view_handler, methods, desc)
        ),
        raising=False,
    )
    monkeypatch.setattr(core.star_context, "registered_web_apis", registered)
    monkeypatch.setattr(
        core.star_context, "get_config", lambda umo: core.astrbot_config, raising=False
    )
    plugin = main.SPCodeToolkit.__new__(main.SPCodeToolkit)
    plugin.context = core.star_context
    plugin._config = dict(main._DEFAULT_CONFIG)
    plugin._webapi_active = True
    webapi.register_webapi_routes(plugin)
    identities = []
    for account in [admin, *users]:
        headers = {"Authorization": f"Bearer {account['token']}"}
        sid = (await client.get("/api/v1/chat/sessions/new", headers=headers)).json()[
            "data"
        ]["session_id"]
        origin = f"webchat:FriendMessage:webchat!{account['resource_owner']}!{sid}"
        identities.append((headers, origin))
    admin_headers, admin_origin = identities[0]
    directory = tmp_path / "manually-selected"
    directory.mkdir()
    (directory / "example.txt").write_text("administrator project")

    (directory / "module").mkdir()
    (directory / "module" / "example.txt").write_text("module version")
    for args in (
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "Initial",
        ],
        ["worktree", "add", "-qb", "alternate", str(tmp_path / "linked")],
    ):
        await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(directory), *args],
            check=True,
            capture_output=True,
        )
    linked = tmp_path / "linked"
    (linked / "example.txt").write_text("linked content")
    for route, fields in [
        ("workspace", {"directory": str(directory)}),
        ("worktrees/activate", {"path": str(linked)}),
    ]:
        response = await client.post(
            f"/api/v1/chat/{route}",
            headers=admin_headers,
            json={"umo": admin_origin, **fields},
        )
        assert response.json()["status"] == "ok", response.text
    browser = "/api/v1/chat/file-browser"
    git_status = "/api/v1/chat/git-status"
    for base in ["/api/v1/plugins/extensions/spcode", "/api/plug/spcode"]:
        response = await client.get(
            git_status, headers=admin_headers, params={"umo": admin_origin}
        )
        assert "alternate" in response.text, response.text
        removed_git = await client.get(
            f"{base}/git-status", headers=admin_headers, params={"umo": admin_origin}
        )
        assert removed_git.json().get("status") == "error", removed_git.text
        removed = await client.get(
            f"{base}/file-browser",
            headers=admin_headers,
            params={"umo": admin_origin, "path": "example.txt"},
        )
        assert removed.json().get("status") == "error", removed.text
        for caller, own_origin in identities:
            for _, other_origin in identities:
                if own_origin != other_origin:
                    denied = await client.get(
                        git_status,
                        headers=caller,
                        params={"umo": other_origin},
                    )
                    assert denied.status_code == 403
        assert (await client.get(git_status, headers=admin_headers)).status_code == 403
        stale = await client.post(
            f"{base}/file-write",
            headers=admin_headers,
            json={
                "umo": admin_origin,
                "path": "example.txt",
                "content": "stale",
                "worktree": str(tmp_path),
            },
        )
        assert stale.json().get("status") == "error", stale.text
        assert (directory / "example.txt").read_text() == "administrator project"
        assert (linked / "example.txt").read_text() == "linked content"
    current = await client.get(
        browser,
        headers=admin_headers,
        params={"umo": admin_origin, "path": "example.txt"},
    )
    assert "linked content" in current.text, current.text
    preview = await client.get(
        browser,
        headers=admin_headers,
        params={
            "umo": admin_origin,
            "path": "example.txt",
            "worktree": str(directory),
        },
    )
    assert "administrator project" in preview.text, preview.text
    assert not any(
        route.startswith(
            (
                "/spcode/project-",
                "/spcode/git-worktree",
                "/spcode/worktree-",
                "/spcode/terminal/",
            )
        )
        for route, *_ in registered
    )
    # The plugin keeps only the capabilities that were not migrated to the core.
    assert {route for route, *_ in registered} == {
        "/spcode/codegraph-set",
        "/spcode/codegraph-init",
        "/spcode/operation-progress",
        "/spcode/codegraph-status",
        "/spcode/vivado-status",
        "/spcode/code-check",
        "/spcode/code-format",
    }
    # The deleted-file restore alias and the deprecated git_path setting are gone.
    assert not any("/spcode/file-remove/restore" == route for route, *_ in registered)
    schema = json.loads((Path(root) / "_conf_schema.json").read_text(encoding="utf-8"))
    assert "git_path" not in schema
    assert not hasattr(plugin, "agentsmd")
    assert not hasattr(plugin, "project")
    cleared = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=admin_headers,
        json={"umo": admin_origin, "path": None},
    )
    assert cleared.json()["status"] == "ok", cleared.text
    current = await client.get(
        browser,
        headers=admin_headers,
        params={"umo": admin_origin, "path": "example.txt"},
    )
    assert "administrator project" in current.text, current.text

    extras = {}
    event = types.SimpleNamespace(
        run_workspace=RunWorkspace(directory, linked),
        set_extra=extras.__setitem__,
    )
    prompt = f"Directory {linked}\nExample AGENTS.md instructions"
    request = ProviderRequest(system_prompt=prompt)
    await plugin._codegraph_guidance(event, request)
    assert request.system_prompt.count(str(linked)) == 1
    assert request.system_prompt.count("Example AGENTS.md instructions") == 1
    assert "# Inline file review comments" not in request.system_prompt
    assert "_spcode_assistant_comment_root" not in extras
    assert not hasattr(plugin, "_collect_assistant_file_comments")
    module_load = await client.post(
        "/api/v1/chat/workspace",
        headers=admin_headers,
        json={"umo": admin_origin, "directory": str(directory / "module")},
    )
    assert module_load.json()["status"] == "ok", module_load.text
    (linked / "module" / "changed.txt").write_text("module change")
    (linked / "outside.txt").write_text("outside")
    params = {"umo": admin_origin, "worktree": str(linked)}
    status = await client.get(git_status, headers=admin_headers, params=params)
    assert "outside.txt" not in status.text, status.text
    assert [file["path"] for file in status.json()["data"]["files"]] == [
        "changed.txt"
    ], status.text
    historical = await client.get(
        "/api/v1/chat/git-file",
        headers=admin_headers,
        params={**params, "path": "example.txt", "ref": "HEAD"},
    )
    assert "module version" in historical.text, historical.text
