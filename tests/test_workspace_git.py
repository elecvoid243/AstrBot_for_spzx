"""Read-only Git workspace APIs through the production Dashboard."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from astrbot.dashboard.services import workspace_git as workspace_git_module
from tests.test_multi_user_chat import account_dashboard as account_dashboard
from tests.test_multi_user_chat import fake_core_lifecycle as fake_core_lifecycle
from tests.test_multi_user_chat import ordinary_chat as ordinary_chat

GIT = "/api/v1/chat/git"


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


def init_repo(repo: Path) -> None:
    """Create a repository with two commits for read API coverage."""
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    (repo / "sub").mkdir()
    (repo / "sub" / "keep.txt").write_text("keep\n", encoding="utf-8")
    git(repo, "add", "a.txt", "sub/keep.txt")
    git(repo, "commit", "-qm", "first")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    (repo / "b.txt").write_text("bee\n", encoding="utf-8")
    git(repo, "add", "a.txt", "b.txt")
    git(repo, "commit", "-qm", "second")


async def load_workspace(client, headers: dict[str, str], umo: str, directory: Path):
    """Bind a session to a project directory."""
    response = await client.post(
        "/api/v1/chat/workspace",
        headers=headers,
        json={"umo": umo, "directory": str(directory)},
    )
    assert response.json()["status"] == "ok", response.text


@pytest.mark.asyncio
async def test_git_read_endpoints_preserve_envelopes_paging_and_etags(
    ordinary_chat, monkeypatch, tmp_path: Path
):
    """Exercise all read-only Git APIs against a real repository."""
    client, _, _, _db, admin, _users = ordinary_chat
    monkeypatch.setattr(
        workspace_git_module,
        "get_astrbot_temp_path",
        lambda: str(tmp_path / "temp"),
    )
    monkeypatch.setattr(
        workspace_git_module,
        "get_astrbot_data_path",
        lambda: str(tmp_path / "data"),
    )
    account = admin
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    repo = tmp_path / "repo"
    init_repo(repo)
    (repo / "a.txt").write_text("work\n", encoding="utf-8")
    (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")
    git(repo, "add", "staged.txt")
    git(repo, "remote", "add", "origin", "https://example.com/repo.git")
    await load_workspace(client, headers, umo, repo)
    base = {"umo": umo}

    probe = await client.get(
        f"{GIT}-repo-check", headers=headers, params={**base, "path": str(repo)}
    )
    assert probe.status_code == 200, probe.text
    probe_data = probe.json()["data"]
    assert probe_data["success"] is True
    assert probe_data["is_git_repo"] is True
    assert probe_data["git_available"] is True

    status = await client.get(f"{GIT}-status", headers=headers, params=base)
    assert status.status_code == 200, status.text
    status_data = status.json()["data"]
    assert status_data["success"] is True
    assert status_data["loaded"] is True
    scopes = {item["path"]: item["scope"] for item in status_data["files"]}
    assert scopes["a.txt"] == "unstaged"
    assert scopes["staged.txt"] == "staged"
    assert scopes["untracked.txt"] == "untracked"
    assert status_data["summary"] == {
        "staged": 1,
        "unstaged": 1,
        "untracked": 1,
        "conflicts": 0,
        "total": 3,
    }
    assert status.headers.get("etag")
    cached_status = await client.get(
        f"{GIT}-status",
        headers={**headers, "If-None-Match": status.headers["etag"]},
        params=base,
    )
    assert cached_status.status_code == 304
    assert cached_status.content == b""

    diff = await client.get(
        f"{GIT}-diff",
        headers=headers,
        params={**base, "scope": "unstaged", "offset": "0", "limit": "1"},
    )
    assert diff.status_code == 200, diff.text
    diff_data = diff.json()["data"]
    assert diff_data["loaded"] is True
    assert diff_data["total_files"] == 1
    assert diff_data["files_changed"][0]["path"] == "a.txt"
    assert diff_data["offset"] == 0 and diff_data["limit"] == 1
    assert diff_data["has_more"] is False
    assert diff_data["etag"] == diff.headers.get("etag")
    cached_diff = await client.get(
        f"{GIT}-diff",
        headers={**headers, "If-None-Match": diff.headers["etag"]},
        params={**base, "scope": "unstaged", "offset": "0", "limit": "1"},
    )
    assert cached_diff.status_code == 304

    paged = await client.get(
        f"{GIT}-diff",
        headers=headers,
        params={**base, "scope": "all", "offset": "0", "limit": "1"},
    )
    paged_data = paged.json()["data"]
    assert paged_data["total_files"] == 2
    assert paged_data["has_more"] is True
    assert len(paged_data["files_changed"]) == 1
    second_page = await client.get(
        f"{GIT}-diff",
        headers=headers,
        params={**base, "scope": "all", "offset": "1", "limit": "1"},
    )
    assert second_page.json()["data"]["has_more"] is False
    assert len(second_page.json()["data"]["files_changed"]) == 1

    staged_diff = await client.get(
        f"{GIT}-diff", headers=headers, params={**base, "scope": "staged"}
    )
    assert [f["path"] for f in staged_diff.json()["data"]["files_changed"]] == [
        "staged.txt"
    ]

    file_patch = await client.get(
        f"{GIT}-diff/file",
        headers=headers,
        params={**base, "scope": "unstaged", "path": "a.txt"},
    )
    assert file_patch.json()["data"]["loaded"] is True
    assert "+work" in file_patch.json()["data"]["diff"]
    not_in_diff = await client.get(
        f"{GIT}-diff/file",
        headers=headers,
        params={**base, "scope": "unstaged", "path": "missing.txt"},
    )
    assert not_in_diff.json()["data"]["reason"] == "path_not_in_diff"
    missing_path = await client.get(
        f"{GIT}-diff/file", headers=headers, params={**base, "scope": "unstaged"}
    )
    assert missing_path.json()["data"]["reason"] == "path_required"
    bad_scope = await client.get(
        f"{GIT}-diff", headers=headers, params={**base, "scope": "weird"}
    )
    assert bad_scope.json()["data"]["reason"] == "invalid_scope"

    full_diff = await client.get(
        f"{GIT}-diff/full", headers=headers, params={**base, "scope": "staged"}
    )
    full_data = full_diff.json()["data"]
    assert full_data["loaded"] is True
    assert "staged.txt" in full_data["diff"]
    assert full_data["files_changed"][0]["path"] == "staged.txt"

    log = await client.get(f"{GIT}-log", headers=headers, params={**base, "n": "1"})
    log_data = log.json()["data"]
    assert log_data["success"] is True
    assert log_data["count"] == 1
    assert log_data["has_more"] is True
    assert log_data["commits"][0]["subject"] == "second"
    assert log_data["commits"][0]["shortstat"]["files"] == 2
    assert log.headers.get("etag")
    cached_log = await client.get(
        f"{GIT}-log",
        headers={**headers, "If-None-Match": log.headers["etag"]},
        params={**base, "n": "1"},
    )
    assert cached_log.status_code == 304
    full_log = await client.get(f"{GIT}-log", headers=headers, params=base)
    commits = full_log.json()["data"]["commits"]
    assert [c["subject"] for c in commits] == ["second", "first"]
    second_sha = commits[0]["sha"]
    first_sha = commits[1]["sha"]

    show = await client.get(
        f"{GIT}-show", headers=headers, params={**base, "ref": second_sha}
    )
    show_data = show.json()["data"]
    assert show_data["success"] is True
    assert show_data["resolved_sha"] == second_sha
    assert {f["path"] for f in show_data["files"]} == {"a.txt", "b.txt"}
    assert show.headers.get("etag")
    show_path = await client.get(
        f"{GIT}-show",
        headers=headers,
        params={**base, "ref": second_sha, "path": "a.txt"},
    )
    file_view = show_path.json()["data"]["file"]
    assert file_view["status"] == "M"
    assert "+two" in file_view["patch"]
    assert file_view["base_content"] == "one\n"
    full_patch = await client.get(
        f"{GIT}-show",
        headers=headers,
        params={**base, "ref": second_sha, "full_patch": "1"},
    )
    assert "+two" in full_patch.json()["data"]["patch"]
    invalid_show = await client.get(
        f"{GIT}-show",
        headers=headers,
        params={**base, "ref": second_sha, "path": "a.txt", "full_patch": "1"},
    )
    assert invalid_show.json()["data"]["reason"] == "invalid_param"
    missing_ref = await client.get(
        f"{GIT}-show", headers=headers, params={**base, "ref": "no-such-ref"}
    )
    assert missing_ref.json()["data"]["reason"] == "ref_not_found"

    branches = await client.get(f"{GIT}-branches", headers=headers, params=base)
    branch_data = branches.json()["data"]
    assert branch_data["success"] is True
    assert branch_data["current"] in {"main", "master"}
    assert [b["name"] for b in branch_data["branches"]]
    assert branch_data["remotes"] == ["origin"]
    assert branch_data["tags"] == []
    assert branches.headers.get("etag")
    cached_branches = await client.get(
        f"{GIT}-branches",
        headers={**headers, "If-None-Match": branches.headers["etag"]},
        params=base,
    )
    assert cached_branches.status_code == 304

    remotes = await client.get(f"{GIT}-remotes", headers=headers, params=base)
    remote_data = remotes.json()["data"]
    assert remote_data["success"] is True
    assert remote_data["remotes"] == [
        {"name": "origin", "url": "https://example.com/repo.git"}
    ]

    stats = await client.get(f"{GIT}-stats", headers=headers, params=base)
    stats_data = stats.json()["data"]
    assert stats_data["success"] is True
    assert stats_data["totals"]["commits"] == 2
    assert stats_data["totals"]["files_changed"] == 3
    assert stats_data["days"]
    assert stats.headers.get("etag")
    cached_stats = await client.get(
        f"{GIT}-stats",
        headers={**headers, "If-None-Match": stats.headers["etag"]},
        params=base,
    )
    assert cached_stats.status_code == 304

    file_at_ref = await client.get(
        f"{GIT}-file",
        headers=headers,
        params={**base, "ref": first_sha, "path": "a.txt"},
    )
    file_data = file_at_ref.json()["data"]
    assert file_data["success"] is True
    assert file_data["content"] == "one\n"
    assert file_data["resolved_sha"] == first_sha
    assert file_data["is_binary"] is False
    assert file_at_ref.headers.get("cache-control") == "no-store"
    index_file = await client.get(
        f"{GIT}-file",
        headers=headers,
        params={**base, "ref": ":index", "path": "staged.txt"},
    )
    assert index_file.json()["data"]["content"] == "staged\n"
    missing_at_ref = await client.get(
        f"{GIT}-file",
        headers=headers,
        params={**base, "ref": first_sha, "path": "b.txt"},
    )
    assert missing_at_ref.json()["data"]["reason"] == "file_missing_at_ref"

    range_diff = await client.get(
        f"{GIT}-file-diff",
        headers=headers,
        params={
            **base,
            "from": first_sha,
            "to": second_sha,
            "path": "a.txt",
        },
    )
    range_data = range_diff.json()["data"]
    assert range_data["success"] is True
    assert range_data["status"] == "modified"
    assert "+two" in range_data["patch"]
    assert range_data["base_content"] == "one\n"
    assert range_diff.headers.get("etag")
    cached_range = await client.get(
        f"{GIT}-file-diff",
        headers={**headers, "If-None-Match": range_diff.headers["etag"]},
        params={
            **base,
            "from": first_sha,
            "to": second_sha,
            "path": "a.txt",
        },
    )
    assert cached_range.status_code == 304
    unchanged = await client.get(
        f"{GIT}-file-diff",
        headers=headers,
        params={**base, "from": first_sha, "to": first_sha, "path": "a.txt"},
    )
    assert unchanged.json()["data"]["status"] == "unchanged"
    bad_from = await client.get(
        f"{GIT}-file-diff",
        headers=headers,
        params={**base, "from": "nope", "to": second_sha, "path": "a.txt"},
    )
    assert bad_from.json()["data"]["reason"] == "ref_not_found"
    assert bad_from.json()["data"]["failing_ref"] == "from"

    exported = await client.post(
        f"{GIT}-file-export",
        headers=headers,
        json={**base, "path": "a.txt", "ref": first_sha},
    )
    export_data = exported.json()["data"]
    assert export_data["success"] is True
    assert export_data["exported"] is True
    assert export_data["size"] == 4
    abs_path = Path(export_data["abs_path"])
    assert abs_path.read_text(encoding="utf-8") == "one\n"
    assert export_data.get("attachment_id")
    bad_export = await client.post(
        f"{GIT}-file-export",
        headers=headers,
        json={**base, "path": "../outside.txt", "ref": first_sha},
    )
    assert bad_export.json()["data"]["reason"] == "path_unsafe"


@pytest.mark.asyncio
async def test_git_read_scope_follows_subdir_worktree_and_accounts(
    ordinary_chat, tmp_path: Path
):
    """Enforce subdirectory, active worktree and ownership boundaries."""
    client, _, _, _db, admin, users = ordinary_chat
    admin_headers = auth(admin)
    _sid, admin_umo = await new_session(client, admin)
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-q")
    (main / "module").mkdir()
    (main / "module" / "a.txt").write_text("main\n", encoding="utf-8")
    (main / "outside.txt").write_text("outside\n", encoding="utf-8")
    git(main, "add", "module/a.txt", "outside.txt")
    git(main, "commit", "-qm", "initial")
    feature = tmp_path / "feature"
    git(main, "worktree", "add", "-qb", "feature", str(feature))
    (feature / "module" / "a.txt").write_text("feature\n", encoding="utf-8")
    (feature / "outside.txt").write_text("changed outside\n", encoding="utf-8")
    await load_workspace(client, admin_headers, admin_umo, main / "module")
    activated = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=admin_headers,
        json={"umo": admin_umo, "path": str(feature)},
    )
    assert activated.json()["status"] == "ok", activated.text

    active_status = await client.get(
        f"{GIT}-status", headers=admin_headers, params={"umo": admin_umo}
    )
    active_files = active_status.json()["data"]["files"]
    assert active_files == [
        {
            "path": "a.txt",
            "x_status": " ",
            "y_status": "M",
            "scope": "unstaged",
        }
    ], active_status.text

    active_patch = await client.get(
        f"{GIT}-diff/file",
        headers=admin_headers,
        params={"umo": admin_umo, "scope": "unstaged", "path": "a.txt"},
    )
    assert "+feature" in active_patch.json()["data"]["diff"]
    main_patch = await client.get(
        f"{GIT}-diff/file",
        headers=admin_headers,
        params={
            "umo": admin_umo,
            "scope": "unstaged",
            "path": "a.txt",
            "worktree": str(main),
        },
    )
    assert main_patch.json()["data"]["reason"] == "path_not_in_diff"

    file_at_ref = await client.get(
        f"{GIT}-file",
        headers=admin_headers,
        params={"umo": admin_umo, "ref": "HEAD", "path": "a.txt"},
    )
    assert file_at_ref.json()["data"]["content"] == "main\n"
    for endpoint, params in (
        (f"{GIT}-log", {"path": "../outside.txt"}),
        (f"{GIT}-show", {"ref": "HEAD", "path": "../outside.txt"}),
        (f"{GIT}-file", {"ref": "HEAD", "path": "../outside.txt"}),
        (
            f"{GIT}-file-diff",
            {"from": "HEAD", "to": "HEAD", "path": "../outside.txt"},
        ),
    ):
        denied = await client.get(
            endpoint, headers=admin_headers, params={"umo": admin_umo, **params}
        )
        assert denied.json()["data"]["success"] is False, denied.text
        assert denied.json()["data"]["reason"] == "path_unsafe"
    wrong_path = await client.get(
        f"{GIT}-repo-check",
        headers=admin_headers,
        params={"umo": admin_umo, "path": str(main)},
    )
    assert wrong_path.status_code == 403

    member = users[0]
    member_headers = auth(member)
    _member_sid, member_umo = await new_session(client, member)
    for response in (
        await client.get(
            f"{GIT}-status", headers=member_headers, params={"umo": admin_umo}
        ),
        await client.get(
            f"{GIT}-status", headers=admin_headers, params={"umo": member_umo}
        ),
        await client.get(
            f"{GIT}-status",
            headers=member_headers,
            params={"umo": member_umo, "worktree": str(feature)},
        ),
    ):
        assert response.status_code == 403, response.text
    cleared = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=admin_headers,
        json={"umo": admin_umo, "path": None},
    )
    assert cleared.json()["status"] == "ok", cleared.text


@pytest.mark.asyncio
async def test_git_workbench_reports_ordinary_directories(
    ordinary_chat, tmp_path: Path
):
    """Ordinary project directories report an uninitialized repository."""
    client, _, _, _db, admin, _users = ordinary_chat
    account = admin
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    directory = tmp_path / "plain"
    directory.mkdir()
    (directory / "note.txt").write_text("plain note", encoding="utf-8")
    await load_workspace(client, headers, umo, directory)
    base = {"umo": umo}

    probe = await client.get(
        f"{GIT}-repo-check",
        headers=headers,
        params={**base, "path": str(directory)},
    )
    assert probe.status_code == 200, probe.text
    probe_data = probe.json()["data"]
    assert probe_data["success"] is False
    assert probe_data["reason"] == "not_a_git_repo"
    assert probe_data["is_git_repo"] is False
    assert probe_data["git_available"] is True

    status = await client.get(f"{GIT}-status", headers=headers, params=base)
    assert status.status_code == 200, status.text
    assert status.json()["data"]["success"] is False
    assert status.json()["data"]["loaded"] is False
    assert status.json()["data"]["reason"] == "not_a_git_repo"

    diff = await client.get(f"{GIT}-diff", headers=headers, params=base)
    assert diff.status_code == 200, diff.text
    assert diff.json()["data"]["loaded"] is False
    assert diff.json()["data"]["reason"] == "not_a_git_repo"
