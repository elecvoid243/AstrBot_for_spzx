"""Workbench acceptance for the SPCODE-absent and SPCODE-installed cases.

The ChatUI workbench backend — files, documents, file references, review
comments, local and remote Git, the terminal and btw — belongs to AstrBot
core, so it must work with and without the SPCODE plugin. The plugin keeps
only the capabilities that were not migrated: code check, code format,
codegraph, vivado and operation progress.

Set ``ASTRBOT_TEST_SPCODE_ROOT`` to a plugin checkout to also exercise the
installed-plugin environment.
"""

from __future__ import annotations

import importlib
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from astrbot.core.assistant_file_comments import collect_assistant_comments
from tests.test_chat_btw import prepare_chat
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

BROWSER = "/api/v1/chat/file-browser"
BINARY = "/api/v1/chat/file-binary"
DOCS = "/api/v1/chat/docs"
GIT = "/api/v1/chat/git"
TERMINAL = "/api/v1/chat/terminal"
BTW = "/api/v1/chat/btw"
PLUGIN_EXTENSION = "/api/v1/plugins/extensions/spcode"

MIGRATED_PLUGIN_ROUTES = (
    "/spcode/file-browser",
    "/spcode/file-binary",
    "/spcode/file-search",
    "/spcode/file-name-search",
    "/spcode/file-write",
    "/spcode/file-rename",
    "/spcode/file-remove",
    "/spcode/file-remove/restore",
    "/spcode/docs",
    "/spcode/host-file-write",
    "/spcode/host-file-manage",
    "/spcode/git-status",
    "/spcode/git-diff",
    "/spcode/git-log",
    "/spcode/git-file",
    "/spcode/git-branches",
    "/spcode/git-init",
    "/spcode/git-stage",
    "/spcode/git-unstage",
    "/spcode/git-commit",
    "/spcode/git-pull",
    "/spcode/git-push",
    "/spcode/git-remote-set-url",
    "/spcode/git-remote-remove",
    "/spcode/btw",
    "/spcode/terminal/start",
)

REMAINING_PLUGIN_ROUTES = {
    "/spcode/codegraph-set",
    "/spcode/codegraph-init",
    "/spcode/operation-progress",
    "/spcode/codegraph-status",
    "/spcode/vivado-status",
    "/spcode/code-check",
    "/spcode/code-format",
}


def auth(account: dict) -> dict[str, str]:
    """Build the signed Dashboard header for an account."""
    return {"Authorization": f"Bearer {account['token']}"}


async def new_session(client, account: dict) -> tuple[str, str]:
    """Create an owned session and return its ID and exact ChatUI origin."""
    response = await client.get("/api/v1/chat/sessions/new", headers=auth(account))
    assert response.status_code == 200, response.text
    sid = response.json()["data"]["session_id"]
    return sid, f"webchat:FriendMessage:webchat!{account['resource_owner']}!{sid}"


def run_git(repo: Path, *args: str) -> str:
    """Run a real Git command against a temporary repository."""
    git = shutil.which("git")
    if not git:
        pytest.skip("Git required")
    result = subprocess.run(
        [
            git,
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


async def bind_workspace(
    client, headers: dict[str, str], umo: str, directory: Path
) -> None:
    """Bind the session to a project directory."""
    response = await client.post(
        "/api/v1/chat/workspace",
        headers=headers,
        json={"umo": umo, "directory": str(directory)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok", response.text


def review_comment(project: Path) -> list[dict]:
    """Collect one inline review comment for a file inside the project."""
    directive = (
        '::code-comment{title="Finding" body="Explain it." file="notes.txt" start=1}'
    )
    return collect_assistant_comments(f"Review\n\n{directive}\n", str(project))


async def assert_migrated_entries_absent(
    client, headers: dict[str, str], umo: str
) -> None:
    """Every migrated plugin entry is unknown to the extension dispatcher."""
    for route in MIGRATED_PLUGIN_ROUTES:
        response = await client.get(
            f"{PLUGIN_EXTENSION}{route.removeprefix('/spcode')}",
            headers=headers,
            params={"umo": umo},
        )
        assert response.json()["status"] == "error", response.text


@pytest.mark.asyncio
async def test_workbench_is_available_without_the_spcode_plugin(
    ordinary_chat, tmp_path: Path
):
    """Every migrated workbench capability works while SPCODE is absent."""
    client, server, core, db, admin, users = ordinary_chat
    admin_headers = auth(admin)
    _sid, umo = await new_session(client, admin)

    registered_routes = {
        route for route, *_rest in getattr(core.star_context, "registered_web_apis", [])
    }
    assert not registered_routes & set(MIGRATED_PLUGIN_ROUTES)
    assert not registered_routes & set(REMAINING_PLUGIN_ROUTES)

    project = tmp_path / "project"
    project.mkdir()
    (project / "notes.txt").write_text("first\nsecond\n", encoding="utf-8")
    (project / "manual.pdf").write_bytes(b"%PDF-1.4 fake binary")
    await bind_workspace(client, admin_headers, umo, project)

    listing = await client.get(
        BROWSER, headers=admin_headers, params={"umo": umo, "path": "notes.txt"}
    )
    assert listing.status_code == 200, listing.text
    assert listing.json()["data"]["content"] == "first\nsecond\n"

    created = await client.post(
        DOCS,
        headers=admin_headers,
        json={"umo": umo, "path": "guide.md", "content": "# Guide\n"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "ok", created.text
    assert (project / "guide.md").read_text(encoding="utf-8") == "# Guide\n"

    reference = await client.get(
        BROWSER,
        headers=admin_headers,
        params={"umo": umo, "path": str(project / "notes.txt")},
    )
    assert reference.status_code == 200, reference.text
    assert reference.json()["data"]["type"] == "file"
    binary = await client.get(
        BINARY,
        headers=admin_headers,
        params={"umo": umo, "path": str(project / "manual.pdf")},
    )
    assert binary.status_code == 200, binary.text

    assert [comment["file"] for comment in review_comment(project)] == ["notes.txt"]

    run_git(project, "init", "-q")
    run_git(project, "add", ".")
    run_git(project, "commit", "-qm", "initial")
    status = await client.get(
        f"{GIT}-status", headers=admin_headers, params={"umo": umo}
    )
    assert status.status_code == 200, status.text
    assert status.json()["data"]["success"] is True

    bare = tmp_path / "bare.git"
    bare.mkdir()
    run_git(bare, "init", "-q", "--bare")
    remote = await client.post(
        f"{GIT}-remote-set-url",
        headers=admin_headers,
        json={"umo": umo, "remote": "origin", "url": str(bare)},
    )
    assert remote.status_code == 200, remote.text
    assert remote.json()["data"]["configured"] is True

    started = await client.post(
        f"{TERMINAL}/start", headers=admin_headers, json={"umo": umo}
    )
    assert started.status_code == 200, started.text

    ctx = await prepare_chat(client, server, core, db, users[0])
    btw = await client.post(
        BTW,
        headers=auth(users[0]),
        json={"umo": ctx["umo"], "prompt": "one-off question"},
    )
    assert btw.status_code == 200, btw.text
    assert btw.json()["data"]["success"] is True

    user = users[0]
    user_headers = auth(user)
    _user_sid, user_umo = await new_session(client, user)
    for url, payload in (
        (
            f"{GIT}-remote-set-url",
            {"umo": user_umo, "remote": "origin", "url": str(bare)},
        ),
        (f"{TERMINAL}/start", {"umo": user_umo}),
    ):
        denied = await client.post(url, headers=user_headers, json=payload)
        assert denied.status_code == 403, denied.text


@pytest.mark.asyncio
async def test_workbench_and_plugin_capabilities_coexist_with_the_plugin_installed(
    ordinary_chat, tmp_path: Path
):
    """The installed plugin keeps its own capabilities without owning the workbench."""
    root = os.environ.get("ASTRBOT_TEST_SPCODE_ROOT")
    if not root:
        pytest.skip("Set ASTRBOT_TEST_SPCODE_ROOT to exercise the installed plugin")
    package = types.ModuleType("native_workspace_spcode")
    package.__path__ = [root]
    sys.modules[package.__name__] = package
    main = importlib.import_module(f"{package.__name__}.main")
    webapi = importlib.import_module(f"{package.__name__}.tools.webapi")

    client, _server, core, _db, admin, _users = ordinary_chat
    admin_headers = auth(admin)
    _sid, umo = await new_session(client, admin)

    registered: list[tuple[str, object, list[str], str]] = []
    core.star_context.register_web_api = lambda route, view_handler, methods, desc: (
        registered.append((route, view_handler, methods, desc))
    )
    core.star_context.registered_web_apis = registered
    core.star_context.get_config = lambda umo=None: core.astrbot_config
    plugin = main.SPCodeToolkit.__new__(main.SPCodeToolkit)
    plugin.context = core.star_context
    plugin._config = dict(main._DEFAULT_CONFIG)
    plugin._webapi_active = True
    webapi.register_webapi_routes(plugin)

    routes = {route for route, *_rest in registered}
    assert routes == REMAINING_PLUGIN_ROUTES
    assert not routes & set(MIGRATED_PLUGIN_ROUTES)

    project = tmp_path / "project"
    project.mkdir()
    (project / "notes.txt").write_text("first\nsecond\n", encoding="utf-8")
    await bind_workspace(client, admin_headers, umo, project)
    listing = await client.get(
        BROWSER, headers=admin_headers, params={"umo": umo, "path": "notes.txt"}
    )
    assert listing.status_code == 200, listing.text
    assert listing.json()["data"]["content"] == "first\nsecond\n"

    # The plugin owns no workbench route, so every migrated entry stays absent.
    await assert_migrated_entries_absent(client, admin_headers, umo)
