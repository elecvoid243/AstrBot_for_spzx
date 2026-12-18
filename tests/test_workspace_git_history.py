"""Git history, conflict, stash and tag APIs through the production Dashboard."""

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


def init_repo(repo: Path, files: dict[str, str] | None = None) -> None:
    """Create a repository with one initial commit on main."""
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    for relative, text in (files or {"a.txt": "one\n"}).items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((text).encode("utf-8"))
    git(repo, "add", "-A", "--", ".")
    git(repo, "commit", "-qm", "initial")


def configure_identity(repo: Path) -> None:
    """Persist a repository-local commit identity for core Git execution."""
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "core.autocrlf", "false")
    git(repo, "config", "merge.conflictstyle", "merge")


def commit_file(repo: Path, relative: str, text: str, message: str) -> str:
    """Write a file, commit it and return the resulting HEAD SHA."""
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes((text).encode("utf-8"))
    git(repo, "add", "--", relative)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.asyncio
async def test_ordinary_owner_runs_history_operations_and_tag(
    ordinary_chat,
):
    """A regular account can merge, cherry-pick, revert, squash, reset and tag."""
    client, _, _, db, _admin, users = ordinary_chat
    account = users[0]
    headers = auth(account)
    _sid, umo = await new_session(client, account)
    repo = (await resolve_run_workspace(umo, db)).cwd
    init_repo(repo, {"a.txt": "one\n", "base.txt": "keep\n"})
    configure_identity(repo)

    initial_conflict = await client.get(
        f"{GIT}-conflict-status", headers=headers, params={"umo": umo}
    )
    assert initial_conflict.status_code == 200, initial_conflict.text
    assert initial_conflict.json()["data"]["in_conflict"] is False
    initial_stash = await client.get(
        f"{GIT}-stash", headers=headers, params={"umo": umo}
    )
    assert initial_stash.status_code == 200, initial_stash.text
    assert initial_stash.json()["data"]["count"] == 0

    git(repo, "checkout", "-qb", "feature")
    commit_file(repo, "feature.txt", "feature\n", "feature work")
    git(repo, "checkout", "main")
    commit_file(repo, "main.txt", "main\n", "main work")

    merged = await client.post(
        f"{GIT}-merge",
        headers=headers,
        json={
            "umo": umo,
            "source": "feature",
            "no_ff": True,
            "message": "merge feature",
        },
    )
    assert merged.status_code == 200, merged.text
    merge_data = merged.json()["data"]
    assert merge_data["success"] is True, merge_data
    assert merge_data["merged"] is True
    assert merge_data["fast_forward"] is False
    assert merge_data["squash"] is False
    assert merge_data["merge_message"] == "merge feature"
    assert len(merge_data["merge_sha"]) == 40
    assert "feature.txt" in merge_data["files_touched"]
    assert merge_data["current"] == "main"
    parents = git(repo, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
    assert len(parents) == 3

    up_to_date = await client.post(
        f"{GIT}-merge", headers=headers, json={"umo": umo, "source": "feature"}
    )
    assert up_to_date.json()["data"]["reason"] == "merge_already_up_to_date"
    exclusive = await client.post(
        f"{GIT}-merge",
        headers=headers,
        json={"umo": umo, "source": "feature", "no_ff": True, "squash": True},
    )
    assert exclusive.json()["data"]["reason"] == "invalid_body"
    invalid_branch = await client.post(
        f"{GIT}-merge", headers=headers, json={"umo": umo, "source": "bad..ref"}
    )
    assert invalid_branch.json()["data"]["reason"] == "invalid_branch"

    (repo / "a.txt").write_bytes(b"dirty\n")
    dirty_merge = await client.post(
        f"{GIT}-merge", headers=headers, json={"umo": umo, "source": "feature"}
    )
    assert dirty_merge.json()["data"]["reason"] == "worktree_dirty"
    (repo / "a.txt").write_bytes(b"one\n")

    revert_source = commit_file(
        repo, "revert-me.txt", "temporary\n", "add temporary file"
    )
    reverted = await client.post(
        f"{GIT}-revert",
        headers=headers,
        json={"umo": umo, "ref": revert_source, "no_edit": True},
    )
    assert reverted.status_code == 200, reverted.text
    revert_data = reverted.json()["data"]
    assert revert_data["success"] is True
    assert revert_data["reverted"] is True
    assert revert_data["revert_sha"] != revert_source
    assert revert_data["revert_message"].startswith("Revert")
    assert "revert-me.txt" in revert_data["files_touched"]
    assert not (repo / "revert-me.txt").exists()
    assert git(repo, "rev-parse", "HEAD").stdout.strip() == revert_data["revert_sha"]
    bad_no_edit = await client.post(
        f"{GIT}-revert",
        headers=headers,
        json={"umo": umo, "ref": revert_data["revert_sha"], "no_edit": False},
    )
    assert bad_no_edit.json()["data"]["reason"] == "invalid_param"
    missing_revert = await client.post(
        f"{GIT}-revert",
        headers=headers,
        json={"umo": umo, "ref": "missing-revert-ref", "no_edit": True},
    )
    assert missing_revert.json()["data"]["reason"] == "commit_not_found"

    git(repo, "checkout", "-qb", "topic")
    topic_sha = commit_file(repo, "topic.txt", "topic\n", "topic work")
    git(repo, "checkout", "main")
    picked = await client.post(
        f"{GIT}-cherry-pick", headers=headers, json={"umo": umo, "ref": topic_sha}
    )
    assert picked.status_code == 200, picked.text
    pick_data = picked.json()["data"]
    assert pick_data["success"] is True
    assert pick_data["picked"] is True
    assert pick_data["ref"] == topic_sha
    assert pick_data["new_sha"] != topic_sha
    assert pick_data["original_message"] == "topic work"
    assert "topic.txt" in pick_data["files_touched"]
    assert (repo / "topic.txt").read_text(encoding="utf-8") == "topic\n"
    missing_pick = await client.post(
        f"{GIT}-cherry-pick",
        headers=headers,
        json={"umo": umo, "ref": "missing-pick-ref"},
    )
    assert missing_pick.json()["data"]["reason"] == "commit_not_found"
    bad_mainline = await client.post(
        f"{GIT}-cherry-pick",
        headers=headers,
        json={"umo": umo, "ref": topic_sha, "mainline": 0},
    )
    assert bad_mainline.json()["data"]["reason"] == "invalid_param"

    squash_one = commit_file(repo, "squash1.txt", "one\n", "squash one")
    squash_two = commit_file(repo, "squash2.txt", "two\n", "squash two")
    before_count = int(git(repo, "rev-list", "--count", "HEAD").stdout.strip())
    squashed = await client.post(
        f"{GIT}-squash",
        headers=headers,
        json={
            "umo": umo,
            "commits": [squash_one, squash_two],
            "message": "squashed two",
        },
    )
    assert squashed.status_code == 200, squashed.text
    squash_data = squashed.json()["data"]
    assert squash_data["success"] is True
    assert squash_data["squashed"] is True
    assert squash_data["squashed_count"] == 2
    assert squash_data["old_head_sha"] == squash_two
    assert squash_data["message"] == "squashed two"
    assert len(squash_data["new_sha"]) == 40 and squash_data["new_sha"] != squash_two
    assert git(repo, "log", "-1", "--pretty=%s").stdout.strip() == "squashed two"
    after_count = int(git(repo, "rev-list", "--count", "HEAD").stdout.strip())
    assert after_count == before_count - 1
    assert (
        git(repo, "rev-parse", "HEAD~1").stdout.strip()
        == git(repo, "rev-parse", f"{squash_one}^").stdout.strip()
    )
    assert "squash1.txt" in squash_data["files_touched"]
    assert "squash2.txt" in squash_data["files_touched"]

    head_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    parent_sha = git(repo, "rev-parse", "HEAD~1").stdout.strip()
    grandparent_sha = git(repo, "rev-parse", "HEAD~2").stdout.strip()
    head_missing = await client.post(
        f"{GIT}-squash",
        headers=headers,
        json={"umo": umo, "commits": [parent_sha, grandparent_sha], "message": "x"},
    )
    assert head_missing.json()["data"]["reason"] == "head_not_selected"
    non_contiguous = await client.post(
        f"{GIT}-squash",
        headers=headers,
        json={"umo": umo, "commits": [head_sha, grandparent_sha], "message": "x"},
    )
    assert non_contiguous.json()["data"]["reason"] == "not_contiguous"
    duplicate = await client.post(
        f"{GIT}-squash",
        headers=headers,
        json={"umo": umo, "commits": [head_sha, head_sha], "message": "x"},
    )
    assert duplicate.json()["data"]["reason"] == "invalid_param"
    bad_message = await client.post(
        f"{GIT}-squash",
        headers=headers,
        json={"umo": umo, "commits": [head_sha, parent_sha], "message": " "},
    )
    assert bad_message.json()["data"]["reason"] == "invalid_message"

    reset_target = git(repo, "rev-parse", "HEAD").stdout.strip()
    reset_commit = commit_file(repo, "reset.txt", "drop me\n", "to reset")
    reset = await client.post(
        f"{GIT}-reset",
        headers=headers,
        json={"umo": umo, "ref": reset_target, "mode": "hard"},
    )
    assert reset.status_code == 200, reset.text
    reset_data = reset.json()["data"]
    assert reset_data["success"] is True
    assert reset_data["reset"] is True
    assert reset_data["before_sha"] == reset_commit
    assert reset_data["after_sha"] == reset_target
    assert reset_data["mode"] == "hard"
    assert not (repo / "reset.txt").exists()
    missing_reset = await client.post(
        f"{GIT}-reset", headers=headers, json={"umo": umo, "mode": "hard"}
    )
    assert missing_reset.json()["data"]["reason"] == "invalid_param"
    dash_reset = await client.post(
        f"{GIT}-reset",
        headers=headers,
        json={"umo": umo, "ref": "--hard", "mode": "hard"},
    )
    assert dash_reset.json()["data"]["reason"] == "invalid_param"
    bad_mode = await client.post(
        f"{GIT}-reset",
        headers=headers,
        json={"umo": umo, "ref": reset_target, "mode": "keep"},
    )
    assert bad_mode.json()["data"]["reason"] == "invalid_param"

    tagged = await client.post(
        f"{GIT}-tag-create",
        headers=headers,
        json={"umo": umo, "tag": "v1.0.0", "rev": reset_target},
    )
    assert tagged.status_code == 200, tagged.text
    tag_data = tagged.json()["data"]
    assert tag_data["success"] is True
    assert tag_data["created"] is True
    assert tag_data["tag"] == "v1.0.0"
    assert tag_data["rev"] == reset_target
    assert tag_data["sha"] == reset_target
    assert git(repo, "rev-parse", "v1.0.0").stdout.strip() == reset_target
    duplicate_tag = await client.post(
        f"{GIT}-tag-create",
        headers=headers,
        json={"umo": umo, "tag": "v1.0.0"},
    )
    assert duplicate_tag.json()["data"]["reason"] == "tag_already_exists"
    invalid_tag = await client.post(
        f"{GIT}-tag-create",
        headers=headers,
        json={"umo": umo, "tag": "bad..name"},
    )
    assert invalid_tag.json()["data"]["reason"] == "invalid_param"
    missing_rev = await client.post(
        f"{GIT}-tag-create",
        headers=headers,
        json={"umo": umo, "tag": "v-missing", "rev": "no-such-rev"},
    )
    assert missing_rev.json()["data"]["reason"] == "ref_not_found"
    head_tag = await client.post(
        f"{GIT}-tag-create", headers=headers, json={"umo": umo, "tag": "v-head"}
    )
    assert (
        head_tag.json()["data"]["sha"] == git(repo, "rev-parse", "HEAD").stdout.strip()
    )


@pytest.mark.asyncio
async def test_merge_conflict_resolve_continue_and_abort(ordinary_chat, tmp_path: Path):
    """Real merge, cherry-pick and revert conflicts resolve, continue and abort."""
    client, _, _, _db, admin, _users = ordinary_chat
    headers = auth(admin)
    _sid, umo = await new_session(client, admin)
    repo = tmp_path / "repo"
    init_repo(repo, {"a.txt": "base\n"})
    configure_identity(repo)
    base_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    await load_workspace(client, headers, umo, repo)

    git(repo, "checkout", "-qb", "feature")
    feature_sha = commit_file(repo, "a.txt", "theirs\n", "feature change")
    git(repo, "checkout", "main")
    commit_file(repo, "a.txt", "ours\n", "main change")

    conflicted = await client.post(
        f"{GIT}-merge",
        headers=headers,
        json={"umo": umo, "source": "feature", "no_ff": True},
    )
    assert conflicted.status_code == 200, conflicted.text
    conflict_data = conflicted.json()["data"]
    assert conflict_data["success"] is False
    assert conflict_data["reason"] == "merge_conflict"
    assert conflict_data["conflict"] is True
    assert conflict_data["operation"] == "merge"
    assert any(
        item["path"] == "a.txt" and item["status"] == "UU"
        for item in conflict_data["conflicted_files"]
    )

    status = await client.get(
        f"{GIT}-conflict-status", headers=headers, params={"umo": umo}
    )
    assert status.status_code == 200, status.text
    status_data = status.json()["data"]
    assert status_data["success"] is True
    assert status_data["in_conflict"] is True
    assert status_data["operation"] == "merge"
    assert status_data["operation_ref"] == feature_sha
    assert status_data["operation_subject"] == "feature change"
    assert status_data["total_conflicted"] == 1
    assert status_data["all_resolved"] is False
    conflict_file = status_data["conflicted_files"][0]
    assert conflict_file["path"] == "a.txt"
    assert conflict_file["status"] == "UU"
    assert conflict_file["binary"] is False
    assert len(conflict_file["hunks"]) == 1
    hunk = conflict_file["hunks"][0]
    assert hunk["index"] == 0
    assert hunk["ours"] == "ours\n"
    assert hunk["theirs"] == "theirs\n"
    assert hunk["ours_label"] == "HEAD"
    assert hunk["theirs_label"] == "feature"
    assert conflict_file["three_way"] == {
        "base": "base",
        "ours": "ours",
        "theirs": "theirs",
    }

    unresolved_continue = await client.post(
        f"{GIT}-conflict-continue", headers=headers, json={"umo": umo}
    )
    assert unresolved_continue.json()["data"]["reason"] == (
        "unresolved_conflicts_remain"
    )
    assert unresolved_continue.json()["data"]["remaining_conflicts"][0]["path"] == (
        "a.txt"
    )
    reset_in_progress = await client.post(
        f"{GIT}-reset",
        headers=headers,
        json={"umo": umo, "ref": base_sha, "mode": "hard"},
    )
    assert reset_in_progress.json()["data"]["reason"] == "operation_in_progress"
    squash_in_progress = await client.post(
        f"{GIT}-squash",
        headers=headers,
        json={"umo": umo, "commits": [base_sha, feature_sha], "message": "x"},
    )
    assert squash_in_progress.json()["data"]["reason"] == "operation_in_progress"

    traversal = await client.post(
        f"{GIT}-conflict-resolve",
        headers=headers,
        json={"umo": umo, "file": "../escape.txt", "resolution": "ours"},
    )
    assert traversal.json()["data"]["reason"] == "path_unsafe"
    not_conflicted = await client.post(
        f"{GIT}-conflict-resolve",
        headers=headers,
        json={"umo": umo, "file": "other.txt", "resolution": "ours"},
    )
    assert not_conflicted.json()["data"]["reason"] == "file_not_conflicted"
    invalid_combo = await client.post(
        f"{GIT}-conflict-resolve",
        headers=headers,
        json={"umo": umo, "all": True, "resolution": "custom", "content": "x"},
    )
    assert invalid_combo.json()["data"]["reason"] == "invalid_body"
    base_choice = await client.post(
        f"{GIT}-conflict-resolve",
        headers=headers,
        json={
            "umo": umo,
            "file": "a.txt",
            "hunks": [{"index": 0, "choice": "base"}],
        },
    )
    assert base_choice.json()["data"]["reason"] == "invalid_param"
    partial = await client.post(
        f"{GIT}-conflict-resolve",
        headers=headers,
        json={"umo": umo, "file": "a.txt", "hunks": []},
    )
    partial_data = partial.json()["data"]
    assert partial_data["success"] is True
    assert partial_data["resolved"] is False
    assert partial_data["partial"] is True
    assert partial_data["mode"] == "hunks"
    assert partial_data["hunks_total"] == 1
    assert partial_data["unresolved_hunks"][0]["index"] == 0
    assert partial_data["remaining_conflicts"][0]["path"] == "a.txt"
    resolved = await client.post(
        f"{GIT}-conflict-resolve",
        headers=headers,
        json={
            "umo": umo,
            "file": "a.txt",
            "hunks": [{"index": 0, "choice": "theirs"}],
        },
    )
    resolved_data = resolved.json()["data"]
    assert resolved_data["success"] is True
    assert resolved_data["resolved"] is True
    assert resolved_data["mode"] == "hunks"
    assert resolved_data["hunks_resolved"] == 1
    assert resolved_data["hunks_total"] == 1
    assert resolved_data["partial"] is False
    assert resolved_data["remaining_conflicts"] == []
    assert resolved_data["all_resolved"] is True
    assert (repo / "a.txt").read_text(encoding="utf-8") == "theirs\n"

    resolved_status = await client.get(
        f"{GIT}-conflict-status", headers=headers, params={"umo": umo}
    )
    resolved_status_data = resolved_status.json()["data"]
    assert resolved_status_data["in_conflict"] is True
    assert resolved_status_data["conflicted_files"] == []
    assert resolved_status_data["resolved_files"] == ["a.txt"]
    assert resolved_status_data["all_resolved"] is True

    continued = await client.post(
        f"{GIT}-conflict-continue",
        headers=headers,
        json={"umo": umo, "message": "custom merge msg"},
    )
    assert continued.status_code == 200, continued.text
    continue_data = continued.json()["data"]
    assert continue_data["success"] is True
    assert continue_data["continued"] is True
    assert continue_data["operation"] == "merge"
    assert continue_data["commit_message"] == "custom merge msg"
    assert "a.txt" in continue_data["files_touched"]
    assert continue_data["current"] == "main"
    assert git(repo, "log", "-1", "--pretty=%s").stdout.strip() == "custom merge msg"

    no_conflict = await client.get(
        f"{GIT}-conflict-status", headers=headers, params={"umo": umo}
    )
    assert no_conflict.json()["data"]["in_conflict"] is False
    assert no_conflict.json()["data"]["all_resolved"] is True
    no_continue = await client.post(
        f"{GIT}-conflict-continue", headers=headers, json={"umo": umo}
    )
    assert no_continue.json()["data"]["reason"] == "no_conflict_in_progress"
    no_abort = await client.post(
        f"{GIT}-conflict-abort", headers=headers, json={"umo": umo}
    )
    assert no_abort.json()["data"]["reason"] == "no_conflict_in_progress"

    git(repo, "checkout", "-qb", "feature2")
    feature2_sha = commit_file(repo, "a.txt", "theirs2\n", "feature2 change")
    git(repo, "checkout", "main")
    commit_file(repo, "a.txt", "ours2\n", "main2 change")
    head_before_abort = git(repo, "rev-parse", "HEAD").stdout.strip()
    await client.post(
        f"{GIT}-merge",
        headers=headers,
        json={"umo": umo, "source": "feature2", "no_ff": True},
    )
    abort_status = await client.get(
        f"{GIT}-conflict-status", headers=headers, params={"umo": umo}
    )
    assert abort_status.json()["data"]["operation"] == "merge"
    assert abort_status.json()["data"]["operation_ref"] == feature2_sha
    aborted = await client.post(
        f"{GIT}-conflict-abort", headers=headers, json={"umo": umo}
    )
    assert aborted.status_code == 200, aborted.text
    abort_data = aborted.json()["data"]
    assert abort_data["success"] is True
    assert abort_data["aborted"] is True
    assert abort_data["operation"] == "merge"
    assert abort_data["operation_ref"] == feature2_sha
    assert abort_data["current"] == "main"
    assert git(repo, "rev-parse", "HEAD").stdout.strip() == head_before_abort
    assert (repo / "a.txt").read_text(encoding="utf-8") == "ours2\n"

    git(repo, "checkout", "-qb", "pickbase", base_sha)
    picked_source_sha = commit_file(repo, "a.txt", "picked\n", "pick change")
    git(repo, "checkout", "main")
    pick_conflict = await client.post(
        f"{GIT}-cherry-pick",
        headers=headers,
        json={"umo": umo, "ref": picked_source_sha},
    )
    pick_conflict_data = pick_conflict.json()["data"]
    assert pick_conflict_data["reason"] == "cherry_pick_conflict"
    assert pick_conflict_data["conflict"] is True
    assert pick_conflict_data["operation"] == "cherry_pick"
    pick_status = await client.get(
        f"{GIT}-conflict-status", headers=headers, params={"umo": umo}
    )
    assert pick_status.json()["data"]["operation"] == "cherry_pick"
    assert pick_status.json()["data"]["operation_ref"] == picked_source_sha
    resolved_all = await client.post(
        f"{GIT}-conflict-resolve",
        headers=headers,
        json={"umo": umo, "all": True, "resolution": "theirs"},
    )
    assert resolved_all.json()["data"]["mode"] == "all"
    assert resolved_all.json()["data"]["files_resolved"] == 1
    assert resolved_all.json()["data"]["all_resolved"] is True
    assert (repo / "a.txt").read_text(encoding="utf-8") == "picked\n"
    pick_continue = await client.post(
        f"{GIT}-conflict-continue", headers=headers, json={"umo": umo}
    )
    pick_continue_data = pick_continue.json()["data"]
    assert pick_continue_data["continued"] is True
    assert pick_continue_data["operation"] == "cherry_pick"
    assert pick_continue_data["commit_message"] == "pick change"
    assert git(repo, "log", "-1", "--pretty=%s").stdout.strip() == "pick change"

    revert_source = commit_file(repo, "a.txt", "rev-one\n", "rev one")
    commit_file(repo, "a.txt", "rev-two\n", "rev two")
    revert_conflict = await client.post(
        f"{GIT}-revert",
        headers=headers,
        json={"umo": umo, "ref": revert_source, "no_edit": True},
    )
    assert revert_conflict.json()["data"]["reason"] == "revert_conflict"
    revert_status = await client.get(
        f"{GIT}-conflict-status", headers=headers, params={"umo": umo}
    )
    assert revert_status.json()["data"]["operation"] == "revert"
    assert revert_status.json()["data"]["operation_ref"] == revert_source
    custom_resolve = await client.post(
        f"{GIT}-conflict-resolve",
        headers=headers,
        json={
            "umo": umo,
            "file": "a.txt",
            "resolution": "custom",
            "content": "custom content\n",
        },
    )
    custom_data = custom_resolve.json()["data"]
    assert custom_data["resolved"] is True
    assert custom_data["mode"] == "custom"
    assert (repo / "a.txt").read_text(encoding="utf-8") == "custom content\n"
    revert_abort = await client.post(
        f"{GIT}-conflict-abort", headers=headers, json={"umo": umo}
    )
    assert revert_abort.json()["data"]["aborted"] is True
    assert revert_abort.json()["data"]["operation"] == "revert"
    assert (repo / "a.txt").read_text(encoding="utf-8") == "rev-two\n"


@pytest.mark.asyncio
async def test_stash_push_list_pop_drop_and_conflict(ordinary_chat, tmp_path: Path):
    """Stash push, list, pop, drop and conflict semantics work in a real repo."""
    client, _, _, _db, admin, _users = ordinary_chat
    headers = auth(admin)
    _sid, umo = await new_session(client, admin)
    repo = tmp_path / "repo"
    init_repo(repo, {"a.txt": "base\n"})
    configure_identity(repo)
    await load_workspace(client, headers, umo, repo)

    empty_list = await client.get(f"{GIT}-stash", headers=headers, params={"umo": umo})
    assert empty_list.json()["data"]["count"] == 0
    assert empty_list.json()["data"]["stashes"] == []

    (repo / "a.txt").write_bytes(b"changed\n")
    (repo / "new.txt").write_bytes(b"untracked\n")
    pushed = await client.post(
        f"{GIT}-stash", headers=headers, json={"umo": umo, "message": "wip"}
    )
    assert pushed.status_code == 200, pushed.text
    push_data = pushed.json()["data"]
    assert push_data["success"] is True
    assert push_data["stashed"] is True
    assert push_data["ref"] == "stash@{0}"
    assert len(push_data["sha"]) == 40
    assert "wip" in push_data["message"]
    assert push_data["file_count"] == 2
    assert push_data["stash_count"] == 1
    by_path = {item["path"]: item for item in push_data["files"]}
    assert by_path["a.txt"]["untracked"] is False
    assert by_path["new.txt"]["untracked"] is True
    assert not (repo / "new.txt").exists()
    assert (repo / "a.txt").read_text(encoding="utf-8") == "base\n"

    listed = await client.get(f"{GIT}-stash", headers=headers, params={"umo": umo})
    list_data = listed.json()["data"]
    assert list_data["count"] == 1
    assert list_data["max_stashes"] == 50
    assert list_data["stashes"][0]["ref"] == "stash@{0}"
    assert list_data["stashes"][0]["sha"] == push_data["sha"]
    assert list_data["stashes"][0]["file_count"] == 2

    popped = await client.post(
        f"{GIT}-stash-pop", headers=headers, json={"umo": umo, "index": 0}
    )
    pop_data = popped.json()["data"]
    assert pop_data["success"] is True
    assert pop_data["popped"] is True
    assert pop_data["file_count"] == 2
    assert pop_data["stash_count"] == 0
    assert (repo / "a.txt").read_text(encoding="utf-8") == "changed\n"
    assert (repo / "new.txt").read_text(encoding="utf-8") == "untracked\n"

    invalid_index = await client.post(
        f"{GIT}-stash-pop", headers=headers, json={"umo": umo, "index": -1}
    )
    assert invalid_index.json()["data"]["reason"] == "invalid_param"
    empty_message = await client.post(
        f"{GIT}-stash", headers=headers, json={"umo": umo, "message": " "}
    )
    assert empty_message.json()["data"]["reason"] == "invalid_message"
    git(repo, "reset", "--hard", "HEAD")
    git(repo, "clean", "-fd")
    missing_pop = await client.post(
        f"{GIT}-stash-pop", headers=headers, json={"umo": umo, "index": 0}
    )
    assert missing_pop.json()["data"]["reason"] == "stash_not_found"

    (repo / "a.txt").write_bytes(b"changed\n")
    (repo / "new.txt").write_bytes(b"untracked\n")
    pushed_again = await client.post(
        f"{GIT}-stash", headers=headers, json={"umo": umo, "message": "second"}
    )
    assert pushed_again.json()["data"]["stashed"] is True
    assert pushed_again.json()["data"]["stash_count"] == 1
    nothing = await client.post(f"{GIT}-stash", headers=headers, json={"umo": umo})
    assert nothing.json()["data"]["reason"] == "nothing_to_stash"

    (repo / "a.txt").write_bytes(b"dirty\n")
    dirty_pop = await client.post(
        f"{GIT}-stash-pop", headers=headers, json={"umo": umo, "index": 0}
    )
    assert dirty_pop.json()["data"]["reason"] == "worktree_dirty"
    git(repo, "checkout", "--", "a.txt")

    commit_file(repo, "a.txt", "committed change\n", "diverge from stash")
    conflict_pop = await client.post(
        f"{GIT}-stash-pop", headers=headers, json={"umo": umo, "index": 0}
    )
    conflict_data = conflict_pop.json()["data"]
    assert conflict_data["success"] is False
    assert conflict_data["reason"] == "stash_conflict"
    assert conflict_data["popped"] is False
    assert conflict_data["ref"] == "stash@{0}"
    after_conflict = await client.get(
        f"{GIT}-stash", headers=headers, params={"umo": umo}
    )
    assert after_conflict.json()["data"]["count"] == 1
    assert "<<<<<<<" in (repo / "a.txt").read_text(encoding="utf-8")

    git(repo, "reset", "--hard", "HEAD")
    git(repo, "clean", "-fd")
    dropped = await client.post(
        f"{GIT}-stash-drop", headers=headers, json={"umo": umo, "index": 0}
    )
    assert dropped.status_code == 200, dropped.text
    drop_data = dropped.json()["data"]
    assert drop_data["success"] is True
    assert drop_data["dropped"] is True
    assert drop_data["ref"] == "stash@{0}"
    assert len(drop_data["sha"]) == 40
    assert drop_data["stash_count"] == 0
    missing_drop = await client.post(
        f"{GIT}-stash-drop", headers=headers, json={"umo": umo, "index": 0}
    )
    assert missing_drop.json()["data"]["reason"] == "stash_not_found"
    clean_push = await client.post(f"{GIT}-stash", headers=headers, json={"umo": umo})
    assert clean_push.json()["data"]["reason"] == "nothing_to_stash"


@pytest.mark.asyncio
async def test_history_operations_follow_subdir_worktree_and_account_isolation(
    ordinary_chat, tmp_path: Path
):
    """New Git endpoints stay inside the owned subdirectory and account."""
    client, _, _, _db, admin, users = ordinary_chat
    admin_headers = auth(admin)
    _sid, admin_umo = await new_session(client, admin)
    main = tmp_path / "main"
    init_repo(
        main,
        {"module/a.txt": "base\n", "outside.txt": "outside\n"},
    )
    configure_identity(main)
    feature = tmp_path / "feature"
    git(main, "worktree", "add", "-qb", "feature", str(feature))
    await load_workspace(client, admin_headers, admin_umo, main / "module")
    activated = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=admin_headers,
        json={"umo": admin_umo, "path": str(feature)},
    )
    assert activated.json()["status"] == "ok", activated.text
    main_head = git(main, "rev-parse", "feature").stdout.strip()

    git(feature, "checkout", "-qb", "other")
    other_sha = commit_file(feature, "module/a.txt", "theirs\n", "other change")
    git(feature, "checkout", "feature")
    commit_file(feature, "module/a.txt", "ours\n", "feature change")

    conflicted = await client.post(
        f"{GIT}-merge",
        headers=admin_headers,
        json={"umo": admin_umo, "source": "other", "no_ff": True},
    )
    assert conflicted.json()["data"]["reason"] == "merge_conflict"
    conflicted_files = conflicted.json()["data"]["conflicted_files"]
    assert [item["path"] for item in conflicted_files] == ["a.txt"]
    status = await client.get(
        f"{GIT}-conflict-status", headers=admin_headers, params={"umo": admin_umo}
    )
    status_data = status.json()["data"]
    assert status_data["operation_ref"] == other_sha
    assert [item["path"] for item in status_data["conflicted_files"]] == ["a.txt"]
    assert status_data["conflicted_files"][0]["three_way"]["ours"] == "ours"
    assert status_data["conflicted_files"][0]["three_way"]["theirs"] == "theirs"
    outside_resolve = await client.post(
        f"{GIT}-conflict-resolve",
        headers=admin_headers,
        json={"umo": admin_umo, "file": "../outside.txt", "resolution": "ours"},
    )
    assert outside_resolve.json()["data"]["reason"] == "path_unsafe"
    resolved = await client.post(
        f"{GIT}-conflict-resolve",
        headers=admin_headers,
        json={"umo": admin_umo, "file": "a.txt", "resolution": "ours"},
    )
    assert resolved.json()["data"]["resolved"] is True
    continued = await client.post(
        f"{GIT}-conflict-continue",
        headers=admin_headers,
        json={"umo": admin_umo, "message": "merge in feature"},
    )
    assert continued.json()["data"]["continued"] is True
    assert (feature / "module" / "a.txt").read_text(encoding="utf-8") == "ours\n"
    assert (feature / "outside.txt").read_text(encoding="utf-8") == "outside\n"
    assert (main / "module" / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert git(main, "rev-parse", "feature").stdout.strip() != main_head

    tagged = await client.post(
        f"{GIT}-tag-create",
        headers=admin_headers,
        json={"umo": admin_umo, "tag": "wt-tag"},
    )
    assert tagged.json()["data"]["created"] is True
    assert (
        git(main, "rev-parse", "wt-tag").stdout.strip()
        == git(feature, "rev-parse", "HEAD").stdout.strip()
    )
    assert (feature / "outside.txt").read_text(encoding="utf-8") == "outside\n"

    member = users[0]
    member_headers = auth(member)
    _member_sid, member_umo = await new_session(client, member)
    denied_requests = [
        await client.post(
            f"{GIT}-merge",
            headers=member_headers,
            json={"umo": admin_umo, "source": "other"},
        ),
        await client.post(
            f"{GIT}-tag-create",
            headers=admin_headers,
            json={"umo": member_umo, "tag": "cross-tag"},
        ),
        await client.post(
            f"{GIT}-stash",
            headers=member_headers,
            json={"umo": member_umo, "worktree": str(feature)},
        ),
        await client.get(
            f"{GIT}-conflict-status",
            headers=member_headers,
            params={"umo": admin_umo},
        ),
        await client.get(
            f"{GIT}-stash",
            headers=admin_headers,
            params={"umo": member_umo},
        ),
        await client.post(
            f"{GIT}-reset",
            headers=admin_headers,
            json={"umo": member_umo, "ref": other_sha, "mode": "hard"},
        ),
        await client.post(
            f"{GIT}-conflict-abort",
            headers=member_headers,
            json={"umo": member_umo, "worktree": str(feature)},
        ),
        await client.post(
            f"{GIT}-stash-pop",
            headers=member_headers,
            json={"umo": member_umo, "worktree": str(feature), "index": 0},
        ),
    ]
    for response in denied_requests:
        assert response.status_code == 403, response.text
    assert not git(main, "tag", "-l", "cross-tag").stdout.strip()

    cleared = await client.post(
        "/api/v1/chat/worktrees/activate",
        headers=admin_headers,
        json={"umo": admin_umo, "path": None},
    )
    assert cleared.json()["status"] == "ok", cleared.text


def test_removed_spcode_history_paths_are_not_white_listed() -> None:
    """The core stopped forwarding migrated history paths to SPCode."""
    from astrbot.dashboard.api.plugins import SPCODE_CHAT_PATHS

    assert (
        not {
            "git-merge",
            "git-cherry-pick",
            "git-revert",
            "git-reset",
            "git-squash",
            "git-conflict-status",
            "git-conflict-resolve",
            "git-conflict-continue",
            "git-conflict-abort",
            "git-stash",
            "git-stash-pop",
            "git-stash-drop",
            "git-tag-create",
        }
        & SPCODE_CHAT_PATHS
    )
