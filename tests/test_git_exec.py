"""Core Git execution wrapper behavior."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from astrbot.core import git_exec


def _git() -> str:
    """Return the system Git executable or skip when unavailable."""
    executable = shutil.which("git")
    if not executable:
        pytest.skip("Git required")
    return executable


def test_global_override_wins_over_bundled_and_path(monkeypatch, tmp_path: Path):
    """An explicit global path overrides the bundled executable and PATH."""
    bundled = tmp_path / "git" / ("cmd/git.exe" if os.name == "nt" else "bin/git")
    bundled.parent.mkdir(parents=True)
    bundled.write_text("bundled", encoding="utf-8")
    monkeypatch.setattr(git_exec, "get_astrbot_path", lambda: str(tmp_path))
    monkeypatch.setattr(git_exec.shutil, "which", lambda name: "/system/git")

    assert (
        git_exec.resolve_git_executable({"git_path": "  /custom/git  "})
        == "/custom/git"
    )
    assert git_exec.resolve_git_executable({"git_path": "   "}) == str(bundled)
    assert git_exec.resolve_git_executable({}) == str(bundled)


def test_path_fallback_and_missing_git(monkeypatch, tmp_path: Path):
    """Bundled Git is preferred; system PATH is the fallback when absent."""
    monkeypatch.setattr(git_exec, "get_astrbot_path", lambda: str(tmp_path))
    monkeypatch.setattr(git_exec.shutil, "which", lambda name: "/system/git")
    assert git_exec.resolve_git_executable({}) == "/system/git"

    monkeypatch.setattr(git_exec.shutil, "which", lambda name: None)
    assert git_exec.resolve_git_executable({}) is None


def test_environment_strips_inherited_git_and_disables_prompts(monkeypatch):
    """Child processes drop GIT_* overrides and never prompt."""
    monkeypatch.setenv("GIT_DIR", "/wrong/repository")
    monkeypatch.setenv("GIT_WORK_TREE", "/wrong/worktree")
    monkeypatch.setenv("GIT_INDEX_FILE", "/wrong/index")
    env = git_exec.build_git_env()

    assert "GIT_DIR" not in env
    assert "GIT_WORK_TREE" not in env
    assert "GIT_INDEX_FILE" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ASKPASS"] == "echo"
    assert env["GCM_INTERACTIVE"] == "never"
    assert env["LC_ALL"] == "C"


def test_sync_git_ignores_inherited_repository_selection(monkeypatch, tmp_path: Path):
    """A caller's GIT_DIR cannot redirect a read to another repository."""
    git = _git()
    repo = tmp_path / "repo"
    other = tmp_path / "other"
    repo.mkdir()
    other.mkdir()
    subprocess.run([git, "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run([git, "init", "-q"], cwd=other, check=True, capture_output=True)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    result = git_exec.run_git(repo, "rev-parse", "--show-toplevel")

    assert result.returncode == 0, result.stderr
    assert Path(result.stdout.strip()).resolve() == repo.resolve()


def test_operation_timeouts_are_applied(monkeypatch, tmp_path: Path):
    """Default and per-operation timeouts reach the subprocess call."""
    seen: list[float] = []

    def fake_run(cmd, **kwargs):
        seen.append(kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(git_exec, "resolve_git_executable", lambda config=None: "git")
    monkeypatch.setattr(git_exec.subprocess, "run", fake_run)

    assert git_exec.run_git(tmp_path, "status").returncode == 0
    assert (
        git_exec.run_git(
            tmp_path, "rev-parse", timeout=git_exec.GIT_PROBE_TIMEOUT_SECONDS
        ).returncode
        == 0
    )
    assert seen == [git_exec.GIT_DEFAULT_TIMEOUT_SECONDS, 5.0]
    assert git_exec.GIT_REMOTE_TIMEOUT_SECONDS == 60.0
    assert git_exec.GIT_STASH_TIMEOUT_SECONDS == 30.0


def test_sync_timeout_propagates(monkeypatch, tmp_path: Path):
    """A timed-out synchronous command surfaces Git's timeout exception."""
    monkeypatch.setattr(git_exec, "resolve_git_executable", lambda config=None: "git")

    def timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(git_exec.subprocess, "run", timeout_run)
    with pytest.raises(subprocess.TimeoutExpired):
        git_exec.run_git(tmp_path, "status", timeout=0.5)


@pytest.mark.asyncio
async def test_async_git_returns_structured_timeout(monkeypatch, tmp_path: Path):
    """The async runner kills and reports a timed-out operation."""
    state = {"killed": False}

    class FakeProcess:
        returncode = None

        async def communicate(self):
            import asyncio

            await asyncio.sleep(10)
            return b"", b""

        def kill(self):
            state["killed"] = True

        async def wait(self):
            return 0

    async def fake_exec(*args, **kwargs):
        return FakeProcess()

    monkeypatch.setattr(git_exec, "resolve_git_executable", lambda config=None: "git")
    monkeypatch.setattr(git_exec.asyncio, "create_subprocess_exec", fake_exec)
    result = await git_exec.run_git_async(tmp_path, "status", timeout=0.01)

    assert result["ok"] is False
    assert result["timed_out"] is True
    assert "timed out" in result["error"]
    assert state["killed"] is True


@pytest.mark.asyncio
async def test_async_git_writes_stdin(tmp_path: Path):
    """Input text reaches Git standard input."""
    git = _git()
    result = await git_exec.run_git_async(
        tmp_path, "hash-object", "--stdin", input_text="hello\n"
    )

    assert result["ok"] is True
    expected_result = await asyncio.to_thread(
        subprocess.run,
        [git, "-C", str(tmp_path), "hash-object", "--stdin"],
        input=b"hello\n",
        capture_output=True,
        check=True,
    )
    expected = expected_result.stdout.decode("utf-8").strip()
    assert result["stdout"] == expected


@pytest.mark.asyncio
async def test_async_missing_git_is_flagged(monkeypatch, tmp_path: Path):
    """No executable reports a missing Git without spawning a subprocess."""
    monkeypatch.setattr(git_exec, "resolve_git_executable", lambda config=None: None)
    result = await git_exec.run_git_async(tmp_path, "status")

    assert result["ok"] is False
    assert result["missing"] is True
    assert result["stdout"] == ""
