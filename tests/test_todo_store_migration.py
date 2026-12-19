"""Tests for the one-time SPCode todo data import into the core todo root."""

from __future__ import annotations

from astrbot.core.agent import todo_store


def test_migrate_legacy_todos_copies_missing_files(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy"
    target = tmp_path / "agent_todos"
    legacy.mkdir()
    (legacy / "one.md").write_text("one", encoding="utf-8")
    (legacy / "two.md").write_text("two", encoding="utf-8")
    target.mkdir()
    (target / "two.md").write_text("core-wins", encoding="utf-8")

    monkeypatch.setattr(todo_store, "legacy_todo_dir", lambda: legacy)

    copied = todo_store.migrate_legacy_todos(target)

    assert copied == 1
    assert (target / "one.md").read_text(encoding="utf-8") == "one"
    assert (target / "two.md").read_text(encoding="utf-8") == "core-wins"
    assert legacy.exists()


def test_default_todo_dir_points_to_agent_todos(tmp_path, monkeypatch):
    monkeypatch.setattr(
        todo_store,
        "get_astrbot_agent_todos_path",
        lambda: str(tmp_path / "agent_todos"),
    )
    assert todo_store.default_todo_dir() == tmp_path / "agent_todos"
