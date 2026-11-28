"""Search request-authorized extra tools without advertising their schemas."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from typing import TYPE_CHECKING
from urllib.parse import quote

from jsonschema import Draft202012Validator, FormatChecker
from mcp.types import CallToolResult, TextContent
from referencing import Registry
from referencing.exceptions import Unresolvable

from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.provider.func_tool_manager import _PermissionGuardedTool

from .mcp_client import MCPTool
from .message import DISCOVERED_TOOL_IDS_KEY, NATIVE_TOOL_DEFINITIONS_KEY
from .run_context import ContextWrapper
from .tool import FunctionTool, ToolSet

if TYPE_CHECKING:
    from astrbot.core.star.star import StarMetadata

CALL_EXTRA_TOOL = "call_extra_tool"
SEARCH_EXTRA_TOOLS = "search_extra_tools"


@dataclass(frozen=True)
class _Candidate:
    """A source description bound to the exact guarded tool registration."""

    tool: _PermissionGuardedTool
    source_id: str
    source_name: str
    source_description: str
    plugin_module: str | None = None
    plugin: StarMetadata | None = None


class PluginToolSearch(FunctionTool):
    """Expose search and track its results for a single agent request."""

    def __init__(self, request: ProviderRequest) -> None:
        super().__init__(
            name=SEARCH_EXTRA_TOOLS,
            description=(
                "Search available plugin and MCP tools by capability using query. "
                "Combine Chinese and English keywords when helpful. To retrieve a "
                "previously discovered definition, provide tool_id instead. Results "
                "include the tool_id and complete schema for call_extra_tool."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                    "tool_id": {"type": "string", "minLength": 1},
                },
                "oneOf": [{"required": ["query"]}, {"required": ["tool_id"]}],
                "additionalProperties": False,
            },
        )
        self.request = request
        self.candidates: dict[str, _Candidate] = {}
        self.discovered: set[str] = set()
        self.native_tools: dict[str, str] = {}

    async def prepare(self, tools: ToolSet, context: ContextWrapper) -> str:
        """Publish the tool definitions and describe the available extra sources.

        Args:
            tools: Final tool set after request and plugin filters.
            context: Current agent and caller.

        Returns:
            The system prompt suffix for sources available to the caller.
        """
        from astrbot.core.star.context import resolve_tool_plugin_module_path
        from astrbot.core.star.star import star_map

        visible = ToolSet()
        candidate_names: dict[str, str] = {}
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
            if isinstance(registered, MCPTool):
                server = registered.mcp_server_name
                scope = (
                    "config"
                    if registered.mcp_client._astrbot_mcp_source == "config"
                    else "runtime"
                )
                source_id = f"mcp:{scope}:{quote(server, safe='')}"
                tool_id = f"{source_id}:{quote(registered.mcp_tool.name, safe='')}"
                source_name = f"MCP {server}"
                description = registered.mcp_client.description
                module = None
                plugin = None
            else:
                # Legacy plugin tools may only carry their module on the handler.
                module = registered.handler_module_path or getattr(
                    registered.handler, "__module__", None
                )
                if module and module not in star_map:
                    module = resolve_tool_plugin_module_path(module)
                plugin = star_map.get(module) if module else None
                if not module or plugin is None or plugin.reserved:
                    visible.add_tool(tool)
                    continue
                source_id = f"plugin:{quote(module, safe='')}"
                tool_id = f"{source_id}:{quote(tool.name, safe='')}"
                source_name = plugin.name or module
                description = (plugin.short_desc or "").strip() or (
                    plugin.desc or ""
                ).strip()
            if not isinstance(tool, _PermissionGuardedTool):
                # Explicit persona selections supply the unwrapped registration.
                if agent_context is None:
                    continue
                tool = _PermissionGuardedTool(
                    tool, agent_context.get_llm_tool_manager()
                )
            candidate_names[tool_id] = (
                re.sub(r"[^A-Za-z0-9_-]", "_", tool.name)[:64] or "extra_tool"
            )
            self.candidates[tool_id] = _Candidate(
                tool, source_id, source_name, description, module, plugin
            )
            if not await self.is_available(tool_id, context):
                del self.candidates[tool_id]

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

        # Native protocols require unique callable names. Keep the original name
        # when it is unambiguous and qualify collisions using the opaque tool ID.
        direct_names = set(visible.names())
        name_counts = Counter(candidate_names.values())
        # Retain published names before assigning names to new candidates, even
        # if changes to the inventory would otherwise introduce a collision.
        historical_names = {
            definition["tool_id"]: definition["name"]
            for message in self.request.contexts
            if isinstance(message, dict) and message.get("role") == "tool"
            for definition in message.get(NATIVE_TOOL_DEFINITIONS_KEY, ())
            if definition["tool_id"] in self.candidates
        }
        assigned_names = set(direct_names)
        native_names: dict[str, str] = {}
        for tool_id, name in sorted(historical_names.items()):
            if name not in assigned_names:
                native_names[tool_id] = name
                assigned_names.add(name)

        taken_names = assigned_names | set(name_counts)
        for tool_id in sorted(self.candidates):
            if tool_id in native_names:
                continue
            name = candidate_names[tool_id]
            if name in assigned_names or name_counts[name] > 1:
                digest = sha256(tool_id.encode()).hexdigest()
                stem = name[:39]
                name = f"{stem}_{digest[:20]}"
                suffix = 1
                while name in taken_names:
                    name = f"{stem}_{digest[:20]}_{suffix}"
                    suffix += 1
                taken_names.add(name)
            native_names[tool_id] = name
        self.native_tools = {
            native_names[tool_id]: tool_id for tool_id in sorted(native_names)
        }

        if self.candidates:
            sources: dict[str, list[_Candidate]] = {}
            for _, candidate in sorted(self.candidates.items()):
                sources.setdefault(candidate.source_id, []).append(candidate)
            summaries = []
            for _, tools_from_source in sorted(sources.items()):
                first = tools_from_source[0]
                description = first.source_description
                if not description:
                    phrases = [
                        " ".join(
                            re.split(
                                r"[.!?。！？]", candidate.tool.description, maxsplit=1
                            )[0].split()
                        )
                        for candidate in tools_from_source
                        if candidate.tool.description.strip()
                    ]
                    description = (
                        "; ".join([phrase for phrase in phrases if phrase][:3])[:240]
                        or "Extra tools."
                    )
                summaries.append(
                    f"- {first.source_name}: {' '.join(description.split())}"
                )
            return (
                "\n\nAvailable extra tool sources (use tool search to find a tool):\n"
                + "\n".join(summaries)
            )
        return ""

    async def is_available(self, tool_id: str, context: ContextWrapper) -> bool:
        """Check live source, registration and caller permissions.

        Args:
            tool_id: Candidate identifier from the request's original tool set.
            context: Current agent and caller.

        Returns:
            Whether the candidate remains available to the caller.
        """
        from astrbot.core.star.star import star_map

        candidate = self.candidates.get(tool_id)
        if candidate is None:
            return False
        tool, plugin = candidate.tool, candidate.plugin
        # Check source state after the asynchronous caller permission lookup.
        if await tool.check_permission(context) is not None:
            return False
        agent = context.context
        event = getattr(agent, "event", None)
        agent_context = getattr(agent, "context", None)
        extra = getattr(agent, "extra", None) or {}
        if (
            tool.get_current_registration() is None
            or tool.name in (self.request.denied_tools or ())
            or tool.name in (extra.get("denied_tools") or ())
        ):
            return False
        if plugin is not None:
            if (
                star_map.get(candidate.plugin_module or "") is not plugin
                or not plugin.activated
            ):
                return False
            plugins = getattr(event, "plugins_name", None)
            if plugins is not None and plugins != ["*"] and plugin.name not in plugins:
                return False
        is_subagent = extra.get("is_subagent")
        if (
            event is not None
            and agent_context is not None
            and (plugin is not None or is_subagent)
        ):
            config_manager = getattr(agent_context, "astrbot_config_mgr", None)
            profile = (
                config_manager.get_conf(event.unified_msg_origin, live=True)
                if config_manager is not None
                else agent_context.get_config(umo=event.unified_msg_origin)
            )
            if plugin is not None:
                plugins = profile.get("plugin_set", ["*"])
                if plugins != ["*"] and plugin.name not in plugins:
                    return False
            if is_subagent and isinstance(profile, dict):
                from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor
                from astrbot.core.subagent_policy import SubAgentPolicy

                policy = SubAgentPolicy.from_profile(profile)
                if (
                    policy is not None
                    and FunctionToolExecutor.denied_by_subagent_policy(
                        tool, policy, profile, agent_context
                    )
                ):
                    return False
        return True

    async def call(self, context: ContextWrapper, **kwargs) -> str | CallToolResult:
        """Search by keywords or retrieve a previously discovered definition.

        Args:
            context: Current agent and caller.
            **kwargs: Search arguments from the model.

        Returns:
            Serialized matching tool definitions, or guidance for a failed search.
        """
        tool_id = kwargs.get("tool_id")
        query = kwargs.get("query")
        if (
            kwargs.keys() == {"tool_id"}
            and isinstance(tool_id, str)
            and tool_id.strip()
        ):
            if tool_id not in self.discovered or not await self.is_available(
                tool_id, context
            ):
                return "No available discovered tool with that ID. Search by keywords."
            matches = [tool_id]
        elif kwargs.keys() == {"query"} and isinstance(query, str) and query.strip():
            matches = await self._search_keywords(query, context)
            if not matches:
                return "No matching extra tools. Try different keywords."
        else:
            return "error: Provide either a non-empty query or a tool_id."

        definitions = []
        for tool_id in matches:
            tool = self.candidates[tool_id].tool
            definitions.append(
                {
                    "tool_id": tool_id,
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                }
            )
        native_names = {tool_id: name for name, tool_id in self.native_tools.items()}
        return CallToolResult(
            content=[
                TextContent(
                    type="text",
                    text=json.dumps({"tools": definitions}, ensure_ascii=False),
                )
            ],
            _meta={
                DISCOVERED_TOOL_IDS_KEY: matches,
                NATIVE_TOOL_DEFINITIONS_KEY: [
                    {**definition, "name": native_names[definition["tool_id"]]}
                    for definition in definitions
                ],
            },
        )

    async def _search_keywords(self, query: str, context: ContextWrapper) -> list[str]:
        """Rank matching, currently available tools using local BM25.

        Args:
            query: Keywords in one or more tool description languages.
            context: Current agent and caller.

        Returns:
            Up to eight matching tool IDs ordered by relevance.
        """
        from rank_bm25 import BM25Okapi

        from astrbot.core.knowledge_base.retrieval.tokenizer import tokenize_text

        query_tokens = tokenize_text(query.lower().replace("_", " "), set())
        if not query_tokens:
            return []

        tools = []
        documents = []
        for tool_id, candidate in sorted(self.candidates.items()):
            if await self.is_available(tool_id, context):
                tools.append(tool_id)
                tool = candidate.tool
                text = f"{tool.name} {tool.description} {candidate.source_name} {candidate.source_description}"
                documents.append(tokenize_text(text.lower().replace("_", " "), set()))
        if not documents or not any(documents):
            return []

        scores = BM25Okapi(documents).get_scores(query_tokens)
        # A zero BM25 score can still represent a match in a small corpus.
        keywords = set(query_tokens)
        matches = [
            index
            for index, tokens in enumerate(documents)
            if keywords.intersection(tokens)
        ]
        matches.sort(key=lambda index: (-scores[index], tools[index]))
        return [tools[index] for index in matches[:8]]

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

        if not await self.is_available(tool_id, context):
            return (
                None,
                None,
                "error: Permission denied. The extra tool is no longer available.",
            )
        tool = self.candidates[tool_id].tool

        validator = Draft202012Validator(
            tool.parameters, registry=Registry(), format_checker=FormatChecker()
        )
        try:
            error = next(validator.iter_errors(arguments), None)
        except Unresolvable:
            return (
                None,
                None,
                "error: The extra tool schema contains an unresolved reference.",
            )
        if error is not None:
            return None, None, f"error: Invalid extra tool arguments: {error.message}"
        guarded_tool = tool.with_source_permission(partial(self.is_available, tool_id))
        return guarded_tool, arguments, None
