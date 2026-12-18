"""Workspace write, rename, recycle-bin delete, docs and host file APIs."""

import hashlib
import shutil
from pathlib import Path

import pytest

from astrbot.core.tools import fs_access
from astrbot.core.workspace import resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

FILE_WRITE = "/api/v1/chat/file-write"
FILE_RENAME = "/api/v1/chat/file-rename"
FILE_REMOVE = "/api/v1/chat/file-remove"
DOCS = "/api/v1/chat/docs"
HOST_WRITE = "/api/v1/chat/host-file-write"
HOST_MANAGE = "/api/v1/chat/host-file-manage"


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


@pytest.fixture
def fake_trash(monkeypatch, tmp_path):
    """Simulate the system recycle bin without touching the host recycle bin."""
    trash = tmp_path / "trash-bin"
    trash.mkdir()
    calls: list[str] = []

    def move(target):
        calls.append(str(target))
        shutil.move(str(target), str(trash / Path(target).name))

    monkeypatch.setattr("send2trash.send2trash", move)
    return trash, calls


@pytest.mark.asyncio
async def test_file_write_preserves_format_and_checks_revisions(ordinary_chat):
    """Preserve encoding/BOM/newlines and enforce disk revision conflicts."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    workspace = (await resolve_run_workspace(umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "crlf.txt").write_bytes(b"old\r\nline\r\n")
    (workspace / "bom.txt").write_bytes(b"\xef\xbb\xbfold\n")
    (workspace / "gbk.txt").write_bytes("旧\r\n".encode("gbk"))
    (workspace / "mixed.txt").write_bytes(b"a\r\nb\r\nc\n")
    (workspace / "latin1.txt").write_bytes("Caf\xe9\r\n".encode("latin-1"))

    for path, content, expected in [
        ("crlf.txt", "new\nline\n", b"new\r\nline\r\n"),
        ("bom.txt", "new\n", b"\xef\xbb\xbfnew\n"),
        ("gbk.txt", "新\n", "新\r\n".encode("gbk")),
        ("mixed.txt", "x\ny\n", b"x\r\ny\r\n"),
    ]:
        response = await client.post(
            FILE_WRITE,
            headers=headers,
            json={"umo": umo, "path": path, "content": content},
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["saved"] is True, data
        assert data["created"] is False
        assert (workspace / path).read_bytes() == expected

    created = await client.post(
        FILE_WRITE,
        headers=headers,
        json={
            "umo": umo,
            "path": ".github/workflows/ci.yml",
            "content": "on: push\n",
        },
    )
    assert created.json()["data"]["saved"] is True
    assert created.json()["data"]["created"] is True
    assert (workspace / ".github" / "workflows" / "ci.yml").read_bytes() == (
        b"on: push\n"
    )

    original = (workspace / "latin1.txt").read_bytes()
    failed = await client.post(
        FILE_WRITE,
        headers=headers,
        json={"umo": umo, "path": "latin1.txt", "content": "你好\n"},
    )
    assert failed.json()["data"]["saved"] is False
    assert failed.json()["data"]["reason"] == "invalid_param"
    assert (workspace / "latin1.txt").read_bytes() == original

    target = workspace / "conflict.txt"
    target.write_bytes(b"one")
    base = hashlib.sha256(b"one").hexdigest()
    payload = {
        "umo": umo,
        "path": "conflict.txt",
        "content": "draft\n",
        "base_revision": base,
    }
    target.write_bytes(b"two")
    conflict = await client.post(FILE_WRITE, headers=headers, json=payload)
    conflict_data = conflict.json()["data"]
    assert conflict_data["saved"] is False
    assert conflict_data["reason"] == "conflict"
    assert conflict_data["revision"] == hashlib.sha256(b"two").hexdigest()
    assert target.read_bytes() == b"two"
    payload["base_revision"] = conflict_data["revision"]
    confirmed = await client.post(FILE_WRITE, headers=headers, json=payload)
    assert confirmed.json()["data"]["saved"] is True
    assert target.read_bytes() == b"draft\n"


@pytest.mark.asyncio
async def test_file_rename_remove_and_docs_crud(ordinary_chat, fake_trash):
    """Rename files, recycle-bin delete, and complete Markdown docs CRUD."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    workspace = (await resolve_run_workspace(umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "src").mkdir()
    (workspace / "src" / "old.txt").write_text("content", encoding="utf-8")
    (workspace / "src" / "taken.txt").write_text("keep", encoding="utf-8")

    renamed = await client.post(
        FILE_RENAME,
        headers=headers,
        json={"umo": umo, "path": "src/old.txt", "new_name": "new.txt"},
    )
    assert renamed.json()["data"]["renamed"] is True
    assert renamed.json()["data"]["new_path"] == "src/new.txt"
    assert (workspace / "src" / "new.txt").read_text() == "content"

    collision = await client.post(
        FILE_RENAME,
        headers=headers,
        json={"umo": umo, "path": "src/new.txt", "new_name": "taken.txt"},
    )
    assert collision.json()["data"]["reason"] == "file_exists"
    traversal = await client.post(
        FILE_RENAME,
        headers=headers,
        json={"umo": umo, "path": "../escape.txt", "new_name": "x.txt"},
    )
    assert traversal.status_code == 403, traversal.text
    git_internal = await client.post(
        FILE_RENAME,
        headers=headers,
        json={"umo": umo, "path": ".git/HEAD", "new_name": "x"},
    )
    assert git_internal.json()["data"]["reason"] == "path_unsafe"

    trash, calls = fake_trash
    removed = await client.post(
        FILE_REMOVE,
        headers=headers,
        json={"umo": umo, "path": "src/taken.txt"},
    )
    assert removed.json()["data"]["deleted"] is True, removed.text
    assert not (workspace / "src" / "taken.txt").exists()
    assert (trash / "taken.txt").read_text() == "keep"
    assert calls == [str(workspace / "src" / "taken.txt")]

    (workspace / "keep.txt").write_bytes(b"keep")
    removed_keep = await client.post(
        FILE_REMOVE,
        headers=headers,
        json={"umo": umo, "path": "keep.txt"},
    )
    assert removed_keep.json()["data"]["deleted"] is True
    assert not (workspace / "keep.txt").exists()

    directory = await client.post(
        FILE_REMOVE,
        headers=headers,
        json={"umo": umo, "path": "src"},
    )
    assert directory.json()["data"]["deleted"] is False
    assert (workspace / "src").is_dir()

    created = await client.post(
        DOCS,
        headers=headers,
        json={"umo": umo, "path": "docs/guide.md", "content": "# Guide\n"},
    )
    assert created.json()["data"]["saved"] is True
    assert created.json()["data"]["created"] is True
    assert (workspace / "docs" / "guide.md").read_text() == "# Guide\n"
    non_md = await client.post(
        DOCS,
        headers=headers,
        json={"umo": umo, "path": "docs/notes.txt", "content": "x"},
    )
    assert non_md.json()["data"]["reason"] == "invalid_param"

    renamed_doc = await client.patch(
        DOCS,
        headers=headers,
        json={
            "umo": umo,
            "path": "docs/guide.md",
            "new_path": "manual/new.md",
        },
    )
    assert renamed_doc.json()["data"]["renamed"] is True
    assert renamed_doc.json()["data"]["new_path"] == "manual/new.md"
    assert (workspace / "manual" / "new.md").exists()

    deleted_doc = await client.request(
        "DELETE",
        DOCS,
        headers=headers,
        json={"umo": umo, "path": "manual/new.md"},
    )
    assert deleted_doc.json()["data"]["deleted"] is True
    assert not (workspace / "manual" / "new.md").exists()
    assert (trash / "new.md").exists()


@pytest.mark.asyncio
async def test_file_remove_and_doc_delete_failures_preserve_files(
    ordinary_chat, monkeypatch, tmp_path
):
    """Recycle-bin failures never fall back to permanent deletion."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    workspace = (await resolve_run_workspace(umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "keep.txt").write_bytes(b"keep")
    (workspace / "keep.md").write_bytes(b"# keep")

    def fail(_path):
        raise OSError("trash unavailable")

    monkeypatch.setattr("send2trash.send2trash", fail)
    removed = await client.post(
        FILE_REMOVE,
        headers=headers,
        json={"umo": umo, "path": "keep.txt"},
    )
    assert removed.json()["data"]["deleted"] is False
    assert removed.json()["data"]["reason"] == "trash_failed"
    assert (workspace / "keep.txt").read_bytes() == b"keep"
    deleted = await client.request(
        "DELETE",
        DOCS,
        headers=headers,
        json={"umo": umo, "path": "keep.md"},
    )
    assert deleted.json()["data"]["deleted"] is False
    assert deleted.json()["data"]["reason"] == "trash_failed"
    assert (workspace / "keep.md").read_bytes() == b"# keep"


@pytest.mark.asyncio
async def test_file_operations_authorize_owner_boundary_and_ignore_mode(
    ordinary_chat, tmp_path
):
    """Manual edits use account ownership, not Agent file modes."""
    client, _, _, db, _admin, users = ordinary_chat
    owner, other = users[0], users[1]
    owner_headers, other_headers = auth(owner), auth(other)
    _sid, owner_umo = await new_session(client, owner)
    _other_sid, other_umo = await new_session(client, other)
    workspace = (await resolve_run_workspace(owner_umo, db)).cwd
    workspace.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")

    for endpoint, payload in [
        (FILE_WRITE, {"path": "x.txt", "content": "x"}),
        (FILE_RENAME, {"path": "x.txt", "new_name": "y.txt"}),
        (FILE_REMOVE, {"path": "x.txt"}),
        (DOCS, {"path": "x.md", "content": "# x"}),
    ]:
        denied = await client.post(
            endpoint,
            headers=other_headers,
            json={"umo": owner_umo, **payload},
        )
        assert denied.status_code == 403, denied.text
    for path in [str(outside), "../outside.txt"]:
        escaped = await client.post(
            FILE_WRITE,
            headers=owner_headers,
            json={"umo": owner_umo, "path": path, "content": "x"},
        )
        assert escaped.status_code == 403, escaped.text
    assert outside.read_text() == "outside"

    (workspace / "inside.txt").write_text("inside", encoding="utf-8")
    fs_access.set_mode_for_umo(owner_umo, fs_access.FileAccessMode.READONLY)
    try:
        saved = await client.post(
            FILE_WRITE,
            headers=owner_headers,
            json={"umo": owner_umo, "path": "inside.txt", "content": "changed"},
        )
        assert saved.json()["data"]["saved"] is True
        renamed = await client.post(
            FILE_RENAME,
            headers=owner_headers,
            json={"umo": owner_umo, "path": "inside.txt", "new_name": "renamed.txt"},
        )
        assert renamed.json()["data"]["renamed"] is True
        assert (workspace / "renamed.txt").read_text() == "changed"
    finally:
        fs_access.clear_mode_for_umo(owner_umo)


@pytest.mark.asyncio
async def test_host_file_write_and_manage_require_admin(
    ordinary_chat, tmp_path, fake_trash, monkeypatch
):
    """Only admins can save, rename or recycle host files outside workspaces."""
    client, _, _, _db, admin, users = ordinary_chat
    admin_headers = auth(admin)
    _sid, admin_umo = await new_session(client, admin)
    _user_sid, user_umo = await new_session(client, users[0])
    target = tmp_path / "host.txt"
    raw = "旧\r\n".encode("gbk")
    target.write_bytes(raw)
    revision = hashlib.sha256(raw).hexdigest()
    body = {
        "umo": admin_umo,
        "path": str(target),
        "content": "新\n",
        "base_revision": revision,
    }
    denied = await client.post(
        HOST_WRITE,
        headers=auth(users[0]),
        json={**body, "umo": user_umo},
    )
    assert denied.status_code == 403, denied.text
    denied_manage = await client.post(
        HOST_MANAGE,
        headers=auth(users[0]),
        json={"umo": user_umo, "path": str(target), "operation": "trash"},
    )
    assert denied_manage.status_code == 403, denied_manage.text
    assert target.read_bytes() == raw

    target.write_bytes(b"external")
    conflict = await client.post(HOST_WRITE, headers=admin_headers, json=body)
    conflict_data = conflict.json()["data"]
    assert conflict_data["saved"] is False
    assert conflict_data["reason"] == "conflict"
    assert conflict_data["revision"] == hashlib.sha256(b"external").hexdigest()
    assert target.read_bytes() == b"external"
    body["base_revision"] = conflict_data["revision"]
    body["content"] = "新\n"
    target.write_bytes("旧\r\n".encode("gbk"))
    body["base_revision"] = hashlib.sha256("旧\r\n".encode("gbk")).hexdigest()
    saved = await client.post(HOST_WRITE, headers=admin_headers, json=body)
    assert saved.json()["data"]["saved"] is True, saved.text
    assert target.read_bytes() == "新\r\n".encode("gbk")
    assert saved.json()["data"]["encoding"] in {"gbk", "cp936"}
    assert saved.json()["data"]["newline"] == "\r\n"

    renamed = await client.post(
        HOST_MANAGE,
        headers=admin_headers,
        json={
            "umo": admin_umo,
            "path": str(target),
            "operation": "rename",
            "new_name": "renamed.txt",
        },
    )
    assert renamed.json()["data"]["renamed"] is True
    moved = tmp_path / "renamed.txt"
    assert moved.exists()

    trash, _calls = fake_trash
    deleted = await client.post(
        HOST_MANAGE,
        headers=admin_headers,
        json={"umo": admin_umo, "path": str(moved), "operation": "trash"},
    )
    assert deleted.json()["data"]["deleted"] is True
    assert not moved.exists()
    assert (trash / "renamed.txt").exists()

    keep = tmp_path / "host-fail.txt"
    keep.write_bytes(b"keep")

    def fail(_path):
        raise OSError("trash unavailable")

    monkeypatch.setattr("send2trash.send2trash", fail)
    failed = await client.post(
        HOST_MANAGE,
        headers=admin_headers,
        json={"umo": admin_umo, "path": str(keep), "operation": "trash"},
    )
    assert failed.json()["data"]["deleted"] is False
    assert failed.json()["data"]["reason"] == "operation_failed"
    assert keep.read_bytes() == b"keep"
