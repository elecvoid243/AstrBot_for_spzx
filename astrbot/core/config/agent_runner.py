from __future__ import annotations

import copy
from typing import Any

from astrbot import logger

AGENT_RUNNER_TYPES = ("local", "dify", "coze", "dashscope", "deerflow")
THIRD_PARTY_AGENT_RUNNER_TYPES = AGENT_RUNNER_TYPES[1:]
TOOL_SCHEMA_MODES = ("skills_like", "full", "tool_discovery")

IMPLEMENTED_OVERFLOW_STRATEGIES = ("llm_compress", "token_budget")
"""Compression strategies the runtime can actually execute."""
_warned_overflow_strategies: set[str] = set()


def get_agent_runner_capability_issues(
    runner: dict, requirements: dict[str, str]
) -> list[dict]:
    """Locate unsupported capabilities at their declaring fields.

    Args:
        runner: Actual integrated runner capability metadata.
        requirements: Field paths mapped to declared or intrinsic capabilities.

    Returns:
        Field diagnostics shared by role previews and task admission.
    """
    return [
        {
            "path": path,
            "code": "INCOMPATIBLE",
            "message": f"{runner['label']} does not support {capability}",
        }
        for path, capability in requirements.items()
        if capability not in runner["capabilities"]
    ]


def get_agent_runner_capabilities(agent_runner: dict) -> dict:
    """Describe only the recovery and execution protocols AstrBot integrates.

    Args:
        agent_runner: Selected runner type and its effective configuration.

    Returns:
        Public capability metadata, without credentials or conversation history.
        Remote queries never imply access to the remote internal tool checkpoints.
    """
    runner_type = agent_runner.get("runner_type", "local")
    api_type = agent_runner.get("config", {}).get("dify_api_type", "chat")
    capabilities = []
    modalities = []
    recovery = "external_boundary"
    if runner_type == "local":
        capabilities = ["internal_checkpoint", "task_tools", "task_result"]
        recovery = "internal_checkpoint"
    elif runner_type == "dify" and api_type == "workflow":
        capabilities = ["remote_query", "task_result"]
        recovery = "remote_query"
        modalities = ["image"]
    elif runner_type == "coze":
        if agent_runner.get("config", {}).get("auto_save_history", True):
            capabilities = ["remote_query"]
            recovery = "remote_query"
        modalities = ["image"]
    elif runner_type == "deerflow":
        capabilities = ["remote_query"]
        recovery = "remote_query"
        modalities = ["image"]
    elif runner_type in {"dify", "deerflow"}:
        modalities = ["image"]
    return {
        "type": runner_type,
        "label": f"dify ({api_type})" if runner_type == "dify" else runner_type,
        "capabilities": capabilities,
        "recovery": recovery,
        "modalities": modalities,
        "binding": {
            key: value
            for key, value in agent_runner.get("config", {}).items()
            if key
            in {
                "dify_api_base",
                "dify_api_type",
                "coze_api_base",
                "bot_id",
                "auto_save_history",
                "dashscope_app_id",
                "dashscope_app_type",
                "deerflow_api_base",
                "deerflow_assistant_id",
            }
        },
    }


AGENT_RUNNER_CONFIG_DEFAULTS: dict[str, dict[str, Any]] = {
    "local": {
        "model": {
            "provider_id": "",
            "fallback_provider_ids": [],
            "request_max_retries": 5,
        },
        "persona": {
            "persona_id": "default",
            "safety_mode": True,
            "safety_mode_strategy": "system_prompt",
        },
        "ask_user_choice": {
            "enabled": True,
            "timeout_seconds": 1800,
            "timeout_fallback_message": (
                "[SYSTEME NOTICE] User did not respond within {timeout} seconds. "
                "Immediately stop all behavior and wait for user's next insturction. "
                "No speculating on user intentions."
            ),
        },
        "compression": {
            "overflow_strategy": "llm_compress",
            "keep_recent_ratio": 0.15,
            "provider_id": "",
            "fallback_max_tokens": 128000,
        },
        "misc": {
            "max_steps": 128,
            "tool_schema_mode": "full",
            "ptc_enabled": False,
            "tool_call_timeout": 120,
            "tool_call_timeout_exclude": [
                "wait_for_subagent",
                "orchestrate_tasks",
                "ask_user_choice",
                "wait_for_chat_message",
                "wait_for_chat_sessions",
            ],
            "repeated_tool_call_notice": {
                "enable": True,
                "threshold": 3,
            },
            "sanitize_context_by_modalities": False,
        },
    },
    "dify": {
        "dify_api_type": "chat",
        "dify_api_key": "",
        "dify_api_base": "https://api.dify.ai/v1",
        "dify_workflow_output_key": "astrbot_wf_output",
        "dify_query_input_key": "astrbot_text_query",
        "variables": {},
        "timeout": 60,
        "proxy": "",
    },
    "coze": {
        "coze_api_key": "",
        "bot_id": "",
        "coze_api_base": "https://api.coze.cn",
        "auto_save_history": True,
        "timeout": 60,
        "proxy": "",
    },
    "dashscope": {
        "dashscope_app_type": "agent",
        "dashscope_api_key": "",
        "dashscope_app_id": "",
        "rag_options": {
            "pipeline_ids": [],
            "file_ids": [],
            "output_reference": False,
        },
        "variables": {},
        "timeout": 60,
        "proxy": "",
    },
    "deerflow": {
        "deerflow_api_base": "http://127.0.0.1:2026",
        "deerflow_api_key": "",
        "deerflow_auth_header": "",
        "deerflow_assistant_id": "lead_agent",
        "deerflow_model_name": "",
        "deerflow_thinking_enabled": False,
        "deerflow_plan_mode": False,
        "deerflow_subagent_enabled": False,
        "deerflow_max_concurrent_subagents": 3,
        "deerflow_recursion_limit": 1000,
        "timeout": 300,
        "proxy": "",
    },
}


def get_agent_runner_config_default(runner_type: str) -> dict[str, Any]:
    """Return an isolated default configuration for an Agent Runner type.

    Args:
        runner_type: Short runner type name.

    Returns:
        A deep copy of the runner configuration defaults.

    Raises:
        ValueError: If the runner type is unsupported.
    """
    if runner_type not in AGENT_RUNNER_CONFIG_DEFAULTS:
        raise ValueError(f"Unsupported Agent Runner type: {runner_type}")
    return copy.deepcopy(AGENT_RUNNER_CONFIG_DEFAULTS[runner_type])


def resolve_context_compression_config(
    compression_config: dict[str, Any],
) -> dict[str, Any]:
    """Map session compression settings to main agent build arguments.

    Args:
        compression_config: The ``agent_runner.config.compression`` section.
            An empty mapping preserves the ordinary chat parser's defaults.

    Returns:
        Build arguments shared by chat, Cron and background-result wakeups.
        The input mapping is not modified.
    """
    strategy = compression_config.get("overflow_strategy", "llm_compress")
    if strategy not in IMPLEMENTED_OVERFLOW_STRATEGIES:
        # Deprecated turn truncation and any unknown value run LLM compression:
        # leaving the raw value here would drop the compression provider and
        # silently degrade to truncation.
        if isinstance(strategy, str) and strategy not in _warned_overflow_strategies:
            _warned_overflow_strategies.add(strategy)
            logger.warning(
                "Context compression strategy %s is not implemented, using %s instead.",
                strategy,
                IMPLEMENTED_OVERFLOW_STRATEGIES[0],
            )
        strategy = IMPLEMENTED_OVERFLOW_STRATEGIES[0]
    return {
        "context_limit_reached_strategy": strategy,
        "llm_compress_keep_recent_ratio": compression_config.get(
            "keep_recent_ratio", 0.15
        ),
        "llm_compress_provider_id": compression_config.get("provider_id", ""),
        "fallback_max_context_tokens": compression_config.get(
            "fallback_max_tokens", 128000
        ),
    }


def _normalize_value(value: Any, default: Any) -> Any:
    if isinstance(default, dict):
        if not isinstance(value, dict):
            return copy.deepcopy(default)
        if not default:
            return copy.deepcopy(value)
        return {
            key: _normalize_value(value.get(key), child_default)
            for key, child_default in default.items()
        }
    if isinstance(default, list):
        return (
            copy.deepcopy(value) if isinstance(value, list) else copy.deepcopy(default)
        )
    if isinstance(default, bool):
        return value if isinstance(value, bool) else default
    if isinstance(default, int):
        if isinstance(value, bool):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        if isinstance(value, bool):
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    if isinstance(default, str):
        return value if isinstance(value, str) else default
    return copy.deepcopy(value) if value is not None else copy.deepcopy(default)


def normalize_agent_runner(agent_runner: object) -> dict[str, Any]:
    """Validate and normalize a complete Agent Runner configuration.

    Args:
        agent_runner: Untrusted root Agent Runner configuration.

    Returns:
        A normalized configuration containing only fields for the selected runner.

    Raises:
        ValueError: If the root value or runner type is invalid.
    """
    if not isinstance(agent_runner, dict):
        raise ValueError("agent_runner must be an object")
    runner_type = agent_runner.get("runner_type")
    if runner_type not in AGENT_RUNNER_TYPES:
        raise ValueError(f"Unsupported Agent Runner type: {runner_type}")
    config = agent_runner.get("config", {})
    default = AGENT_RUNNER_CONFIG_DEFAULTS[runner_type]
    normalized = _normalize_value(config, default)
    if runner_type == "local":
        misc = normalized["misc"]
        if misc["ptc_enabled"] and misc["tool_schema_mode"] == "skills_like":
            raise ValueError("PTC and Skills-like cannot be enabled together.")
        # Rewrite legacy values (e.g. the deprecated ``truncate_by_turns``) so
        # the select never shows a raw strategy name the runtime cannot run.
        if (
            normalized["compression"]["overflow_strategy"]
            not in IMPLEMENTED_OVERFLOW_STRATEGIES
        ):
            normalized["compression"]["overflow_strategy"] = (
                IMPLEMENTED_OVERFLOW_STRATEGIES[0]
            )
        ratio = normalized["compression"]["keep_recent_ratio"]
        normalized["compression"]["keep_recent_ratio"] = min(0.3, max(0.0, ratio))
        if normalized["model"]["request_max_retries"] < 1:
            normalized["model"]["request_max_retries"] = 1
        if normalized["misc"]["max_steps"] < 1:
            normalized["misc"]["max_steps"] = 1
        timeout_seconds = normalized["ask_user_choice"]["timeout_seconds"]
        normalized["ask_user_choice"]["timeout_seconds"] = min(
            3600, max(30, timeout_seconds)
        )
    return {"runner_type": runner_type, "config": normalized}
