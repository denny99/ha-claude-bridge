import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, cast

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)

from ha_claude_bridge.agent import (
    FALLBACK_BUDGET,
    FALLBACK_EMPTY,
    FALLBACK_ERROR,
    FALLBACK_MAX_TURNS,
    AgentRunner,
    ToolStep,
)
from ha_claude_bridge.config import Config

BASE = {
    "TELEGRAM_BOT_TOKEN": "t",
    "TELEGRAM_ALLOWED_CHAT_IDS": "1",
    "ANTHROPIC_API_KEY": "k",
    "HA_URL": "http://ha:8123",
    "HA_TOKEN": "h",
    "SESSION_TTL_MINUTES": "30",
}


def make() -> AgentRunner:
    return AgentRunner(Config.from_env(BASE))


def test_options_wire_mcp_server_as_http() -> None:
    opts = make().build_options(None)
    assert isinstance(opts.mcp_servers, dict)
    server = opts.mcp_servers["ha"]
    assert server["type"] == "http"
    assert server["url"] == "http://ha:8123/api/mcp"
    assert server["headers"] == {"Authorization": "Bearer h"}


def test_options_allow_ha_wildcard_and_file_tools() -> None:
    opts = make().build_options(None)
    assert "mcp__ha__*" in opts.allowed_tools
    for tool in ("Read", "Write", "Edit", "Glob", "Grep"):
        assert tool in opts.allowed_tools


def test_options_block_bash() -> None:
    opts = make().build_options(None)
    assert "Bash" in opts.disallowed_tools


def test_options_are_locked_down() -> None:
    opts = make().build_options(None)
    assert opts.permission_mode == "dontAsk"
    assert opts.setting_sources == []
    assert opts.max_turns == 15
    assert opts.model == "claude-sonnet-5"


def test_options_pass_resume_when_session_known() -> None:
    assert make().build_options("sess-1").resume == "sess-1"


def test_reset_returns_false_when_no_session() -> None:
    assert make().reset((99, None)) is False


def test_reset_drops_session() -> None:
    runner = make()
    runner._sessions[(1, None)] = ("sess-1", 0.0)
    assert runner.reset((1, None)) is True
    assert runner.active_sessions() == 0


def test_expired_session_is_not_resumed(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = make()
    runner._sessions[(1, None)] = ("sess-old", 0.0)
    monkeypatch.setattr("ha_claude_bridge.agent.time.monotonic", lambda: 60 * 31.0)
    assert runner._live_session((1, None)) is None


def test_fresh_session_is_resumed(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = make()
    runner._sessions[(1, None)] = ("sess-new", 0.0)
    monkeypatch.setattr("ha_claude_bridge.agent.time.monotonic", lambda: 60 * 5.0)
    assert runner._live_session((1, None)) == "sess-new"


def _init(session_id: str) -> SystemMessage:
    return SystemMessage(subtype="init", data={"session_id": session_id})


def _result(
    *,
    session_id: str,
    subtype: str = "success",
    is_error: bool = False,
    result: str | None = None,
    errors: list[str] | None = None,
    api_error_status: int | None = None,
) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=1,
        session_id=session_id,
        result=result,
        errors=errors,
        api_error_status=api_error_status,
    )


def make_fake_query(
    events: list[Any],
) -> tuple[Callable[..., AsyncIterator[Any]], list[ClaudeAgentOptions]]:
    """Build a stand-in for `claude_agent_sdk.query` that yields `events` in order.

    An entry that is an exception instance is raised instead of yielded, so tests
    can simulate a stream that fails partway through. Every call's `options` is
    recorded in the returned list for assertions.
    """
    captured: list[ClaudeAgentOptions] = []

    async def fake_query(*, prompt: str, options: ClaudeAgentOptions) -> AsyncIterator[Any]:
        captured.append(options)
        for event in events:
            if isinstance(event, BaseException):
                raise event
            yield event

    return fake_query, captured


async def test_run_returns_result_text_and_stores_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make()
    fake_query, _ = make_fake_query(
        [_init("sess-1"), _result(session_id="sess-1", result="Hallo Welt")]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    text = await runner.run((1, None), "hi")

    assert text == "Hallo Welt"
    assert runner.active_sessions() == 1
    assert runner._sessions[(1, None)][0] == "sess-1"


async def test_run_follow_up_resumes_stored_session(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = make()
    runner._sessions[(1, None)] = ("sess-old", 0.0)
    monkeypatch.setattr("ha_claude_bridge.agent.time.monotonic", lambda: 60 * 5.0)
    fake_query, captured = make_fake_query([_result(session_id="sess-old", result="weiter")])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    await runner.run((1, None), "weiter bitte")

    assert captured[0].resume == "sess-old"


async def test_run_persists_session_id_when_stream_fails_after_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make()
    fake_query, _ = make_fake_query([_init("sess-2"), RuntimeError("transport boom")])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    with pytest.raises(RuntimeError, match="transport boom"):
        await runner.run((1, None), "hi")

    assert runner.active_sessions() == 1
    assert runner._sessions[(1, None)][0] == "sess-2"


async def test_run_error_result_is_distinguishable_and_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    runner = make()
    fake_query, _ = make_fake_query(
        [
            _result(
                session_id="sess-3",
                subtype="error_during_execution",
                is_error=True,
                result=None,
                errors=["tool exploded"],
                api_error_status=429,
            )
        ]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    with caplog.at_level(logging.ERROR, logger="ha_claude_bridge.agent"):
        text = await runner.run((1, None), "hi")

    assert text == FALLBACK_ERROR
    assert text != FALLBACK_EMPTY
    assert "error_during_execution" in caplog.text
    assert "tool exploded" in caplog.text
    assert "429" in caplog.text


async def test_run_max_turns_cutoff_has_its_own_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make()
    fake_query, _ = make_fake_query(
        [_result(session_id="sess-4", subtype="error_max_turns", is_error=True, result=None)]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    text = await runner.run((1, None), "hi")

    assert text == FALLBACK_MAX_TURNS
    assert text != FALLBACK_ERROR
    assert text != FALLBACK_EMPTY


async def test_run_prefers_result_message_session_id_over_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make()
    fake_query, _ = make_fake_query(
        [_init("sess-init"), _result(session_id="sess-result", result="ok")]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    await runner.run((1, None), "hi")

    assert runner._sessions[(1, None)][0] == "sess-result"


async def test_run_falls_back_to_init_session_id_when_result_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make()
    fake_query, _ = make_fake_query([_init("sess-init-only")])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    await runner.run((1, None), "hi")

    assert runner._sessions[(1, None)][0] == "sess-init-only"


async def test_run_empty_successful_result_returns_neutral_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make()
    fake_query, _ = make_fake_query([_result(session_id="sess-6", result=None)])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    text = await runner.run((1, None), "hi")

    assert text == FALLBACK_EMPTY


# ---------------------------------------------------------------------------
# Fortschrittsmeldungen
# ---------------------------------------------------------------------------


def _assistant(*blocks: Any) -> AssistantMessage:
    return AssistantMessage(content=list(blocks), model="claude-sonnet-5")


def _tool(name: str, **payload: Any) -> ToolUseBlock:
    return ToolUseBlock(id=f"tu-{name}", name=name, input=payload)


async def test_run_reports_every_tool_use_block(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = make()
    fake_query, _ = make_fake_query(
        [
            _assistant(
                TextBlock(text="ich schaue mal"),
                _tool("mcp__ha__get_state", entity_id="sensor.x"),
            ),
            _assistant(_tool("Write", file_path="/vault/x.md")),
            _result(session_id="sess-1", result="fertig"),
        ]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)
    steps: list[ToolStep] = []

    text = await runner.run((1, None), "hi", steps.append)

    assert [s.name for s in steps] == ["mcp__ha__get_state", "Write"]
    assert steps[0].input == {"entity_id": "sensor.x"}
    assert text == "fertig"


async def test_run_ignores_non_tool_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zwischen-Prosa und Thinking sind bewusst nicht Teil der Anzeige."""
    runner = make()
    fake_query, _ = make_fake_query(
        [
            _assistant(TextBlock(text="nur Prosa"), ThinkingBlock(thinking="hmm", signature="s")),
            _result(session_id="sess-1", result="fertig"),
        ]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)
    steps: list[ToolStep] = []

    await runner.run((1, None), "hi", steps.append)

    assert steps == []


async def test_run_without_callback_behaves_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = make()
    fake_query, _ = make_fake_query(
        [
            _assistant(_tool("mcp__ha__get_state", entity_id="sensor.x")),
            _result(session_id="sess-1", result="fertig"),
        ]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    assert await runner.run((1, None), "hi") == "fertig"


async def test_run_survives_a_raising_callback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fortschritt ist Kosmetik: ein kaputter Callback darf keine Antwort kosten."""
    runner = make()
    fake_query, _ = make_fake_query(
        [
            _assistant(_tool("mcp__ha__get_state", entity_id="sensor.x")),
            _result(session_id="sess-1", result="fertig"),
        ]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    def boom(step: ToolStep) -> None:
        raise RuntimeError("Anzeige kaputt")

    with caplog.at_level(logging.DEBUG, logger="ha_claude_bridge.agent"):
        text = await runner.run((1, None), "hi", boom)

    assert text == "fertig"
    assert runner._sessions[(1, None)][0] == "sess-1"
    assert any(r.levelname == "DEBUG" for r in caplog.records), (
        "der weggesteckte Fehler muss geloggt werden, sonst fällt ein entfernter Log-Aufruf nie auf"
    )


async def test_run_coerces_non_mapping_tool_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """Das SDK typisiert `input` als dict, aber `label()` darf sich darauf verlassen."""
    runner = make()
    block = ToolUseBlock(id="tu-1", name="mcp__ha__get_state", input=cast(Any, "kein dict"))
    fake_query, _ = make_fake_query([_assistant(block), _result(session_id="s", result="ok")])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)
    steps: list[ToolStep] = []

    await runner.run((1, None), "hi", steps.append)

    assert steps[0].input == {}


# ---------------------------------------------------------------------------
# Sessions pro Topic
# ---------------------------------------------------------------------------


async def test_topics_in_one_chat_get_separate_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Telegram-Forum-Topics teilen eine `chat_id` — die Session darf das nicht.

    Sonst sieht eine Frage im Topic „PV" den Gespraechsverlauf aus „Heizung",
    obwohl der Nutzer die Themen bewusst getrennt hat.
    """
    runner = make()
    fake_query, captured = make_fake_query([_result(session_id="sess-heizung", result="ok")])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)
    await runner.run((1, 10), "wie warm")

    fake_query2, captured2 = make_fake_query([_result(session_id="sess-pv", result="ok")])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query2)
    await runner.run((1, 20), "wieviel strom")

    assert captured2[0].resume is None, "Topic 20 darf die Session von Topic 10 nicht erben"
    assert runner.active_sessions() == 2


async def test_follow_up_in_the_same_topic_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = make()
    fake_query, _ = make_fake_query([_result(session_id="sess-a", result="ok")])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)
    await runner.run((1, 10), "erste frage")

    fake_query2, captured2 = make_fake_query([_result(session_id="sess-a", result="ok")])
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query2)
    await runner.run((1, 10), "nachfrage")

    assert captured2[0].resume == "sess-a"


async def test_reset_only_clears_its_own_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = make()
    runner._sessions[(1, 10)] = ("sess-heizung", 0.0)
    runner._sessions[(1, 20)] = ("sess-pv", 0.0)
    monkeypatch.setattr("ha_claude_bridge.agent.time.monotonic", lambda: 60 * 5.0)

    assert runner.reset((1, 10)) is True

    assert runner.reset((1, 10)) is False, "zweites reset im selben Topic hat nichts mehr"
    assert runner._live_session((1, 20)) == "sess-pv", "das andere Topic bleibt unberuehrt"


async def test_general_topic_is_its_own_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """„General" traegt keine `message_thread_id` — None ist ein eigener Schluessel,
    nicht ein Platzhalter fuer „irgendein Topic"."""
    runner = make()
    runner._sessions[(1, None)] = ("sess-general", 0.0)
    monkeypatch.setattr("ha_claude_bridge.agent.time.monotonic", lambda: 60 * 5.0)

    assert runner._live_session((1, 10)) is None
    assert runner._live_session((1, None)) == "sess-general"


# ---------------------------------------------------------------------------
# Effort und Kostendeckel
# ---------------------------------------------------------------------------


def test_options_pass_effort_from_config() -> None:
    assert make().build_options(None).effort == "medium"


def test_options_pass_explicit_effort() -> None:
    runner = AgentRunner(Config.from_env({**BASE, "CLAUDE_EFFORT": "low"}))
    assert runner.build_options(None).effort == "low"


def test_options_leave_budget_unset_by_default() -> None:
    """Ohne MAX_BUDGET_USD darf kein Deckel gesetzt sein — sonst bricht ein Lauf
    an einer Grenze ab, die niemand konfiguriert hat."""
    assert make().build_options(None).max_budget_usd is None


def test_options_pass_budget_when_configured() -> None:
    runner = AgentRunner(Config.from_env({**BASE, "MAX_BUDGET_USD": "0.25"}))
    assert runner.build_options(None).max_budget_usd == 0.25


async def test_exceeded_budget_has_its_own_wording(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ein gerissener Kostendeckel ist kein allgemeiner Fehler: der Nutzer soll
    erfahren, dass die Frage zu teuer wurde, nicht dass „etwas schiefging"."""
    runner = make()
    fake_query, _ = make_fake_query(
        [_result(session_id="s", subtype="error_max_budget_usd", is_error=True, result=None)]
    )
    monkeypatch.setattr("ha_claude_bridge.agent.query", fake_query)

    text = await runner.run((1, None), "hi")

    assert text == FALLBACK_BUDGET
    assert text != FALLBACK_ERROR
    assert text != FALLBACK_MAX_TURNS


def test_options_expose_only_the_file_tools() -> None:
    """`tools` bestimmt, was im Kontext landet — nicht `allowed_tools` (Berechtigung).

    Ohne diese Zeile liefert die SDK den vollen Claude-Code-Werkzeugkasten mit
    (26 Tools: Cron, Workflow, Task*, ScheduleWakeup, DesignSync, Worktrees …).
    Gemessen: 19.336 statt 5.812 Prefix-Tokens, die bei jeder kalten Frage neu in
    den Cache geschrieben werden.
    """
    assert make().build_options(None).tools == ["Read", "Write", "Edit", "Glob", "Grep"]


def test_no_agentic_harness_tool_leaks_into_the_context() -> None:
    """Regression gegen ein versehentliches Aufweiten der Liste."""
    tools = make().build_options(None).tools
    assert isinstance(tools, list)
    for forbidden in ("Bash", "Agent", "Task", "Workflow", "Cron", "Skill", "WebSearch"):
        assert not any(forbidden in t for t in tools), forbidden


# ---------------------------------------------------------------------------
# Gefilterter HA-MCP-Zugang
# ---------------------------------------------------------------------------


def test_options_attach_the_server_directly_before_setup() -> None:
    """Ohne geladenen Filter bleibt der Server direkt angehaengt — teurer, aber der
    Bot funktioniert. Ein Ausfall waere der schlechtere Tausch."""
    servers = make().build_options(None).mcp_servers
    assert isinstance(servers, dict)
    server = servers["ha"]
    assert server["type"] == "http"
    assert server["url"] == "http://ha:8123/api/mcp"


def test_options_use_the_filtered_in_process_server_once_loaded() -> None:
    from claude_agent_sdk import SdkMcpTool

    async def handler(args: object) -> dict[str, object]:
        return {"content": []}

    runner = make()
    runner.use_filtered_tools(
        [SdkMcpTool(name="get_state", description="d", input_schema={}, handler=handler)]
    )

    servers = runner.build_options(None).mcp_servers
    assert isinstance(servers, dict)
    assert servers["ha"]["type"] == "sdk", (
        "der Filter muss den HTTP-Server ersetzen, nicht ergaenzen"
    )


def test_filtered_server_keeps_the_name_ha() -> None:
    """`ALLOWED_TOOLS` und die Label in progress.py haengen am Prefix `mcp__ha__`."""
    from claude_agent_sdk import SdkMcpTool

    async def handler(args: object) -> dict[str, object]:
        return {"content": []}

    runner = make()
    runner.use_filtered_tools(
        [SdkMcpTool(name="get_state", description="d", input_schema={}, handler=handler)]
    )
    servers = runner.build_options(None).mcp_servers
    assert isinstance(servers, dict)
    assert set(servers) == {"ha"}


def test_empty_filter_result_does_not_replace_the_direct_server() -> None:
    runner = make()
    runner.use_filtered_tools([])
    servers = runner.build_options(None).mcp_servers
    assert isinstance(servers, dict)
    assert servers["ha"]["type"] == "http"
