"""Regression tests for the console-free Windows launcher."""

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest


def test_background_logging_respects_file_sink(tmp_path: Path) -> None:
    """Exercise the real console and file sinks without changing the test logger.

    Args:
        tmp_path: Isolated launcher and runtime root.
    """
    root = Path(__file__).resolve().parents[2]
    # Isolate even a regression that writes next to the launcher itself.
    shutil.copyfile(root / "main_bg.py", tmp_path / "main_bg.py")
    code = """
import sys
from pathlib import Path

stdout, stderr, excepthook = sys.stdout, sys.stderr, sys.excepthook
sys.stdout = sys.stderr = None
try:
    from main_bg import LogManager, logger
    logger.info("disabled-marker")
    print("stdout-marker")
    print("stderr-marker", file=sys.stderr)
    assert LogManager.active_log_path is None
    assert not Path("data/logs/astrbot.log").exists()

    path = Path("data/custom/application.log").resolve()
    config = dict(log_level="INFO", log_file_enable=True,
                  log_file_path="custom/application.log", log_file_max_mb=1)
    LogManager.configure_logger(logger, config)
    assert LogManager.active_log_path == path
    logger.info("first-marker")
    sys.excepthook(RuntimeError, RuntimeError("uncaught-marker"), None)
    logger.info("x" * 600000)
    logger.info("y" * 600000)
    logger.info("second-marker")
    LogManager.configure_logger(logger, {"log_level": "INFO", "log_file_enable": False})
    assert LogManager.active_log_path is None
    logger.info("disabled-marker")
finally:
    sys.stdout, sys.stderr, sys.excepthook = stdout, stderr, excepthook
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={**os.environ, "ASTRBOT_ROOT": str(tmp_path), "PYTHONPATH": str(root)},
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "data/logs/astrbot.log").exists()
    logs = list((tmp_path / "data/custom").glob("application*.log"))
    assert len(logs) == 2
    contents = "".join(path.read_text(encoding="utf-8") for path in logs)
    assert contents.count("first-marker") == contents.count("second-marker") == 1
    assert "RuntimeError: uncaught-marker" in contents
    assert "disabled-marker" not in contents


def test_tray_opens_active_log_or_web_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check the tray action after changing the active log destination.

    Args:
        tmp_path: Directory containing the test log.
        monkeypatch: Isolate native UI calls and the active log destination.
    """
    import main_bg

    stdout, stderr = sys.stdout, sys.stderr
    main_bg._ensure_stdio()
    assert sys.stdout is stdout and sys.stderr is stderr

    tray, browser, startfile = Mock(), Mock(), Mock()
    monkeypatch.setitem(sys.modules, "pystray", tray)
    monkeypatch.setattr(main_bg.webbrowser, "open", browser)
    monkeypatch.setattr(os, "startfile", startfile, raising=False)
    monkeypatch.setattr(
        main_bg, "_get_default_webui_url", lambda: "https://localhost:8181"
    )
    main_bg.AstrBotBackground(webui_dir_arg=None)._build_tray_icon()
    open_log = tray.MenuItem.call_args_list[1].args[1]

    path = tmp_path / "configured.log"
    path.touch()
    monkeypatch.setattr(main_bg.LogManager, "active_log_path", path)
    open_log(None, None)
    startfile.assert_called_once_with(str(path))
    browser.assert_not_called()
    monkeypatch.setattr(main_bg.LogManager, "active_log_path", None)
    open_log(None, None)
    browser.assert_called_once_with("https://localhost:8181/#/data/logs")
