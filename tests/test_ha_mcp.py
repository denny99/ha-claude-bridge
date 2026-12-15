"""Tests für den gefilterten Zugang zum HA-MCP-Server."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from ha_claude_bridge.config import Config
from ha_claude_bridge.ha_mcp import TELEGRAM_TOOLS, HaMcp

BASE = {
    "TELEGRAM_BOT_TOKEN": "t",
    "TELEGRAM_ALLOWED_CHAT_IDS": "1",
    "ANTHROPIC_API_KEY": "k",
    "HA_URL": "http://ha:8123",
    "HA_TOKEN": "h",
}


def _cfg() -> Config:
    return Config.from_env(BASE)


def _schema(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "description": f"tut {name}",
        "inputSchema": {"type": "object", "properties": {"x": {"type": "string"}}},
    }


class FakeRpc:
    """Zeichnet JSON-RPC-Aufrufe auf, statt den echten Server zu befragen.

    `tools_result` ist die Antwort auf `tools/list`, `call_result` die auf
    `tools/call`. Eine Exception als Wert wird geworfen — damit lassen sich die
    Ausfallpfade prüfen, ohne das Netz anzufassen.
    """

    def __init__(
        self,
        tools_result: Any = None,
        call_result: Any = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._tools_result = tools_result
        self._call_result = call_result

    async def __call__(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        value = self._tools_result if method == "tools/list" else self._call_result
        if isinstance(value, BaseException):
            raise value
        assert value is not None, method
        return value  # type: ignore[no-any-return]


def _listing(*names: str) -> dict[str, Any]:
    return {"tools": [_schema(n) for n in names]}


# ---------------------------------------------------------------------------
# Filtern
# ---------------------------------------------------------------------------


async def test_only_the_allowlisted_tools_survive() -> None:
    """Der ganze Zweck: 67 Schemas des Servers kosten ~18k Prefix-Tokens pro kalter
    Frage. Über Telegram werden keine Scripte, Automations oder Dashboards
    geschrieben — das macht Claude Desktop, das weiter direkt am Server hängt."""
    rpc = FakeRpc(_listing("get_state", "create_automation", "save_config_file", "list_areas"))

    tools = await HaMcp(_cfg(), rpc).load()

    assert tools is not None
    assert sorted(t.name for t in tools) == ["get_state", "list_areas"]


async def test_schemas_come_from_the_server_not_from_us() -> None:
    """Kein Duplizieren: ändert der Server ein Schema, ziehen wir automatisch mit."""
    rpc = FakeRpc(_listing("get_state"))

    tools = await HaMcp(_cfg(), rpc).load()

    assert tools is not None
    assert tools[0].description == "tut get_state"
    assert tools[0].input_schema == {"type": "object", "properties": {"x": {"type": "string"}}}


async def test_tool_order_is_stable() -> None:
    """Tool-Schemas stehen an Position 0 des Prompt-Prefix. Eine wechselnde
    Reihenfolge ändert den Cache-Key und macht jeden Lauf zum Cache-Miss."""
    forward = await HaMcp(_cfg(), FakeRpc(_listing("get_state", "list_areas"))).load()
    reverse = await HaMcp(_cfg(), FakeRpc(_listing("list_areas", "get_state"))).load()

    assert forward is not None and reverse is not None
    assert [t.name for t in forward] == [t.name for t in reverse]


async def test_allowlist_holds_no_write_tools_beyond_call_service() -> None:
    """`call_service` setzt Werte und schaltet — mehr Schreibzugriff braucht der Chat
    nicht. Regression gegen ein versehentliches Aufweiten der Liste."""
    verboten = ("create_", "delete_", "update_", "save_", "restore_", "_config_file", "dashboard")
    for name in TELEGRAM_TOOLS:
        assert not any(v in name for v in verboten), name


# ---------------------------------------------------------------------------
# Weiterleiten
# ---------------------------------------------------------------------------


async def test_handler_forwards_to_the_real_server() -> None:
    rpc = FakeRpc(_listing("get_state"), call_result={"content": [{"type": "text", "text": "21°"}]})
    tools = await HaMcp(_cfg(), rpc).load()
    assert tools is not None

    result = await tools[0].handler({"entity_id": "sensor.x"})

    assert result == {"content": [{"type": "text", "text": "21°"}]}
    assert rpc.calls[-1] == (
        "tools/call",
        {"name": "get_state", "arguments": {"entity_id": "sensor.x"}},
    )


async def test_failing_call_becomes_a_tool_error_not_an_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ein Fehler im Werkzeug muss beim Modell landen, damit es umplanen kann — eine
    Exception würde den ganzen Lauf abbrechen und die Antwort kosten."""
    rpc = FakeRpc(_listing("get_state"), call_result=RuntimeError("HA weg"))
    tools = await HaMcp(_cfg(), rpc).load()
    assert tools is not None

    with caplog.at_level(logging.WARNING, logger="ha_claude_bridge.ha_mcp"):
        result = await tools[0].handler({})

    assert result["isError"] is True
    assert "content" in result
    assert any(r.levelname == "WARNING" for r in caplog.records)


# ---------------------------------------------------------------------------
# Ausfall des Filters
# ---------------------------------------------------------------------------


async def test_unreachable_server_yields_none_for_the_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scheitert `tools/list` beim Start, liefert `load()` None und der Aufrufer
    hängt den Server direkt an: teurer, aber der Bot antwortet weiter. Ein Ausfall
    wäre der schlechtere Tausch."""
    rpc = FakeRpc(tools_result=RuntimeError("timeout"))

    with caplog.at_level(logging.WARNING, logger="ha_claude_bridge.ha_mcp"):
        assert await HaMcp(_cfg(), rpc).load() is None

    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_listing_without_any_known_tool_yields_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Kennt der Server keines unserer Tools (umbenannt, andere Version), ist der
    Filter wertlos — dann lieber unfiltriert weiterlaufen als ohne HA-Zugang."""
    rpc = FakeRpc(_listing("etwas_ganz_anderes"))

    with caplog.at_level(logging.WARNING, logger="ha_claude_bridge.ha_mcp"):
        assert await HaMcp(_cfg(), rpc).load() is None

    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_quiet_load_keeps_the_expected_startup_failure_out_of_the_warning_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A retried attempt must not log at WARNING — otherwise the retry loop spams.

    Home Assistant needs ~45s longer than this container to come up after a joint stack
    restart, so "not reachable yet" is the normal case at startup, not an incident. At
    WARNING with `exc_info` every single attempt would drop a full traceback into the
    log. `quiet=True` moves the reason to DEBUG and leaves the one operational verdict
    to the caller, which is the only place that knows whether another try follows.
    """
    import logging

    rpc = FakeRpc(RuntimeError("connect"))

    with caplog.at_level(logging.DEBUG):
        assert await HaMcp(_cfg(), rpc).load(quiet=True) is None

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert any("nicht abrufbar" in r.message for r in caplog.records)


async def test_malformed_listing_yields_none() -> None:
    assert await HaMcp(_cfg(), FakeRpc({"kein": "tools-key"})).load() is None
    assert await HaMcp(_cfg(), FakeRpc({"tools": "kein listing"})).load() is None
    assert await HaMcp(_cfg(), FakeRpc({"tools": [{"ohne": "name"}]})).load() is None
