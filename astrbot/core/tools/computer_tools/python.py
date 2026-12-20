import platform
from dataclasses import dataclass, field

import mcp

from astrbot.api import FunctionTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext, AstrMessageEvent
from astrbot.core.computer.computer_client import get_booter, get_local_booter
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.ptc.result import current_subcall
from astrbot.core.tools import fs_access

from ..registry import builtin_tool
from .process_approval import APPROVAL_PROPERTIES, ExecutionFailed, approve_process
from .util import (
    check_admin_permission,
    workspace_root_for_context,
)

_OS_NAME = platform.system()
_DEFAULT_TIMEOUT_SECONDS = 60
_SANDBOX_PYTHON_TOOL_CONFIG = {
    "provider_settings.computer_use_runtime": "sandbox",
}
_LOCAL_PYTHON_TOOL_CONFIG = {
    "provider_settings.computer_use_runtime": "local",
}

param_schema = {
    "type": "object",
    "properties": {
        "code": {
            "type": "string",
            "description": (
                "A short Python snippet to execute. Use this tool only for short code. "
                "For long code, write it to a file with the available file tool first, "
                "then execute that file instead of passing the code inline."
            ),
        },
        "silent": {
            "type": "boolean",
            "description": "Whether to suppress the output of the code execution.",
            "default": False,
        },
        "timeout": {
            "type": "integer",
            "description": "Optional timeout in seconds for code execution.",
            "default": _DEFAULT_TIMEOUT_SECONDS,
        },
    },
    "required": ["code"],
}


async def handle_result(result: dict, event: AstrMessageEvent) -> ToolExecResult:
    data = result.get("data", {})
    output = data.get("output", {})
    error = data.get("error", "")
    images: list[dict] = output.get("images", [])
    text: str = output.get("text", "")

    subcall = current_subcall.get()
    resp = mcp.types.CallToolResult(content=[])

    if error:
        resp.content.append(mcp.types.TextContent(type="text", text=f"error: {error}"))

    if images:
        for img in images:
            resp.content.append(
                mcp.types.ImageContent(
                    type="image", data=img["image/png"], mimeType="image/png"
                )
            )

            if not subcall and event.get_platform_name() == "webchat":
                await event.send(message=MessageChain().base64_image(img["image/png"]))
    if text:
        resp.content.append(mcp.types.TextContent(type="text", text=text))

    if not resp.content:
        resp.content.append(mcp.types.TextContent(type="text", text="No output."))

    if subcall and ("output" in data or error):
        subcall.value = {
            "text": text or "",
            "error": str(error or ""),
            "success": bool(result.get("success", not error)),
        }
    return resp


@builtin_tool(config=_SANDBOX_PYTHON_TOOL_CONFIG)
@dataclass
class PythonTool(FunctionTool):
    name: str = "astrbot_execute_ipython"
    description: str = f"Run codes in an IPython shell. Current OS: {_OS_NAME}."
    parameters: dict = field(default_factory=lambda: param_schema)

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        code: str,
        silent: bool = False,
        timeout: int = _DEFAULT_TIMEOUT_SECONDS,
    ) -> ToolExecResult:
        if permission_error := check_admin_permission(context, "Python execution"):
            if subcall := current_subcall.get():
                subcall.error = "PERMISSION_DENIED"
            return permission_error
        sb = await get_booter(
            context.context.context,
            context.context.event.unified_msg_origin,
        )
        if self.name in context.tool_call_timeout_exclude:
            # The runner already skips its own timeout for excluded tools, so the
            # configured tool call timeout must not cap them here either: only the
            # value passed by the model (schema default when omitted) applies.
            effective_timeout = timeout if timeout > 0 else _DEFAULT_TIMEOUT_SECONDS
        else:
            effective_timeout = (
                min(timeout, context.tool_call_timeout)
                if timeout > 0
                else context.tool_call_timeout
            )
        try:
            result = await sb.python.exec(
                code,
                timeout=effective_timeout,
                silent=silent,
            )
            return await handle_result(result, context.context.event)
        except Exception as e:
            if isinstance(e, PermissionError) and (subcall := current_subcall.get()):
                subcall.error = "PERMISSION_DENIED"
            return f"Error executing code: {str(e)}"


@builtin_tool(config=_LOCAL_PYTHON_TOOL_CONFIG)
@dataclass
class LocalPythonTool(FunctionTool):
    name: str = "astrbot_execute_python"
    description: str = (
        f"Execute a short Python snippet in AstrBot's Python environment. Current OS: {_OS_NAME}. "
        "Use system-compatible commands. Use this tool only for short code; for long code, "
        "write it to a file first using the available file tool, then execute that file."
    )

    parameters: dict = field(
        default_factory=lambda: {
            **param_schema,
            "properties": {**param_schema["properties"], **APPROVAL_PROPERTIES},
        }
    )

    async def call(
        self,
        context: ContextWrapper[AstrAgentContext],
        code: str,
        silent: bool = False,
        timeout: int = _DEFAULT_TIMEOUT_SECONDS,
        writable_roots: list[str] | None = None,
        justification: str | None = None,
        full_access: bool = False,
    ) -> ToolExecResult:
        if permission_error := check_admin_permission(context, "Python execution"):
            if subcall := current_subcall.get():
                subcall.error = "PERMISSION_DENIED"
            return permission_error
        sb = get_local_booter()
        if self.name in context.tool_call_timeout_exclude:
            # The runner already skips its own timeout for excluded tools, so the
            # configured tool call timeout must not cap them here either: only the
            # value passed by the model (schema default when omitted) applies.
            effective_timeout = timeout if timeout > 0 else _DEFAULT_TIMEOUT_SECONDS
        else:
            effective_timeout = (
                min(timeout, context.tool_call_timeout)
                if timeout > 0
                else context.tool_call_timeout
            )
        try:
            current_workspace_root = await workspace_root_for_context(context)
            sandbox_spec = await fs_access.sandbox_spec_for_context(
                context,
                current_workspace_root=current_workspace_root,
            )
            try:
                async with approve_process(
                    context,
                    self,
                    sandbox_spec,
                    cwd=current_workspace_root,
                    command=code,
                    parameters={"silent": silent},
                    timeout=effective_timeout,
                    writable_roots=writable_roots,
                    justification=justification,
                    full_access=full_access,
                ) as sandbox_spec:
                    result = await sb.python.exec(
                        code,
                        timeout=effective_timeout,
                        silent=silent,
                        cwd=str(current_workspace_root),
                        permission_owner_id=fs_access.permission_origin(context),
                        sandbox_spec=sandbox_spec,
                        owner_id=context.context.event.unified_msg_origin,
                    )
                    data = result.get("data", {})
                    if data.get("exit_code"):
                        data["error"] = (
                            f"Exit code {data['exit_code']}\n{data.get('error', '')}"
                        )
                    if data.get("error") or result.get("success") is False:
                        raise ExecutionFailed
            except ExecutionFailed:
                pass
            error = result.get("data", {}).get("error", "")
            if (
                sandbox_spec is not None
                and not full_access
                and error
                and any(
                    token in error.lower()
                    for token in (
                        "permissionerror",
                        "permission denied",
                        "access is denied",
                        "winerror 5",
                    )
                )
            ):
                result["data"]["error"] += (
                    "\nCheck prior side effects before retrying. For additional write access, "
                    "request existing directories via writable_roots and explain why in justification."
                )
            return await handle_result(result, context.context.event)
        except Exception as e:
            if isinstance(e, PermissionError) and (subcall := current_subcall.get()):
                subcall.error = "PERMISSION_DENIED"
            return f"Error executing code: {str(e)}"
