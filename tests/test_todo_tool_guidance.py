"""Tests for the builtin todo tool assembly and prompt guidance."""

from __future__ import annotations

from types import SimpleNamespace

from astrbot.core.astr_main_agent import _apply_todo_tools
from astrbot.core.astr_main_agent_resources import (
    FILE_REMOVE_GUIDANCE_MARKER,
    TODO_GUIDANCE_MARKER,
)
from astrbot.core.tools.todo_tools import TodoManageTool


class _ToolManager:
    def get_builtin_tool(self, tool_cls):
        return tool_cls()


class _PluginContext:
    def get_llm_tool_manager(self):
        return _ToolManager()


def _request():
    return SimpleNamespace(func_tool=None, system_prompt="", session_id=None)


def test_apply_todo_tools_adds_tool_and_guidance():
    req = _request()
    _apply_todo_tools(req, _PluginContext())

    assert req.func_tool.get_tool("todo_manage") is not None
    assert isinstance(req.func_tool.get_tool("todo_manage"), TodoManageTool)
    assert TODO_GUIDANCE_MARKER in req.system_prompt
    assert FILE_REMOVE_GUIDANCE_MARKER not in req.system_prompt

    _apply_todo_tools(req, _PluginContext())
    assert req.system_prompt.count(TODO_GUIDANCE_MARKER) == 1


def test_apply_todo_tools_adds_file_remove_guidance_when_tool_exists():
    req = _request()
    _apply_todo_tools(req, _PluginContext())
    req.func_tool.add_tool(SimpleNamespace(name="astrbot_file_remove"))

    _apply_todo_tools(req, _PluginContext())

    assert FILE_REMOVE_GUIDANCE_MARKER in req.system_prompt
