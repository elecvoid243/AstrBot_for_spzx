"""Workspace read-only file APIs through the production Dashboard."""

import hashlib
import os
import shutil
import subprocess

import pytest

from astrbot.core.tools import fs_access
from astrbot.core.workspace import resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

BROWSER = "/api/v1/chat/file-browser"
BINARY = "/api/v1/chat/file-binary"
SEARCH = "/api/v1/chat/file-search"
NAME_SEARCH = "/api/v1/chat/file-name-search"


def auth(account: dict) -> dict[str, str]:
    """Build the signed Dashboard header for an account."""
    return {"Authorization": f"Bearer {account['token']}"}


async def new_session(client, account: dict) -> tuple[str, str]:
    """Create an owned session and return its ID and exact ChatUI origin."""
    headers = auth(account)
    response = await client.get("/api/v1/chat/sessions/new", headers=headers)
    assert response.status_code == 200, response.text
    sid = response.json()["data"]["session_id"]
    umo = f"webchat:FriendMessage:webchat!{account['resource_owner']}!{sid}"
    return sid, umo


def run_git(repo, *args: str) -> None:
    """Run a real Git command against a temporary repository."""
    git = shutil.which("git")
    if not git:
        pytest.skip("Git required")
    subprocess.run(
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
    )


@pytest.mark.asyncio
async def test_workspace_file_browser_contract(ordinary_chat):
    """Exercise file-browser file, directory, caching and error responses."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    sid, umo = await new_session(client, account)
    workspace = (await resolve_run_workspace(umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_bytes(b"first\r\nsecond\r\n")
    (workspace / "gbk.txt").write_bytes("中文\r\n".encode("gbk"))
    (workspace / "manual.pdf").write_bytes(b"%PDF-1.4 fake binary")
    (workspace / "binary.dat").write_bytes(b"\x00\x01\x02")
    docs = workspace / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text("# Guide\nneedle here\n", encoding="utf-8")
    (workspace / ".secret").write_text("needle secret", encoding="utf-8")

    listing = await client.get(
        BROWSER,
        headers=headers,
        params={"umo": umo, "path": str(workspace)},
    )
    assert listing.status_code == 200, listing.text
    assert listing.headers.get("etag")
    entries = listing.json()["data"]["entries"]
    assert [entry["name"] for entry in entries] == [
        "docs",
        "binary.dat",
        "gbk.txt",
        "manual.pdf",
        "notes.txt",
    ]
    assert all(entry["path"].startswith(str(workspace)) for entry in entries)
    cached_listing = await client.get(
        BROWSER,
        headers={**headers, "If-None-Match": listing.headers["etag"]},
        params={"umo": umo, "path": str(workspace)},
    )
    assert cached_listing.status_code == 304
    assert cached_listing.content == b""

    file_view = await client.get(
        BROWSER,
        headers=headers,
        params={"umo": umo, "path": "notes.txt"},
    )
    assert file_view.status_code == 200, file_view.text
    data = file_view.json()["data"]
    assert data["type"] == "file"
    assert data["content"] == "first\nsecond\n"
    assert data["encoding"] == "utf-8"
    assert data["is_binary"] is False
    assert data["newline"] == "\r\n"
    assert (
        data["revision"]
        == hashlib.sha256((workspace / "notes.txt").read_bytes()).hexdigest()
    )
    etag = file_view.headers["etag"]
    not_modified = await client.get(
        BROWSER,
        headers={**headers, "If-None-Match": etag},
        params={"umo": umo, "path": "notes.txt"},
    )
    assert not_modified.status_code == 304
    assert not_modified.content == b""

    gbk = await client.get(
        BROWSER,
        headers=headers,
        params={"umo": umo, "path": "gbk.txt"},
    )
    assert gbk.json()["data"]["content"] == "中文\n"
    assert gbk.json()["data"]["encoding"] in {"cp936", "gbk"}

    missing = await client.get(
        BROWSER,
        headers=headers,
        params={"umo": umo, "path": "missing.txt"},
    )
    assert missing.status_code == 200, missing.text
    assert missing.json()["data"]["type"] is None
    assert missing.json()["data"]["reason"] == "path_not_found"

    binary_view = await client.get(
        BROWSER,
        headers=headers,
        params={"umo": umo, "path": "binary.dat"},
    )
    binary_data = binary_view.json()["data"]
    assert binary_data["is_binary"] is True
    assert binary_data["content"] is None
    assert binary_data["reason"] == "binary_file"

    raw = await client.get(
        BINARY,
        headers=headers,
        params={"umo": umo, "path": "manual.pdf"},
    )
    assert raw.status_code == 200, raw.text
    assert raw.content == b"%PDF-1.4 fake binary"
    assert raw.headers["content-type"] == "application/pdf"
    assert raw.headers.get("etag")
    cached_binary = await client.get(
        BINARY,
        headers={**headers, "If-None-Match": raw.headers["etag"]},
        params={"umo": umo, "path": "manual.pdf"},
    )
    assert cached_binary.status_code == 304
    assert cached_binary.content == b""
    (workspace / "archive.zip").write_bytes(b"zip")
    denied_type = await client.get(
        BINARY,
        headers=headers,
        params={"umo": umo, "path": "archive.zip"},
    )
    assert denied_type.status_code == 415
    assert denied_type.json()["data"]["reason"] == "unsupported_media_type"
    with (workspace / "huge.pdf").open("wb") as stream:
        stream.truncate(50 * 1024 * 1024 + 1)
    too_large = await client.get(
        BINARY,
        headers=headers,
        params={"umo": umo, "path": "huge.pdf"},
    )
    assert too_large.status_code == 413
    assert too_large.json()["data"]["reason"] == "file_too_large"


@pytest.mark.asyncio
async def test_content_and_filename_search_use_workspace_scope(ordinary_chat):
    """Search only the owned workspace using existing filters."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    sid, umo = await new_session(client, account)
    workspace = (await resolve_run_workspace(umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "docs").mkdir(exist_ok=True)
    (workspace / "docs" / "guide.md").write_text(
        "# Guide\nneedle here\n", encoding="utf-8"
    )
    (workspace / "docs" / "other.txt").write_text(
        "needle elsewhere\n", encoding="utf-8"
    )
    (workspace / "root.txt").write_text("needle root\n", encoding="utf-8")
    (workspace / ".hidden").write_text("needle hidden\n", encoding="utf-8")

    content = await client.post(
        SEARCH,
        headers=headers,
        json={
            "umo": umo,
            "pattern": "needle",
            "path_filter": "docs",
            "glob_filter": "*.md",
            "case_sensitive": False,
            "regex": False,
            "max_results": 10,
            "context_chars": 60,
        },
    )
    assert content.status_code == 200, content.text
    body = content.json()["data"]
    assert body["success"] is True
    assert body["reason"] is None
    assert [item["path"] for item in body["results"]] == ["docs/guide.md"]
    assert body["results"][0]["line"] == 2
    assert "needle here" in body["results"][0]["snippet"]

    names = await client.post(
        NAME_SEARCH,
        headers=headers,
        json={
            "umo": umo,
            "pattern": "guide",
            "path_filter": "docs",
            "case_sensitive": False,
            "regex": False,
            "max_results": 10,
        },
    )
    assert names.status_code == 200, names.text
    name_body = names.json()["data"]
    assert name_body["success"] is True
    assert name_body["results"] == [
        {
            "path": "docs/guide.md",
            "name": "guide.md",
            "type": "file",
            "size": (workspace / "docs" / "guide.md").stat().st_size,
        }
    ]

    unsafe = await client.post(
        SEARCH,
        headers=headers,
        json={"umo": umo, "pattern": "needle", "path_filter": "../"},
    )
    assert unsafe.json()["data"]["reason"] == "path_unsafe_filter"
    invalid = await client.post(
        NAME_SEARCH,
        headers=headers,
        json={"umo": umo, "pattern": ""},
    )
    assert invalid.json()["data"]["reason"] == "invalid_pattern"


@pytest.mark.asyncio
async def test_worktree_and_subdirectory_scope_with_real_git(ordinary_chat, tmp_path):
    """Resolve project modules in main and activated worktree checkouts."""
    git = shutil.which("git")
    if not git:
        pytest.skip("Git required")
    client, _, _, _db, admin, users = ordinary_chat
    headers = auth(admin)
    main, feature = tmp_path / "main", tmp_path / "feature"
    main.mkdir()
    run_git(main, "init", "-q")
    (main / "module").mkdir()
    (main / "module" / "a.txt").write_text("main content\n", encoding="utf-8")
    (main / "module" / "image.png").write_bytes(b"main-image")
    run_git(main, "add", "module/a.txt", "module/image.png")
    run_git(main, "commit", "-qm", "initial")
    run_git(main, "worktree", "add", "-qb", "feature", str(feature))
    (feature / "module" / "a.txt").write_text("feature content\n", encoding="utf-8")
    (feature / "module" / "feature.txt").write_text(
        "feature search\n", encoding="utf-8"
    )

    sid, umo = await new_session(client, admin)
    loaded = await client.post(
        "/api/v1/chat/workspace",
        headers=headers,
        json={"umo": umo, "directory": str(main / "module")},
    )
    assert loaded.json()["status"] == "ok", loaded.text

    main_view = await client.get(
        BROWSER,
        headers=headers,
        params={
            "umo": umo,
            "path": str(main / "module" / "a.txt"),
            "worktree": str(main),
        },
    )
    assert main_view.json()["data"]["content"] == "main content\n", main_view.text
    feature_view = await client.get(
        BROWSER,
        headers=headers,
        params={
            "umo": umo,
            "path": str(feature / "module" / "a.txt"),
            "worktree": str(feature),
        },
    )
    assert feature_view.json()["data"]["content"] == "feature content\n", (
        feature_view.text
    )
    wrong_module = await client.get(
        BROWSER,
        headers=headers,
        params={
            "umo": umo,
            "path": str(feature / "a.txt"),
            "worktree": str(feature),
        },
    )
    assert wrong_module.status_code == 403

    activated = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=headers,
        json={"umo": umo, "path": str(feature)},
    )
    assert activated.json()["status"] == "ok", activated.text
    active = await client.get(
        BROWSER,
        headers=headers,
        params={"umo": umo, "path": str(feature / "module" / "a.txt")},
    )
    assert active.json()["data"]["content"] == "feature content\n", active.text
    search = await client.post(
        SEARCH,
        headers=headers,
        json={"umo": umo, "pattern": "feature search"},
    )
    assert search.json()["data"]["results"][0]["path"] == "feature.txt", search.text
    module_ref = await client.get(
        BINARY,
        headers=headers,
        params={
            "umo": umo,
            "path": str(main / "module" / "image.png"),
            "ref": "HEAD",
            "worktree": str(main),
        },
    )
    assert module_ref.status_code == 200, module_ref.text
    assert module_ref.content == b"main-image"

    member = auth(users[0])
    _member_sid, member_umo = await new_session(client, users[0])
    for response in (
        await client.get(BROWSER, headers=member, params={"umo": umo, "path": "a.txt"}),
        await client.get(
            BROWSER, headers=headers, params={"umo": member_umo, "path": "x"}
        ),
    ):
        assert response.status_code == 403, response.text
    foreign_path = await client.get(
        BROWSER,
        headers=member,
        params={"umo": member_umo, "path": str(main / "module" / "a.txt")},
    )
    assert foreign_path.status_code == 403
    bad_worktree = await client.get(
        BROWSER,
        headers=member,
        params={"umo": member_umo, "path": "x", "worktree": str(tmp_path)},
    )
    assert bad_worktree.status_code == 403


@pytest.mark.asyncio
async def test_binary_ref_and_host_path_boundaries(ordinary_chat, tmp_path):
    """Serve whitelisted historical bytes and restrict host reads to admins."""
    git = shutil.which("git")
    if not git:
        pytest.skip("Git required")
    client, _, _, _db, admin, users = ordinary_chat
    admin_headers = auth(admin)
    sid, umo = await new_session(client, admin)
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")
    (repo / "image.png").write_bytes(b"committed-bytes")
    run_git(repo, "add", "image.png")
    run_git(repo, "commit", "-qm", "initial")
    loaded = await client.post(
        "/api/v1/chat/workspace",
        headers=admin_headers,
        json={"umo": umo, "directory": str(repo)},
    )
    assert loaded.json()["status"] == "ok", loaded.text
    ref_bytes = await client.get(
        BINARY,
        headers=admin_headers,
        params={"umo": umo, "path": "image.png", "ref": "HEAD"},
    )
    assert ref_bytes.status_code == 200, ref_bytes.text
    assert ref_bytes.content == b"committed-bytes"
    assert ref_bytes.headers["content-type"] == "image/png"
    missing_ref = await client.get(
        BINARY,
        headers=admin_headers,
        params={"umo": umo, "path": "image.png", "ref": "no-such-ref"},
    )
    assert missing_ref.status_code == 404
    assert missing_ref.json()["data"]["reason"] == "ref_not_found"

    outside = tmp_path / "host secret.pdf"
    outside.write_bytes(b"host pdf")
    host_read = await client.get(
        BROWSER,
        headers=admin_headers,
        params={"umo": umo, "path": str(outside), "scope": "host"},
    )
    assert host_read.status_code == 200, host_read.text
    assert host_read.json()["data"]["content"] == "host pdf"
    host_binary = await client.get(
        BINARY,
        headers=admin_headers,
        params={"umo": umo, "path": str(outside), "scope": "host"},
    )
    assert host_binary.status_code == 200, host_binary.text
    assert host_binary.content == b"host pdf"

    ordinary = auth(users[0])
    _, ordinary_umo = await new_session(client, users[0])
    denied = await client.get(
        BROWSER,
        headers=ordinary,
        params={"umo": ordinary_umo, "path": str(outside), "scope": "host"},
    )
    assert denied.status_code == 403, denied.text
    denied_binary = await client.get(
        BINARY,
        headers=ordinary,
        params={"umo": ordinary_umo, "path": str(outside), "scope": "host"},
    )
    assert denied_binary.status_code == 403, denied_binary.text


@pytest.mark.asyncio
async def test_path_traversal_symlink_escape_and_readonly_mode(ordinary_chat, tmp_path):
    """Reject workspace escapes and ignore agent file access modes."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    sid, umo = await new_session(client, account)
    workspace = (await resolve_run_workspace(umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside secret", encoding="utf-8")
    (workspace / "inside.txt").write_text("inside", encoding="utf-8")
    traversal = await client.get(
        BROWSER,
        headers=headers,
        params={"umo": umo, "path": "../outside.txt"},
    )
    assert traversal.status_code == 403
    absolute_outside = await client.get(
        BROWSER,
        headers=headers,
        params={"umo": umo, "path": str(outside)},
    )
    assert absolute_outside.status_code == 403
    link = workspace / "escape.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        link = None
    if link is not None:
        escaped = await client.get(
            BROWSER,
            headers=headers,
            params={"umo": umo, "path": "escape.txt"},
        )
        assert escaped.status_code == 403, escaped.text
    fs_access.set_mode_for_umo(umo, fs_access.FileAccessMode.READONLY)
    try:
        still_readable = await client.get(
            BROWSER,
            headers=headers,
            params={"umo": umo, "path": "inside.txt"},
        )
        assert still_readable.json()["data"]["content"] == "inside"
        still_searchable = await client.post(
            SEARCH,
            headers=headers,
            json={"umo": umo, "pattern": "inside"},
        )
        assert still_searchable.json()["data"]["success"] is True
    finally:
        fs_access.clear_mode_for_umo(umo)
