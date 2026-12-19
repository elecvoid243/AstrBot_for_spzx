from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import tempfile
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import yaml

from astrbot.core import logger
from astrbot.core.utils.astrbot_path import (
    get_astrbot_builtin_plugin_path,
    get_astrbot_data_path,
    get_astrbot_plugin_path,
    get_astrbot_skills_path,
    get_astrbot_temp_path,
)

SKILLS_CONFIG_FILENAME = "skills.json"
SANDBOX_SKILLS_CACHE_FILENAME = "sandbox_skills_cache.json"
DEFAULT_SKILLS_CONFIG: dict[str, dict] = {"skills": {}}
SANDBOX_SKILLS_ROOT = "skills"
SANDBOX_WORKSPACE_ROOT = "/workspace"
WORKSPACE_SKILLS_ROOT = "skills"
WORKSPACE_SKILL_FRONTMATTER_MAX_CHARS = 64 * 1024
_SANDBOX_SKILLS_CACHE_VERSION = 1

_SKILL_NAME_RE = re.compile(r"^[\w.-]+$")


def _normalize_skill_name(name: str | None) -> str:
    raw = str(name or "")
    return re.sub(r"\s+", "_", raw.strip())


def _default_sandbox_skill_path(name: str) -> str:
    return f"{SANDBOX_WORKSPACE_ROOT}/{SANDBOX_SKILLS_ROOT}/{name}/SKILL.md"


def _normalize_cached_sandbox_skill_path(name: str, path: str) -> str:
    normalized = str(path or "").strip().replace("\\", "/")
    if not normalized:
        return _default_sandbox_skill_path(name)

    pure_path = PurePosixPath(normalized)
    if ".." in pure_path.parts:
        return _default_sandbox_skill_path(name)

    if pure_path.name != "SKILL.md":
        return _default_sandbox_skill_path(name)

    if pure_path.parent.name != name:
        return _default_sandbox_skill_path(name)

    return str(pure_path)


def _is_ignored_zip_entry(name: str) -> bool:
    parts = PurePosixPath(name).parts
    if not parts:
        return True
    return parts[0] == "__MACOSX"


def _normalize_skill_markdown_path(
    skill_dir: Path,
    *,
    rename_legacy: bool = True,
) -> Path | None:
    """Return the canonical `SKILL.md` path for a skill directory.

    If only legacy `skill.md` exists, it is renamed to `SKILL.md` in-place.
    """
    canonical = skill_dir / "SKILL.md"
    entries = set()
    if skill_dir.exists():
        entries = {entry.name for entry in skill_dir.iterdir()}
    if "SKILL.md" in entries:
        return canonical
    legacy = skill_dir / "skill.md"
    if "skill.md" not in entries:
        return None
    try:
        if not rename_legacy:
            return legacy
        tmp = skill_dir / f".{uuid.uuid4().hex}.tmp_skill_md"
        legacy.rename(tmp)
        tmp.rename(canonical)
    except OSError:
        return legacy
    return canonical


def _validate_local_skill_target(root: Path, target: Path) -> None:
    """Reject paths outside the skill root or nested within another skill.

    Args:
        root: The configured local skill root.
        target: Proposed skill directory.

    Raises:
        ValueError: The path is unsafe or would contain another skill.
    """
    root = root.absolute()
    target = target.absolute()
    if (
        not target.is_relative_to(root)
        or not target.resolve().is_relative_to(root.resolve())
        or target.resolve() == root.resolve()
    ):
        raise ValueError("Skill destination is outside the skill root")
    current = target
    while current != root:
        if current.is_symlink():
            raise ValueError("Symbolic links are not supported for skill destinations")
        current = current.parent
        if current != root and (
            (current / "SKILL.md").exists() or (current / "skill.md").exists()
        ):
            raise ValueError("A skill cannot be installed inside another skill")
    if target.is_dir():
        for descendant in target.rglob("*"):
            if descendant.is_symlink():
                raise ValueError(
                    "Symbolic links are not supported inside skill directories"
                )
            if (
                descendant.is_file()
                and descendant.name in {"SKILL.md", "skill.md"}
                and descendant.parent != target
            ):
                raise ValueError("A skill cannot contain another skill")


@dataclass
class SkillInfo:
    name: str
    description: str
    path: str
    active: bool
    source_type: str = "local_only"
    source_label: str = "local"
    local_exists: bool = True
    sandbox_exists: bool = False
    plugin_name: str = ""
    readonly: bool = False
    preset: bool = False
    disable_model_invocation: bool = False
    user_invocable: bool = True
    skill_id: str = ""
    namespace: str = ""
    qualified_name: str = ""
    directory_name: str = ""
    error: str = ""


def resolve_skill_reference(
    skills: list[SkillInfo], reference: str
) -> SkillInfo | None:
    """Resolve a stable ID, complete name, or unambiguous legacy name.

    Args:
        skills: Available skills.
        reference: Stored identifier or user-entered name.

    Returns:
        The unique matching skill, or None when missing or ambiguous.
    """
    ref = str(reference or "").strip()
    for field in ("skill_id", "qualified_name"):
        matches = [
            s
            for s in skills
            if getattr(s, field, "") and getattr(s, field).casefold() == ref.casefold()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return None
    matches = [s for s in skills if s.name.casefold() == ref.casefold()]
    plain = [s for s in matches if not getattr(s, "namespace", "")]
    if len(plain) == 1:
        return plain[0]
    if plain:
        return None
    return matches[0] if len(matches) == 1 else None


def _skill_identity_metadata(text: str, fallback: str) -> tuple[str, str, str]:
    """Read the optional declared name and namespace.

    Args:
        text: Skill markdown.
        fallback: Directory name used when no name is declared.

    Returns:
        The name, namespace, and validation error.
    """
    data = {}
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        try:
            end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
            data = yaml.safe_load("\n".join(lines[1:end])) or {}
        except (StopIteration, yaml.YAMLError):
            return fallback, "", "Invalid skill frontmatter"
    if not isinstance(data, dict):
        data = {}
    name = data.get("name", fallback)
    namespace = data.get("namespace", "")
    if not isinstance(name, str) or not _SKILL_NAME_RE.fullmatch(name.strip()):
        return fallback, "", "Invalid skill name"
    if not isinstance(namespace, str) or (
        namespace and not re.fullmatch(r"[A-Za-z0-9-]+", namespace)
    ):
        return name.strip(), str(namespace or ""), "Invalid skill namespace"
    return name.strip(), namespace, ""


def _frontmatter_declares_namespace(text: str) -> bool:
    """Return whether skill frontmatter explicitly declares a namespace.

    Args:
        text: Full skill markdown content.

    Returns:
        True when the ``namespace`` key exists, including an empty value.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return False
    try:
        payload = yaml.safe_load("\n".join(lines[1:end])) or {}
    except yaml.YAMLError:
        return False
    return isinstance(payload, dict) and "namespace" in payload


def _insert_namespace_frontmatter(text: str, namespace: str) -> str:
    """Insert a namespace field into skill markdown frontmatter.

    Args:
        text: Full skill markdown content.
        namespace: Namespace to write.

    Returns:
        The updated skill markdown content.
    """
    lines = text.splitlines(keepends=True)
    end = None
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return f"---\nnamespace: {namespace}\n---\n{text}"
    lines.insert(end, f"namespace: {namespace}\n")
    return "".join(lines)


def _registered_skill_id(
    identities: dict, key: str, directory: Path, *, writable: bool = False
) -> tuple[str, bool]:
    """Bind an ID to a filesystem directory object, detecting replacements.

    Args:
        identities: Persisted registry keyed by normalized skill path.
        key: Registry path key.
        directory: Actual skill directory.
        writable: Whether an identity marker may be persisted in this directory.

    Returns:
        The stable identifier and whether the registry changed.
    """
    stat = directory.stat(follow_symlinks=False)
    record = identities.get(key)
    if stat.st_ino:
        fingerprint = [stat.st_dev, stat.st_ino]
    else:
        marker = ""
        marker_file = directory / ".astrbot-skill-identity"
        if writable:
            try:
                if not marker_file.exists():
                    marker_file.write_text(uuid.uuid4().hex, encoding="ascii")
                marker = marker_file.read_text(encoding="ascii").strip()
                stat = directory.stat(follow_symlinks=False)
            except OSError:
                marker = ""
        fingerprint = [stat.st_dev, 0, stat.st_ctime_ns, marker]
    if isinstance(record, dict) and record.get("fingerprint") == fingerprint:
        return record["id"], False
    if isinstance(record, str):
        skill_id = record
    else:
        skill_id = "skill_" + uuid.uuid4().hex
    identities[key] = {"id": skill_id, "fingerprint": fingerprint}
    return skill_id, True


def qualify_skills(skills: list[SkillInfo]) -> list[SkillInfo]:
    """Assign unique human-readable names to an inventory.

    Args:
        skills: Skill records to name.

    Returns:
        The same records with their qualified names populated.
    """
    for skill in skills:
        base = f"{skill.namespace}:{skill.name}" if skill.namespace else skill.name
        matches = [
            other
            for other in skills
            if other.namespace.casefold() == skill.namespace.casefold()
            and other.name.casefold() == skill.name.casefold()
        ]
        if len(matches) > 1:
            duplicate_dir = (
                sum(
                    other.directory_name.casefold() == skill.directory_name.casefold()
                    for other in matches
                )
                > 1
            )
            suffix = (
                f"{skill.source_label}/{skill.directory_name}"
                if duplicate_dir
                else skill.directory_name
            )
            if (
                duplicate_dir
                and sum(
                    other.directory_name.casefold() == skill.directory_name.casefold()
                    and other.source_label.casefold() == skill.source_label.casefold()
                    for other in matches
                )
                > 1
            ):
                suffix += f"/{skill.skill_id}"
            base += f"({suffix})"
        skill.qualified_name = base
    return skills


def _parse_frontmatter_description(
    text: str, *, field: str = "description"
) -> str | bool:
    """Extract a skill metadata field from YAML frontmatter.

    Expects the standard SKILL.md format used by OpenAI Codex CLI and
    Anthropic Claude Skills::

        ---
        name: my-skill
        description: What this skill does and when to use it.
        ---

    Args:
        text: Full skill markdown or its frontmatter.
        field: Metadata field to extract.

    Returns:
        The field value or its default when missing or invalid.
    """
    default = {
        "description": "",
        "disable-model-invocation": False,
        "user-invocable": True,
    }[field]
    if not text.startswith("---"):
        return default
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return default
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return default

    frontmatter = "\n".join(lines[1:end_idx])
    try:
        payload = yaml.safe_load(frontmatter) or {}
    except yaml.YAMLError:
        return default
    if not isinstance(payload, dict):
        return default

    if field != "description":
        value = payload.get(field)
        return value if isinstance(value, bool) else default

    description = payload.get("description", "")
    if not isinstance(description, str):
        return default
    return description.strip()


# Regex for sanitizing paths used in prompt examples — only allow
# safe path characters to prevent prompt injection via crafted skill paths.
_SAFE_PATH_RE = re.compile(r"[^\w./ ,()'\-]", re.UNICODE)
_WINDOWS_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:(?:/|\\)")
_WINDOWS_UNC_PATH_RE = re.compile(r"^(//|\\\\)[^/\\]+[/\\][^/\\]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1F\x7F]")


def _is_windows_prompt_path(path: str) -> bool:
    if os.name != "nt":
        return False
    return bool(_WINDOWS_DRIVE_PATH_RE.match(path) or _WINDOWS_UNC_PATH_RE.match(path))


def _sanitize_prompt_path_for_prompt(path: str) -> str:
    if not path:
        return ""

    if _WINDOWS_DRIVE_PATH_RE.match(path) or _WINDOWS_UNC_PATH_RE.match(path):
        path = path.replace("\\", "/")

    drive_prefix = ""
    if _WINDOWS_DRIVE_PATH_RE.match(path):
        drive_prefix = path[:2]
        path = path[2:]

    path = path.replace("`", "")
    path = _CONTROL_CHARS_RE.sub("", path)
    sanitized = _SAFE_PATH_RE.sub("", path)
    return f"{drive_prefix}{sanitized}"


def _sanitize_prompt_description(description: str) -> str:
    description = description.replace("`", "")
    description = _CONTROL_CHARS_RE.sub(" ", description)
    description = " ".join(description.split())
    return description


def _sanitize_skill_display_name(name: str) -> str:
    if re.fullmatch(r"[\w.:-]+(?:\([\w./-]+\))?", name):
        return name
    return "<invalid_skill_name>"


def _build_skill_read_command_example(path: str) -> str:
    if path == "<skills_root>/<skill_name>/SKILL.md":
        return f"cat {path}"
    if _is_windows_prompt_path(path):
        # Prompt examples always use forward slashes regardless of the host
        # OS (os.path.normpath would emit backslashes on Windows).
        command = "type"
        path_arg = '"' + path.replace("\\", "/") + '"'
    else:
        command = "cat"
        path_arg = shlex.quote(path)
    return f"{command} {path_arg}"


def build_skills_prompt(skills: list[SkillInfo]) -> str:
    """Build the skills section of the system prompt.

    Generates a markdown-formatted skill inventory for the LLM.  Only
    ``name`` and ``description`` are shown upfront; the LLM must read
    the full ``SKILL.md`` before execution (progressive disclosure).
    """
    skills_lines: list[str] = []
    example_path = ""
    for skill in skills:
        display_name = _sanitize_skill_display_name(skill.qualified_name or skill.name)

        description = skill.description or "No description"
        if skill.source_type in {"sandbox_only", "workspace"}:
            description = _sanitize_prompt_description(description)
            if not description:
                description = "Read SKILL.md for details."

        if skill.source_type == "sandbox_only":
            # Prefer the actual path from sandbox cache if available
            rendered_path = _sanitize_prompt_path_for_prompt(skill.path)
            if not rendered_path:
                rendered_path = _default_sandbox_skill_path(skill.name)
        else:
            rendered_path = _sanitize_prompt_path_for_prompt(skill.path)
            if not rendered_path:
                rendered_path = "<skills_root>/<skill_name>/SKILL.md"

        skills_lines.append(
            f"- **{display_name}**: {description}\n  File: `{rendered_path}`"
        )
        if not example_path:
            example_path = rendered_path
    skills_block = "\n".join(skills_lines)
    # Sanitize example_path — it may originate from sandbox cache (untrusted)
    if example_path == "<skills_root>/<skill_name>/SKILL.md":
        example_path = "<skills_root>/<skill_name>/SKILL.md"
    else:
        example_path = _sanitize_prompt_path_for_prompt(example_path)
        example_path = example_path or "<skills_root>/<skill_name>/SKILL.md"
    example_command = _build_skill_read_command_example(example_path)

    return (
        "## Skills\n\n"
        "You have specialized skills — reusable instruction bundles stored "
        "in `SKILL.md` files. Each skill has a **name** and a **description** "
        "that tells you what it does and when to use it.\n\n"
        "### Available skills\n\n"
        f"{skills_block}\n\n"
        "### Skill rules\n\n"
        "1. **Discovery** — The list above is the complete skill inventory "
        "for this session. Full instructions are in the referenced "
        "`SKILL.md` file.\n"
        "2. **When to trigger** — Use a skill if the user names it "
        "explicitly, or if the task clearly matches the skill's description. "
        "*Never silently skip a matching skill* — either use it or briefly "
        "explain why you chose not to.\n"
        "3. **Mandatory grounding** — Before executing any skill you MUST "
        "first read its `SKILL.md` in full using the **absolute path** "
        "shown above. Use an available, permitted file-reading tool first, "
        "or an available, permitted shell command compatible with the "
        f"current runtime shell (e.g. `{example_command}`). "
        "Never rely on memory or assumptions about a skill's content.\n"
        "4. **Progressive disclosure** — Load only what is directly "
        "referenced from `SKILL.md`:\n"
        "   - If `scripts/` exist, prefer running or patching them over "
        "rewriting code from scratch.\n"
        "   - If `assets/` or templates exist, reuse them.\n"
        "   - Do NOT bulk-load every file in the skill directory.\n"
        "5. **Coordination** — When multiple skills apply, pick the minimal "
        "set needed. Announce which skill(s) you are using and why "
        "(one short line). Prefer `astrbot_*` tools when running skill "
        "scripts.\n"
        "6. **Context hygiene** — Avoid deep reference chasing; open only "
        "files that are directly linked from `SKILL.md`.\n"
        "7. **Failure handling** — If a skill cannot be applied, state the "
        "issue clearly and continue with the best alternative.\n"
    )


class SkillManager:
    def __init__(
        self,
        skills_root: str | None = None,
        plugins_root: str | None = None,
    ) -> None:
        self.skills_root = skills_root or get_astrbot_skills_path()
        self.plugins_root = plugins_root or get_astrbot_plugin_path()
        data_path = Path(get_astrbot_data_path())
        self.config_path = str(data_path / SKILLS_CONFIG_FILENAME)
        self.sandbox_skills_cache_path = str(data_path / SANDBOX_SKILLS_CACHE_FILENAME)
        os.makedirs(self.skills_root, exist_ok=True)

    def _iter_plugin_skill_dirs(self) -> list[tuple[str, str, Path, bool]]:
        """Return plugin-provided skill directories and preset status."""
        plugin_dirs: list[tuple[Path, bool]] = []
        plugins_root = Path(self.plugins_root)
        try:
            if plugins_root.is_dir():
                for plugin_dir in plugins_root.iterdir():
                    try:
                        if plugin_dir.is_dir():
                            plugin_dirs.append((plugin_dir, False))
                    except OSError as exc:
                        logger.warning(
                            f"Skip unreadable plugin directory {plugin_dir}: {exc}"
                        )
        except OSError as exc:
            logger.warning(f"Cannot list plugin directory {plugins_root}: {exc}")

        from astrbot.core.star.star import star_registry

        builtin_plugins_root = Path(get_astrbot_builtin_plugin_path())
        builtin_plugin_names = {
            metadata.root_dir_name
            for metadata in star_registry
            if metadata.reserved and metadata.root_dir_name
        }
        for plugin_name in builtin_plugin_names:
            plugin_dir = builtin_plugins_root / plugin_name
            try:
                if plugin_dir.is_dir():
                    plugin_dirs.append((plugin_dir, True))
            except OSError as exc:
                logger.warning(f"Skip unreadable plugin directory {plugin_dir}: {exc}")

        result: list[tuple[str, str, Path, bool]] = []
        for plugin_dir, preset in sorted(
            plugin_dirs,
            key=lambda item: (not item[1], item[0].name),
        ):
            plugin_name = plugin_dir.name
            skills_dir = plugin_dir / "skills"
            try:
                if not skills_dir.is_dir():
                    continue
                direct_skill_md = _normalize_skill_markdown_path(
                    skills_dir,
                    rename_legacy=False,
                )
                if direct_skill_md is not None and _SKILL_NAME_RE.match(plugin_name):
                    result.append((plugin_name, plugin_name, skills_dir, preset))

                for skill_dir in sorted(
                    skills_dir.iterdir(), key=lambda item: item.name
                ):
                    try:
                        if not skill_dir.is_dir():
                            continue
                        skill_name = skill_dir.name
                        if not _SKILL_NAME_RE.match(skill_name):
                            continue
                        if (
                            _normalize_skill_markdown_path(
                                skill_dir, rename_legacy=False
                            )
                            is None
                        ):
                            continue
                        result.append((skill_name, plugin_name, skill_dir, preset))
                    except OSError as exc:
                        logger.warning(
                            f"Skip unreadable plugin skill directory {skill_dir}: {exc}"
                        )
            except OSError as exc:
                logger.warning(
                    f"Skip unreadable plugin skills directory {skills_dir}: {exc}"
                )
        return result

    def _get_plugin_skill_dir(self, name: str) -> Path | None:
        for (
            skill_name,
            _plugin_name,
            skill_dir,
            _preset,
        ) in self._iter_plugin_skill_dirs():
            if skill_name == name:
                return skill_dir
        return None

    def list_workspace_skills(
        self, workspace_root: str | Path | None
    ) -> list[SkillInfo]:
        """List request-scoped skills from a session workspace.

        Args:
            workspace_root: The current session workspace directory.

        Returns:
            Skills discovered under ``<workspace_root>/skills``.
        """
        if not workspace_root:
            return []

        raw_workspace_root = Path(workspace_root)
        skills_root = raw_workspace_root / WORKSPACE_SKILLS_ROOT
        if not skills_root.is_dir():
            return []

        try:
            resolved_workspace_root = raw_workspace_root.resolve(strict=True)
            resolved_skills_root = skills_root.resolve(strict=True)
            if not resolved_skills_root.is_relative_to(resolved_workspace_root):
                return []
            skill_dirs = sorted(
                resolved_skills_root.iterdir(), key=lambda item: item.name
            )
        except OSError:
            return []

        expanded_dirs = []
        for entry in skill_dirs:
            if (
                entry.is_dir()
                and not entry.is_symlink()
                and entry.resolve().is_relative_to(resolved_skills_root)
            ):
                expanded_dirs.append(entry)
                try:
                    expanded_dirs.extend(
                        child
                        for child in entry.iterdir()
                        if child.is_dir()
                        and not child.is_symlink()
                        and child.resolve().is_relative_to(resolved_skills_root)
                    )
                except OSError:
                    pass
        config = self._load_config()
        identities = config.setdefault("skill_identities", {})
        modified = False
        skills: list[SkillInfo] = []
        for skill_dir in expanded_dirs:
            if not skill_dir.is_dir():
                continue
            skill_name = skill_dir.name
            if not _SKILL_NAME_RE.match(skill_name):
                continue
            try:
                entry_names = {entry.name for entry in skill_dir.iterdir()}
            except OSError:
                continue
            if "SKILL.md" not in entry_names:
                continue
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.is_file():
                continue

            try:
                resolved_skill_md = skill_md.resolve(strict=True)
            except OSError:
                continue
            if not resolved_skill_md.is_relative_to(resolved_skills_root):
                continue

            description = ""
            disable_model_invocation = False
            user_invocable = True
            content = ""
            try:
                with resolved_skill_md.open(encoding="utf-8") as f:
                    content = f.read(WORKSPACE_SKILL_FRONTMATTER_MAX_CHARS)
                description = _parse_frontmatter_description(content)
                disable_model_invocation = _parse_frontmatter_description(
                    content, field="disable-model-invocation"
                )
                user_invocable = _parse_frontmatter_description(
                    content, field="user-invocable"
                )
            except (OSError, UnicodeError):
                description = ""

            name, namespace, error = _skill_identity_metadata(content, skill_name)
            key = resolved_skill_md.as_posix()
            skill_id, changed = _registered_skill_id(
                identities, key, resolved_skill_md.parent
            )
            modified |= changed
            skills.append(
                SkillInfo(
                    name=name,
                    namespace=namespace,
                    directory_name=skill_name,
                    skill_id=skill_id,
                    error=error,
                    description=description,
                    path=resolved_skill_md.as_posix(),
                    active=True,
                    source_type="workspace",
                    source_label="workspace",
                    local_exists=True,
                    readonly=True,
                    disable_model_invocation=disable_model_invocation,
                    user_invocable=user_invocable,
                )
            )

        if modified:
            self._save_config(config)
        return qualify_skills(skills)

    def _load_config(self) -> dict:
        if not os.path.exists(self.config_path):
            self._save_config(DEFAULT_SKILLS_CONFIG.copy())
            return DEFAULT_SKILLS_CONFIG.copy()
        with open(self.config_path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or "skills" not in data:
            return DEFAULT_SKILLS_CONFIG.copy()
        return data

    def _save_config(self, config: dict) -> None:
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=4)

    def _load_sandbox_skills_cache(self) -> dict:
        if not os.path.exists(self.sandbox_skills_cache_path):
            return {"version": _SANDBOX_SKILLS_CACHE_VERSION, "skills": []}
        try:
            with open(self.sandbox_skills_cache_path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {"version": _SANDBOX_SKILLS_CACHE_VERSION, "skills": []}
            skills = data.get("skills", [])
            if not isinstance(skills, list):
                skills = []
            return {
                "version": int(data.get("version", _SANDBOX_SKILLS_CACHE_VERSION)),
                "skills": skills,
                "updated_at": data.get("updated_at"),
            }
        except Exception:
            return {"version": _SANDBOX_SKILLS_CACHE_VERSION, "skills": []}

    def _save_sandbox_skills_cache(self, cache: dict) -> None:
        cache["version"] = _SANDBOX_SKILLS_CACHE_VERSION
        cache["updated_at"] = datetime.now(timezone.utc).isoformat()
        with open(self.sandbox_skills_cache_path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)

    def set_sandbox_skills_cache(self, skills: list[dict]) -> None:
        """Persist sandbox skill metadata discovered from runtime side."""
        deduped: dict[str, dict] = {}
        for item in skills:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "")).strip()
            if not name or not _SKILL_NAME_RE.match(name):
                continue
            description = str(item.get("description", "") or "")
            skill_id = str(item.get("skill_id", "") or "")
            directory_name = str(item.get("directory_name", "") or name)
            path = _normalize_cached_sandbox_skill_path(
                skill_id or directory_name, str(item.get("path", "") or "")
            )
            deduped[skill_id or name] = {
                "name": name,
                "skill_id": skill_id,
                "namespace": str(item.get("namespace", "") or ""),
                "directory_name": directory_name,
                "description": description,
                "path": path,
                "disable_model_invocation": item.get("disable_model_invocation")
                is True,
                "user_invocable": item.get("user_invocable") is not False,
            }
        cache = {
            "version": _SANDBOX_SKILLS_CACHE_VERSION,
            "skills": [deduped[name] for name in sorted(deduped)],
        }
        self._save_sandbox_skills_cache(cache)

    def get_sandbox_skills_cache_status(self) -> dict[str, object]:
        cache = self._load_sandbox_skills_cache()
        skills = cache.get("skills", [])
        count = len(skills) if isinstance(skills, list) else 0
        return {
            "exists": os.path.exists(self.sandbox_skills_cache_path),
            "ready": count > 0,
            "count": count,
            "updated_at": cache.get("updated_at"),
        }

    def list_skills(
        self,
        *,
        active_only: bool = False,
        runtime: str = "local",
        show_sandbox_path: bool = True,
    ) -> list[SkillInfo]:
        """List installed and plugin skills using stable per-location identities.

        Args:
            active_only: Return only enabled and valid skills.
            runtime: Current computer runtime.
            show_sandbox_path: Return sandbox paths when available.

        Returns:
            Available skill records, including invalid records for management.
        """
        config = self._load_config()
        configs = config.setdefault("skills", {})
        identities = config.setdefault("skill_identities", {})
        candidates: list[tuple[str, str, Path, bool, str]] = []
        try:
            entries = sorted(Path(self.skills_root).iterdir())
        except OSError as exc:
            logger.warning(f"Cannot list local skills: {exc}")
            entries = []
        for entry in entries:
            try:
                if (
                    entry.is_symlink()
                    or not entry.is_dir()
                    or not entry.resolve().is_relative_to(
                        Path(self.skills_root).resolve()
                    )
                ):
                    continue
                direct = _normalize_skill_markdown_path(entry)
                if direct and not direct.is_symlink():
                    candidates.append((entry.name, "", entry, False, ""))
                if direct:
                    continue
                for child in sorted(entry.iterdir()):
                    if child.is_symlink() or not child.resolve().is_relative_to(
                        Path(self.skills_root).resolve()
                    ):
                        continue
                    if (
                        child.is_dir()
                        and (md := _normalize_skill_markdown_path(child))
                        and not md.is_symlink()
                    ):
                        relative_parts = (
                            child.resolve()
                            .relative_to(Path(self.skills_root).resolve())
                            .parts
                        )
                        candidates.append(
                            (
                                child.name,
                                "",
                                child,
                                False,
                                entry.name
                                if (
                                    len(relative_parts) == 2
                                    and re.fullmatch(r"[A-Za-z0-9-]+", entry.name)
                                )
                                else "",
                            )
                        )
            except OSError as exc:
                logger.warning(f"Cannot list skill directory {entry}: {exc}")
        candidates.extend((*item, "") for item in self._iter_plugin_skill_dirs())
        skills = []
        modified = False
        cache = self._load_sandbox_skills_cache()
        cached = {
            str(item.get("skill_id") or item.get("name", "")): item
            for item in cache.get("skills", [])
            if isinstance(item, dict)
        }
        for (
            directory_name,
            plugin_name,
            skill_dir,
            preset,
            auto_namespace,
        ) in candidates:
            skill_md = _normalize_skill_markdown_path(
                skill_dir, rename_legacy=not bool(plugin_name)
            )
            if skill_md is None:
                continue
            try:
                content = skill_md.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                content = ""
                name, namespace, error = (
                    directory_name,
                    "",
                    "Cannot read skill as UTF-8",
                )
            else:
                name, namespace, error = _skill_identity_metadata(
                    content, directory_name
                )
            if (
                auto_namespace
                and content
                and not namespace
                and not error
                and not _frontmatter_declares_namespace(content)
            ):
                try:
                    content = _insert_namespace_frontmatter(content, auto_namespace)
                    skill_md.write_text(content, encoding="utf-8")
                    _, namespace, error = _skill_identity_metadata(
                        content, directory_name
                    )
                except OSError as exc:
                    logger.warning(
                        f"Cannot auto-assign namespace for {skill_md}: {exc}"
                    )
            key = str(skill_md.resolve()).replace("\\", "/")
            skill_id, changed = _registered_skill_id(
                identities, key, skill_dir, writable=not bool(plugin_name)
            )
            modified |= changed
            if skill_id not in configs:
                configs[skill_id] = dict(configs.pop(directory_name, {"active": True}))
                modified = True
            active = configs[skill_id].get("active", True)
            cache_item = cached.get(skill_id)
            if (
                cache_item is None
                and sum(candidate[0] == directory_name for candidate in candidates) == 1
            ):
                cache_item = cached.get(directory_name)
            sandbox_exists = bool(runtime == "sandbox" and cache_item)
            path = str(skill_md).replace("\\", "/")
            if runtime == "sandbox" and show_sandbox_path:
                path = _normalize_cached_sandbox_skill_path(
                    str((cache_item or {}).get("skill_id") or directory_name),
                    str((cache_item or {}).get("path", "")),
                )
            skills.append(
                SkillInfo(
                    name=name,
                    namespace=namespace,
                    skill_id=skill_id,
                    directory_name=directory_name,
                    error=error,
                    description=_parse_frontmatter_description(content),
                    path=path,
                    active=active,
                    source_type="plugin"
                    if plugin_name
                    else ("both" if sandbox_exists else "local_only"),
                    source_label=plugin_name
                    or ("synced" if sandbox_exists else "local"),
                    plugin_name=plugin_name,
                    readonly=bool(plugin_name),
                    preset=preset,
                    sandbox_exists=sandbox_exists,
                    disable_model_invocation=_parse_frontmatter_description(
                        content, field="disable-model-invocation"
                    ),
                    user_invocable=_parse_frontmatter_description(
                        content, field="user-invocable"
                    ),
                )
            )
        if runtime == "sandbox":
            for cache_key, item in cached.items():
                directory_name = str(
                    item.get("directory_name") or item.get("name") or ""
                )
                declared_id = str(item.get("skill_id") or "")
                if any(
                    (declared_id and s.skill_id == declared_id)
                    or (not declared_id and s.directory_name == directory_name)
                    for s in skills
                ) or not _SKILL_NAME_RE.fullmatch(directory_name):
                    continue
                key = "sandbox:" + str(item.get("path") or directory_name)
                if key not in identities:
                    identities[key] = "skill_" + uuid.uuid4().hex
                    modified = True
                skill_id = declared_id or identities[key]
                if skill_id not in configs:
                    configs[skill_id] = dict(
                        configs.pop(directory_name, {"active": True})
                    )
                    modified = True
                namespace = str(item.get("namespace") or "")
                error = (
                    ""
                    if not namespace or re.fullmatch(r"[A-Za-z0-9-]+", namespace)
                    else "Invalid skill namespace"
                )
                skills.append(
                    SkillInfo(
                        name=str(item.get("name") or directory_name),
                        namespace=namespace,
                        error=error,
                        directory_name=directory_name,
                        skill_id=skill_id,
                        description=str(item.get("description", "")),
                        path=_normalize_cached_sandbox_skill_path(
                            declared_id or directory_name, str(item.get("path", ""))
                        ),
                        active=configs[skill_id].get("active", True),
                        source_type="sandbox_only",
                        source_label="sandbox_preset",
                        local_exists=False,
                        sandbox_exists=True,
                        disable_model_invocation=item.get("disable_model_invocation")
                        is True,
                        user_invocable=item.get("user_invocable") is not False,
                    )
                )
        qualify_skills(skills)
        if modified:
            self._save_config(config)
        return sorted(
            (s for s in skills if not active_only or (s.active and not s.error)),
            key=lambda s: (s.qualified_name.casefold(), s.skill_id),
        )

    def is_sandbox_only_skill(self, name: str) -> bool:
        skill_dir = Path(self.skills_root) / name
        skill_md_exists = _normalize_skill_markdown_path(skill_dir) is not None
        if skill_md_exists:
            return False
        cache = self._load_sandbox_skills_cache()
        skills = cache.get("skills", [])
        if not isinstance(skills, list):
            return False
        for item in skills:
            if not isinstance(item, dict):
                continue
            if str(item.get("name", "")).strip() == name:
                return True
        return False

    def is_plugin_skill(self, name: str) -> bool:
        skill = resolve_skill_reference(self.list_skills(show_sandbox_path=False), name)
        return bool(skill and skill.source_type == "plugin")

    def set_skill_active(self, name: str, active: bool) -> None:
        skill = resolve_skill_reference(
            self.list_skills(runtime="sandbox", show_sandbox_path=False), name
        )
        if skill is None:
            raise ValueError("Skill not found or ambiguous")
        if skill and skill.source_type == "sandbox_only":
            raise PermissionError(
                "Sandbox preset skill cannot be enabled/disabled from local skill management."
            )
        config = self._load_config()
        config.setdefault("skills", {})
        config["skills"][skill.skill_id] = {"active": bool(active)}
        self._save_config(config)

    def update_skill_namespace(self, skill_id: str, namespace: str) -> SkillInfo:
        """Move an editable skill to its declared namespace and preserve its ID.

        Args:
            skill_id: Stable identifier of the skill.
            namespace: New namespace, or empty for no namespace.

        Returns:
            Updated skill record.

        Raises:
            ValueError: The skill, namespace, or destination is invalid.
            PermissionError: The skill is read-only.
        """
        if not isinstance(namespace, str) or (
            namespace and not re.fullmatch(r"[A-Za-z0-9-]+", namespace)
        ):
            raise ValueError("Invalid skill namespace")
        skills = self.list_skills(show_sandbox_path=False)
        skill = resolve_skill_reference(skills, skill_id)
        if skill is None:
            raise ValueError("Skill not found or ambiguous")
        if skill.readonly or not skill.local_exists:
            raise PermissionError("Skill is read-only")
        path = Path(skill.path)
        _validate_local_skill_target(Path(self.skills_root), path.parent)
        old_key = str(path.resolve()).replace("\\", "/")
        content = path.read_text(encoding="utf-8")
        lines = content.splitlines(keepends=True)
        if lines and lines[0].strip() == "---":
            end = next(
                (i for i in range(1, len(lines)) if lines[i].strip() == "---"), None
            )
        else:
            end = None
        if end is None:
            lines = [
                "---\n",
                f"namespace: {namespace}\n" if namespace else "",
                "---\n",
                *lines,
            ]
        else:
            index = next(
                (i for i in range(1, end) if re.match(r"^namespace\s*:", lines[i])),
                None,
            )
            if index is not None:
                if namespace:
                    lines[index] = f"namespace: {namespace}\n"
                else:
                    lines.pop(index)
            elif namespace:
                lines.insert(end, f"namespace: {namespace}\n")
        root = Path(self.skills_root)
        parent = root
        if namespace:
            parent = next(
                (
                    p
                    for p in root.iterdir()
                    if p.is_dir() and p.name.casefold() == namespace.casefold()
                ),
                root / namespace,
            )
        target = parent / skill.directory_name
        _validate_local_skill_target(root, target)
        if target.resolve() != path.parent.resolve() and target.exists():
            raise ValueError("Skill destination already exists")
        parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() != path.parent.resolve():
            shutil.move(str(path.parent), str(target))
        new_path = target / path.name
        try:
            new_path.write_text("".join(lines), encoding="utf-8")
        except Exception:
            if new_path.parent.resolve() != path.parent.resolve():
                shutil.move(str(new_path.parent), str(path.parent))
            raise
        config = self._load_config()
        identities = config.setdefault("skill_identities", {})
        identities.pop(old_key, None)
        new_key = str(new_path.resolve()).replace("\\", "/")
        identities[new_key] = skill.skill_id
        _registered_skill_id(identities, new_key, new_path.parent, writable=True)
        self._save_config(config)
        return next(
            s
            for s in self.list_skills(show_sandbox_path=False)
            if s.skill_id == skill.skill_id
        )

    def _remove_skill_from_sandbox_cache(
        self, skill_id: str, name: str, *, unique: bool
    ) -> None:
        cache = self._load_sandbox_skills_cache()
        skills = cache.get("skills", [])
        if not isinstance(skills, list):
            return

        legacy_matches = sum(
            isinstance(item, dict)
            and not item.get("skill_id")
            and str(item.get("name", "")).strip() == name
            for item in skills
        )
        filtered = [
            item
            for item in skills
            if not (
                isinstance(item, dict)
                and (
                    item.get("skill_id") == skill_id
                    or (
                        unique
                        and legacy_matches == 1
                        and not item.get("skill_id")
                        and str(item.get("name", "")).strip() == name
                    )
                )
            )
        ]

        if len(filtered) != len(skills):
            cache["skills"] = filtered
            self._save_sandbox_skills_cache(cache)

    def delete_skill(self, name: str) -> None:
        inventory = self.list_skills(runtime="sandbox", show_sandbox_path=False)
        skill = resolve_skill_reference(inventory, name)
        if skill is None:
            raise ValueError("Skill not found or ambiguous")
        if skill.source_type == "sandbox_only":
            raise PermissionError(
                "Sandbox preset skill cannot be deleted from local skill management."
            )
        if skill.readonly:
            raise PermissionError(
                "Plugin-provided skill cannot be deleted from local skill management."
            )

        skill_dir = Path(skill.path).parent
        _validate_local_skill_target(Path(self.skills_root), skill_dir)
        if skill_dir.exists():
            shutil.rmtree(skill_dir)

        # Ensure UI consistency even when there is no active sandbox session
        # to refresh cache from runtime side.
        self._remove_skill_from_sandbox_cache(
            skill.skill_id,
            skill.directory_name,
            unique=sum(
                other.directory_name == skill.directory_name for other in inventory
            )
            == 1,
        )

        config = self._load_config()
        config.get("skills", {}).pop(skill.skill_id, None)
        config.get("skill_identities", {}).pop(
            str(Path(skill.path).resolve()).replace("\\", "/"), None
        )
        self._save_config(config)

    def install_skill_from_zip(
        self,
        zip_path: str,
        *,
        overwrite: bool = True,
        skill_name_hint: str | None = None,
        namespace: str = "",
    ) -> str:
        """Install a skill archive with optional namespace for undeclared skills.

        Args:
            zip_path: Archive to import.
            overwrite: Whether existing directories may be replaced.
            skill_name_hint: Optional destination directory name.
            namespace: Namespace assigned to skills without a declaration.

        Returns:
            Comma-separated installed directory names.

        Raises:
            ValueError: The archive, namespace, or skill metadata is invalid.
            FileExistsError: A destination exists and overwrite is disabled.
        """
        archive = Path(zip_path)
        if not archive.exists():
            raise FileNotFoundError(f"Zip file not found: {zip_path}")
        if not zipfile.is_zipfile(archive):
            raise ValueError("Uploaded file is not a valid zip archive.")
        if namespace and not re.fullmatch(r"[A-Za-z0-9-]+", namespace):
            raise ValueError("Invalid skill namespace")
        hint = _normalize_skill_name(skill_name_hint)
        if hint and not _SKILL_NAME_RE.fullmatch(hint):
            raise ValueError("Invalid skill name.")
        with (
            zipfile.ZipFile(archive) as zf,
            tempfile.TemporaryDirectory(dir=get_astrbot_temp_path()) as tmp,
        ):
            members = [
                member
                for member in zf.infolist()
                if member.filename
                and not _is_ignored_zip_entry(member.filename.replace("\\", "/"))
            ]
            case_paths: dict[str, str] = {}
            files_seen: set[str] = set()
            for member in members:
                name = member.filename.replace("\\", "/")
                if (
                    name.startswith("/")
                    or re.match(r"^[A-Za-z]:", name)
                    or ".." in PurePosixPath(name).parts
                ):
                    raise ValueError("Zip archive contains invalid relative paths.")
                parts = PurePosixPath(name).parts
                for length in range(1, len(parts) + 1):
                    path = "/".join(parts[:length])
                    previous = case_paths.setdefault(path.casefold(), path)
                    if previous != path:
                        raise ValueError("Zip archive contains case-conflicting paths.")
                if not member.is_dir():
                    normalized = "/".join(parts).casefold()
                    if normalized in files_seen:
                        raise ValueError("Zip archive contains duplicate files.")
                    files_seen.add(normalized)
            zf.extractall(tmp, members=members)
            root = Path(tmp)
            if _normalize_skill_markdown_path(root):
                sources = [(root, hint or _normalize_skill_name(archive.stem))]
            else:
                dirs = [
                    p
                    for p in sorted(root.iterdir())
                    if p.is_dir() and _normalize_skill_markdown_path(p)
                ]
                sources = [
                    (p, hint if hint and len(dirs) == 1 else p.name) for p in dirs
                ]
            if not sources:
                raise ValueError(
                    "No valid SKILL.md found in any folder of the zip archive."
                )
            plans = []
            for src, directory in sources:
                if not directory or not _SKILL_NAME_RE.fullmatch(directory):
                    raise ValueError("Invalid skill name.")
                md = _normalize_skill_markdown_path(src)
                content = md.read_text(encoding="utf-8")
                _, declared, error = _skill_identity_metadata(content, directory)
                if error:
                    raise ValueError(f"{directory}: {error}")
                lines = content.splitlines(keepends=True)
                has_namespace = False
                if lines and lines[0].strip() == "---":
                    end = next(
                        i for i in range(1, len(lines)) if lines[i].strip() == "---"
                    )
                    frontmatter = yaml.safe_load("".join(lines[1:end])) or {}
                    has_namespace = (
                        isinstance(frontmatter, dict) and "namespace" in frontmatter
                    )
                if namespace and not has_namespace:
                    if lines and lines[0].strip() == "---":
                        lines.insert(1, f"namespace: {namespace}\n")
                    else:
                        lines = ["---\n", f"namespace: {namespace}\n", "---\n", *lines]
                    md.write_text("".join(lines), encoding="utf-8")
                    declared = namespace
                parent = Path(self.skills_root)
                if declared:
                    parent = next(
                        (
                            p
                            for p in parent.iterdir()
                            if p.is_dir() and p.name.casefold() == declared.casefold()
                        ),
                        parent / declared,
                    )
                target = parent / directory
                _validate_local_skill_target(Path(self.skills_root), target)
                for nested in src.rglob("*"):
                    if nested.is_symlink() or (
                        nested.is_file()
                        and nested.name in {"SKILL.md", "skill.md"}
                        and nested.parent != src
                    ):
                        raise ValueError(
                            "A skill cannot contain another skill or symbolic links"
                        )
                if target.exists() and not overwrite:
                    raise FileExistsError(f"Skill {directory} already exists.")
                target_key = target.absolute().as_posix().casefold().rstrip("/")
                for _, prior_target, _ in plans:
                    prior_key = (
                        prior_target.absolute().as_posix().casefold().rstrip("/")
                    )
                    if (
                        target_key == prior_key
                        or target_key.startswith(prior_key + "/")
                        or prior_key.startswith(target_key + "/")
                    ):
                        raise FileExistsError(
                            f"Overlapping skill destinations: {prior_target} and {target}"
                        )
                plans.append((src, target, directory))
            installed = []
            for src, target, directory in plans:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    shutil.rmtree(target)
                shutil.move(str(src), str(target))
                installed.append(directory)
            self.list_skills()
            return ", ".join(installed)
