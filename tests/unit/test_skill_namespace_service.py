"""Skill management resolves same-named skills by stable identity."""

from unittest.mock import AsyncMock, MagicMock
from zipfile import ZipFile

import pytest

from astrbot.core.skills.skill_manager import SkillInfo
from astrbot.dashboard.services.skills_service import SkillsService, SkillsServiceError


@pytest.mark.asyncio
async def test_manage_same_named_skills_by_id(monkeypatch, tmp_path):
    local = tmp_path / "skills" / "group" / "local-folder"
    plugin = tmp_path / "plugins" / "example" / "skills" / "plugin-folder"
    local.mkdir(parents=True)
    plugin.mkdir(parents=True)
    (local / "SKILL.md").write_text("local", encoding="utf-8")
    (plugin / "SKILL.md").write_text("plugin", encoding="utf-8")
    entries = [
        SkillInfo(name="same", namespace="group", qualified_name="group:same(local-folder)", directory_name="local-folder", skill_id="skill_local", description="", path=str(local / "SKILL.md"), active=True),
        SkillInfo(name="same", namespace="group", qualified_name="group:same(plugin-folder)", directory_name="plugin-folder", skill_id="skill_plugin", description="", path=str(plugin / "SKILL.md"), active=True, source_type="plugin", readonly=True),
    ]
    manager = MagicMock()
    manager.skills_root = str(tmp_path / "skills")
    manager.list_skills.return_value = entries
    monkeypatch.setattr("astrbot.dashboard.services.skills_service.SkillManager", lambda: manager)
    monkeypatch.setattr("astrbot.dashboard.services.skills_service.get_astrbot_temp_path", lambda: str(tmp_path))
    monkeypatch.setattr("astrbot.dashboard.services.skills_service.sync_skills_to_active_sandboxes", AsyncMock())
    service = SkillsService(MagicMock())

    assert service.get_skill_file("skill_local")["content"] == "local"
    assert service.get_skill_file("skill_plugin")["editable"] is False
    with pytest.raises(FileNotFoundError):
        service.get_skill_file("same")
    with pytest.raises(SkillsServiceError, match="read-only"):
        await service.update_skill_file({"name": "skill_plugin", "content": "no"})
    await service.update_skill_file({"name": "skill_local", "content": "updated"})
    assert (local / "SKILL.md").read_text(encoding="utf-8") == "updated"
    assert (plugin / "SKILL.md").read_text(encoding="utf-8") == "plugin"
    archive = service.prepare_skill_archive("skill_local")
    with ZipFile(archive.path) as zipped:
        assert zipped.read("local-folder/SKILL.md") == b"updated"
    service.update_skill({"name": "skill_local", "active": False})
    manager.set_skill_active.assert_called_once_with("skill_local", False)
    await service.delete_skill({"name": "skill_local"})
    manager.delete_skill.assert_called_once_with("skill_local")
