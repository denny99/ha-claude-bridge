"""Env-basierte Konfiguration. Validierung passiert beim Start, nicht bei der ersten Nachricht."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast, get_args

# Die fuenf Stufen der API. Typ und Validierung kommen aus derselben Quelle, damit
# sie nicht auseinanderlaufen — `get_args` liest die Literale direkt ab.
Effort = Literal["low", "medium", "high", "xhigh", "max"]
EFFORT_LEVELS: frozenset[str] = frozenset(get_args(Effort))


class ConfigError(Exception):
    """Konfiguration ist unvollständig oder ungültig."""


def _required(env: Mapping[str, str], key: str) -> str:
    value = env.get(key, "").strip()
    if not value:
        raise ConfigError(f"{key} ist nicht gesetzt")
    return value


def _int(env: Mapping[str, str], key: str, default: int) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} muss eine Zahl sein, war: {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{key} muss positiv sein, war: {value!r}")
    return value


def _optional_positive_float(env: Mapping[str, str], key: str) -> float | None:
    """Optionale positive Kommazahl. Leer heißt „nicht gesetzt", nicht „null"."""
    raw = env.get(key, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        # Ein deutsches Dezimalkomma ist hier der wahrscheinlichste Tippfehler und
        # scheitert an `float()` — die Meldung nennt deshalb den Rohwert.
        raise ConfigError(f"{key} muss eine Zahl sein, war: {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{key} muss positiv sein, war: {value!r}")
    return value


def _parse_chat_ids(raw: str) -> frozenset[int]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ConfigError("TELEGRAM_ALLOWED_CHAT_IDS ist leer")
    try:
        return frozenset(int(p) for p in parts)
    except ValueError as exc:
        raise ConfigError(f"TELEGRAM_ALLOWED_CHAT_IDS enthält keine Zahl: {raw!r}") from exc


@dataclass(frozen=True, slots=True)
class Config:
    telegram_bot_token: str
    allowed_chat_ids: frozenset[int]
    anthropic_api_key: str
    ha_url: str
    ha_token: str
    ha_mcp_path: str = "/api/mcp"
    vault_path: str = "/vault"
    vault_git_url: str = ""
    vault_git_token: str = ""
    vault_git_branch: str = "main"
    vault_git_author_name: str = "ha-claude-bridge"
    vault_git_author_email: str = "bot@example.com"
    claude_model: str = "claude-sonnet-5"
    # `high` ist der API-Default. Für Hausfragen ist das zu teuer, `low` riskiert
    # aber bei Analysefragen („warum lief die Wärmepumpe so oft an") Unterdenken —
    # Sonnet 5 hält sich strikt an die Stufen und skaliert bei `low` die Arbeit eng
    # auf das Gefragte. `medium` liegt dazwischen.
    claude_effort: Effort = "medium"
    # Harte Obergrenze pro Lauf. Ein überschrittenes Budget beendet den Lauf mit
    # `error_max_budget_usd` — siehe FALLBACK_BUDGET in agent.py.
    max_budget_usd: float | None = None
    max_turns: int = 15
    session_ttl_minutes: int = 30
    log_level: str = "INFO"
    # Hermes-Backend: gesetzt, beantwortet Hermes Agent die Fragen statt des eingebauten
    # Claude-Agenten (siehe hermes.py). Telegram und HA Voice teilen sich dann ein Gedächtnis.
    hermes_url: str = ""
    hermes_api_key: str = ""
    # `None` heißt: Hermes' globaler `agent.reasoning_effort` gilt.
    hermes_effort: Effort | None = None
    hermes_timeout_seconds: int = 900

    @property
    def mcp_url(self) -> str:
        return f"{self.ha_url.rstrip('/')}{self.ha_mcp_path}"

    @property
    def vault_enabled(self) -> bool:
        return bool(self.vault_git_url)

    @property
    def hermes_enabled(self) -> bool:
        return bool(self.hermes_url)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        vault_url = env.get("VAULT_GIT_URL", "").strip()
        vault_token = env.get("VAULT_GIT_TOKEN", "").strip()
        if vault_url and not vault_token:
            raise ConfigError("VAULT_GIT_TOKEN ist nötig, wenn VAULT_GIT_URL gesetzt ist")

        ha_mcp_path = env.get("HA_MCP_PATH", "").strip() or "/api/mcp"
        if not ha_mcp_path.startswith("/"):
            raise ConfigError(f"HA_MCP_PATH muss mit '/' beginnen, war: {ha_mcp_path!r}")

        raw_effort = env.get("CLAUDE_EFFORT", "").strip().lower() or "medium"
        if raw_effort not in EFFORT_LEVELS:
            raise ConfigError(
                f"CLAUDE_EFFORT muss eines von {sorted(EFFORT_LEVELS)} sein, war: {raw_effort!r}"
            )
        # Nach der Pruefung oben ist der Wert eines der Literale; mypy kann das aus
        # einem `in frozenset` nicht folgern, deshalb der enge cast.
        effort = cast("Effort", raw_effort)

        hermes_url = env.get("HERMES_URL", "").strip().rstrip("/")
        hermes_key = env.get("HERMES_API_KEY", "").strip()
        if hermes_url and not hermes_key:
            raise ConfigError("HERMES_API_KEY ist nötig, wenn HERMES_URL gesetzt ist")
        raw_hermes_effort = env.get("HERMES_EFFORT", "").strip().lower()
        if raw_hermes_effort and raw_hermes_effort not in EFFORT_LEVELS:
            raise ConfigError(
                f"HERMES_EFFORT muss eines von {sorted(EFFORT_LEVELS)} sein, "
                f"war: {raw_hermes_effort!r}"
            )
        hermes_effort = cast("Effort", raw_hermes_effort) if raw_hermes_effort else None

        log_level = env.get("LOG_LEVEL", "").strip() or "INFO"
        if log_level.upper() not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigError(f"LOG_LEVEL ist ungültig, war: {log_level!r}")

        return cls(
            telegram_bot_token=_required(env, "TELEGRAM_BOT_TOKEN"),
            allowed_chat_ids=_parse_chat_ids(_required(env, "TELEGRAM_ALLOWED_CHAT_IDS")),
            # Mit Hermes rechnet Hermes ab — der eigene Anthropic-Key ist dann überflüssig.
            anthropic_api_key=(
                env.get("ANTHROPIC_API_KEY", "").strip()
                if hermes_url
                else _required(env, "ANTHROPIC_API_KEY")
            ),
            ha_url=_required(env, "HA_URL"),
            ha_token=_required(env, "HA_TOKEN"),
            ha_mcp_path=ha_mcp_path,
            vault_path=env.get("VAULT_PATH", "").strip() or "/vault",
            vault_git_url=vault_url,
            vault_git_token=vault_token,
            vault_git_branch=env.get("VAULT_GIT_BRANCH", "").strip() or "main",
            vault_git_author_name=env.get("VAULT_GIT_AUTHOR_NAME", "").strip()
            or "ha-claude-bridge",
            vault_git_author_email=env.get("VAULT_GIT_AUTHOR_EMAIL", "").strip()
            or "bot@example.com",
            claude_model=env.get("CLAUDE_MODEL", "").strip() or "claude-sonnet-5",
            claude_effort=effort,
            max_budget_usd=_optional_positive_float(env, "MAX_BUDGET_USD"),
            max_turns=_int(env, "MAX_TURNS", 15),
            session_ttl_minutes=_int(env, "SESSION_TTL_MINUTES", 30),
            log_level=log_level,
            hermes_url=hermes_url,
            hermes_api_key=hermes_key,
            hermes_effort=hermes_effort,
            hermes_timeout_seconds=_int(env, "HERMES_TIMEOUT_SECONDS", 900),
        )
