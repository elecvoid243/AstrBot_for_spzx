"""Search request-authorized plugin tools without advertising their schemas."""

from __future__ import annotations

import json
from collections import defaultdict
from typing import TYPE_CHECKING

from jsonschema import Draft202012Validator, FormatChecker
from mcp.types import CallToolResult, TextContent
from referencing import Registry
from referencing.exceptions import Unresolvable

from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool

from .message import DISCOVERED_TOOL_IDS_KEY
from .run_context import ContextWrapper
from .tool import FunctionTool, ToolSet

if TYPE_CHECKING:
    from astrbot.core.star.star import StarMetadata

CALL_EXTRA_TOOL = "call_extra_tool"
SEARCH_EXTRA_TOOLS = "search_extra_tools"


class PluginToolSearch(FunctionTool):
    """Search current candidates and validate calls to previously discovered tools."""

    def __init__(self, request: ProviderRequest) -> None:
        super().__init__(
            name=SEARCH_EXTRA_TOOLS,
            description=(
                "Search available plugin tools by capability. Use relevant keywords "
                "in the tool's language, or combine Chinese and English keywords. "
                "The results provide a tool_id and its complete parameter schema "
                "for call_extra_tool."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        )
        self.request = request
        self.candidates: dict[
            str, tuple[_PermissionGuardedTool, str, StarMetadata]
        ] = {}
        self.discovered: set[str] = set()

    async def prepare(self, tools: ToolSet, context: ContextWrapper) -> None:
        """Publish direct tools, discovery entry points and available source summaries.

        Args:
            tools: Final tool set after request and plugin filters.
            context: Current agent and caller.
        """
        from astrbot.core.star.context import resolve_tool_plugin_module_path
        from astrbot.core.star.star import star_map

        visible = ToolSet()
        sources: dict[str, list[tuple[FunctionTool, StarMetadata]]] = defaultdict(list)
        agent_context = getattr(context.context, "context", None)
        for tool in sorted(tools, key=lambda item: item.name):
            if not tool.active:
                continue
            registered = (
                tool.get_current_registration()
                if isinstance(tool, _PermissionGuardedTool)
                else tool
            )
            if registered is None:
                continue
            # Legacy tools registered during plugin initialization may only
            # carry their module on the handler.
            module = registered.handler_module_path or getattr(
                registered.handler, "__module__", None
            )
            if module and module not in star_map:
                module = resolve_tool_plugin_module_path(module)
            plugin = star_map.get(module) if module else None
            if not module or plugin is None or plugin.reserved:
                visible.add_tool(tool)
                continue
            if not isinstance(tool, _PermissionGuardedTool):
                # Explicit persona selections supply the unwrapped registration.
                if agent_context is None:
                    continue
                tool = _PermissionGuardedTool(
                    tool, agent_context.get_llm_tool_manager()
                )
            self.candidates[tool.name] = (tool, module, plugin)
            if await self.is_available(tool.name, context):
                sources[plugin.name or module].append((tool, plugin))

        visible.add_tool(self)
        visible.add_tool(
            FunctionTool(
                name=CALL_EXTRA_TOOL,
                description=(
                    "Execute a tool returned by search_extra_tools. Copy the "
                    "tool_id from the result and pass business parameters in arguments."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tool_id": {"type": "string", "minLength": 1},
                        "arguments": {"type": "object", "additionalProperties": True},
                    },
                    "required": ["tool_id", "arguments"],
                    "additionalProperties": False,
                },
            )
        )
        self.request.func_tool = visible
        if sources:
            summaries = []
            for name, tools_from_source in sorted(sources.items()):
                plugin = tools_from_source[0][1]
                description = (plugin.short_desc or "").strip() or (
                    plugin.desc or ""
                ).strip()
                if not description:
                    phrases = [
                        tool.description.split(".", 1)[0].strip()
                        for tool, _ in tools_from_source
                        if tool.description.strip()
                    ]
                    description = "; ".join(phrases[:3])[:240] or "Plugin tools."
                summaries.append(f"- {name}: {' '.join(description.split())}")
            self.request.system_prompt += (
                "\n\nAvailable plugin tool sources (use search_extra_tools to find a tool):\n"
                + "\n".join(summaries)
            )

    async def is_available(self, tool_id: str, context: ContextWrapper) -> bool:
        """Check live plugin, registration and caller permissions.

        Args:
            tool_id: Candidate identifier from the request's original tool set.
            context: Current agent and caller.

        Returns:
            Whether the candidate remains available to the caller.
        """
        from astrbot.core.star.star import star_map

        tool, module, plugin = self.candidates[tool_id]
        agent = context.context
        event = getattr(agent, "event", None)
        agent_context = getattr(agent, "context", None)
        if (
            star_map.get(module) is not plugin
            or not plugin.activated
            or tool.get_current_registration() is None
            or tool.name in (self.request.denied_tools or ())
            or tool.name
            in ((getattr(agent, "extra", None) or {}).get("denied_tools") or ())
        ):
            return False
        plugins = getattr(event, "plugins_name", None)
        if plugins is not None and plugins != ["*"] and plugin.name not in plugins:
            return False
        if event is not None and agent_context is not None:
            config_manager = getattr(agent_context, "astrbot_config_mgr", None)
            profile = (
                config_manager.get_conf(event.unified_msg_origin, live=True)
                if config_manager is not None
                else agent_context.get_config(umo=event.unified_msg_origin)
            )
            plugins = profile.get("plugin_set", ["*"])
            if plugins != ["*"] and plugin.name not in plugins:
                return False
        return await tool.check_permission(context) is None

    async def call(self, context: ContextWrapper, **kwargs) -> str | CallToolResult:
        """Return complete definitions for tools matching the supplied keywords.

        Args:
            context: Current agent and caller.
            **kwargs: Search arguments from the model.

        Returns:
            Matching definitions with host-only discovery IDs, or search guidance.
        """
        from rank_bm25 import BM25Okapi

        from astrbot.core.knowledge_base.retrieval.tokenizer import tokenize_text

        no_match = "No matching plugin tools. Try different keywords."
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip():
            return "error: Provide a non-empty string query to search for plugin tools."
        query_tokens = tokenize_text(query.lower().replace("_", " "), set())
        if not query_tokens:
            return no_match

        tools = []
        documents = []
        for tool_id, (tool, _, plugin) in self.candidates.items():
            if await self.is_available(tool_id, context):
                tools.append(tool)
                text = f"{tool.name} {tool.description} {plugin.short_desc or plugin.desc or ''}"
                documents.append(tokenize_text(text.lower().replace("_", " "), set()))
        if not documents or not any(documents):
            return no_match

        scores = BM25Okapi(documents).get_scores(query_tokens)
        # A zero BM25 score can still represent a match in a small corpus.
        keywords = set(query_tokens)
        matches = [
            index
            for index, tokens in enumerate(documents)
            if keywords.intersection(tokens)
        ]
        matches.sort(key=lambda index: (-scores[index], tools[index].name))
        if not matches:
            return no_match

        definitions = []
        for index in matches[:8]:
            tool = tools[index]
            definitions.append(
                {
                    "tool_id": tool.name,
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                }
            )
        return CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text=json.dumps({"tools": definitions}, ensure_ascii=False),
                )
            ],
            _meta={DISCOVERED_TOOL_IDS_KEY: [tool["tool_id"] for tool in definitions]},
        )

    async def resolve(
        self, args: dict, context: ContextWrapper
    ) -> tuple[FunctionTool | None, dict | None, str | None]:
        """Resolve and validate a call before the runner invokes the target.

        Args:
            args: Arguments supplied to call_extra_tool.
            context: Current agent and caller.

        Returns:
            Target and validated business arguments, or a model-readable error.
        """
        tool_id = args.get("tool_id")
        arguments = args.get("arguments")
        if (
            not isinstance(tool_id, str)
            or not tool_id
            or not isinstance(arguments, dict)
            or args.keys() != {"tool_id", "arguments"}
        ):
            return None, None, "error: Provide a tool_id and an arguments object."
        if tool_id not in self.discovered:
            return (
                None,
                None,
                "error: Tool has not been discovered. Search for it first.",
            )

        if tool_id not in self.candidates or not await self.is_available(
            tool_id, context
        ):
            return (
                None,
                None,
                "error: Permission denied. The plugin tool is no longer available.",
            )

        tool, _, _ = self.candidates[tool_id]
        validator = Draft202012Validator(
            tool.parameters, registry=Registry(), format_checker=FormatChecker()
        )
        try:
            error = next(validator.iter_errors(arguments), None)
        except Unresolvable:
            return (
                None,
                None,
                "error: The plugin tool schema contains an unresolved reference.",
            )
        if error is not None:
            return None, None, f"error: Invalid plugin tool arguments: {error.message}"
        return tool, arguments, None
