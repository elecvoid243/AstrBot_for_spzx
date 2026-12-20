"""Directory-scoped instructions supplied to the model."""

import os
import stat
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from astrbot.core.agent.message import TextPart
from astrbot.core.ptc.result import current_subcall
from astrbot.core.workspace import RunWorkspace

if TYPE_CHECKING:
    from astrbot.core.astr_agent_context import AgentContextWrapper
    from astrbot.core.platform.astr_message_event import AstrMessageEvent


# Bound both entry count and individual size. The cache is only for transient
# read failures; an entry never proves the model has seen the instructions.
_last_good: OrderedDict[tuple[str, str, RunWorkspace, Path], str] = OrderedDict()


class UnsafeInstructionPath(PermissionError):
    """A redirected or non-regular source must never be served from cache."""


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
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise UnsafeInstructionPath("Expected a regular, unlinked instruction file")
    if not path.is_relative_to(root) or path.resolve(strict=True) != path:
        raise UnsafeInstructionPath(
            "Instruction path is outside the selected workspace"
        )
    with path.open("rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise UnsafeInstructionPath("Instruction file changed during open")
        return stream.read().decode("utf-8")


def load_directory_instructions(
    event: "AstrMessageEvent",
    selected: RunWorkspace,
    workspace: Path,
    scope: Path,
    visible: Iterable[str] = (),
) -> tuple[str, str]:
    """Read a scope and compare it to the most recent visible revision.

    Args:
        event: Request origin and sender owning the fallback text.
        selected: Authorized workspace selection for this run.
        workspace: Canonical boundary for this instruction file.
        scope: Directory containing the instruction file.
        visible: Original system and tool text, in chronological order.

    Returns:
        A new instruction block and a non-blocking status message, either empty.
    """
    candidates = [(workspace, scope / "AGENTS.md")]
    if (
        scope == selected.cwd
        and selected.active_worktree
        and scope != selected.project_root
    ):
        candidates.append((selected.project_root, selected.project_root / "AGENTS.md"))

    # A fallback applies to this checkout, not to other targets in the project.
    # Compare the most recent source for this scope, even if an older version
    # of the same source is still visible earlier in the conversation.
    latest = ""
    for part in visible:
        position = -1
        for _, source in candidates:
            marker = f"Directory instructions from `{source}`\nApply within `{scope}`"
            retired = (
                f"The instruction file `{source}` no longer applies within `{scope}`."
            )
            start = part.rfind(marker)
            if start > position:
                latest = part[start:]
                position = start
            if part.rfind(retired) > position and latest.startswith(marker):
                latest = ""

    warnings = []
    for boundary, source in candidates:
        key = (event.unified_msg_origin, str(event.get_sender_id()), selected, source)
        previous = _last_good.get(key)
        try:
            text = read_workspace_text(boundary, source)
        except FileNotFoundError:
            _last_good.pop(key, None)
            if previous or latest.startswith(f"Directory instructions from `{source}`"):
                warnings.append(
                    f"The instruction file `{source}` no longer applies within `{scope}`."
                )
            continue
        except (UnsafeInstructionPath, RuntimeError):
            _last_good.pop(key, None)
            warnings.append(f"Warning: skipped unsafe instruction path `{source}`.")
            break
        except (OSError, UnicodeError):
            warnings.append(
                f"Warning: could not read directory instructions at `{source}`."
            )
            if not previous:
                break
            text = previous
            warnings[-1] += " Using cached instructions which may be stale."
        else:
            _last_good.pop(key, None)
            if text and len(text) <= 131072:
                _last_good[key] = text
                if len(_last_good) > 64:
                    _last_good.popitem(last=False)
        if not text:
            if previous or latest:
                warnings.append(
                    f"The instruction file `{source}` no longer applies within `{scope}`."
                )
            break
        block = DirectoryInstructions(source, scope, text).render()
        return ("" if latest.startswith(block) else block), "\n".join(warnings)
    return "", "\n".join(warnings)


def collect_directory_instructions(
    context: "AgentContextWrapper",
    root: Path | None,
    targets: Iterable[Path],
    *,
    before_write: bool = False,
) -> tuple[bool, str]:
    """Collect complete, newly applicable instructions for authorized local files.

    Args:
        context: Current tool call including model-visible messages.
        root: Working directory used to resolve the tool's paths.
        targets: Canonical file paths after the tool's access checks.
        before_write: Pause a mutation only when new rules must be reviewed.

    Returns:
        Whether to pause and the text to include in the tool result.
    """
    if root is None:
        return False, ""
    selected = getattr(context.context, "run_workspace", None) or getattr(
        context.context.event, "run_workspace", None
    )
    if not isinstance(selected, RunWorkspace):
        selected = RunWorkspace(root, root)
    roots = {selected.project_root, selected.cwd}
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
        block, warning = load_directory_instructions(
            context.context.event, selected, workspace, scope, visible
        )
        if warning:
            warnings.append(warning)
        if block:
            blocks.append(block)
    pause = before_write and bool(blocks)
    if pause:
        blocks.insert(
            0,
            "Operation not executed. No files were changed. Review these directory instructions and decide whether to resubmit the operation.",
        )
    notice = "".join(f"{part}\n\n" for part in [*blocks, *warnings])
    if before_write and notice and (subcall := current_subcall.get()):
        subcall.notices.append(notice)
        if pause:
            subcall.stop = "Directory instructions require review."
    return pause, notice
