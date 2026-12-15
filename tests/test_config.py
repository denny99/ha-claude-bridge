import pytest

from ha_claude_bridge.config import Config, ConfigError

BASE = {
    "TELEGRAM_BOT_TOKEN": "t",
    "TELEGRAM_ALLOWED_CHAT_IDS": "-123456789",
    "ANTHROPIC_API_KEY": "k",
    "HA_URL": "http://ha:8123",
    "HA_TOKEN": "h",
}


def test_minimal_config_applies_defaults() -> None:
    cfg = Config.from_env(BASE)
    assert cfg.allowed_chat_ids == frozenset({-123456789})
    assert cfg.claude_model == "claude-sonnet-5"
    assert cfg.max_turns == 15
    assert cfg.session_ttl_minutes == 30
    assert cfg.vault_path == "/vault"
    assert cfg.ha_mcp_path == "/api/mcp"
    assert cfg.vault_enabled is False


def test_mcp_url_joins_without_double_slash() -> None:
    cfg = Config.from_env({**BASE, "HA_URL": "http://ha:8123/"})
    assert cfg.mcp_url == "http://ha:8123/api/mcp"


@pytest.mark.parametrize("missing", sorted(BASE))
def test_missing_required_var_raises(missing: str) -> None:
    env = {k: v for k, v in BASE.items() if k != missing}
    with pytest.raises(ConfigError, match=missing):
        Config.from_env(env)


def test_multiple_chat_ids_are_parsed() -> None:
    cfg = Config.from_env({**BASE, "TELEGRAM_ALLOWED_CHAT_IDS": " -1, 2 ,3 "})
    assert cfg.allowed_chat_ids == frozenset({-1, 2, 3})


def test_non_numeric_chat_id_raises() -> None:
    with pytest.raises(ConfigError, match="TELEGRAM_ALLOWED_CHAT_IDS"):
        Config.from_env({**BASE, "TELEGRAM_ALLOWED_CHAT_IDS": "abc"})


def test_empty_chat_id_list_raises() -> None:
    with pytest.raises(ConfigError, match="TELEGRAM_ALLOWED_CHAT_IDS"):
        Config.from_env({**BASE, "TELEGRAM_ALLOWED_CHAT_IDS": "  "})


def test_vault_url_without_token_raises() -> None:
    with pytest.raises(ConfigError, match="VAULT_GIT_TOKEN"):
        Config.from_env({**BASE, "VAULT_GIT_URL": "https://github.com/x/y.git"})


def test_vault_enabled_when_url_and_token_present() -> None:
    cfg = Config.from_env(
        {**BASE, "VAULT_GIT_URL": "https://github.com/x/y.git", "VAULT_GIT_TOKEN": "p"}
    )
    assert cfg.vault_enabled is True
    assert cfg.vault_git_branch == "main"


def test_non_numeric_max_turns_raises() -> None:
    with pytest.raises(ConfigError, match="MAX_TURNS"):
        Config.from_env({**BASE, "MAX_TURNS": "viele"})


def test_zero_max_turns_raises() -> None:
    with pytest.raises(ConfigError, match="MAX_TURNS"):
        Config.from_env({**BASE, "MAX_TURNS": "0"})


def test_negative_max_turns_raises() -> None:
    with pytest.raises(ConfigError, match="MAX_TURNS"):
        Config.from_env({**BASE, "MAX_TURNS": "-5"})


def test_negative_session_ttl_minutes_raises() -> None:
    with pytest.raises(ConfigError, match="SESSION_TTL_MINUTES"):
        Config.from_env({**BASE, "SESSION_TTL_MINUTES": "-1"})


def test_ha_mcp_path_without_leading_slash_raises() -> None:
    with pytest.raises(ConfigError, match="HA_MCP_PATH"):
        Config.from_env({**BASE, "HA_MCP_PATH": "custom/mcp"})


def test_invalid_log_level_raises() -> None:
    with pytest.raises(ConfigError, match="LOG_LEVEL"):
        Config.from_env({**BASE, "LOG_LEVEL": "DEBGU"})


def test_lowercase_log_level_is_accepted() -> None:
    cfg = Config.from_env({**BASE, "LOG_LEVEL": "debug"})
    assert cfg.log_level == "debug"


# ---------------------------------------------------------------------------
# Effort und Kostendeckel
# ---------------------------------------------------------------------------


def test_effort_defaults_to_medium() -> None:
    """`high` ist der API-Default und fuer Hausfragen zu teuer; `low` riskiert bei
    Analysefragen (get_history/get_statistics) Unterdenken. `medium` liegt dazwischen."""
    assert Config.from_env(BASE).claude_effort == "medium"


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_every_effort_level_is_accepted(level: str) -> None:
    assert Config.from_env({**BASE, "CLAUDE_EFFORT": level}).claude_effort == level


def test_effort_is_case_insensitive_and_trimmed() -> None:
    assert Config.from_env({**BASE, "CLAUDE_EFFORT": "  MEDIUM "}).claude_effort == "medium"


def test_unknown_effort_raises_and_names_the_value() -> None:
    with pytest.raises(ConfigError, match="mittel"):
        Config.from_env({**BASE, "CLAUDE_EFFORT": "mittel"})


def test_budget_is_unset_by_default() -> None:
    assert Config.from_env(BASE).max_budget_usd is None


def test_budget_is_parsed_as_float() -> None:
    assert Config.from_env({**BASE, "MAX_BUDGET_USD": "0.50"}).max_budget_usd == 0.50


@pytest.mark.parametrize("bad", ["null", "-1", "0", "0,50"])
def test_invalid_budget_raises(bad: str) -> None:
    """`0,50` mit Komma ist der wahrscheinlichste Tippfehler in einer deutschen .env."""
    with pytest.raises(ConfigError, match="MAX_BUDGET_USD"):
        Config.from_env({**BASE, "MAX_BUDGET_USD": bad})


# --- Hermes-Backend -----------------------------------------------------------------------

HERMES = {"HERMES_URL": "http://hermes:8642/", "HERMES_API_KEY": "secret"}


def test_hermes_is_off_by_default() -> None:
    cfg = Config.from_env(BASE)
    assert cfg.hermes_enabled is False
    assert cfg.hermes_url == ""


def test_hermes_url_and_key_enable_backend() -> None:
    cfg = Config.from_env({**BASE, **HERMES})
    assert cfg.hermes_enabled is True
    assert cfg.hermes_url == "http://hermes:8642"
    assert cfg.hermes_api_key == "secret"
    assert cfg.hermes_effort is None
    assert cfg.hermes_timeout_seconds == 900


def test_hermes_url_without_key_raises() -> None:
    with pytest.raises(ConfigError, match="HERMES_API_KEY"):
        Config.from_env({**BASE, "HERMES_URL": "http://h:8642"})


def test_anthropic_key_is_optional_with_hermes() -> None:
    env = {k: v for k, v in BASE.items() if k != "ANTHROPIC_API_KEY"}
    cfg = Config.from_env({**env, **HERMES})
    assert cfg.anthropic_api_key == ""


def test_hermes_effort_is_validated() -> None:
    assert Config.from_env({**BASE, **HERMES, "HERMES_EFFORT": "High"}).hermes_effort == "high"
    with pytest.raises(ConfigError, match="HERMES_EFFORT"):
        Config.from_env({**BASE, **HERMES, "HERMES_EFFORT": "turbo"})


def test_hermes_timeout_is_parsed() -> None:
    cfg = Config.from_env({**BASE, **HERMES, "HERMES_TIMEOUT_SECONDS": "300"})
    assert cfg.hermes_timeout_seconds == 300
