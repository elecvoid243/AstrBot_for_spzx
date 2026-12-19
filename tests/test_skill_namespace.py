"""Skill identity, namespace discovery and import behaviour."""

import shutil
import zipfile
from pathlib import Path

import pytest

from astrbot.core.skills.skill_manager import SkillManager, resolve_skill_reference


@pytest.fixture
def manager(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    builtin = tmp_path / "builtin"
    builtin.mkdir()
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_data_path", lambda: str(data)
    )
    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_temp_path", lambda: str(temp)
    )
    monkeypatch.setattr(
        "astrbot.core.skills.skill_manager.get_astrbot_builtin_plugin_path",
        lambda: str(builtin),
    )
    return SkillManager(skills_root=str(tmp_path / "skills"), plugins_root=str(plugins))


def write_skill(folder: Path, namespace: str, name: str):
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\nnamespace: '{namespace}'\ndescription: test\n---\nBody\n",
        encoding="utf-8",
    )


def test_nested_directory_auto_assigns_namespace(manager):
    folder = Path(manager.skills_root) / "mattpocock" / "ask-matt"
    folder.mkdir(parents=True)
    skill_md = folder / "SKILL.md"
    skill_md.write_text(
        "---\nname: ask-matt\ndescription: test\n---\nBody\n", encoding="utf-8"
    )

    skill = manager.list_skills()[0]

    assert skill.namespace == "mattpocock"
    assert skill.qualified_name == "mattpocock:ask-matt"
    assert "namespace: mattpocock" in skill_md.read_text(encoding="utf-8")
    manager.list_skills()
    assert skill_md.read_text(encoding="utf-8").count("namespace: mattpocock") == 1


def test_nested_directory_auto_namespace_respects_explicit_declaration(manager):
    folder = Path(manager.skills_root) / "mattpocock" / "ask-matt"
    folder.mkdir(parents=True)
    skill_md = folder / "SKILL.md"
    skill_md.write_text(
        "---\nname: ask-matt\nnamespace: ''\ndescription: test\n---\nBody\n",
        encoding="utf-8",
    )

    skill = manager.list_skills()[0]

    assert skill.namespace == ""
    assert "namespace: ''" in skill_md.read_text(encoding="utf-8")


def test_top_level_skill_does_not_receive_auto_namespace(manager):
    folder = Path(manager.skills_root) / "plain"
    folder.mkdir()
    skill_md = folder / "SKILL.md"
    skill_md.write_text(
        "---\nname: plain\ndescription: test\n---\nBody\n", encoding="utf-8"
    )

    skill = manager.list_skills()[0]

    assert skill.namespace == ""
    assert "namespace:" not in skill_md.read_text(encoding="utf-8")


def test_nested_directory_with_invalid_namespace_is_left_alone(manager):
    folder = Path(manager.skills_root) / "not_valid" / "ask-matt"
    folder.mkdir(parents=True)
    skill_md = folder / "SKILL.md"
    skill_md.write_text(
        "---\nname: ask-matt\ndescription: test\n---\nBody\n", encoding="utf-8"
    )

    skill = manager.list_skills()[0]

    assert skill.namespace == ""
    assert "namespace:" not in skill_md.read_text(encoding="utf-8")


def test_deeply_nested_directory_does_not_receive_auto_namespace(manager):
    folder = Path(manager.skills_root) / "outer" / "mattpocock" / "ask-matt"
    folder.mkdir(parents=True)
    skill_md = folder / "SKILL.md"
    skill_md.write_text(
        "---\nname: ask-matt\ndescription: test\n---\nBody\n", encoding="utf-8"
    )

    assert manager.list_skills() == []
    assert "namespace:" not in skill_md.read_text(encoding="utf-8")


def test_namespace_collision_and_legacy_resolution(manager):
    root = Path(manager.skills_root)
    write_skill(root / "alpha" / "one", "Alpha", "brainstorming")
    write_skill(root / "alpha" / "two", "alpha", "brainstorming")
    skills = manager.list_skills()
    assert {s.qualified_name for s in skills} == {
        "Alpha:brainstorming(one)",
        "alpha:brainstorming(two)",
    }
    assert resolve_skill_reference(skills, "brainstorming") is None
    assert (
        resolve_skill_reference(skills, "ALPHA:BRAINSTORMING(one)").directory_name
        == "one"
    )


def test_namespace_edit_preserves_id_and_moves_files(manager):
    root = Path(manager.skills_root)
    write_skill(root / "old-folder", "Old", "actual-name")
    before = manager.list_skills()[0]
    after = manager.update_skill_namespace(before.skill_id, "New")
    assert after.skill_id == before.skill_id
    assert after.qualified_name == "New:actual-name"
    assert Path(after.path).parent == root / "New" / "old-folder"
    assert "namespace: New" in Path(after.path).read_text(encoding="utf-8")


def test_import_namespace_and_metadata_validation(manager, tmp_path):
    archive = tmp_path / "package.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("folder/SKILL.md", "---\nname: actual\n---\nBody\n")
    manager.install_skill_from_zip(str(archive), overwrite=False, namespace="Series")
    skill = manager.list_skills()[0]
    assert skill.qualified_name == "Series:actual"
    assert Path(skill.path).parent == Path(manager.skills_root) / "Series" / "folder"
    with pytest.raises(ValueError):
        manager.update_skill_namespace(skill.skill_id, "bad namespace")


def test_namespace_is_not_allowed_to_be_an_existing_skill(manager, tmp_path):
    root = Path(manager.skills_root)
    write_skill(root / "series", "", "series")
    write_skill(root / "other", "", "other")
    other = next(s for s in manager.list_skills() if s.name == "other")
    with pytest.raises(ValueError, match="inside another skill"):
        manager.update_skill_namespace(other.skill_id, "series")
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("new/SKILL.md", "---\nname: new\n---\n")
    with pytest.raises(ValueError, match="inside another skill"):
        manager.install_skill_from_zip(str(archive), namespace="series")
    assert (root / "series" / "SKILL.md").exists()


def test_external_skill_symlink_is_not_followed(manager, tmp_path):
    outside = tmp_path / "outside"
    write_skill(outside, "", "outside")
    link = Path(manager.skills_root) / "external"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Cannot create symlink on this platform")
    assert manager.list_skills() == []
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("new/SKILL.md", "---\nname: new\n---\n")
    with pytest.raises(ValueError):
        manager.install_skill_from_zip(str(archive), namespace="external")
    assert not (outside / "new").exists()


def test_replaced_directory_cannot_inherit_identity_or_activation(manager):
    folder = Path(manager.skills_root) / "replaced"
    write_skill(folder, "", "replaced")
    old = manager.list_skills()[0]
    manager.set_skill_active(old.skill_id, False)
    shutil.rmtree(folder)
    write_skill(folder, "", "replaced")
    new = manager.list_skills()[0]
    assert new.skill_id != old.skill_id
    assert new.active


def test_import_rejects_planned_ancestor_and_descendant_without_writing(
    manager, tmp_path
):
    archive = tmp_path / "overlap.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("A/SKILL.md", "---\nname: first\n---\n")
        bundle.writestr("B/SKILL.md", "---\nname: second\nnamespace: A\n---\n")
    with pytest.raises(FileExistsError, match="Overlapping skill destinations"):
        manager.install_skill_from_zip(str(archive), overwrite=False)
    assert list(Path(manager.skills_root).iterdir()) == []


def test_import_rejects_case_conflicting_directories_before_extraction(
    manager, tmp_path
):
    archive = tmp_path / "duplicate.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("same/SKILL.md", "---\nname: first\n---\n")
        bundle.writestr("SAME/SKILL.md", "---\nname: second\n---\n")
    with pytest.raises(ValueError, match="case-conflicting"):
        manager.install_skill_from_zip(str(archive), overwrite=False, namespace="pack")
    assert list(Path(manager.skills_root).iterdir()) == []


def test_import_default_namespace_preserves_explicit_empty_declaration(
    manager, tmp_path
):
    archive = tmp_path / "skills.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("unset/SKILL.md", "---\nname: unset\n---\n")
        bundle.writestr(
            "explicit/SKILL.md", "---\nname: explicit\nnamespace: ''\n---\n"
        )
    manager.install_skill_from_zip(str(archive), overwrite=False, namespace="pack")
    skills = {s.name: s for s in manager.list_skills()}
    assert skills["unset"].namespace == "pack"
    assert skills["explicit"].namespace == ""
    assert (
        Path(skills["explicit"].path).parent == Path(manager.skills_root) / "explicit"
    )
    assert "namespace: ''" in Path(skills["explicit"].path).read_text(encoding="utf-8")
