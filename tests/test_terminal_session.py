"""Unit tests for the core persistent terminal session manager."""

from __future__ import annotations

import os
import sys
import time
from types import SimpleNamespace

import pytest

from astrbot.core import terminal_session
from astrbot.core.terminal_session import (
    PS_UTF8_INIT,
    TerminalSessionManager,
    decode_bytes_with_fallback,
)


@pytest.fixture
def manager(monkeypatch, tmp_path):
    """Return a manager that writes root-owned output below a temp dir."""
    monkeypatch.setattr(
        terminal_session,
        "get_astrbot_system_tmp_path",
        lambda: str(tmp_path / "system-tmp"),
    )
    return TerminalSessionManager()


@pytest.fixture
def tmp_cwd(tmp_path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    return str(cwd)


async def _wait_for_output(mgr, owner, sid, needle, timeout_s=10.0):
    """Poll until output contains the needle or fail on timeout."""
    deadline = time.monotonic() + timeout_s
    out = ""
    try:
        while time.monotonic() < deadline:
            res = await mgr.poll(owner_id=owner, session_id=sid, yield_time_ms=200)
            out += res["stdout"]
            if needle in out:
                return res
        raise TimeoutError(f"output {needle!r} not seen in {out!r}")
    finally:
        await mgr.terminate(owner_id=owner, session_id=sid)


@pytest.mark.asyncio
async def test_start_returns_session_and_cleanup_removes_it(manager, tmp_cwd):
    started = await manager.start(
        owner_id="umo:1",
        shell="powershell",
        cwd=tmp_cwd,
        exe_override=[sys.executable, "-i"],
    )
    assert started["session_id"].startswith("term_")
    assert started["pid"] > 0
    assert started["status"] == "running"
    sid = started["session_id"]
    ended = await manager.terminate(owner_id="umo:1", session_id=sid)
    assert ended["status"] == "terminated"
    with pytest.raises(ValueError):
        await manager.poll(owner_id="umo:1", session_id=sid, yield_time_ms=0)
    assert await manager.owner_session("umo:1") is None


@pytest.mark.asyncio
async def test_write_and_poll_roundtrip(manager, tmp_cwd):
    started = await manager.start(
        owner_id="umo:1",
        shell="powershell",
        cwd=tmp_cwd,
        exe_override=[sys.executable, "-i"],
    )
    sid = started["session_id"]
    await manager.write(
        owner_id="umo:1", session_id=sid, chars="print(6*7, flush=True)\n"
    )
    result = await _wait_for_output(manager, "umo:1", sid, "42")
    assert "42" in result["stdout"]


@pytest.mark.asyncio
async def test_poll_cursor_is_incremental_and_peek_keeps_cursor(manager, tmp_cwd):
    started = await manager.start(
        owner_id="umo:1",
        shell="powershell",
        cwd=tmp_cwd,
        exe_override=[sys.executable, "-i"],
    )
    sid = started["session_id"]
    try:
        await manager.write(
            owner_id="umo:1",
            session_id=sid,
            chars="print('A'*200, flush=True)\n",
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            snapshot = await manager.poll(
                owner_id="umo:1",
                session_id=sid,
                yield_time_ms=200,
                advance=False,
            )
            if "A" * 200 in snapshot["stdout"]:
                break
        assert "A" * 200 in snapshot["stdout"]
        again = await manager.poll(
            owner_id="umo:1",
            session_id=sid,
            yield_time_ms=0,
            advance=False,
        )
        assert "A" * 200 in again["stdout"]
        first = await manager.poll(
            owner_id="umo:1",
            session_id=sid,
            yield_time_ms=0,
            max_output_chars=64,
        )
        assert len(first["stdout"]) <= 64
        assert first["cursor"] > 0
        assert first["has_more"] is True
    finally:
        await manager.terminate(owner_id="umo:1", session_id=sid)


@pytest.mark.asyncio
async def test_operations_reject_foreign_owner_and_unknown_session(manager, tmp_cwd):
    started = await manager.start(
        owner_id="umo:1",
        shell="powershell",
        cwd=tmp_cwd,
        exe_override=[sys.executable, "-i"],
    )
    sid = started["session_id"]
    try:
        with pytest.raises(ValueError):
            await manager.poll(owner_id="umo:2", session_id=sid, yield_time_ms=0)
        with pytest.raises(ValueError):
            await manager.write(owner_id="umo:2", session_id=sid, chars="x\n")
        with pytest.raises(ValueError):
            await manager.terminate(owner_id="umo:2", session_id=sid)
        assert (await manager.owner_session("umo:1"))["status"] == "running"
    finally:
        await manager.terminate(owner_id="umo:1", session_id=sid)


@pytest.mark.asyncio
async def test_single_session_per_owner_replaces_previous(manager, tmp_cwd):
    first = await manager.start(
        owner_id="umo:1",
        shell="powershell",
        cwd=tmp_cwd,
        exe_override=[sys.executable, "-i"],
    )
    second = await manager.start(
        owner_id="umo:1",
        shell="powershell",
        cwd=tmp_cwd,
        exe_override=[sys.executable, "-i"],
    )
    assert first["session_id"] != second["session_id"]
    with pytest.raises(ValueError):
        await manager.poll(
            owner_id="umo:1",
            session_id=first["session_id"],
            yield_time_ms=0,
        )
    await manager.terminate(owner_id="umo:1", session_id=second["session_id"])


def test_resolve_argv_structures(monkeypatch):
    assert TerminalSessionManager._resolve_argv("cmd", None) == ["cmd.exe", "/Q"]
    monkeypatch.setattr(
        terminal_session.shutil,
        "which",
        lambda name: "C:/pwsh.exe" if name == "pwsh" else None,
    )
    assert TerminalSessionManager._resolve_argv("powershell", None) == [
        "C:/pwsh.exe",
        "-NoLogo",
        "-NoProfile",
        "-NoExit",
        "-Command",
        PS_UTF8_INIT,
    ]
    assert TerminalSessionManager._resolve_argv("powershell", ["python", "-i"]) == [
        "python",
        "-i",
    ]
    assert "InputEncoding" in PS_UTF8_INIT
    assert "OutputEncoding" in PS_UTF8_INIT


def test_decode_fallback_handles_utf8_gbk_and_invalid():
    assert decode_bytes_with_fallback(None) == ""
    assert decode_bytes_with_fallback(b"") == ""
    assert decode_bytes_with_fallback("hello 世界".encode()) == "hello 世界"
    assert decode_bytes_with_fallback("中文编码".encode("gbk")) == "中文编码"
    assert decode_bytes_with_fallback(b"\xff\xfe\x00garbage") is not None


def _decode_cmd(raw: bytes, *, advance: bool = True, session=None) -> str:
    if session is None:
        session = SimpleNamespace(gbk_decoder=None)
    return TerminalSessionManager._decode_cmd_output(session, raw, advance)


def test_cmd_decode_tolerates_utf8_child_output():
    raw = b"npm run build\r\n\r\n\xe2\x9c\x85 Found 395 unique mdi-* icons\n"
    text = _decode_cmd(raw)
    assert "\u2705 Found 395 unique mdi-* icons" in text


def test_cmd_decode_recovers_gbk_after_utf8_chunk():
    session = SimpleNamespace(gbk_decoder=None)
    _decode_cmd(b"\xe2\x9c\x85 Found\n", session=session)
    assert _decode_cmd("目录".encode("gbk"), session=session) == "目录"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt", reason="cmd.exe GBK byte world is Windows-only")
async def test_cmd_session_chinese_roundtrip(manager, tmp_cwd):
    started = await manager.start(
        owner_id="umo:cmd",
        shell="cmd",
        cwd=tmp_cwd,
        exe_override=[sys.executable, "-i"],
    )
    sid = started["session_id"]
    await manager.write(
        owner_id="umo:cmd",
        session_id=sid,
        chars="print('中文测试', flush=True)\n",
    )
    result = await _wait_for_output(manager, "umo:cmd", sid, "中文测试")
    assert "中文测试" in result["stdout"]
