import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
from astrbot.core.config.agent_runner import (
    AGENT_RUNNER_CONFIG_DEFAULTS,
    get_agent_runner_config_default,
    normalize_agent_runner,
    resolve_context_compression_config,
)
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.config.default import CONFIG_METADATA_3, DEFAULT_CONFIG
from astrbot.core.pipeline.process_stage.stage import AgentRequestSubStage
from astrbot.core.umop_config_router import UmopConfigRouter
from astrbot.core.utils.migra_helper import (
    _migrate_agent_runner_config,
    finalize_config_migrations,
)


@pytest.mark.parametrize(
    "runner_type", ["local", "dify", "coze", "dashscope", "deerflow"]
)
def test_agent_runner_defaults_are_isolated_and_normalized(runner_type: str):
    first = get_agent_runner_config_default(runner_type)
    second = get_agent_runner_config_default(runner_type)

    first["test_mutation"] = True

    assert second == AGENT_RUNNER_CONFIG_DEFAULTS[runner_type]
    assert normalize_agent_runner({"runner_type": runner_type, "config": second}) == {
        "runner_type": runner_type,
        "config": second,
    }
    if runner_type != "local":
        assert "persona_id" not in second


def test_chat_message_wait_is_in_default_timeout_exclusions():
    exclusions = get_agent_runner_config_default("local")["misc"][
        "tool_call_timeout_exclude"
    ]
    assert exclusions.count("wait_for_chat_message") == 1
    assert exclusions.count("wait_for_chat_sessions") == 1
    assert (
        DEFAULT_CONFIG["agent_runner"]["config"]["misc"]["tool_call_timeout_exclude"]
        == exclusions
    )


@pytest.mark.parametrize("mode", ["full", "tool_discovery"])
def test_ptc_profile_round_trip(tmp_path, mode):
    path = tmp_path / "profile.json"
    config = copy.deepcopy(DEFAULT_CONFIG)
    misc = config["agent_runner"]["config"]["misc"]
    assert misc.pop("ptc_enabled") is False
    misc["tool_schema_mode"] = mode
    path.write_text(json.dumps(config), encoding="utf-8")
    profile = AstrBotConfig(config_path=str(path))
    settings = profile["agent_runner"]["config"]["misc"]
    assert not settings["ptc_enabled"]
    for enabled in (True, False):
        settings["ptc_enabled"] = enabled
        profile.save_config()
        loaded = AstrBotConfig(config_path=str(path))
        preferences = MagicMock()
        router = UmopConfigRouter(preferences)
        sessions = ("webchat:FriendMessage:a", "webchat:FriendMessage:b")
        router.umop_to_conf_id = dict.fromkeys(sessions, "shared")
        manager = AstrBotConfigManager(profile, router, preferences)
        manager.abconf_data = {"shared": {"path": path.name, "name": "Shared"}}
        manager.confs["shared"] = loaded
        for session in sessions:
            resolved = manager.get_conf(session)
            assert resolved is loaded
            saved = resolved["agent_runner"]["config"]["misc"]
            assert saved["ptc_enabled"] is enabled
            assert saved["tool_schema_mode"] == mode


@pytest.mark.parametrize("saved_mode", [None, "full", "skills_like", "tool_discovery"])
def test_tool_schema_mode_config_defaults_and_round_trips(tmp_path, saved_mode):
    config = copy.deepcopy(DEFAULT_CONFIG)
    misc = config["agent_runner"]["config"]["misc"]
    if saved_mode is None:
        del misc["tool_schema_mode"]
    else:
        misc["tool_schema_mode"] = saved_mode
    path = tmp_path / "tool-mode.json"
    path.write_text(json.dumps(config), encoding="utf-8")

    loaded = AstrBotConfig(config_path=str(path))
    loaded.save_config()
    reloaded = AstrBotConfig(config_path=str(path))

    assert reloaded["agent_runner"]["config"]["misc"]["tool_schema_mode"] == (
        saved_mode or "full"
    )
    field = CONFIG_METADATA_3["ai_group"]["metadata"]["others"]["items"][
        "agent_runner.config.misc.tool_schema_mode"
    ]
    assert field["type"] == "string"
    assert field["options"] == ["skills_like", "full", "tool_discovery"]
    assert len(field["labels"]) == len(field["options"])


def test_switching_runner_type_discards_previous_runner_fields():
    normalized = normalize_agent_runner(
        {
            "runner_type": "dify",
            "config": {
                "provider_id": "legacy-provider",
                "persona_id": "legacy-persona",
                "model": {"provider_id": "chat-model"},
                "dify_api_key": "secret",
                "unexpected": True,
            },
        }
    )

    assert normalized["config"] == {
        **get_agent_runner_config_default("dify"),
        "dify_api_key": "secret",
    }
    assert "provider_id" not in normalized["config"]
    assert "persona_id" not in normalized["config"]
    assert "model" not in normalized["config"]


@pytest.mark.asyncio
async def test_agent_request_normalizes_incomplete_runner_config():
    config = {
        "wake_prefix": [],
        "provider_settings": {
            "wake_prefix": "",
            "streaming_response": True,
            "unsupported_streaming_strategy": "aggregate",
        },
        "agent_runner": {
            "runner_type": "dify",
            "config": {"dify_api_key": "saved-key"},
        },
    }
    stage = AgentRequestSubStage()

    await stage.initialize(SimpleNamespace(astrbot_config=config))

    assert stage.agent_sub_stage.runner_config == {
        **get_agent_runner_config_default("dify"),
        "dify_api_key": "saved-key",
    }


@pytest.mark.parametrize(
    "runner_type", ["local", "dify", "coze", "dashscope", "deerflow"]
)
def test_each_runner_configuration_round_trips(tmp_path, runner_type: str):
    config = copy.deepcopy(DEFAULT_CONFIG)
    expected = {
        "runner_type": runner_type,
        "config": get_agent_runner_config_default(runner_type),
    }
    config["agent_runner"] = expected
    config_path = tmp_path / f"{runner_type}.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    loaded = AstrBotConfig(config_path=str(config_path))
    loaded.save_config()
    reloaded = AstrBotConfig(config_path=str(config_path))

    assert reloaded["agent_runner"] == expected


def test_local_legacy_fields_are_fully_migrated():
    config = {
        "config_version": 2,
        "provider": [],
        "provider_settings": {
            "agent_runner_type": "local",
            "default_provider_id": "chat-main",
            "fallback_chat_models": ["chat-backup"],
            "request_max_retries": 7,
            "default_personality": "developer",
            "llm_safety_mode": False,
            "safety_mode_strategy": "system_prompt",
            "max_agent_step": 42,
            "tool_schema_mode": "skills_like",
            "tool_call_timeout": 88,
            "tool_call_timeout_exclude": ["wait_for_subagent", "special_tool"],
            "repeated_tool_call_notice": {"enable": False, "threshold": 5},
            "sanitize_context_by_modalities": True,
            "context_limit_reached_strategy": "truncate_by_turns",
            "llm_compress_keep_recent_ratio": 0.2,
            "llm_compress_provider_id": "compressor",
            "max_context_length": 20,
            "dequeue_context_length": 3,
            "fallback_max_context_tokens": 64000,
        },
    }

    default_config = {
        "provider": [
            {"id": "chat-main", "provider_type": "chat_completion"},
            {"id": "chat-backup", "provider_type": "chat_completion"},
            {"id": "compressor", "provider_type": "chat_completion"},
        ]
    }
    assert _migrate_agent_runner_config(config, default_config)
    assert config["config_version"] == 4
    assert config["agent_runner"] == {
        "runner_type": "local",
        "config": {
            "model": {
                "provider_id": "chat-main",
                "fallback_provider_ids": ["chat-backup"],
                "request_max_retries": 7,
            },
            "persona": {
                "persona_id": "developer",
                "safety_mode": False,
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
                # Deprecated turn truncation is rewritten to the only strategy
                # the runtime executes, so the select never shows a raw value.
                "overflow_strategy": "llm_compress",
                "keep_recent_ratio": 0.2,
                "provider_id": "compressor",
                "fallback_max_tokens": 64000,
            },
            "misc": {
                "max_steps": 42,
                "tool_schema_mode": "skills_like",
                "ptc_enabled": False,
                "tool_call_timeout": 88,
                "tool_call_timeout_exclude": ["wait_for_subagent", "special_tool"],
                "repeated_tool_call_notice": {"enable": False, "threshold": 5},
                "sanitize_context_by_modalities": True,
            },
        },
    }
    assert not {
        "agent_runner_type",
        "default_provider_id",
        "fallback_chat_models",
        "request_max_retries",
        "default_personality",
        "max_agent_step",
        "tool_call_timeout",
        "tool_call_timeout_exclude",
        "repeated_tool_call_notice",
        "sanitize_context_by_modalities",
    }.intersection(config["provider_settings"])


def test_overflow_strategy_falls_back_for_unknown_values():
    """Deprecated and malformed values never disable compression."""
    for stored in ("truncate_by_turns", "", 0):
        resolved = resolve_context_compression_config({"overflow_strategy": stored})
        assert resolved["context_limit_reached_strategy"] == "llm_compress"

    default = resolve_context_compression_config({})
    assert default["context_limit_reached_strategy"] == "llm_compress"


def test_resolve_keeps_implemented_token_budget_strategy():
    """An implemented strategy is passed through instead of rewritten."""
    resolved = resolve_context_compression_config(
        {"overflow_strategy": "token_budget"}
    )
    assert resolved["context_limit_reached_strategy"] == "token_budget"


def test_resolve_falls_back_unknown_strategy():
    """A strategy the runtime cannot execute resolves to LLM compression."""
    resolved = resolve_context_compression_config({"overflow_strategy": "memento"})
    assert resolved["context_limit_reached_strategy"] == "llm_compress"


def test_normalize_keeps_implemented_and_rewrites_deprecated_strategy():
    """A stored implemented strategy survives a save; a dead one does not."""
    placeholder = normalize_agent_runner(
        {"runner_type": "local", "config": {"compression": {}}}
    )
    assert placeholder["config"]["compression"]["overflow_strategy"] == "llm_compress"

    kept = normalize_agent_runner(
        {
            "runner_type": "local",
            "config": {"compression": {"overflow_strategy": "token_budget"}},
        }
    )
    assert kept["config"]["compression"]["overflow_strategy"] == "token_budget"

    rewritten = normalize_agent_runner(
        {
            "runner_type": "local",
            "config": {"compression": {"overflow_strategy": "truncate_by_turns"}},
        }
    )
    assert rewritten["config"]["compression"]["overflow_strategy"] == "llm_compress"


def test_local_migration_replaces_default_root_inserted_before_version_bump():
    config = {
        "config_version": 2,
        "provider": [
            {"id": "chat-main", "provider_type": "chat_completion"},
            {"id": "compressor", "provider_type": "chat_completion"},
        ],
        "provider_settings": {
            "agent_runner_type": "local",
            "default_provider_id": "chat-main",
            "fallback_chat_models": ["chat-backup"],
            "request_max_retries": 8,
            "default_personality": "developer",
            "llm_safety_mode": False,
            "max_agent_step": 48,
            "tool_call_timeout": 96,
            "sanitize_context_by_modalities": True,
            "context_limit_reached_strategy": "llm_compress",
            "llm_compress_provider_id": "compressor",
            "max_context_length": 24,
            "dequeue_context_length": 4,
        },
        "agent_runner": {
            "runner_type": "local",
            "config": get_agent_runner_config_default("local"),
        },
    }

    default_config = {
        "provider": [
            {"id": "chat-main", "provider_type": "chat_completion"},
            {"id": "chat-backup", "provider_type": "chat_completion"},
            {"id": "compressor", "provider_type": "chat_completion"},
        ]
    }
    assert _migrate_agent_runner_config(config, default_config)

    assert config["agent_runner"] == {
        "runner_type": "local",
        "config": {
            "model": {
                "provider_id": "chat-main",
                "fallback_provider_ids": ["chat-backup"],
                "request_max_retries": 8,
            },
            "persona": {
                "persona_id": "developer",
                "safety_mode": False,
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
                "provider_id": "compressor",
                "fallback_max_tokens": 128000,
            },
            "misc": {
                "max_steps": 48,
                "tool_schema_mode": "full",
                "ptc_enabled": False,
                "tool_call_timeout": 96,
                "tool_call_timeout_exclude": [
                    "wait_for_subagent",
                    "orchestrate_tasks",
                    "ask_user_choice",
                    "wait_for_chat_message",
                    "wait_for_chat_sessions",
                ],
                "repeated_tool_call_notice": {"enable": True, "threshold": 3},
                "sanitize_context_by_modalities": True,
            },
        },
    }
    assert not set(config["provider_settings"]).intersection(
        {
            "agent_runner_type",
            "default_provider_id",
            "fallback_chat_models",
            "default_personality",
            "llm_compress_provider_id",
            "tool_call_timeout",
            "sanitize_context_by_modalities",
        }
    )


def test_missing_local_provider_references_are_removed():
    config = {
        "provider": [],
        "provider_settings": {
            "agent_runner_type": "local",
            "default_provider_id": "missing-main",
            "fallback_chat_models": ["available", "missing-fallback"],
            "llm_compress_provider_id": "missing-compressor",
        },
    }
    global_config = {
        "provider": [{"id": "available", "provider_type": "chat_completion"}]
    }

    _migrate_agent_runner_config(config, global_config)

    runner_config = config["agent_runner"]["config"]
    assert runner_config["model"]["provider_id"] == ""
    assert runner_config["model"]["fallback_provider_ids"] == ["available"]
    assert runner_config["compression"]["provider_id"] == ""


@pytest.mark.parametrize(
    ("runner_type", "provider_config", "expected_key"),
    [
        (
            "dify",
            {"dify_api_key": "dify-key", "dify_api_type": "workflow"},
            "dify_api_key",
        ),
        (
            "coze",
            {"coze_api_key": "coze-key", "bot_id": "bot"},
            "coze_api_key",
        ),
        (
            "dashscope",
            {"dashscope_api_key": "dash-key", "dashscope_app_id": "app"},
            "dashscope_api_key",
        ),
        (
            "deerflow",
            {"deerflow_api_key": "deer-key", "deerflow_plan_mode": True},
            "deerflow_api_key",
        ),
    ],
)
def test_third_party_provider_config_is_copied_inline(
    runner_type: str,
    provider_config: dict,
    expected_key: str,
):
    provider_id = f"{runner_type}-provider"
    config = {
        "config_version": 2,
        "provider": [],
        "provider_settings": {
            "agent_runner_type": runner_type,
            f"{runner_type}_agent_runner_provider_id": provider_id,
            "default_personality": "operator",
        },
    }
    global_config = {
        "provider": [
            {
                "id": provider_id,
                "type": runner_type,
                "provider": runner_type,
                "provider_type": "agent_runner",
                "enable": True,
                **provider_config,
            }
        ]
    }

    assert _migrate_agent_runner_config(config, global_config)
    assert finalize_config_migrations([global_config, config])

    runner_config = config["agent_runner"]["config"]
    assert config["agent_runner"]["runner_type"] == runner_type
    assert runner_config[expected_key] == provider_config[expected_key]
    assert not {
        "id",
        "type",
        "provider",
        "provider_type",
        "enable",
        "persona_id",
    }.intersection(runner_config)
    assert global_config["provider"] == []


def test_profile_migration_merges_runner_provider_source(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    data_path = tmp_path / "data"
    profile_path = data_path / "config" / "abconf_profile.json"
    profile_path.parent.mkdir(parents=True)
    default_config = {
        "provider_sources": [
            {
                "id": "dify-source",
                "type": "dify",
                "provider_type": "agent_runner",
                "dify_api_key": "source-key",
                "dify_api_base": "https://example.test/v1",
            }
        ],
        "provider": [
            {
                "id": "dify-provider",
                "provider_source_id": "dify-source",
                "enable": True,
            }
        ],
    }
    (data_path / "cmd_config.json").write_text(
        json.dumps(default_config), encoding="utf-8"
    )
    profile_config = {
        "config_version": 2,
        "provider": [],
        "provider_settings": {
            "agent_runner_type": "dify",
            "dify_agent_runner_provider_id": "dify-provider",
        },
    }
    profile_path.write_text(json.dumps(profile_config), encoding="utf-8")
    monkeypatch.setattr(
        "astrbot.core.utils.migra_helper.get_astrbot_config_path",
        lambda: str(profile_path.parent),
    )
    monkeypatch.setattr(
        "astrbot.core.utils.migra_helper.get_astrbot_data_path",
        lambda: str(data_path),
    )

    loaded = AstrBotConfig(config_path=str(profile_path))

    assert loaded["agent_runner"]["runner_type"] == "dify"
    assert loaded["agent_runner"]["config"]["dify_api_key"] == "source-key"
    assert (
        loaded["agent_runner"]["config"]["dify_api_base"] == "https://example.test/v1"
    )
    assert "provider_source_id" not in loaded["agent_runner"]["config"]

    assert finalize_config_migrations([default_config, loaded])
    assert default_config["provider"] == []


def test_missing_third_party_provider_uses_runner_defaults():
    config = {
        "provider": [],
        "provider_settings": {
            "agent_runner_type": "coze",
            "coze_agent_runner_provider_id": "missing",
            "default_personality": "operator",
        },
    }

    _migrate_agent_runner_config(config)

    expected = get_agent_runner_config_default("coze")
    assert config["agent_runner"] == {
        "runner_type": "coze",
        "config": expected,
    }


def test_legacy_default_provider_only_selects_actual_third_party_runner():
    chat_config = {
        "provider": [],
        "provider_settings": {
            "agent_runner_type": "local",
            "default_provider_id": "chat-model",
        },
    }
    runner_config = {
        "provider": [],
        "provider_settings": {
            "agent_runner_type": "local",
            "default_provider_id": "dify-provider",
        },
    }
    global_config = {
        "provider": [
            {
                "id": "chat-model",
                "type": "openai_chat_completion",
                "provider_type": "chat_completion",
            },
            {
                "id": "dify-provider",
                "type": "dify",
                "provider_type": "agent_runner",
                "dify_api_key": "secret",
            },
        ]
    }

    _migrate_agent_runner_config(chat_config, global_config)
    _migrate_agent_runner_config(runner_config, global_config)

    assert chat_config["agent_runner"]["runner_type"] == "local"
    assert chat_config["agent_runner"]["config"]["model"]["provider_id"] == "chat-model"
    assert runner_config["agent_runner"]["runner_type"] == "dify"
    assert runner_config["agent_runner"]["config"]["dify_api_key"] == "secret"


def test_multiple_profiles_can_copy_one_provider_and_migration_is_idempotent():
    global_config = {
        "provider": [
            {
                "id": "shared-deerflow",
                "type": "deerflow",
                "provider_type": "agent_runner",
                "deerflow_api_key": "shared-key",
            },
            {
                "id": "unused-coze",
                "type": "coze",
                "provider_type": "agent_runner",
                "coze_api_key": "unused",
            },
            {
                "id": "unused-custom-runner",
                "type": "custom-runner",
                "provider_type": "agent_runner",
            },
        ],
        "provider_settings": {},
        "agent_runner": {
            "runner_type": "local",
            "config": get_agent_runner_config_default("local"),
        },
    }
    profiles = []
    for persona_id in ("one", "two"):
        profile = {
            "provider": [],
            "provider_settings": {
                "agent_runner_type": "deerflow",
                "deerflow_agent_runner_provider_id": "shared-deerflow",
                "default_personality": persona_id,
            },
        }
        _migrate_agent_runner_config(profile, global_config)
        profiles.append(profile)

    finalize_config_migrations([global_config, *profiles])
    first_result = copy.deepcopy([global_config, *profiles])

    assert [
        profile["agent_runner"]["config"]["deerflow_api_key"] for profile in profiles
    ] == ["shared-key", "shared-key"]
    assert all(
        "persona_id" not in profile["agent_runner"]["config"] for profile in profiles
    )
    assert global_config["provider"] == []
    assert not finalize_config_migrations([global_config, *profiles])
    assert [global_config, *profiles] == first_result


@pytest.mark.parametrize("config_version", [2, 3, 4, 5])
@pytest.mark.parametrize("max_steps", [30, 64])
@pytest.mark.parametrize("is_profile", [False, True])
def test_agent_step_limit_upgrade_is_persisted_once(
    tmp_path, monkeypatch, config_version, max_steps, is_profile
):
    profile_root = tmp_path / "profiles"
    profile_root.mkdir()
    monkeypatch.setattr(
        "astrbot.core.utils.migra_helper.get_astrbot_config_path",
        lambda: str(profile_root),
    )
    monkeypatch.setattr(
        "astrbot.core.utils.migra_helper.get_astrbot_data_path",
        lambda: str(tmp_path),
    )
    default_path = tmp_path / "cmd_config.json"
    default_path.write_text(json.dumps(DEFAULT_CONFIG), encoding="utf-8")
    config_path = profile_root / "custom.json" if is_profile else default_path
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["config_version"] = config_version
    if config_version == 2:
        config.pop("agent_runner")
        config["provider_settings"]["max_agent_step"] = max_steps
    else:
        config["agent_runner"]["config"]["misc"]["max_steps"] = max_steps
    config_path.write_text(json.dumps(config), encoding="utf-8")

    loaded = AstrBotConfig(config_path=str(config_path))
    expected_steps = 128 if config_version < 4 and max_steps == 30 else max_steps
    assert loaded["agent_runner"]["config"]["misc"]["max_steps"] == expected_steps
    persisted = json.loads(config_path.read_text(encoding="utf-8-sig"))
    assert persisted["config_version"] == max(config_version, 4)
    assert persisted["agent_runner"]["config"]["misc"]["max_steps"] == expected_steps

    loaded["agent_runner"]["config"]["misc"]["max_steps"] = 30
    loaded.save_config()
    for _ in range(2):
        reloaded = AstrBotConfig(config_path=str(config_path))
        assert reloaded["agent_runner"]["config"]["misc"]["max_steps"] == 30
        assert not _migrate_agent_runner_config(reloaded)


def test_new_agent_runner_config_is_authoritative_and_opaque_on_reload(tmp_path):
    config = copy.deepcopy(DEFAULT_CONFIG)
    config["config_version"] = 2
    config["provider_settings"]["agent_runner_type"] = "coze"
    config["agent_runner"] = {
        "runner_type": "dify",
        "config": {
            **get_agent_runner_config_default("dify"),
            "dify_api_key": "saved-key",
            "variables": {"nested": {"value": 1}},
        },
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")

    loaded = AstrBotConfig(config_path=str(config_path))

    assert loaded["agent_runner"]["runner_type"] == "dify"
    assert loaded["agent_runner"]["config"]["dify_api_key"] == "saved-key"
    assert loaded["agent_runner"]["config"]["variables"] == {"nested": {"value": 1}}
    assert "agent_runner_type" not in loaded["provider_settings"]


def test_ptc_dashboard_rejects_conflict_before_save(tmp_path):
    from astrbot.dashboard.services.config_service import save_config

    path = tmp_path / "profile.json"
    path.write_text(json.dumps(DEFAULT_CONFIG), encoding="utf-8")
    profile = AstrBotConfig(config_path=str(path))
    original = path.read_bytes()
    payload = copy.deepcopy(dict(profile))
    payload["agent_runner"]["config"]["misc"].update(
        ptc_enabled=True, tool_schema_mode="skills_like"
    )
    with pytest.raises(ValueError, match="PTC and Skills-like"):
        save_config(payload, profile, is_core=True)
    assert path.read_bytes() == original
    assert not profile["agent_runner"]["config"]["misc"]["ptc_enabled"]
