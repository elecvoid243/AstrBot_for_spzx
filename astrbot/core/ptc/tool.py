"""Runner-bound program entry and main-process tool authorization."""

import asyncio
import json
from contextlib import aclosing
from functools import lru_cache

import jsonschema
from mcp.types import CallToolResult, ImageContent, TextContent

from astrbot.core.agent.tool import FunctionTool, ToolExecResult, ToolSet
from astrbot.core.tools.file_tool_mode import file_tool_allowed, resolve_file_tool_mode

from .result import SubcallResult, approval_handoff, current_subcall
from .runtime import PtcRuntime
from .trace import ProgramTrace

LOCAL_SHELL_RESULT = (
    "{stdout: string, stderr: string, exit_code: number | null, pid: number, "
    "status: string, session_id: string, session_closed: boolean, cursor: number, has_more: boolean}"
)

# Only tools with a structured result adapter may execute. Never run an
# unadapted tool and then report an error after its side effects.
RESULT_TYPES = {
    "upload_file": "{local_path: string, remote_path: string}",
    "download_file": '{local_path: string, remote_path: string, sent_as: "file" | "image" | null}',
    "shell_session": (
        "{sessions: {session_id: string, command: string, pid: number, status: string, "
        "exit_code: number | null, started_at: number, sandboxed: boolean, unread_output_bytes: number}[]} | "
        f"({LOCAL_SHELL_RESULT} & {{written_chars?: number}})"
    ),
    "remove_file": "{path: string, ok: true, deleted: number, freed: string, link?: boolean, note?: string, warning?: string}",
    "python": "{text: string, error: string, success: boolean, images?: string[]}",
    "ipython": "{text: string, error: string, success: boolean, images?: string[]}",
    "shell": "{stdout: string, stderr: string, exit_code: number | null, success: boolean, pid?: number | null, stdout_file?: string}",
    "apply_patch": (
        '{mode: "preview" | "applied", added: number, removed: number, files: '
        "{path: string, kind: string, move_to: string | null, destructive_reason: string | null, "
        "diff: string, added: number, removed: number}[]} | "
        '{mode: "history", path: string, backups: {id: string, timestamp: string, size: number, diff_preview: string}[]} | '
        '{mode: "rollback", path: string, backup_id: string}'
    ),
    "write_file": '{path: string, kind: "created" | "write", encoding: string, backup_id: string | null}',
    "edit_file": (
        '{mode: "edit", path: string, replacements: number, encoding: string, diff: string, backup_id: string | null} | '
        '{mode: "history", path: string, backups: {id: string, timestamp: string, size: number, diff_preview: string}[]} | '
        '{mode: "rollback", path: string, backup_id: string}'
    ),
    "read_file": "{content: string, images?: string[]}",
    "grep": "{matches: {path: string, line: number, text: string, context: boolean}[], truncated: boolean}",
}


@lru_cache(maxsize=1)
def _builtins() -> dict[type[FunctionTool], tuple[str, tuple[str, ...]]]:
    """Load concrete registrations after the Agent modules finish importing.

    Returns:
        JavaScript name and supported runtimes by exact builtin class.
    """
    from astrbot.core.tools import computer_tools as computer

    both = ("local", "sandbox")
    return {
        computer.LocalExecuteShellTool: ("shell", ("local",)),
        computer.ExecuteShellTool: ("shell", ("sandbox",)),
        computer.ShellSessionTool: ("shell_session", ("local",)),
        computer.LocalPythonTool: ("python", ("local",)),
        computer.PythonTool: ("ipython", ("sandbox",)),
        computer.FileReadTool: ("read_file", both),
        computer.FileWriteTool: ("write_file", both),
        computer.FileEditTool: ("edit_file", both),
        computer.ApplyPatchTool: ("apply_patch", both),
        computer.FileRemoveTool: ("remove_file", ("local",)),
        computer.GrepTool: ("grep", both),
        computer.FileUploadTool: ("upload_file", ("sandbox",)),
        computer.FileDownloadTool: ("download_file", ("sandbox",)),
    }


async def _denial_reason(tool, context, denied_tools) -> str | None:
    """Check the current policy both at projection and before each subcall.

    Args:
        tool: Concrete builtin from the request.
        context: Original Agent context wrapper.
        denied_tools: Current request blacklist.

    Returns:
        The current denial reason, or None if allowed.
    """
    from astrbot.core.tools import file_approval, fs_access
    from astrbot.core.tools.computer_tools import check_admin_permission
    from astrbot.core.workspace import WorkspaceUnavailable

    alias, runtimes = _builtins()[type(tool)]
    agent = context.context
    profile = agent.context.get_config(umo=agent.event.unified_msg_origin)
    extra = getattr(agent, "extra", None) or {}
    denied = set(denied_tools or ()) | set(extra.get("denied_tools") or ())
    if extra.get("is_subagent"):
        from astrbot.core.subagent_policy import SubAgentPolicy

        manager = getattr(agent.context, "astrbot_config_mgr", None)
        if manager is not None:
            profile = manager.get_conf(agent.event.unified_msg_origin, live=True)
        if policy := SubAgentPolicy.from_profile(profile):
            denied.update(policy.tools_blacklist)
    # The request blacklist predates any mode change during this program.
    origin = fs_access.permission_origin(context)
    await fs_access.load_mode_for_umo(origin)
    access_profile = (
        profile
        if origin == agent.event.unified_msg_origin
        else agent.context.get_config(umo=origin)
    )
    mode = fs_access.get_mode_for_umo(
        origin, default=fs_access.resolve_default(access_profile)
    )
    if mode is fs_access.FileAccessMode.READONLY:
        if tool.name in fs_access.readonly_blocked_tools(access_profile) and not (
            alias in {"write_file", "edit_file", "remove_file", "apply_patch"}
            and file_approval.eligible(agent.event, profile)
        ):
            return "File access is read-only."
    settings = profile.get("provider_settings", {})
    runtime = settings.get("computer_use_runtime")
    if (
        tool.name != type(tool).name
        or tool.handler is not None
        or tool.handler_module_path
    ):
        return "The registered built-in tool has been replaced."
    if not tool.active:
        return "Tool is disabled."
    if tool.name in denied or "run_code" in denied:
        return "Blocked by the current tool blacklist."
    if runtime not in runtimes:
        return "Tool unavailable in the current computer use runtime."
    if runtime == "local" and isinstance(
        getattr(agent, "run_workspace", None), WorkspaceUnavailable
    ):
        return "Workspace unavailable."
    if not file_tool_allowed(tool.name, resolve_file_tool_mode(settings)):
        return "Disabled by the current file tool mode."
    if alias in {
        "shell",
        "shell_session",
        "python",
        "ipython",
        "upload_file",
        "download_file",
    }:
        if reason := check_admin_permission(context, tool.name):
            return reason
    return await tool.check_permission(context)


async def project_ptc_tools(
    tool_set: ToolSet, context, denied_tools
) -> "RunCodeTool | None":
    """Replace builtin registrations after request hooks and before discovery.

    Args:
        tool_set: Request-local tools after all ordinary filters.
        context: Original Agent context wrapper.
        denied_tools: Original names denied by the request.

    Returns:
        The projected entry if any builtin remains available.
    """
    tools = {}
    direct = []
    for tool in tool_set:
        spec = _builtins().get(type(tool))
        if spec is None:
            if tool.name != "run_code":
                direct.append(tool)
        elif not await _denial_reason(tool, context, denied_tools):
            tools[spec[0]] = tool
    tool_set.tools = direct
    if not tools:
        return None
    entry = RunCodeTool(tools)
    tool_set.add_tool(entry)
    return entry


class RunCodeTool(FunctionTool):
    runtime: PtcRuntime | None = None
    request = None
    call_id: str | None = None

    def __init__(self, tools: dict[str, FunctionTool]):
        signatures = []
        for alias, tool in tools.items():
            params = []
            for key, prop in tool.parameters["properties"].items():
                name = key if key.isidentifier() else json.dumps(key)
                optional = "" if key in tool.parameters.get("required", ()) else "?"
                kind = prop["type"]
                if "enum" in prop:
                    kind = " | ".join(map(json.dumps, prop["enum"]))
                elif kind == "integer":
                    kind = "number"
                elif kind == "array" and prop["items"]["type"] == "string":
                    kind = "string[]"
                elif kind == "object":
                    kind = "Record<string, string>"
                params.append(f"{name}{optional}: {kind}")
            result = RESULT_TYPES[alias]
            if alias == "shell" and "yield_time_ms" in tool.parameters["properties"]:
                result = LOCAL_SHELL_RESULT
            signatures.append(
                f"tools.{alias}(args: {{{', '.join(params)}}}): Promise<{result}>"
            )
        if "upload_file" in tools:
            signatures.append(
                "upload_file copies an existing host file into the sandbox using its basename."
            )
        if "download_file" in tools:
            signatures.append(
                "Only download sandbox files at the user's request. also_send_to_user defaults to true. "
                "Set it to false for a host-only copy. SEND_FAILED means the copy succeeded but delivery failed."
            )
        if any(
            "writable_roots" in tool.parameters["properties"] for tool in tools.values()
        ):
            signatures.append(
                "For local Windows shell or python, request extra write/delete access "
                "to existing directory trees with writable_roots and justification. "
                "Only if directory access is insufficient, request full_access=true "
                "with justification instead for one launch outside the ACL sandbox. "
                "Check side effects before retrying. Elevated shell sessions reject input."
            )
        if "python" in tools or "ipython" in tools:
            signatures.append(
                "Use short Python snippets. Check success and error for script failures. "
                "timeout is in seconds (default 60), silent suppresses text."
            )
        if "shell" in tools:
            signatures.append(
                "shell returns nonzero exit codes normally. timeout is in seconds. "
                + (
                    "Local stdout includes stderr. yield_time_ms defaults to 10000 (0-120000). "
                    "An open session may still be running or have unread output."
                    if "yield_time_ms" in tools["shell"].parameters["properties"]
                    else "Sandbox timeout defaults to 300. Read stdout_file for background output."
                )
            )
        if "shell_session" in tools:
            signatures.append(
                "Await shell_session with session_id for every action except list. "
                "Save open session IDs in state to poll later. Omit cursor to continue reading. "
                "write sends chars verbatim, write_line appends LF. yield_time_ms defaults to "
                "5000 (0-300000). Interrupt may leave the process running, check status."
            )
        if "remove_file" in tools:
            signatures.append(
                tools["remove_file"].description
                + "\nNew directory instructions and confirmation requests stop the program "
                "without saving state. Only use confirm=true with explicit user approval. "
                "Raise max_items only after approval for that batch."
            )
        if "apply_patch" in tools:
            signatures.append(
                tools["apply_patch"].description
                + "\nUnreviewed directory instructions on writes and confirmation requests "
                "stop the program without saving state. Use confirm=true only with explicit user approval."
            )
        if "write_file" in tools or "edit_file" in tools:
            signatures.append(
                "Unreviewed directory instructions stop the program before writes without saving state."
            )
        if "edit_file" in tools:
            signatures.append(
                "edit_file takes old and new for replacement, list_history=true for backups, "
                "or backup_id to roll back. Successful edits return the full diff."
            )
        if "read_file" in tools:
            signatures.append(
                "read_file offset is zero-based and limit is a positive line count."
            )
        if "grep" in tools:
            signatures.append(
                "grep uses a case-sensitive regex. Lines start at 1. context marks adjacent lines."
            )
        super().__init__(
            name="run_code",
            description=(
                "Run an asynchronous JavaScript function body (no TypeScript syntax). "
                "Describe your goal in the user's language. Await all calls. "
                "At most 128 calls per program, including invalid and queued calls. "
                "Reads and grep share 4 parallel slots. All other operations run exclusively in order. "
                "Failure does not undo external effects. Check progress before retrying. "
                "A new access approval request ends the program without saving state. "
                "Only the reviewed call can proceed after approval. "
                "Only console.log and return deliver ordinary output. Catch failures using error.code. "
                "Only emit_image(ref: string) attaches an image. Use references from result.images "
                "(not paths). Save references in state to reuse within this Agent run. "
                "Only the listed tools can access external resources. "
                "state starts as {} for this Agent run. Mutate its fields to persist JSON data "
                "(16 MiB UTF-8) on success. timeout_ms defaults to 120000, maximum 600000.\n"
                + "\n".join(signatures)
            ),
            parameters={
                "type": "object",
                "properties": {
                    "code": {"type": "string", "pattern": r"\S"},
                    "description": {"type": "string", "pattern": r"\S"},
                    "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 600000},
                },
                "required": ["code", "description"],
                "additionalProperties": False,
            },
        )
        self.tools = tools
        self.signature_tools = tools

    async def call(self, context, **kwargs) -> ToolExecResult:
        """Execute validated programs using this Agent's worker.

        Args:
            context: Original caller, including workspace and role.
            **kwargs: Model-provided program and execution options.

        Returns:
            Mandatory notices and selected program output.
        """
        error = next(
            jsonschema.Draft202012Validator(self.parameters).iter_errors(kwargs), None
        )
        if error:
            return f"run_code failed: {error.message}"
        if not self.runtime or not self.tools:
            return "run_code failed: unavailable for this Agent."
        notices = []

        async def dispatch(name, args):
            from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor

            tool = self.tools.get(name)
            if (
                name not in RESULT_TYPES
                or _builtins().get(type(tool), (None,))[0] != name
            ):
                reason = "Tool is outside this Agent's permitted tool set."
            else:
                reason = await _denial_reason(tool, context, self.request.denied_tools)
            if reason:
                original = self.signature_tools[name].name
                return {
                    "error": "PERMISSION_DENIED",
                    "message": reason,
                    "_denial": f"{original}: {reason}",
                }
            schema = {**tool.parameters, "additionalProperties": False}
            invalid = next(
                jsonschema.Draft202012Validator(schema).iter_errors(args), None
            )
            if invalid:
                return {"error": "INVALID_ARGUMENT", "message": invalid.message}
            result = SubcallResult(notices)
            handoff = approval_handoff.get()
            if handoff:

                async def allowed():
                    """Revalidate the original built-in against the live policy."""
                    return self.tools.get(name) is tool and not await _denial_reason(
                        tool, context, self.request.denied_tools
                    )

                handoff.allowed = allowed
            display = []
            images = []
            token = current_subcall.set(result)
            try:
                async with aclosing(
                    FunctionToolExecutor.execute(tool, context, **args)
                ) as responses:
                    async for response in responses:
                        if response:
                            images.extend(
                                item
                                for item in response.content
                                if isinstance(item, ImageContent)
                            )
                        if response and (
                            trace
                            or response.isError
                            or result.error == "PERMISSION_DENIED"
                        ):
                            display.extend(
                                item.text
                                for item in response.content
                                if isinstance(item, TextContent)
                            )
                        if response and response.isError:
                            result.error = "PERMISSION_DENIED"
                            break
            finally:
                current_subcall.reset(token)
            if result.stop:
                response_data = {"stop": result.stop}
            elif result.error or result.value is None:
                response_data = {
                    "error": result.error or "TOOL_ERROR",
                    "message": f"{name} failed",
                }
            else:
                response_data = {"value": result.value}
                if images:
                    response_data["_images"] = images
                    if trace:
                        from astrbot.core.platform.sources.webchat.message_parts_helper import (
                            save_tool_image_attachment,
                        )

                        # Keep the asynchronous trace queue free of image payloads.
                        attachments = []
                        for image in images:
                            if attachment_id := await save_tool_image_attachment(
                                image.data, image.mimeType
                            ):
                                attachments.append(attachment_id)
                        response_data["_attachments"] = attachments
            if handoff and handoff.card:
                card = handoff.card
                actual = (
                    json.dumps(result.value, ensure_ascii=False)
                    if result.value is not None
                    else "\n".join(display) or response_data.get("error", "No result")
                )
                message = (
                    f"Approval #{card['ptc_subcall_id'].split(':')[-1]} {tool.name}: "
                    f"decision={card['decision']}, execution={card['execution']}."
                )
                notices.append(message)
                display = [message, actual]
                response_data["_approval_result"] = actual
            elif response_data.get("error") == "PERMISSION_DENIED":
                reason = "\n".join(display) or "Tool access denied."
                response_data["_denial"] = f"{tool.name}: {reason}"
            if trace and display:
                response_data["_display"] = "\n".join(display)
            return response_data

        selected = []
        trace = None
        event = context.context.event if self.call_id else None
        if (
            self.call_id
            and getattr(event, "get_platform_name", lambda: None)() == "webchat"
        ):
            trace = ProgramTrace(self.call_id, self.signature_tools)
            publisher = asyncio.create_task(trace.publish(event))
        try:
            output = await self.runtime.execute(
                kwargs["code"],
                list(self.signature_tools),
                dispatch,
                kwargs.get("timeout_ms", 120000),
                trace=trace,
                selected=selected,
                notices=notices,
            )
        except asyncio.CancelledError:
            if trace:
                trace.interrupted = True
            raise
        finally:
            if trace:
                trace.pending.put_nowait(None)
                await publisher
        if not notices and not selected:
            return output
        prefix = "\n".join(dict.fromkeys(notices)) + "\n" if notices else ""
        return CallToolResult(
            content=[TextContent(type="text", text=prefix + output), *selected],
            _meta={"ptc_notice_length": len(prefix)},
        )
