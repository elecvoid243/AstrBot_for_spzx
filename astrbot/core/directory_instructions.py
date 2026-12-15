"""Directory-scoped instructions supplied to the model."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path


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
            f"Apply within `{self.scope}` and its subdirectories:\n{self.text}"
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
