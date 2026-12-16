"""Worktree copies keep index and working files separate in a real repository."""

import os
from pathlib import Path

import pytest

from astrbot.core.git_workspace import GitWorkspace, run_git
from astrbot.core.worktree_copy import copy_worktree_changes
from tests.test_native_worktrees import trees as trees


def test_copy_only_changes_in_selected_module(trees):
    _, feature, _, _ = trees
    module = feature / "app"
    for name in ("delete.txt", "staged-delete.txt", "bytes.bin"):
        (module / name).write_bytes(b"original\x00")
    (feature / "outside").write_text("original", encoding="utf-8")
    (feature / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
    assert run_git(feature, "add", ".").returncode == 0
    assert (
        run_git(
            feature,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "initial",
        ).returncode
        == 0
    )

    (module / "name.txt").write_text("staged", encoding="utf-8")
    (module / "staged-delete.txt").unlink()
    (feature / "outside").write_text("outside staged", encoding="utf-8")
    (module / "bytes.bin").write_bytes(b"\0\xff\r\n")
    assert run_git(feature, "add", "-A").returncode == 0
    (module / "name.txt").write_text("working", encoding="utf-8")
    (module / "delete.txt").unlink()
    (module / "bytes.bin").write_bytes(b"\0\xfa\r\n")
    (feature / "outside").write_text("outside unstaged", encoding="utf-8")
    (feature / "untracked").write_text("outside", encoding="utf-8")
    (module / "nested").mkdir()
    (module / "nested" / "未跟踪 文件.bin").write_bytes(b"\x00\xfe")
    (module / "build.ignored").write_text("ignored", encoding="utf-8")

    source = GitWorkspace.inspect(module)
    target = source.add_worktree("copy/variant")
    before = run_git(feature, "status", "--porcelain").stdout
    index = Path(
        run_git(
            feature, "rev-parse", "--path-format=absolute", "--git-path", "index"
        ).stdout.strip()
    )
    before_index = index.read_bytes()

    copy_worktree_changes(source, target)
    assert (
        run_git(target, "rev-parse", "HEAD").stdout
        == run_git(feature, "rev-parse", "HEAD").stdout
    )
    assert (
        run_git(target, "status", "--porcelain", "--", "app").stdout
        == run_git(feature, "status", "--porcelain", "--", "app").stdout
    )
    assert run_git(target, "show", ":app/name.txt").stdout == "staged"
    assert (target / "app/name.txt").read_text(encoding="utf-8") == "working"
    assert (target / "app/bytes.bin").read_bytes() == b"\0\xfa\r\n"
    assert not (target / "app/delete.txt").exists()
    assert not (target / "app/staged-delete.txt").exists()
    assert not (target / "app/build.ignored").exists()
    assert not (target / "untracked").exists()
    assert (target / "outside").read_text(encoding="utf-8") == "original"
    assert run_git(target, "diff", "--cached", "--", "outside").stdout == ""
    copied = target / "app/nested/未跟踪 文件.bin"
    assert copied.read_bytes() == b"\x00\xfe"
    copied.write_bytes(b"independent")
    assert (module / "nested/未跟踪 文件.bin").read_bytes() == b"\0\xfe"
    assert index.read_bytes() == before_index
    assert run_git(feature, "status", "--porcelain").stdout == before


def test_copy_refuses_unrelated_or_dirty_destination(trees):
    main, feature, _, other = trees

    source = GitWorkspace.inspect(feature / "app")
    # A same-repository checkout is not necessarily a safe, unused destination.
    (main / "app/private").write_text("preserve", encoding="utf-8")
    for unsafe in (feature, other, main):
        with pytest.raises(ValueError):
            copy_worktree_changes(source, unsafe)
    assert (main / "app/name.txt").read_text(encoding="utf-8") == "main"
    assert (main / "app/private").read_text(encoding="utf-8") == "preserve"
    assert (feature / "app/name.txt").read_text(encoding="utf-8") == "feature"


def test_untracked_link_to_outside_is_never_dereferenced(trees, tmp_path):
    _, feature, _, _ = trees

    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "protected").write_text("outside", encoding="utf-8")
    link = feature / "app" / "link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    source = GitWorkspace.inspect(feature / "app")
    target = source.add_worktree("copy/safe")
    with pytest.raises(ValueError):
        copy_worktree_changes(source, target)
    assert not (target / "app/link").exists()
    assert (target / "app/name.txt").read_text(encoding="utf-8") == "main"
