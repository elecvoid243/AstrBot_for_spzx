from __future__ import annotations

import re
import shlex
from typing import Any

from ..olayer import ShellComponent

_MAX_SEARCH_LINE_COLUMNS = 1000


def _truncate_long_lines(text: str) -> str:
    output_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        line_ending = ""
        line_body = line
        if line.endswith("\r\n"):
            line_body = line[:-2]
            line_ending = "\r\n"
        elif line.endswith("\n") or line.endswith("\r"):
            line_body = line[:-1]
            line_ending = line[-1]

        if len(line_body) > _MAX_SEARCH_LINE_COLUMNS:
            line_body = line_body[:_MAX_SEARCH_LINE_COLUMNS]

        output_lines.append(f"{line_body}{line_ending}")
    return "".join(output_lines)


def _build_rg_command(
    *,
    pattern: str,
    path: str,
    glob: str | None,
    after_context: int | None,
    before_context: int | None,
    structured: bool = False,
) -> list[str]:
    command = [
        "rg",
        "--color=never",
        "-n",
        *(
            ["-H", "-0"]
            if structured
            else ["--max-columns", str(_MAX_SEARCH_LINE_COLUMNS)]
        ),
        "-e",
        pattern,
    ]
    if glob:
        command.extend(["-g", glob])
    if after_context is not None:
        command.extend(["-A", str(after_context)])
    if before_context is not None:
        command.extend(["-B", str(before_context)])
    command.extend(["--", path])
    return command


def _build_grep_command(
    *,
    pattern: str,
    path: str,
    glob: str | None,
    after_context: int | None,
    before_context: int | None,
    structured: bool = False,
) -> list[str]:
    command = ["grep", "-R", "-H", "-n", "-e", pattern]
    if structured:
        command.extend(["-Z", "-I"])
    if glob:
        command.append(f"--include={glob}")
    if after_context is not None:
        command.extend(["-A", str(after_context)])
    if before_context is not None:
        command.extend(["-B", str(before_context)])
    command.extend(["--", path])
    return command


def _quote_command(command: list[str]) -> str:
    return shlex.join(command)


def build_search_command(
    *,
    pattern: str,
    path: str,
    glob: str | None,
    after_context: int | None,
    before_context: int | None,
    structured: bool = False,
) -> str:
    rg_args = _build_rg_command(
        pattern=pattern,
        path=path,
        glob=glob,
        after_context=after_context,
        before_context=before_context,
        structured=structured,
    )
    grep_args = _build_grep_command(
        pattern=pattern,
        path=path,
        glob=glob,
        after_context=after_context,
        before_context=before_context,
        structured=structured,
    )
    rg_command = _quote_command(rg_args)
    grep_command = _quote_command(grep_args)
    return (
        "if command -v rg >/dev/null 2>&1; then "
        f"{rg_command}; "
        "elif command -v grep >/dev/null 2>&1; then "
        f"{grep_command}; "
        "else "
        "echo 'Neither rg nor grep is available in the sandbox.' >&2; "
        "exit 127; "
        "fi"
    )


async def search_files_via_shell(
    shell: ShellComponent,
    *,
    pattern: str,
    path: str | None = None,
    glob: str | None = None,
    after_context: int | None = None,
    before_context: int | None = None,
    structured: bool = False,
    timeout: int = 30,
) -> dict[str, Any]:
    command = build_search_command(
        pattern=pattern,
        path=path or ".",
        glob=glob,
        after_context=after_context,
        before_context=before_context,
        structured=structured,
    )
    result = await shell.exec(command, timeout=timeout)
    stdout = str(result.get("stdout", "") or "")
    stderr = str(result.get("stderr", "") or "")
    exit_code = result.get("exit_code")
    if exit_code in (0, None):
        if structured:
            return {"success": True, "matches": decode_search_records(stdout)}
        return {"success": True, "content": _truncate_long_lines(stdout)}
    if exit_code == 1:
        if structured:
            return {"success": True, "matches": []}
        return {"success": True, "content": ""}
    return {
        "success": False,
        "content": "",
        "error": stderr or f"command exited with code {exit_code}",
        "exit_code": exit_code,
    }


def decode_search_records(output: str, *, single_path: str | None = None) -> list[dict]:
    """Decode NUL-delimited rg/grep records before display formatting.

    Args:
        output: Raw output with NUL after each filename. The Python binding
            also repeats its match or context separator after the line number.
        single_path: Explicit filename omitted by single-file Python searches.

    Returns:
        Matching and surrounding lines, in search order.

    Raises:
        ValueError: The backend did not preserve the record delimiters.
    """
    records = []
    for row in output.split("\n"):
        if not row or row == "--":
            continue
        if single_path is None:
            path, delimiter, row = row.partition("\0")
            if not delimiter:
                raise ValueError("Missing search path separator")
        else:
            path = single_path
        match = re.match(r"[:\-]?(\d+)\x00?([:\-])", row)
        if not match:
            raise ValueError("Missing search line separator")
        records.append(
            {
                "path": path,
                "line": int(match[1]),
                "context": match[2] == "-",
                "text": row[match.end() :].removesuffix("\r"),
            }
        )
    return records
