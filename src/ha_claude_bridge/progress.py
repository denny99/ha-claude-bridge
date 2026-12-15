"""Fortschrittsanzeige für laufende Agent-Läufe.

Übersetzt die Werkzeugereignisse aus `agent.py` in deutsche Chat-Zeilen und
verwaltet die eine Statusnachricht, die während eines Laufs mitwächst. Kennt
python-telegram-bot nicht: die drei Telegram-Operationen werden über das
`Sink`-Protokoll injiziert, damit die Zeit- und Zustandslogik ohne Telegram
testbar bleibt.
"""

from __future__ import annotations

import asyncio
import html
import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any, Protocol

from .agent import ToolStep
from .telegram_utils import TELEGRAM_LIMIT

log = logging.getLogger(__name__)


def _truncate_value(raw: str) -> str:
    """Kappet längere Werte auf MAX_VALUE_CHARS und markiert mit …."""
    if len(raw) <= MAX_VALUE_CHARS:
        return raw
    return raw[:MAX_VALUE_CHARS] + "…"


MCP_PREFIX = "mcp__ha__"
# Hermes Agent (HERMES_URL): MCP-Werkzeuge heißen dort nach dem Server in Hermes' config.yaml,
# die Werkzeuge seines homeassistant-Plugins tragen ein `ha_`-Präfix. Beides wird auf die
# Namen abgebildet, die `label` schon kennt.
MCP_PREFIXES = (MCP_PREFIX, "mcp__homeassistant_mcp__")
HERMES_ALIASES = {
    "ha_get_state": "get_state",
    "ha_call_service": "call_service",
    "ha_list_entities": "list_entities",
}
HEADER = "🧠 arbeite…"
MAX_LINES = 8
MAX_VALUE_CHARS = 120
# Headroom unter Telegrams Nachrichtenlimit, nicht bloß dieselbe Zahl zweimal
# hingeschrieben: ändert sich TELEGRAM_LIMIT, verschiebt sich MAX_CHARS automatisch mit.
MAX_CHARS = TELEGRAM_LIMIT - 196
DONE_MARKER = "✓ fertig"


def _text(payload: Mapping[str, Any], key: str) -> str | None:
    """Escapter, nicht-leerer String unter `key` — sonst None.

    Werte werden zuerst gekürzt, dann escapt, um Bruch von Escape-Sequenzen
    wie `&amp;` auszuschließen.
    """
    value = payload.get(key)
    if isinstance(value, str) and value.strip():
        stripped = value.strip()
        truncated = _truncate_value(stripped)
        return html.escape(truncated)
    return None


def _entities(payload: Mapping[str, Any]) -> list[str]:
    """Alle brauchbaren Entity-IDs, escapt. Deckt `entity_id` und `entity_ids` ab.

    Werte werden zuerst gekürzt, dann escapt, um Bruch von Escape-Sequenzen
    auszuschließen.
    """
    single = _text(payload, "entity_id")
    if single is not None:
        return [single]
    value = payload.get("entity_ids")
    if not isinstance(value, list):
        return []
    result = []
    for v in value:
        if isinstance(v, str) and v.strip():
            truncated = _truncate_value(v.strip())
            result.append(html.escape(truncated))
    return result


def _span(payload: Mapping[str, Any]) -> str | None:
    """Zeitraum als „24 h" oder „7 d", falls der Input einen hergibt."""
    for key, unit in (("hours", "h"), ("days", "d")):
        value = payload.get(key)
        # `bool` ist Subtyp von `int`: True würde sonst als „1 h" durchgehen.
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        # `math.isfinite` wandelt sein Argument zuerst in `float` um. Bei einem sehr
        # großen `int` (z. B. einer 400-stelligen Zahl aus Modell-JSON) scheitert das
        # mit `OverflowError`, bevor `isfinite` überhaupt urteilen kann. `int` in
        # Python ist beliebig groß und nie unendlich oder NaN, daher betrifft die
        # Prüfung nur den `float`-Fall — inf, -inf und nan.
        if isinstance(value, float) and not math.isfinite(value):
            continue
        if value > 0:
            # Wie jeder andere modellgelieferte Wert durch die Kappung, damit ein
            # astronomisch großer Wert (z. B. 1e308) keine ~300 Zeichen lange Zeile
            # erzeugt.
            return f"{_truncate_value(str(int(value)))} {unit}"
    return None


def _basename(payload: Mapping[str, Any]) -> str | None:
    """Nur der Dateiname, escapt. Der volle Pfad ist auf dem Handy nur Rauschen.

    Werte werden zuerst gekürzt, dann escapt, um Bruch von Escape-Sequenzen
    auszuschließen.
    """
    # `file_path` beim Claude Agent SDK, `path` bei Hermes' Datei-Werkzeugen.
    raw = payload.get("file_path", payload.get("path"))
    if not isinstance(raw, str) or not raw.strip():
        return None
    name = PurePosixPath(raw.strip()).name
    if not name:
        return None
    truncated = _truncate_value(name)
    return html.escape(truncated)


def label(step: ToolStep) -> str:
    """Eine Chat-Zeile für einen Werkzeugaufruf.

    Wirft nie: fehlt die erwartete Eingabe oder hat sie einen unerwarteten Typ,
    fällt die Zeile auf das Label ohne Argument zurück. Ein unerwartetes
    Tool-Schema ist ein Anzeigeproblem, kein Fehlerfall.
    """
    name = step.name
    for prefix in MCP_PREFIXES:
        name = name.removeprefix(prefix)
    name = HERMES_ALIASES.get(name, name)
    payload = step.input

    if name in ("search_entities", "list_entities"):
        query = _text(payload, "query")
        return f'🔍 suche Entities „{query}"' if query else "🔍 suche Entities"

    if name in ("get_state", "batch_get_state"):
        entities = _entities(payload)
        if len(entities) == 1:
            return f"📊 frage Zustand <code>{entities[0]}</code> ab"
        if len(entities) > 1:
            return f"📊 frage {len(entities)} Zustände ab"
        return "📊 frage Zustände ab"

    if name in ("get_history", "get_logbook", "get_statistics"):
        entities = _entities(payload)
        head = f"📈 Historie <code>{entities[0]}</code>" if entities else "📈 Historie"
        span = _span(payload)
        return f"{head}, {span}" if span else head

    if name == "call_service":
        entities = _entities(payload)
        return f"⚡ schalte <code>{entities[0]}</code>" if entities else "⚡ führe Aktion aus"

    if name == "Read":
        note = _basename(payload)
        return f"📖 lese Notiz <code>{note}</code>" if note else "📖 lese im Vault"

    if name in ("Write", "Edit"):
        note = _basename(payload)
        return f"📝 schreibe Notiz <code>{note}</code>" if note else "📝 schreibe im Vault"

    if name in ("Glob", "Grep", "search_files"):
        return "🔍 suche im Vault"

    # Hermes Agent
    if name == "read_file":
        note = _basename(payload)
        return f"📖 lese Notiz <code>{note}</code>" if note else "📖 lese im Vault"

    if name in ("write_file", "patch"):
        note = _basename(payload)
        return f"📝 schreibe Notiz <code>{note}</code>" if note else "📝 schreibe im Vault"

    if name == "ha_list_services":
        return "🔍 suche Aktionen"

    if name == "web_search":
        query = _text(payload, "query")
        return f'🌐 suche im Web „{query}"' if query else "🌐 suche im Web"

    if name == "web_extract":
        return "🌐 lese Webseite"

    if name == "terminal":
        return "💻 führe Befehl aus"

    if name == "memory":
        return "🧠 merke mir etwas"

    if name == "session_search":
        return "🔍 durchsuche frühere Gespräche"

    if name in ("skill_view", "skills_list"):
        return "📚 lese Skill"

    if name in ("tool_search", "tool_describe"):
        return "🔧 schaue Werkzeug nach"

    truncated_name = _truncate_value(name)
    return f"⚙️ <code>{html.escape(truncated_name)}</code>"


def render(lines: Sequence[str], elapsed: float) -> str:
    """Header mit Sekundenzähler plus die jüngsten `MAX_LINES` Schrittzeilen.

    Gekappt wird von vorn: die letzten Schritte sind die interessanten. Die
    führende `…`-Zeile macht sichtbar, dass oben etwas fehlt — sowohl bei der
    Zeilenkappung (MAX_LINES) als auch bei der Zeichenkappung weiter unten; beide
    Kappungsebenen markieren ihren Verlust gleich.

    `elapsed` wird als Differenz von monotonic-clock-Werten erwartet: immer
    endlich und nicht-negativ. Anders als bei `_span()` sind keine Wächterfunktionen
    gegen nicht-endliche Werte nötig — keine Eingabe eines Aufrufers kann das
    verletzen.

    Die Nachricht wird auch nach Zeichenzahl gekappt (MAX_CHARS < TELEGRAM_LIMIT), um
    Telegram-Grenzen einzuhalten. Dies geschieht durch Fallen lassen ganzer Zeilen
    von vorn, nie durch Partial-Cuts von Zeilen (um Tag-Bruch auszuschließen).
    """
    head = f"{HEADER} {int(elapsed)}s"

    # Alle Zeilen außer dem Header sammeln
    body = list(lines) if len(lines) <= MAX_LINES else ["…", *lines[-MAX_LINES:]]

    # Zeichenzahl-Kappung: Zeilen von vorne fallen lassen, bis wir unter dem Budget sind.
    # Das Trennzeichen bleibt sichtbar, solange es noch Inhalt gibt. Der Schleifenkopf
    # gibt immer zurück, sobald das Budget passt — bei leerem `body` besteht die
    # Nachricht dann nur noch aus `head`, der stets unter dem Budget liegt, also wird
    # die Schleife nie mit leerem `body` weiterlaufen.
    while True:
        full_text = "\n".join([head, *body])
        if len(full_text) <= MAX_CHARS:
            return full_text
        if body[0] != "…":
            # Älteste Inhaltszeile fallen lassen. War das Trennzeichen bislang nicht
            # gesetzt (MAX_LINES hat nicht gegriffen), muss diese Zeichenkappung ihren
            # eigenen Verlust genauso markieren wie die Zeilenkappung oben.
            body.pop(0)
            if not body or body[0] != "…":
                body.insert(0, "…")
        elif len(body) > 1:
            # Trennzeichen ist erste Zeile, danach kommt Inhalt: Inhalt fallen lassen (Index 1)
            body.pop(1)
        else:
            # Nur noch das Trennzeichen übrig: fallen lassen
            body.pop(0)


class Sink(Protocol):
    """Die drei Telegram-Operationen, die die Statusnachricht braucht.

    Absichtlich schmal: `progress.py` soll python-telegram-bot nicht importieren
    müssen, und die Tests sollen ohne Telegram auskommen.
    """

    async def send(self, text: str) -> None: ...
    async def edit(self, text: str) -> None: ...
    async def delete(self) -> None: ...


class StatusMessage:
    """Die eine Nachricht, die während eines Laufs mitwächst.

    Die Karenzzeit steckt im übersprungenen ersten `refresh()`: gerufen wird die
    Methode aus dem Keepalive-Tick, also erscheint die Nachricht frühestens beim
    zweiten Tick. Damit braucht es weder eine Karenz-Konstante noch eine eigene
    Drosselung der Editfrequenz — der Tickabstand ist beides.

    `refresh()` und `clear()` werfen nie. Fortschritt ist Kosmetik; ein Fehler
    hier darf weder den Keepalive-Task killen noch eine Antwort kosten.

    `_visible` und `_cleared` sind bewusst getrennte Flags: `_visible` sagt, ob
    die Nachricht aktuell auf dem Bildschirm steht (steuert send vs. edit),
    `_cleared` sagt, ob der Lauf beendet ist. Nach `clear()` ist `_visible`
    wieder `False` — ohne `_cleared` würde der nächste Keepalive-Tick das als
    „noch nie gesendet" lesen und die Nachricht erneut senden.

    `_lock` serialisiert `refresh()` und `clear()` gegeneinander, über den
    gesamten Sink-Aufruf hinweg. Ohne ihn kann `clear()` mitten in einem noch
    laufenden `send()` einsehen, dass `_visible` noch `False` ist, sich selbst
    als erledigt markieren und zurückkehren — bevor `send()` zurückkehrt und
    `_visible` doch noch auf `True` setzt. Übrig bliebe eine Nachricht, die
    wirklich im Chat steht, aber von niemandem mehr gelöscht wird, weil beide
    Methoden wegen `_cleared` beim nächsten Aufruf sofort zurückkehren. Der
    Lock schließt genau dieses Fenster: `clear()` wartet, bis `refresh()`
    fertig ist, und sieht danach den wahren Zustand von `_visible`.

    Cancellation ist damit unproblematisch: `asyncio.CancelledError` ist eine
    `BaseException`, kein `Exception`, entkommt also dem `except Exception` in
    `refresh()` und propagiert durch das `async with` nach außen — dessen
    `__aexit__` gibt den Lock dabei trotzdem frei. `handle_text` cancelt den
    Keepalive-Task und ruft danach `clear()` ein zweites Mal; das ist mit dem
    Lock unbedenklich, weil dieser zweite Aufruf dank `_cleared` ohnehin nur
    noch ein No-op ist.
    """

    def __init__(self, sink: Sink, clock: Callable[[], float] = time.monotonic) -> None:
        self._sink = sink
        self._clock = clock
        self._started = clock()
        self._lines: list[str] = []
        self._refreshes = 0
        self._visible = False
        self._cleared = False
        self._last_text: str | None = None
        self._lock = asyncio.Lock()

    def add(self, line: str) -> None:
        self._lines.append(line)

    def add_step(self, step: ToolStep) -> None:
        """Synchron, passend zu `StepCallback`: hier wird nur angehängt.

        Das Senden übernimmt der nächste `refresh()` aus dem Keepalive-Tick. So
        hält kein Telegram-Aufruf den SDK-Stream auf.
        """
        self.add(label(step))

    async def refresh(self) -> None:
        if self._cleared:
            return  # schneller Ausstieg ohne Lock: kein refresh() nach clear() darf sie zurückholen
        self._refreshes += 1
        if self._refreshes < 2:
            return  # Karenzzeit: der erste Tick zeigt nichts, Lock wird noch nicht gebraucht
        async with self._lock:
            if self._cleared:
                return  # clear() ist durchgelaufen, während wir auf den Lock gewartet haben
            try:
                text = render(self._lines, self._clock() - self._started)
                if text == self._last_text:
                    return  # Telegram lehnt ein edit ohne Änderung ab
                if self._visible:
                    await self._sink.edit(text)
                else:
                    await self._sink.send(text)
                    self._visible = True
                self._last_text = text
            except Exception:
                log.debug("Statusnachricht konnte nicht aktualisiert werden", exc_info=True)

    async def clear(self) -> None:
        if self._cleared:
            return  # zweiter Aufruf ist ein No-op: dispatch und handle_text rufen beide
        async with self._lock:
            if self._cleared:
                return  # doppelter Aufruf, oder ein wartendes refresh() war zuerst dran
            self._cleared = True
            if not self._visible:
                return
            self._visible = False
            try:
                await self._sink.delete()
                return
            except Exception:
                log.warning(
                    "Statusnachricht konnte nicht gelöscht werden, schreibe Abschluss",
                    exc_info=True,
                )
            try:
                await self._sink.edit(DONE_MARKER)
            except Exception:
                log.error(
                    "Statusnachricht konnte weder gelöscht noch editiert werden",
                    exc_info=True,
                )
