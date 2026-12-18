"""Remote Git operations and the administrator boundary through the Dashboard."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from astrbot.core.workspace import resolve_run_workspace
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


async def load_workspace(client, headers: dict[str, str], umo: str, directory: Path):
    """Bind a session to a project directory."""
    response = await client.post(
        "/api/v1/chat/workspace",
        headers=headers,
        json={"umo": umo, "directory": str(directory)},
    )
    assert response.json()["status"] == "ok", response.text


def init_bare(bare: Path) -> Path:
    """Create a bare repository used as the local remote."""
    bare.mkdir(parents=True, exist_ok=True)
    git(bare, "init", "-q", "--bare")
    git(bare, "symbolic-ref", "HEAD", "refs/heads/main")
    return bare


def init_repo(repo: Path, files: dict[str, str] | None = None) -> None:
    """Create a repository with one initial commit on main."""
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    for relative, text in (files or {"a.txt": "one\n"}).items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    git(repo, "add", "-A", "--", ".")
    git(repo, "commit", "-qm", "initial")
    configure_identity(repo)


def configure_identity(repo: Path) -> None:
    """Persist a repository-local commit identity for core Git execution."""
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "config", "merge.conflictstyle", "merge")
    git(repo, "config", "pull.rebase", "false")


def commit_file(repo: Path, relative: str, text: str, message: str) -> str:
    """Write a file, commit it and return the resulting HEAD SHA."""
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode("utf-8"))
    git(repo, "add", "--", relative)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def remote_url(bare: Path) -> str:
    """Return a local path usable as a Git remote URL."""
    return bare.as_posix()


@pytest.mark.asyncio
async def test_administrator_pulls_pushes_and_manages_remote_addresses(
    ordinary_chat, tmp_path: Path
):
    """An administrator configures a remote, pushes, pulls and removes it."""
    client, _, _, _db, admin, _users = ordinary_chat
    headers = auth(admin)
    _sid, umo = await new_session(client, admin)
    bare = init_bare(tmp_path / "bare.git")
    repo = tmp_path / "repo"
    init_repo(repo, {"a.txt": "one\n"})
    await load_workspace(client, headers, umo, repo)

    added = await client.post(
        f"{GIT}-remote-set-url",
        headers=headers,
        json={"umo": umo, "remote": "origin", "url": remote_url(bare)},
    )
    assert added.status_code == 200, added.text
    added_data = added.json()["data"]
    assert added_data["success"] is True
    assert added_data["configured"] is True
    assert added_data["action"] == "added"
    assert added_data["remote"] == "origin"
    assert added_data["remotes"] == ["origin"]

    unchanged = await client.post(
        f"{GIT}-remote-set-url",
        headers=headers,
        json={"umo": umo, "remote": "origin", "url": remote_url(bare)},
    )
    assert unchanged.json()["data"]["action"] == "unchanged"

    other = tmp_path / "other.git"
    init_bare(other)
    updated = await client.post(
        f"{GIT}-remote-set-url",
        headers=headers,
        json={"umo": umo, "remote": "origin", "url": remote_url(other)},
    )
    assert updated.json()["data"]["action"] == "updated"
    assert updated.json()["data"]["url"] == remote_url(other)
    await client.post(
        f"{GIT}-remote-set-url",
        headers=headers,
        json={"umo": umo, "remote": "origin", "url": remote_url(bare)},
    )

    invalid_url = await client.post(
        f"{GIT}-remote-set-url",
        headers=headers,
        json={"umo": umo, "remote": "origin", "url": " "},
    )
    assert invalid_url.json()["data"]["reason"] == "invalid_url"
    invalid_remote = await client.post(
        f"{GIT}-remote-set-url",
        headers=headers,
        json={"umo": umo, "remote": "-bad", "url": remote_url(bare)},
    )
    assert invalid_remote.json()["data"]["reason"] == "invalid_remote"

    pushed_sha = commit_file(repo, "pushed.txt", "pushed\n", "push work")
    pushed = await client.post(
        f"{GIT}-push", headers=headers, json={"umo": umo, "branch": "main"}
    )
    assert pushed.status_code == 200, pushed.text
    pushed_data = pushed.json()["data"]
    assert pushed_data["success"] is True
    assert pushed_data["pushed"] is True
    assert pushed_data["set_upstream"] is True
    assert pushed_data["remote"] == "origin"
    assert pushed_data["branch"] == "main"
    assert pushed_data["remote_branch"] == "origin/main"
    assert pushed_data["local_sha"] == pushed_sha
    assert pushed_data["upstream"] == "origin/main"
    assert git(bare, "rev-parse", "main").stdout.strip() == pushed_sha

    again = await client.post(
        f"{GIT}-push", headers=headers, json={"umo": umo, "branch": "main"}
    )
    assert again.json()["data"]["pushed"] is False

    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", remote_url(bare), "clone")
    configure_identity(clone)
    remote_sha = commit_file(clone, "remote.txt", "remote\n", "remote work")
    git(clone, "push", "-q", "origin", "main")

    pulled = await client.post(f"{GIT}-pull", headers=headers, json={"umo": umo})
    assert pulled.status_code == 200, pulled.text
    pulled_data = pulled.json()["data"]
    assert pulled_data["success"] is True
    assert pulled_data["pulled"] is True
    assert pulled_data["updated"] is True
    assert pulled_data["mode"] == "merge"
    assert pulled_data["remote"] == "origin"
    assert pulled_data["branch"] == "main"
    assert pulled_data["after_sha"] == remote_sha
    assert pulled_data["fast_forward"] is True
    assert "remote.txt" in pulled_data["files_touched"]
    assert (repo / "remote.txt").read_text(encoding="utf-8") == "remote\n"

    up_to_date = await client.post(
        f"{GIT}-pull", headers=headers, json={"umo": umo}
    )
    assert up_to_date.json()["data"]["updated"] is False

    missing_remote = await client.post(
        f"{GIT}-pull", headers=headers, json={"umo": umo, "remote": "absent"}
    )
    assert missing_remote.json()["data"]["reason"] == "remote_not_found"

    removed = await client.post(
        f"{GIT}-remote-remove", headers=headers, json={"umo": umo, "remote": "origin"}
    )
    assert removed.status_code == 200, removed.text
    removed_data = removed.json()["data"]
    assert removed_data["success"] is True
    assert removed_data["removed"] is True
    assert removed_data["remote"] == "origin"
    assert removed_data["remotes"] == []
    assert "origin" not in git(repo, "remote").stdout

    absent = await client.post(
        f"{GIT}-remote-remove", headers=headers, json={"umo": umo, "remote": "origin"}
    )
    assert absent.json()["data"]["reason"] == "remote_not_found"


@pytest.mark.asyncio
async def test_ordinary_account_cannot_run_remote_operations(
    ordinary_chat, tmp_path: Path
):
    """An ordinary account is refused before any remote or file change."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    bare = init_bare(tmp_path / "bare.git")
    repo = (await resolve_run_workspace(umo, db)).cwd
    init_repo(repo, {"a.txt": "one\n"})
    git(repo, "remote", "add", "origin", remote_url(bare))
    before_head = git(repo, "rev-parse", "HEAD").stdout.strip()
    before_remotes = git(repo, "remote").stdout

    for endpoint, payload in (
        (f"{GIT}-pull", {"umo": umo}),
        (f"{GIT}-push", {"umo": umo, "branch": "main"}),
        (f"{GIT}-remote-set-url", {"umo": umo, "remote": "extra", "url": "x"}),
        (f"{GIT}-remote-remove", {"umo": umo, "remote": "origin"}),
    ):
        denied = await client.post(endpoint, headers=headers, json=payload)
        assert denied.status_code == 403, denied.text

    assert git(repo, "rev-parse", "HEAD").stdout.strip() == before_head
    assert git(repo, "remote").stdout == before_remotes
    assert git(repo, "status", "--porcelain").stdout.strip() == ""
    assert git(bare, "branch").stdout.strip() == ""


@pytest.mark.asyncio
async def test_session_owner_reads_remote_list_but_only_admin_writes(
    ordinary_chat, tmp_path: Path
):
    """The session owner still reads the remote list of the own workspace."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    bare = init_bare(tmp_path / "bare.git")
    repo = (await resolve_run_workspace(umo, db)).cwd
    init_repo(repo)
    git(repo, "remote", "add", "origin", remote_url(bare))

    listed = await client.get(f"{GIT}-remotes", headers=headers, params={"umo": umo})
    assert listed.status_code == 200, listed.text
    listed_data = listed.json()["data"]
    assert listed_data["success"] is True
    assert listed_data["remotes"] == [
        {"name": "origin", "url": remote_url(bare)}
    ]

    other = users[1]
    other_headers = auth(other)
    _other_sid, other_umo = await new_session(client, other)
    foreign = await client.get(
        f"{GIT}-remotes", headers=other_headers, params={"umo": umo}
    )
    assert foreign.status_code == 403, foreign.text

    crossed = await client.post(
        f"{GIT}-push", headers=other_headers, json={"umo": umo, "branch": "main"}
    )
    assert crossed.status_code == 403, crossed.text
    assert git(repo, "remote").stdout.strip() == "origin"


@pytest.mark.asyncio
async def test_remote_operations_follow_the_active_worktree(
    ordinary_chat, tmp_path: Path
):
    """A push from an active worktree leaves the main worktree untouched."""
    client, _, _, _db, admin, _users = ordinary_chat
    headers = auth(admin)
    _sid, umo = await new_session(client, admin)
    bare = init_bare(tmp_path / "bare.git")
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    (main / "module").mkdir()
    (main / "module" / "a.txt").write_text("main\n", encoding="utf-8")
    git(main, "add", "module/a.txt")
    git(main, "commit", "-qm", "initial")
    configure_identity(main)
    git(main, "remote", "add", "origin", remote_url(bare))
    feature = tmp_path / "feature"
    git(main, "worktree", "add", "-qb", "feature", str(feature))
    configure_identity(feature)
    await load_workspace(client, headers, umo, main / "module")

    main_head = git(main, "rev-parse", "main").stdout.strip()
    commit_file(feature, "module/a.txt", "feature\n", "feature work")
    pushed = await client.post(
        f"{GIT}-push",
        headers=headers,
        json={"umo": umo, "branch": "feature", "worktree": str(feature)},
    )
    assert pushed.status_code == 200, pushed.text
    pushed_data = pushed.json()["data"]
    assert pushed_data["success"] is True
    assert pushed_data["pushed"] is True
    assert pushed_data["remote"] == "origin"
    assert pushed_data["branch"] == "feature"
    assert git(bare, "rev-parse", "feature").stdout.strip() == pushed_data["local_sha"]
    assert git(main, "rev-parse", "main").stdout.strip() == main_head
