"""Directory-scoped instructions supplied to the model."""

import os
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from astrbot.core.agent.message import TextPart
from astrbot.core.workspace import RunWorkspace

if TYPE_CHECKING:
    from astrbot.core.astr_agent_context import AgentContextWrapper


@dataclass(frozen=True)
class DirectoryInstructions:
    """Verbatim instructions with a source and the directory they govern."""

    source: Path
    scope: Path
    text: str

    def render(self) -> str:
        """Render the complete scoped instructions for the model.

        Returns:
            The source, scope and unmodified file contents.
        """
        return (
            f"Directory instructions from `{self.source}`\n"
            f"Apply within `{self.scope}` and its subdirectories:\n{self.text}\n"
            "End of directory instructions."
        )


def read_workspace_text(root: Path, path: Path) -> str:
    """Read a regular instruction file without following redirected paths.

    Args:
        root: Authorized, canonical workspace root.
        path: Absolute instruction path inside that root.

    Returns:
        The UTF-8 text with its original newline sequences.

    Raises:
        OSError: The file is missing, inaccessible, linked or outside the root.
        UnicodeError: The contents are not UTF-8.
    """
    if not path.is_relative_to(root) or path.resolve(strict=True) != path:
        raise PermissionError("Instruction path is outside the selected workspace")
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise PermissionError("Expected a regular, unlinked instruction file")
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise PermissionError("Instruction file changed during open")
        return stream.read().decode("utf-8")


def collect_directory_instructions(
    context: "AgentContextWrapper",
    root: Path,
    targets: Iterable[Path],
    *,
    before_write: bool = False,
) -> str:
    """Collect complete, newly applicable instructions for authorized local files.

    Args:
        context: Current tool call including model-visible messages.
        root: Working directory used to resolve the tool's paths.
        targets: Canonical file paths after the tool's access checks.
        before_write: Pause a mutation only when new rules must be reviewed.

    Returns:
        New instructions in ancestor order, or an empty string.
    """
    selected = getattr(context.context, "run_workspace", None) or getattr(
        context.context.event, "run_workspace", None
    )
    roots = (
        {selected.project_root, selected.cwd}
        if isinstance(selected, RunWorkspace)
        else {root}
    )
    directories: dict[Path, Path] = {}
    for target in targets:
        # For nested authorized roots, stop at the closest one.
        chain = []
        ancestors = list(target.parents)
        if before_write and target.is_dir() and target.resolve() == target:
            ancestors.insert(0, target)
        for directory in ancestors:
            chain.append(directory)
            if directory in roots:
                for scope in reversed(chain):
                    directories[scope] = directory
                break

    visible: list[str] = []
    for message in context.messages:
        if (
            message.role not in ("system", "tool")
            or message.compaction_id
            or message.tool_result_unknown
        ):
            continue
        if isinstance(message.content, str):
            visible.append(message.content)
        elif isinstance(message.content, list):
            visible.extend(
                part.text for part in message.content if isinstance(part, TextPart)
            )

    warnings = []
    blocks = []
    for scope, workspace in directories.items():
        source = scope / "AGENTS.md"
        try:
            text = read_workspace_text(workspace, source)
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError, UnicodeError):
            warnings.append(
                f"Warning: could not read directory instructions at `{source}`."
            )
            continue
        if text:
            block = DirectoryInstructions(source, scope, text).render()
            if not any(block in part for part in visible):
                blocks.append(block)
    if before_write:
        if not blocks:
            return ""
        blocks.insert(
            0,
            "Operation not executed. No files were changed. Review these directory instructions and decide whether to resubmit the operation.",
        )
    return "\n\n".join([*blocks, *warnings])
