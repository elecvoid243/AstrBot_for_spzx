"""Local Git write APIs through the production Dashboard."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

from astrbot.core.workspace import resolve_run_workspace
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

GIT = "/api/v1/chat/git"
FILE_RESTORE = "/api/v1/chat/file-restore"
FILE_DISCARD_HUNK = "/api/v1/chat/file-discard-hunk"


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


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a real Git command against a temporary repository."""
    executable = shutil.which("git")
    if not executable:
        pytest.skip("Git required")
    return subprocess.run(
        [
            executable,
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


async def load_workspace(client, headers: dict[str, str], umo: str, directory: Path):
    """Bind a session to a project directory."""
    response = await client.post(
        "/api/v1/chat/workspace",
        headers=headers,
        json={"umo": umo, "directory": str(directory)},
    )
    assert response.json()["status"] == "ok", response.text


def init_repo(repo: Path, files: dict[str, str] | None = None) -> None:
    """Create a repository with one initial commit."""
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q")
    for relative, text in (files or {"a.txt": "one\n"}).items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(repo, "add", "-A", "--", ".")
    git(repo, "commit", "-qm", "initial")


def configure_identity(repo: Path) -> None:
    """Persist a repository-local commit identity for core Git execution."""
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")


@pytest.mark.asyncio
async def test_ordinary_owner_initializes_plain_directory_and_commits(
    ordinary_chat, tmp_path: Path
):
    """A regular account can initialize its own plain directory and commit."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    directory = (await resolve_run_workspace(umo, db)).cwd
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "note.txt").write_text("plain note\n", encoding="utf-8")

    non_empty = await client.post(
        f"{GIT}-init",
        headers=headers,
        json={"umo": umo, "path": str(directory), "initial_branch": "main"},
    )
    assert non_empty.status_code == 200, non_empty.text
    assert non_empty.json()["data"]["reason"] == "directory_not_empty"

    init = await client.post(
        f"{GIT}-init",
        headers=headers,
        json={
            "umo": umo,
            "path": str(directory),
            "initial_branch": "main",
            "bare": False,
            "force": True,
        },
    )
    assert init.status_code == 200, init.text
    init_data = init.json()["data"]
    assert init_data["success"] is True
    assert init_data["initialized"] is True
    assert init_data["initial_branch"] == "main"
    assert init_data["bare"] is False
    assert init_data["force"] is True
    assert Path(init_data["path"]) == directory.resolve()
    assert Path(init_data["git_dir"]) == directory.resolve() / ".git"
    assert (directory / ".git").is_dir()
    configure_identity(directory)

    probe = await client.get(
        f"{GIT}-repo-check",
        headers=headers,
        params={"umo": umo, "path": str(directory)},
    )
    assert probe.json()["data"]["success"] is True
    assert probe.json()["data"]["is_git_repo"] is True

    bad_path = await client.post(
        f"{GIT}-init",
        headers=headers,
        json={"umo": umo, "path": "relative/dir"},
    )
    assert bad_path.json()["data"]["reason"] == "path_unsafe"
    already_repo = await client.post(
        f"{GIT}-init",
        headers=headers,
        json={"umo": umo, "path": str(directory), "force": True},
    )
    assert already_repo.json()["data"]["reason"] == "already_a_git_repo"

    traversal = await client.post(
        f"{GIT}-stage",
        headers=headers,
        json={"umo": umo, "files": ["../escape.txt"]},
    )
    assert traversal.json()["data"]["reason"] == "path_unsafe"
    mixed = await client.post(
        f"{GIT}-stage",
        headers=headers,
        json={"umo": umo, "files": ["note.txt"], "all": True},
    )
    assert mixed.json()["data"]["reason"] == "invalid_files"
    missing = await client.post(f"{GIT}-stage", headers=headers, json={"umo": umo})
    assert missing.json()["data"]["reason"] == "invalid_files"

    staged = await client.post(
        f"{GIT}-stage",
        headers=headers,
        json={"umo": umo, "files": ["note.txt"]},
    )
    assert staged.status_code == 200, staged.text
    staged_data = staged.json()["data"]
    assert staged_data["success"] is True
    assert staged_data["staged"] is True
    assert staged_data["files"] == ["note.txt"]
    assert staged_data["staged_count"] == 1
    assert Path(staged_data["directory"]) == directory.resolve()

    unstaged = await client.post(
        f"{GIT}-unstage",
        headers=headers,
        json={"umo": umo, "all": True},
    )
    assert unstaged.status_code == 200, unstaged.text
    unstaged_data = unstaged.json()["data"]
    assert unstaged_data["success"] is True
    assert unstaged_data["unstaged"] is True
    assert unstaged_data["files"] == []
    assert unstaged_data["staged_count"] == 0

    await client.post(
        f"{GIT}-stage", headers=headers, json={"umo": umo, "files": ["note.txt"]}
    )
    committed = await client.post(
        f"{GIT}-commit", headers=headers, json={"umo": umo, "message": "initial commit"}
    )
    assert committed.status_code == 200, committed.text
    commit_data = committed.json()["data"]
    assert commit_data["success"] is True
    assert commit_data["committed"] is True
    assert len(commit_data["sha"]) == 40
    assert commit_data["files"] == ["note.txt"]
    assert commit_data["committed_count"] == 1
    assert commit_data["staged_count"] == 0
    assert git(directory, "log", "-1", "--pretty=%s").stdout.strip() == "initial commit"

    empty_message = await client.post(
        f"{GIT}-commit", headers=headers, json={"umo": umo, "message": ""}
    )
    assert empty_message.json()["data"]["reason"] == "invalid_message"
    nothing = await client.post(
        f"{GIT}-commit", headers=headers, json={"umo": umo, "message": "again"}
    )
    assert nothing.json()["data"]["reason"] == "nothing_to_commit"

    amended = await client.post(
        f"{GIT}-commit-amend",
        headers=headers,
        json={"umo": umo, "message": "initial commit amended\n\nbody"},
    )
    assert amended.status_code == 200, amended.text
    amend_data = amended.json()["data"]
    assert amend_data["success"] is True
    assert amend_data["amended"] is True
    assert amend_data["before_sha"] == commit_data["sha"]
    assert amend_data["after_sha"] != commit_data["sha"]
    assert amend_data["subject"] == "initial commit amended"
    assert "body" in amend_data["message"]
    assert git(directory, "log", "-1", "--pretty=%s").stdout.strip() == (
        "initial commit amended"
    )

    (directory / "note.txt").write_text("staged change\n", encoding="utf-8")
    await client.post(
        f"{GIT}-stage", headers=headers, json={"umo": umo, "files": ["note.txt"]}
    )
    staged_amend = await client.post(
        f"{GIT}-commit-amend",
        headers=headers,
        json={"umo": umo, "message": "should fail"},
    )
    assert staged_amend.json()["data"]["reason"] == "staged_changes_present"
    assert staged_amend.json()["data"]["staged_files"] == ["note.txt"]


@pytest.mark.asyncio
async def test_ordinary_owner_branch_create_switch_delete_protection(
    ordinary_chat, tmp_path: Path
):
    """Branch creation, switching and deletion keep current-branch protection."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    repo = (await resolve_run_workspace(umo, db)).cwd
    init_repo(repo)
    initial = git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    head_sha = git(repo, "rev-parse", "HEAD").stdout.strip()

    created = await client.post(
        f"{GIT}-branch-create",
        headers=headers,
        json={"umo": umo, "name": "feature/x"},
    )
    assert created.status_code == 200, created.text
    created_data = created.json()["data"]
    assert created_data["success"] is True
    assert created_data["created"] is True
    assert created_data["name"] == "feature/x"
    assert created_data["sha"] == head_sha
    assert created_data["current"] == initial
    assert {b["name"] for b in created_data["branches"]} >= {initial, "feature/x"}

    duplicate = await client.post(
        f"{GIT}-branch-create",
        headers=headers,
        json={"umo": umo, "name": "feature/x"},
    )
    assert duplicate.json()["data"]["reason"] == "branch_exists"
    invalid_name = await client.post(
        f"{GIT}-branch-create",
        headers=headers,
        json={"umo": umo, "name": "bad..name"},
    )
    assert invalid_name.json()["data"]["reason"] == "invalid_branch"

    switched = await client.post(
        f"{GIT}-branch-switch",
        headers=headers,
        json={"umo": umo, "name": "feature/x"},
    )
    assert switched.status_code == 200, switched.text
    switch_data = switched.json()["data"]
    assert switch_data["success"] is True
    assert switch_data["switched"] is True
    assert switch_data["current"] == "feature/x"
    assert switch_data["previous"] == initial
    assert switch_data["created"] is False
    branches = {b["name"]: b for b in switch_data["branches"]}
    assert branches["feature/x"]["current"] is True

    cross = await client.post(
        f"{GIT}-branch-switch",
        headers=headers,
        json={"umo": umo, "name": initial, "start_point": "HEAD"},
    )
    assert cross.json()["data"]["reason"] == "invalid_body"
    assert "start_point" in cross.json()["data"]["stderr"]
    cross_create_detach = await client.post(
        f"{GIT}-branch-switch",
        headers=headers,
        json={"umo": umo, "name": "new", "create": True, "detach": True},
    )
    assert cross_create_detach.json()["data"]["reason"] == "invalid_body"

    delete_current = await client.post(
        f"{GIT}-branch-delete",
        headers=headers,
        json={"umo": umo, "name": "feature/x", "force": True},
    )
    assert delete_current.status_code == 200, delete_current.text
    delete_current_data = delete_current.json()["data"]
    assert delete_current_data["reason"] == "branch_is_current"
    assert delete_current_data["was_current"] is True
    assert delete_current_data["current"] == "feature/x"
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "feature/x"

    (repo / "a.txt").write_text("feature work\n", encoding="utf-8")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-qm", "feature commit")

    (repo / "a.txt").write_text("dirty\n", encoding="utf-8")
    dirty = await client.post(
        f"{GIT}-branch-switch",
        headers=headers,
        json={"umo": umo, "name": initial},
    )
    assert dirty.json()["data"]["reason"] == "worktree_dirty"
    forced = await client.post(
        f"{GIT}-branch-switch",
        headers=headers,
        json={"umo": umo, "name": initial, "force": True},
    )
    assert forced.json()["data"]["success"] is True
    assert forced.json()["data"]["current"] == initial

    unmerged = await client.post(
        f"{GIT}-branch-delete",
        headers=headers,
        json={"umo": umo, "name": "feature/x"},
    )
    assert unmerged.json()["data"]["reason"] == "branch_not_merged"
    deleted = await client.post(
        f"{GIT}-branch-delete",
        headers=headers,
        json={"umo": umo, "name": "feature/x", "force": True},
    )
    assert deleted.status_code == 200, deleted.text
    deleted_data = deleted.json()["data"]
    assert deleted_data["success"] is True
    assert deleted_data["deleted"] is True
    assert deleted_data["was_current"] is False
    assert deleted_data["current"] == initial
    branch_names = set(git(repo, "branch", "--format=%(refname:short)").stdout.split())
    assert "feature/x" not in branch_names

    missing_branch = await client.post(
        f"{GIT}-branch-delete",
        headers=headers,
        json={"umo": umo, "name": "no-such-branch", "force": True},
    )
    assert missing_branch.json()["data"]["reason"] == "branch_not_found"


@pytest.mark.asyncio
async def test_file_restore_and_discard_hunk_scopes(ordinary_chat, tmp_path: Path):
    """File restore and hunk discard follow explicit and detected scopes."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[1]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    repo = (await resolve_run_workspace(umo, db)).cwd
    original = "line1\nline2\nline3\nline4\nline5\n"
    init_repo(repo, {"a.txt": original})
    resolved_repo = str(repo.resolve())

    (repo / "a.txt").write_text(original.replace("line1", "changed"), encoding="utf-8")
    restored = await client.post(
        FILE_RESTORE, headers=headers, json={"umo": umo, "file": "a.txt"}
    )
    assert restored.status_code == 200, restored.text
    restored_data = restored.json()["data"]
    assert restored_data["restored"] is True
    assert restored_data["scope"] == "unstaged"
    assert restored_data["file"] == "a.txt"
    assert restored_data["directory"] == resolved_repo
    assert restored_data["worktree"] == resolved_repo
    assert restored_data["umo"] == umo
    assert (repo / "a.txt").read_text(encoding="utf-8") == original

    (repo / "a.txt").write_text(original.replace("line2", "staged"), encoding="utf-8")
    git(repo, "add", "a.txt")
    staged_restore = await client.post(
        FILE_RESTORE, headers=headers, json={"umo": umo, "file": "a.txt"}
    )
    staged_restore_data = staged_restore.json()["data"]
    assert staged_restore_data["restored"] is True
    assert staged_restore_data["scope"] == "staged"
    assert (repo / "a.txt").read_text(encoding="utf-8") == original
    assert git(repo, "diff", "--cached", "--name-only").stdout.strip() == ""

    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")
    untracked = await client.post(
        FILE_RESTORE, headers=headers, json={"umo": umo, "file": "untracked.txt"}
    )
    assert untracked.json()["data"]["restored"] is True
    assert untracked.json()["data"]["scope"] == "unstaged"
    assert not (repo / "untracked.txt").exists()

    not_modified = await client.post(
        FILE_RESTORE, headers=headers, json={"umo": umo, "file": "a.txt"}
    )
    assert not_modified.json()["data"]["restored"] is False
    assert not_modified.json()["data"]["reason"] == "not_modified"
    missing_file = await client.post(FILE_RESTORE, headers=headers, json={"umo": umo})
    assert missing_file.json()["data"]["reason"] == "missing_file"
    traversal = await client.post(
        FILE_RESTORE, headers=headers, json={"umo": umo, "file": "../escape.txt"}
    )
    assert traversal.json()["data"]["reason"] == "path_unsafe"

    (repo / "a.txt").write_text(original.replace("line1", "hunk"), encoding="utf-8")
    patch = git(repo, "diff", "--", "a.txt").stdout
    discarded = await client.post(
        FILE_DISCARD_HUNK,
        headers=headers,
        json={
            "umo": umo,
            "file": "a.txt",
            "patch_text": patch,
            "scope": "unstaged",
        },
    )
    assert discarded.status_code == 200, discarded.text
    discard_data = discarded.json()["data"]
    assert discard_data["discarded"] is True
    assert discard_data["scope"] == "unstaged"
    assert discard_data["hunks_reverted"] == 1
    assert len(discard_data["patch_sha256"]) == 16
    assert discard_data["file"] == "a.txt"
    assert discard_data["directory"] == resolved_repo
    assert (
        discard_data["patch_sha256"]
        == hashlib.sha256(patch.encode("utf-8")).hexdigest()[:16]
    )
    assert (repo / "a.txt").read_text(encoding="utf-8") == original

    (repo / "a.txt").write_text(
        original.replace("line2", "staged-hunk"), encoding="utf-8"
    )
    git(repo, "add", "a.txt")
    staged_patch = git(repo, "diff", "--cached", "--", "a.txt").stdout
    staged_discard = await client.post(
        FILE_DISCARD_HUNK,
        headers=headers,
        json={
            "umo": umo,
            "file": "a.txt",
            "patch_text": staged_patch,
            "scope": "staged",
        },
    )
    assert staged_discard.json()["data"]["discarded"] is True
    assert staged_discard.json()["data"]["scope"] == "staged"
    assert git(repo, "diff", "--cached", "--name-only").stdout.strip() == ""
    assert (repo / "a.txt").read_text(encoding="utf-8").startswith("line1\n")

    git(repo, "checkout", "--", "a.txt")
    empty_patch = await client.post(
        FILE_DISCARD_HUNK,
        headers=headers,
        json={"umo": umo, "file": "a.txt", "patch_text": ""},
    )
    assert empty_patch.json()["data"]["reason"] == "patch_empty"
    mismatch = await client.post(
        FILE_DISCARD_HUNK,
        headers=headers,
        json={
            "umo": umo,
            "file": "a.txt",
            "patch_text": "diff --git a/other.txt b/other.txt\n@@ -1 +1 @@\n-a\n+b\n",
        },
    )
    assert mismatch.json()["data"]["reason"] == "patch_file_mismatch"
    multi = await client.post(
        FILE_DISCARD_HUNK,
        headers=headers,
        json={
            "umo": umo,
            "file": "a.txt",
            "patch_text": (
                "diff --git a/a.txt b/a.txt\n@@ -1 +1 @@\n-a\n+b\n"
                "diff --git a/a.txt b/a.txt\n@@ -2 +2 @@\n-c\n+d\n"
            ),
        },
    )
    assert multi.json()["data"]["reason"] == "multi_file_patch"
    unsafe = await client.post(
        FILE_DISCARD_HUNK,
        headers=headers,
        json={
            "umo": umo,
            "file": "a.txt",
            "patch_text": "diff --git a/../x b/a.txt\n@@ -1 +1 @@\n-a\n+b\n",
        },
    )
    assert unsafe.json()["data"]["reason"] == "patch_unsafe_path"


@pytest.mark.asyncio
async def test_local_git_writes_follow_subdir_worktree_and_account_isolation(
    ordinary_chat, tmp_path: Path
):
    """Writes stay inside the owned subdirectory or active worktree."""
    client, _, _, _db, admin, users = ordinary_chat
    admin_headers = auth(admin)
    _sid, admin_umo = await new_session(client, admin)
    main = tmp_path / "main"
    init_repo(
        main,
        {
            "module/a.txt": "main module\n",
            "outside.txt": "main outside\n",
        },
    )
    feature = tmp_path / "feature"
    git(main, "worktree", "add", "-qb", "feature", str(feature))
    await load_workspace(client, admin_headers, admin_umo, main / "module")
    activated = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=admin_headers,
        json={"umo": admin_umo, "path": str(feature)},
    )
    assert activated.json()["status"] == "ok", activated.text
    main_head = git(main, "rev-parse", "HEAD").stdout.strip()

    (feature / "module" / "a.txt").write_text("feature module\n", encoding="utf-8")
    (feature / "outside.txt").write_text("feature outside\n", encoding="utf-8")
    outside_stage = await client.post(
        f"{GIT}-stage",
        headers=admin_headers,
        json={"umo": admin_umo, "files": ["../outside.txt"]},
    )
    assert outside_stage.json()["data"]["reason"] == "path_unsafe"
    staged = await client.post(
        f"{GIT}-stage",
        headers=admin_headers,
        json={"umo": admin_umo, "files": ["a.txt"]},
    )
    assert staged.json()["data"]["success"] is True
    assert staged.json()["data"]["files"] == ["a.txt"]
    committed = await client.post(
        f"{GIT}-commit",
        headers=admin_headers,
        json={"umo": admin_umo, "message": "feature change"},
    )
    assert committed.json()["data"]["committed"] is True, committed.text
    assert git(feature, "log", "-1", "--pretty=%s").stdout.strip() == "feature change"
    assert git(main, "rev-parse", "HEAD").stdout.strip() == main_head
    assert (feature / "outside.txt").read_text(encoding="utf-8") == "feature outside\n"

    (feature / "module" / "a.txt").write_text("restore me\n", encoding="utf-8")
    (feature / "outside.txt").write_text("keep outside\n", encoding="utf-8")
    restored = await client.post(
        FILE_RESTORE,
        headers=admin_headers,
        json={"umo": admin_umo, "file": "a.txt"},
    )
    assert restored.json()["data"]["restored"] is True
    assert (feature / "module" / "a.txt").read_text(
        encoding="utf-8"
    ) == "feature module\n"
    assert (feature / "outside.txt").read_text(encoding="utf-8") == "keep outside\n"
    outside_restore = await client.post(
        FILE_RESTORE,
        headers=admin_headers,
        json={"umo": admin_umo, "file": "../outside.txt"},
    )
    assert outside_restore.json()["data"]["reason"] == "path_unsafe"
    assert (feature / "outside.txt").read_text(encoding="utf-8") == "keep outside\n"

    member = users[0]
    member_headers = auth(member)
    _member_sid, member_umo = await new_session(client, member)
    for response in (
        await client.post(
            f"{GIT}-stage",
            headers=member_headers,
            json={"umo": admin_umo, "files": ["a.txt"]},
        ),
        await client.post(
            f"{GIT}-stage",
            headers=admin_headers,
            json={"umo": member_umo, "files": ["a.txt"]},
        ),
        await client.post(
            f"{GIT}-stage",
            headers=member_headers,
            json={"umo": member_umo, "files": ["a.txt"], "worktree": str(feature)},
        ),
        await client.post(
            f"{GIT}-init",
            headers=member_headers,
            json={"umo": member_umo, "path": str(feature), "force": True},
        ),
    ):
        assert response.status_code == 403, response.text

    cleared = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=admin_headers,
        json={"umo": admin_umo, "path": None},
    )
    assert cleared.json()["status"] == "ok", cleared.text


def test_removed_spcode_local_write_paths_are_not_white_listed() -> None:
    """The core stopped forwarding migrated local Git writes to SPCode."""
    from astrbot.dashboard.api.plugins import SPCODE_CHAT_PATHS

    assert (
        not {
            "git-init",
            "git-stage",
            "git-unstage",
            "git-commit",
            "git-commit-amend",
            "git-branch-create",
            "git-branch-delete",
            "git-branch-switch",
            "file-restore",
            "file-discard-hunk",
        }
        & SPCODE_CHAT_PATHS
    )
