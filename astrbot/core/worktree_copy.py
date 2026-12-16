"""Copy selected changes into a new worktree without stashing the source."""

import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from astrbot.core.git_workspace import GitWorkspace, run_git
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path


def copy_worktree_changes(source: GitWorkspace, destination: Path) -> None:
    """Replay a project module's index and working files in a fresh checkout.

    Args:
        source: Repository inspected from the selected working directory.
        destination: Absolute root of the new checkout of the same commit.

    Raises:
        ValueError: The checkout is unsafe, conflicted or cannot accept the changes.
        OSError: An untracked file or temporary patch cannot be accessed.
        subprocess.TimeoutExpired: A Git command timed out.
    """
    checkout = GitWorkspace.inspect(destination)
    heads = {Path(item["path"]): item["head_sha"] for item in checkout.worktrees}
    if (
        checkout.root != destination
        or destination == source.root
        or checkout.common_dir != source.common_dir
        or destination.is_relative_to(source.root)
        or heads.get(source.root) != heads.get(destination)
    ):
        raise ValueError("A separate checkout of the same repository is required")
    clean = run_git(destination, "status", "--porcelain")
    if clean.returncode or clean.stdout:
        raise ValueError("Refusing to overwrite a changed checkout")
    scope = source.relative.as_posix()
    files = run_git(
        source.root,
        "--literal-pathspecs",
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
        "--",
        scope,
    )
    conflict = run_git(
        source.root, "--literal-pathspecs", "ls-files", "--unmerged", "-z", "--", scope
    )
    if files.returncode or conflict.returncode or conflict.stdout:
        raise ValueError("Cannot read uncommitted changes from the selected module")

    untracked = []
    for name in files.stdout.split("\0"):
        if not name:
            continue
        relative = Path(name)
        original = source.root / relative
        target = destination / relative
        if (
            relative.is_absolute()
            or not relative.is_relative_to(source.relative)
            or ".." in relative.parts
            or original.resolve(strict=True) != original
            or not original.is_file()
        ):
            raise ValueError("Unsafe untracked path")
        untracked.append((original, target))

    # File-backed binary patches preserve bytes and avoid Windows command length limits.
    temp = Path(get_astrbot_temp_path())
    temp.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=temp) as folder:
        for cached in (True, False):
            patch = Path(folder) / ("staged.patch" if cached else "working.patch")
            diff = run_git(
                source.root,
                "--literal-pathspecs",
                "diff",
                *(["--cached", "HEAD"] if cached else []),
                "--binary",
                "--full-index",
                "--no-renames",
                "--no-textconv",
                "--no-ext-diff",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                f"--output={patch}",
                "--",
                scope,
                timeout=120,
            )
            if diff.returncode:
                raise ValueError("Failed to read Git changes")
            if not patch.stat().st_size:
                continue
            applied = run_git(
                destination,
                "apply",
                *(["--index"] if cached else []),
                "--whitespace=nowarn",
                str(patch),
                timeout=120,
            )
            if applied.returncode:
                raise ValueError("Failed to apply Git changes")

    for original, target in untracked:
        if (
            original.resolve(strict=True) != original
            or target.resolve() != target
            or target.exists()
        ):
            raise ValueError("Cannot safely copy an untracked file")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target, follow_symlinks=False)
