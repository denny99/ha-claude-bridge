"""Tests für die Fortschrittsanzeige: Übersetzung von Werkzeugschritten in Chat-Zeilen."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import pytest

from ha_claude_bridge.agent import ToolStep
from ha_claude_bridge.progress import (
    DONE_MARKER,
    MAX_CHARS,
    MAX_LINES,
    MAX_VALUE_CHARS,
    StatusMessage,
    label,
    render,
)

# ---------------------------------------------------------------------------
# label
# ---------------------------------------------------------------------------


def test_label_search_entities_quotes_the_query() -> None:
    step = ToolStep("mcp__ha__search_entities", {"query": "Heizung"})
    assert label(step) == '🔍 suche Entities „Heizung"'


def test_label_search_entities_without_query() -> None:
    assert label(ToolStep("mcp__ha__list_entities", {})) == "🔍 suche Entities"


def test_label_get_state_names_the_entity() -> None:
    step = ToolStep("mcp__ha__get_state", {"entity_id": "sensor.pv_leistung"})
    assert label(step) == "📊 frage Zustand <code>sensor.pv_leistung</code> ab"


def test_label_batch_state_counts_instead_of_listing() -> None:
    step = ToolStep("mcp__ha__batch_get_state", {"entity_ids": ["a.b", "c.d", "e.f"]})
    assert label(step) == "📊 frage 3 Zustände ab"


def test_label_batch_state_with_single_entity_names_it() -> None:
    step = ToolStep("mcp__ha__batch_get_state", {"entity_ids": ["a.b"]})
    assert label(step) == "📊 frage Zustand <code>a.b</code> ab"


def test_label_history_appends_span_in_hours() -> None:
    step = ToolStep("mcp__ha__get_history", {"entity_id": "sensor.x", "hours": 24})
    assert label(step) == "📈 Historie <code>sensor.x</code>, 24 h"


def test_label_history_appends_span_in_days() -> None:
    step = ToolStep("mcp__ha__get_statistics", {"entity_id": "sensor.x", "days": 7})
    assert label(step) == "📈 Historie <code>sensor.x</code>, 7 d"


def test_label_history_without_span_omits_it() -> None:
    step = ToolStep("mcp__ha__get_logbook", {"entity_id": "sensor.x"})
    assert label(step) == "📈 Historie <code>sensor.x</code>"


def test_label_call_service_marks_a_switching_action() -> None:
    step = ToolStep("mcp__ha__call_service", {"entity_id": "light.kueche"})
    assert label(step) == "⚡ schalte <code>light.kueche</code>"


def test_label_call_service_without_entity_stays_generic() -> None:
    assert label(ToolStep("mcp__ha__call_service", {})) == "⚡ führe Aktion aus"


def test_label_read_shows_only_the_basename() -> None:
    step = ToolStep("Read", {"file_path": "/vault/10_Devices/Heizung.md"})
    assert label(step) == "📖 lese Notiz <code>Heizung.md</code>"


@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_label_write_and_edit_share_a_line(tool: str) -> None:
    step = ToolStep(tool, {"file_path": "/vault/80_Energie/Tarif.md"})
    assert label(step) == "📝 schreibe Notiz <code>Tarif.md</code>"


@pytest.mark.parametrize("tool", ["Glob", "Grep"])
def test_label_vault_search(tool: str) -> None:
    assert label(ToolStep(tool, {"pattern": "Heizung"})) == "🔍 suche im Vault"


def test_label_unknown_tool_falls_back_to_its_name_without_mcp_prefix() -> None:
    step = ToolStep("mcp__ha__brand_new_thing", {"whatever": 1})
    assert label(step) == "⚙️ <code>brand_new_thing</code>"


def test_label_escapes_html_in_entity_id() -> None:
    """Entity-IDs stammen aus Modellausgabe. Ein rohes `<` macht die ganze
    Telegram-Nachricht ungültig, nicht nur diese Zeile."""
    out = label(ToolStep("mcp__ha__get_state", {"entity_id": "sensor.a<b&c"}))
    assert "sensor.a&lt;b&amp;c" in out
    assert "a<b" not in out


def test_label_escapes_html_in_query() -> None:
    out = label(ToolStep("mcp__ha__search_entities", {"query": "<script>"}))
    assert "&lt;script&gt;" in out
    assert "<script>" not in out


def test_label_escapes_html_in_tool_name() -> None:
    out = label(ToolStep("<img>", {}))
    assert "&lt;img&gt;" in out


def test_label_omits_non_finite_span() -> None:
    """Non-finite Werte (inf, -inf, nan) in Spannen werden ignoriert."""
    for value in [float("inf"), float("-inf"), float("nan")]:
        step = ToolStep("mcp__ha__get_history", {"entity_id": "sensor.x", "hours": value})
        assert label(step) == "📈 Historie <code>sensor.x</code>"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"entity_id": None},
        {"entity_id": 42},
        {"entity_id": ""},
        {"entity_id": "   "},
        {"entity_ids": []},
        {"entity_ids": [None]},
        {"entity_ids": "kein-list"},
        {"hours": "viele"},
        {"hours": True},
        {"hours": -3},
        {"hours": float("inf")},
        {"hours": float("-inf")},
        {"hours": float("nan")},
        {"hours": 1e308},
        {"hours": 10**400},
        {"days": float("inf")},
        {"days": float("-inf")},
        {"days": float("nan")},
        {"days": 1e308},
        {"days": 10**400},
        {"file_path": None},
        {"file_path": "/"},
    ],
)
def test_label_never_raises_and_always_returns_something(payload: dict[str, Any]) -> None:
    """Ein unerwartetes Tool-Schema ist ein Anzeigeproblem, kein Fehlerfall."""
    for tool in (
        "mcp__ha__get_state",
        "mcp__ha__get_history",
        "mcp__ha__call_service",
        "mcp__ha__search_entities",
        "Read",
        "Write",
    ):
        assert label(ToolStep(tool, payload)).strip()


def test_label_truncates_long_entity_ids() -> None:
    """Entity-IDs länger als MAX_VALUE_CHARS werden gekürzt und erhalten …."""
    long_entity = "a" * (MAX_VALUE_CHARS + 50)
    step = ToolStep("mcp__ha__get_state", {"entity_id": long_entity})
    output = label(step)
    assert "…</code>" in output
    # Sicherstellen, dass Code-Tag balanciert ist
    assert output.count("<code>") == output.count("</code>")


def test_label_truncates_before_escaping_prevents_partial_entities() -> None:
    """Kappung vor dem Escapen verhindert Bruch von Escape-Sequenzen.

    MAX_VALUE_CHARS (120) ist ein exaktes Vielfaches von `len("&amp;")` (5). Bei
    einem Wert aus lauter `&` schneidet Escapen-dann-Kappen deshalb zufällig genau
    auf einer Entity-Grenze — der Fehler bliebe unbemerkt. Ein führendes Zeichen,
    das kein `&` ist, verschiebt diese Grenze und macht den Unterschied sichtbar:
    Escapen-dann-Kappen erzeugt ein hängendes `&amp` ohne `;`.
    """
    misaligning_value = "x" + "&" * (MAX_VALUE_CHARS + 50)
    step = ToolStep("mcp__ha__get_state", {"entity_id": misaligning_value})
    output = label(step)
    # Keine kaputte Entity: jedes „&" muss vollständig mit „;" abgeschlossen sein.
    assert not re.search(r"&(?:amp|lt|gt|quot|#39)(?!;)", output), (
        f"kaputte HTML-Entity in {output!r}"
    )
    assert output.count("<code>") == output.count("</code>")


def test_label_truncates_long_tool_names() -> None:
    """Unbekannte Tool-Namen länger als MAX_VALUE_CHARS werden gekürzt."""
    long_tool = "very_" * 50
    step = ToolStep(long_tool, {})
    output = label(step)
    assert "…</code>" in output
    assert output.count("<code>") == output.count("</code>")


# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------


def test_render_header_shows_whole_seconds() -> None:
    assert render([], 14.7).splitlines()[0] == "🧠 arbeite… 14s"


def test_render_without_lines_is_just_the_header() -> None:
    assert render([], 4.0) == "🧠 arbeite… 4s"


def test_render_keeps_every_line_up_to_the_maximum() -> None:
    lines = [f"Schritt {i}" for i in range(MAX_LINES)]
    assert render(lines, 1.0).splitlines()[1:] == lines


def test_render_drops_oldest_lines_and_marks_the_cut() -> None:
    lines = [f"Schritt {i}" for i in range(MAX_LINES + 3)]

    body = render(lines, 1.0).splitlines()[1:]

    assert body[0] == "…"
    assert body[1:] == lines[-MAX_LINES:]
    assert len(body) == MAX_LINES + 1


def test_render_layer_one_value_truncation_is_load_bearing() -> None:
    """Beweist, dass Layer-1-Werttruncation essentiell ist, um Telegram-Grenzen einzuhalten.

    Ohne Werttruncation würde ein einzelner 2000-Zeichen-entity_id zu einer ~2000-Zeichen-
    Label-Zeile führen; 8 solche Zeilen würden 16000 Zeichen überschreiten. Mit
    Truncation auf MAX_VALUE_CHARS bleibt jede Zeile unter 200 Zeichen.
    """
    # Acht ToolSteps mit sehr langen entity_ids (würde ohne Truncation zu großen Zeilen)
    steps = [ToolStep("mcp__ha__get_state", {"entity_id": "a" * 2000}) for _ in range(MAX_LINES)]
    lines = [label(step) for step in steps]

    # Eine einzelne Zeile messen, um die Truncation zu verifizieren
    single_line = lines[0]
    # Mit Truncation sollte jede Zeile deutlich unter 200 Zeichen sein
    assert len(single_line) < 200, f"Zeile zu lang: {len(single_line)} Zeichen"
    assert "…</code>" in single_line, "Kappungsmarker fehlt"

    # Alle 8 Zeilen rendern
    result = render(lines, 999.0)

    # Mit Truncation bleibt die Nachricht unter dem Limit
    assert len(result) < 4096
    assert len(result) <= MAX_CHARS


def test_render_enforces_char_limit_by_dropping_whole_lines() -> None:
    """Wenn die Zeichenzahl den Limit übersteigt, fallen ganze Zeilen von vorn.

    Keine Partial-Cuts von Zeilen — das würde <code>-Tags brechen.
    """
    # Viele sehr lange Zeilen, die zusammen über MAX_CHARS gehen
    absurd_lines = ["x" * 2000 for _ in range(10)]
    result = render(absurd_lines, 999.0)
    assert len(result) <= MAX_CHARS
    # Verifizieren: keine Zeile ist eine Partial-Cut einer Input-Zeile
    result_lines = result.splitlines()[1:]  # Alles außer Header
    for result_line in result_lines:
        if result_line != "…" and result_line not in absurd_lines:
            # Diese Zeile sollte entweder exakt eine Input-Zeile sein, oder sie
            # sollte gar nicht erscheinen (weil fallen gelassen).
            # Dann ist es eine Partial-Cut — das ist verboten
            raise AssertionError(f"Partial-Cut entdeckt: {result_line[:50]}…")


def test_render_does_not_partial_cut_lines() -> None:
    """Zeilen werden ganz fallen gelassen, nie partiell gekürzt."""
    # Konstruktion: ein Trennzeichen plus 3 Zeilen à 2000 Zeichen
    lines = ["x" * 2000, "y" * 2000, "z" * 2000]
    result = render(lines, 999.0)
    assert len(result) <= MAX_CHARS
    result_lines = result.splitlines()[1:]  # Alles außer Header
    # Jede Zeile sollte entweder
    #   1. das Trennzeichen sein, oder
    #   2. exakt eine der 3 Input-Zeilen sein (keine Partial-Cut)
    for line in result_lines:
        if line != "…":
            assert line in lines, f"Partial-Cut oder unbekannte Zeile entdeckt: {line[:50]}"


def test_render_marks_layer_two_drops_even_without_a_max_lines_cut() -> None:
    """Auch ohne MAX_LINES-Kappung (unter 8 Zeilen) muss die reine Zeichenkappung
    ihren Verlust markieren — sonst sieht `render()` nach vollständigem Verlauf aus,
    obwohl vorne etwas fehlt."""
    lines = ["y" * 2000] * 3
    result = render(lines, 999.0)
    result_lines = result.splitlines()[1:]
    assert result_lines[0] == "…"


def test_render_preserves_marker_when_dropping_content_lines() -> None:
    """Trennzeichen bleibt sichtbar, solange Inhaltszeilen vorhanden sind.

    Wenn die Zeichenzahl ein Budget überschreitet und wir bereits das
    Trennzeichen haben (von MAX_LINES truncation), wird die Inhaltszeile
    fallen gelassen, nicht das Trennzeichen selbst.
    """
    # Konstruktion: Zeilen mit erkennbarem Muster (unterscheidbar)
    # die eine … Zeile triggern (> MAX_LINES) plus zusammen über MAX_CHARS gehen
    lines = [f"Zeile {i}: " + "x" * 500 for i in range(MAX_LINES + 2)]
    result = render(lines, 999.0)

    assert len(result) <= MAX_CHARS
    result_lines = result.splitlines()[1:]  # Alles außer Header

    # Das Trennzeichen sollte immer noch vorhanden sein
    assert result_lines[0] == "…", (
        "Trennzeichen muss beim Fallen-Lassen von Inhalt erhalten bleiben"
    )

    # Nach dem Marker sollten maximal MAX_LINES Inhaltszeilen sein
    content_after_marker = result_lines[1:]
    assert len(content_after_marker) <= MAX_LINES

    # `lines[0]`/`lines[1]` sind schon durch die MAX_LINES-Kappung draußen — das
    # allein würde eine Prüfung auf ihre Abwesenheit trivial erfüllen, unabhängig
    # von der Zeichenkappung. Die Zeichenkappung muss zusätzlich `lines[2]`
    # (die älteste der MAX_LINES-Überlebenden) fallen lassen, während die
    # nächstälteste (`lines[3]`) erhalten bleibt.
    assert lines[2] not in content_after_marker, "Zeichenkappung hat lines[2] nicht fallen gelassen"
    assert lines[3] in content_after_marker


# ---------------------------------------------------------------------------
# StatusMessage
# ---------------------------------------------------------------------------


class FakeSink:
    """Stand-in für die Telegram-Seite: zeichnet auf, statt zu senden.

    `fail_send`/`fail_edit`/`fail_delete` lassen die jeweilige Operation werfen,
    damit die Tests belegen können, dass die Anzeige Fehler wegsteckt statt sie
    in einen laufenden Agent-Lauf zu tragen.
    """

    def __init__(
        self,
        fail_send: bool = False,
        fail_edit: bool = False,
        fail_delete: bool = False,
    ) -> None:
        self.sent: list[str] = []
        self.edited: list[str] = []
        self.deletes = 0
        # Öffentlich und mutable, damit Tests eine Operation mitten im Testlauf
        # kippen können (z. B. "der zweite edit-Versuch klappt wieder").
        self.fail_send = fail_send
        self.fail_edit = fail_edit
        self.fail_delete = fail_delete

    async def send(self, text: str) -> None:
        if self.fail_send:
            raise RuntimeError("send kaputt")
        self.sent.append(text)

    async def edit(self, text: str) -> None:
        if self.fail_edit:
            raise RuntimeError("edit kaputt")
        self.edited.append(text)

    async def delete(self) -> None:
        self.deletes += 1
        if self.fail_delete:
            raise RuntimeError("delete kaputt")


class FakeClock:
    """Steuerbare monotone Uhr, damit der Sekundenzähler prüfbar ist."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def test_first_refresh_shows_nothing() -> None:
    """Karenzzeit: kurze Läufe sollen den Chat gar nicht erst anfassen."""
    sink = FakeSink()
    status = StatusMessage(sink, clock=FakeClock())

    await status.refresh()

    assert sink.sent == []
    assert sink.edited == []


async def test_second_refresh_sends_once() -> None:
    sink = FakeSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)
    status.add("Vault aktualisiert")

    await status.refresh()
    clock.now = 4.0
    await status.refresh()

    assert sink.sent == ["🧠 arbeite… 4s\nVault aktualisiert"]
    assert sink.edited == []


async def test_later_refreshes_edit_instead_of_sending_again() -> None:
    sink = FakeSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)

    await status.refresh()
    clock.now = 4.0
    await status.refresh()
    clock.now = 8.0
    status.add("📊 frage Zustand <code>sensor.x</code> ab")
    await status.refresh()

    assert len(sink.sent) == 1
    assert sink.edited == ["🧠 arbeite… 8s\n📊 frage Zustand <code>sensor.x</code> ab"]


async def test_add_step_uses_the_label_mapping() -> None:
    sink = FakeSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)
    status.add_step(ToolStep("mcp__ha__get_state", {"entity_id": "sensor.x"}))

    await status.refresh()
    clock.now = 4.0
    await status.refresh()

    assert "📊 frage Zustand <code>sensor.x</code> ab" in sink.sent[0]


async def test_unchanged_text_is_not_edited_again() -> None:
    """Telegram lehnt ein edit ohne Änderung mit BadRequest ab."""
    sink = FakeSink()
    status = StatusMessage(sink, clock=FakeClock())  # Uhr steht

    await status.refresh()
    await status.refresh()
    await status.refresh()

    assert len(sink.sent) == 1
    assert sink.edited == []


async def test_failed_send_is_retried_on_the_next_tick() -> None:
    sink = FakeSink(fail_send=True)
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)

    await status.refresh()
    clock.now = 4.0
    await status.refresh()  # darf nicht werfen
    clock.now = 8.0
    await status.refresh()

    assert sink.sent == []
    assert sink.edited == [], "ohne erfolgreiches send darf nicht editiert werden"


async def test_failed_edit_does_not_raise() -> None:
    sink = FakeSink(fail_edit=True)
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)

    await status.refresh()
    clock.now = 4.0
    await status.refresh()
    clock.now = 8.0
    await status.refresh()  # darf nicht werfen

    assert len(sink.sent) == 1


async def test_clear_without_a_visible_message_is_a_noop() -> None:
    sink = FakeSink()
    status = StatusMessage(sink, clock=FakeClock())

    await status.clear()

    assert sink.deletes == 0
    assert sink.edited == []


async def test_clear_deletes_the_message() -> None:
    sink = FakeSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)
    await status.refresh()
    clock.now = 4.0
    await status.refresh()

    await status.clear()

    assert sink.deletes == 1


async def test_clear_falls_back_to_editing_when_delete_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = FakeSink(fail_delete=True)
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)
    await status.refresh()
    clock.now = 4.0
    await status.refresh()

    with caplog.at_level(logging.WARNING, logger="ha_claude_bridge.progress"):
        await status.clear()

    assert sink.edited == [DONE_MARKER]
    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_clear_with_both_operations_failing_only_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = FakeSink(fail_delete=True, fail_edit=True)
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)
    await status.refresh()
    clock.now = 4.0
    await status.refresh()

    with caplog.at_level(logging.ERROR, logger="ha_claude_bridge.progress"):
        await status.clear()  # darf nicht werfen

    assert any(r.levelname == "ERROR" for r in caplog.records)


async def test_second_clear_is_a_noop() -> None:
    """`dispatch` räumt vor der Antwort auf, `handle_text` nochmal im finally."""
    sink = FakeSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)
    await status.refresh()
    clock.now = 4.0
    await status.refresh()

    await status.clear()
    await status.clear()

    assert sink.deletes == 1


async def test_refresh_after_clear_does_not_resurrect_the_message() -> None:
    sink = FakeSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)
    await status.refresh()
    clock.now = 4.0
    await status.refresh()
    await status.clear()

    clock.now = 8.0
    await status.refresh()

    assert len(sink.sent) == 1
    assert sink.edited == []


async def test_refresh_survives_a_broken_render(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """`render()` muss innerhalb des `try` in `refresh()` liegen.

    Der Keepalive-Task treibt sowohl diesen `refresh()` als auch die
    Typing-Indikator an; eine Exception, die aus `refresh()` entkommt, würde
    also nicht nur die Statusnachricht, sondern auch das Tippen-Symbol
    mitreißen.
    """

    def broken_render(lines: object, elapsed: object) -> str:
        raise RuntimeError("render kaputt")

    monkeypatch.setattr("ha_claude_bridge.progress.render", broken_render)
    sink = FakeSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)

    await status.refresh()  # Karenzzeit, render() wird noch nicht gerufen
    clock.now = 4.0
    with caplog.at_level(logging.DEBUG, logger="ha_claude_bridge.progress"):
        await status.refresh()  # darf nicht werfen, obwohl render() kaputt ist

    assert sink.sent == []
    assert sink.edited == []
    assert any(r.levelname == "DEBUG" for r in caplog.records), (
        "der weggesteckte Fehler muss geloggt werden, sonst fällt ein entfernter Log-Aufruf nie auf"
    )


async def test_failed_edit_does_not_freeze_the_message_forever() -> None:
    """Ein fehlgeschlagenes edit darf `_last_text` nicht setzen.

    Sonst hielte der nächste Tick den (nie angekommenen) Stand für bereits
    angewendet und würde den Retry überspringen — die Nachricht bliebe nach
    einem einzelnen Netzwerk-Ruckler dauerhaft stehen.
    """
    sink = FakeSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)

    await status.refresh()  # Karenzzeit
    clock.now = 4.0
    await status.refresh()  # send() erfolgreich

    clock.now = 8.0
    sink.fail_edit = True
    await status.refresh()  # edit() schlägt fehl

    # Uhr bleibt bei 8.0: der gerenderte Text ist identisch zum letzten Versuch.
    # Nur wenn `_last_text` beim Fehlschlag NICHT gesetzt wurde, erkennt refresh()
    # das nicht als "unverändert" und versucht das edit erneut.
    sink.fail_edit = False
    await status.refresh()

    assert sink.edited == ["🧠 arbeite… 8s"]


class SlowSendSink:
    """Sink, deren `send()` erst zurückkehrt, wenn der Test es erlaubt.

    Simuliert den echten Telegram-Netzwerkaufruf, der `refresh()` für eine
    spürbare Zeit im `await` suspendiert — genau das Fenster, in dem sich
    `clear()` sonst dazwischendrängen könnte.
    """

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.edited: list[str] = []
        self.deletes = 0
        self.send_started = asyncio.Event()
        self.release_send = asyncio.Event()

    async def send(self, text: str) -> None:
        self.send_started.set()
        await self.release_send.wait()
        self.sent.append(text)

    async def edit(self, text: str) -> None:
        self.edited.append(text)

    async def delete(self) -> None:
        self.deletes += 1


async def test_refresh_and_clear_are_serialized_against_a_slow_send() -> None:
    """`refresh()` und `clear()` dürfen sich nicht verschränken.

    Ohne Lock kann `clear()` mitten in einem noch laufenden `send()` einsehen,
    dass `_visible` noch `False` ist, sich selbst über `_cleared` als erledigt
    markieren und zurückkehren, ohne den Sink anzufassen — bevor `send()`
    zurückkehrt und `_visible` doch noch auf `True` setzt. Übrig bliebe eine
    Nachricht, die wirklich im Chat steht, aber die niemand mehr löscht: genau
    die Leiche unter der Antwort, die diese Funktion verhindern soll.
    """
    sink = SlowSendSink()
    clock = FakeClock()
    status = StatusMessage(sink, clock=clock)

    await status.refresh()  # Karenzzeit
    clock.now = 4.0

    refresh_task = asyncio.ensure_future(status.refresh())
    await sink.send_started.wait()  # send() hat begonnen und wartet jetzt wirklich
    assert not refresh_task.done(), "refresh() sollte noch in send() hängen"

    clear_task = asyncio.ensure_future(status.clear())
    await asyncio.sleep(0)  # clear() eine Chance geben zu laufen — und am Lock zu blockieren
    assert not clear_task.done(), "clear() muss auf den Lock warten, nicht durchlaufen"

    sink.release_send.set()  # send() darf jetzt zurückkehren
    await refresh_task
    await clear_task

    assert sink.deletes == 1, "clear() darf sein Löschen nicht überspringen"
    # Die Leiche wäre: _visible weiterhin True, obwohl _cleared bereits True ist
    # und nichts mehr gelöscht wurde. Beides pinnen, nicht nur den Löschzähler.
    assert status._visible is False
    assert status._cleared is True


# --- Werkzeugnamen von Hermes Agent ---------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "payload", "expected"),
    [
        ("ha_get_state", {"entity_id": "sun.sun"}, "📊 frage Zustand <code>sun.sun</code> ab"),
        ("ha_call_service", {"entity_id": "light.flur"}, "⚡ schalte <code>light.flur</code>"),
        ("ha_list_entities", {"domain": "light"}, "🔍 suche Entities"),
        ("ha_list_services", {"domain": "light"}, "🔍 suche Aktionen"),
        (
            "mcp__homeassistant_mcp__get_history",
            {"entity_id": "sensor.x", "hours": 24},
            "📈 Historie <code>sensor.x</code>, 24 h",
        ),
        ("web_search", {"query": "Fronius Speicher"}, '🌐 suche im Web „Fronius Speicher"'),
        ("web_search", {}, "🌐 suche im Web"),
        ("web_extract", {"urls": ["https://example.org/a"]}, "🌐 lese Webseite"),
        (
            "read_file",
            {"path": "/b/Notizen/Wärmepumpe.md"},
            "📖 lese Notiz <code>Wärmepumpe.md</code>",
        ),
        ("write_file", {"path": "/b/Inbox/x.md"}, "📝 schreibe Notiz <code>x.md</code>"),
        (
            "patch",
            {"path": "/b/Journal/2026-10-10.md"},
            "📝 schreibe Notiz <code>2026-10-10.md</code>",
        ),
        ("search_files", {"pattern": "Filter"}, "🔍 suche im Vault"),
        ("terminal", {"command": "git push"}, "💻 führe Befehl aus"),
        ("memory", {"action": "add"}, "🧠 merke mir etwas"),
        ("session_search", {"query": "Filter"}, "🔍 durchsuche frühere Gespräche"),
        ("skill_view", {"name": "second-brain"}, "📚 lese Skill"),
        ("tool_describe", {"name": "ha_get_state"}, "🔧 schaue Werkzeug nach"),
        ("tool_search", {"query": "history"}, "🔧 schaue Werkzeug nach"),
    ],
)
def test_label_knows_hermes_tools(name: str, payload: dict[str, Any], expected: str) -> None:
    assert label(ToolStep(name=name, input=payload)) == expected
