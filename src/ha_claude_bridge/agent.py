"""Agent-Loop über das Claude Agent SDK."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    McpServerConfig,
    ResultMessage,
    SdkMcpTool,
    SystemMessage,
    ToolUseBlock,
    query,
)

from .config import Config
from .ha_mcp import SERVER_NAME, as_server

log = logging.getLogger(__name__)

PROMPT_PATH = Path(__file__).parent / "prompts" / "system.md"

# Zwei verschiedene Schalter, die leicht verwechselt werden:
#
# `tools` bestimmt, welche Built-in-Tools der SDK **verfuegbar** sind — und damit,
# welche Schemas in den Kontext und in jeden Cache-Write wandern. Ohne diese Liste
# liefert die SDK ihren vollen Claude-Code-Werkzeugkasten mit: 26 Tools, darunter
# Cron*, Task*, Workflow, ScheduleWakeup, DesignSync, Worktrees. Gemessen kostet
# das 19.336 statt 5.812 Prefix-Tokens pro kalter Frage.
#
# `allowed_tools` ist dagegen nur die Berechtigung (CLI-Flag `--allowedTools`) und
# verkleinert den Kontext *nicht* — ein `mcp__ha__*` darin sperrt also nichts weg,
# es erlaubt nur.
BUILTIN_TOOLS = ["Read", "Write", "Edit", "Glob", "Grep"]
ALLOWED_TOOLS = ["mcp__ha__*", *BUILTIN_TOOLS]
DISALLOWED_TOOLS = ["Bash", "Agent", "WebSearch", "WebFetch"]

FALLBACK_EMPTY = "Ich habe dazu keine Antwort erzeugen können."
FALLBACK_ERROR = (
    "Bei der Verarbeitung ist ein Fehler aufgetreten. Bitte versuch es gleich noch einmal."
)
FALLBACK_BUDGET = (
    "Diese Frage hätte mehr gekostet als erlaubt, deshalb habe ich abgebrochen. "
    "Frag gern etwas gezielter noch einmal."
)
FALLBACK_MAX_TURNS = (
    "Ich habe das Schritt-Limit erreicht, ohne fertig zu werden. "
    "Frag gern etwas gezielter oder in kleineren Schritten noch einmal."
)


# Result-Subtypes, die eine eigene Erklaerung verdienen. Alles andere ist ein
# allgemeiner Fehler und bekommt FALLBACK_ERROR.
_ERROR_REPLIES = {
    "error_max_turns": FALLBACK_MAX_TURNS,
    "error_max_budget_usd": FALLBACK_BUDGET,
}


@dataclass(frozen=True, slots=True)
class ToolStep:
    """Ein Werkzeugaufruf des Agenten, wie er im SDK-Stream auftaucht.

    Rohdaten: Name und Eingabe, wie das Modell sie geschickt hat. Die Übersetzung
    in eine anzeigbare Zeile passiert in `progress.py` — dieses Modul kennt weder
    Telegram noch Deutsch.
    """

    name: str
    input: Mapping[str, Any]


StepCallback = Callable[[ToolStep], None]

# `(chat_id, message_thread_id)` — der Schlüssel eines Gesprächs.
#
# Ein Telegram-Forum-Topic ist **kein eigener Chat**: alle Topics einer Supergruppe
# teilen dieselbe `chat_id` und unterscheiden sich nur über die
# `message_thread_id`. Nur über die Chat-ID geschlüsselt wäre eine Frage im Topic
# „PV" die Fortsetzung des Gesprächs aus „Heizung" — inklusive dessen Verlauf, und
# ein `/reset` im einen Topic würde den Kontext des anderen mitnehmen.
#
# `None` steht für „General" und ist ein eigener Schlüssel, kein Platzhalter für
# „irgendein Topic".
Conversation = tuple[int, int | None]


class AgentRunner:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._sessions: dict[Conversation, tuple[str, float]] = {}
        self._filtered_tools: list[SdkMcpTool[Any]] | None = None

    def use_filtered_tools(self, tools: list[SdkMcpTool[Any]]) -> None:
        """Ersetzt den direkten HA-MCP-Server durch den gefilterten In-Prozess-Server.

        Wird beim Start aufgerufen, sobald `ha_mcp.HaMcp.load()` etwas geliefert hat.
        Eine leere Liste wird ignoriert: sie würde dem Agenten den Home-Assistant-
        Zugang komplett nehmen, was schlimmer wäre als die teuren 67 Schemas.
        """
        if tools:
            self._filtered_tools = tools

    def _mcp_servers(self) -> dict[str, McpServerConfig]:
        """Der gefilterte In-Prozess-Server, sonst der Server direkt.

        Der Name bleibt in beiden Fällen `ha` — `ALLOWED_TOOLS` und die Label in
        `progress.py` hängen am Prefix `mcp__ha__`.
        """
        if self._filtered_tools is not None:
            return {SERVER_NAME: as_server(self._filtered_tools)}
        return {
            SERVER_NAME: {
                "type": "http",
                "url": self._cfg.mcp_url,
                "headers": {"Authorization": f"Bearer {self._cfg.ha_token}"},
            }
        }

    def _live_session(self, conversation: Conversation) -> str | None:
        entry = self._sessions.get(conversation)
        if entry is None:
            return None
        session_id, last_seen = entry
        if time.monotonic() - last_seen > self._cfg.session_ttl_minutes * 60:
            del self._sessions[conversation]
            log.info("Session für Chat %s, Topic %s abgelaufen", conversation[0], conversation[1])
            return None
        return session_id

    def build_options(self, session_id: str | None) -> ClaudeAgentOptions:
        return ClaudeAgentOptions(
            model=self._cfg.claude_model,
            # Ohne `effort` laeuft die API auf `high`. Fuer Hausfragen ist das zu
            # teuer — die Stufe kommt deshalb aus der Konfiguration (Default
            # `medium`, Begruendung dort).
            effort=self._cfg.claude_effort,
            # Harte Obergrenze pro Lauf; `None` heisst kein Deckel. Ein Riss endet
            # als `error_max_budget_usd` und wird unten eigen gemeldet.
            max_budget_usd=self._cfg.max_budget_usd,
            system_prompt={"type": "file", "path": str(PROMPT_PATH)},
            cwd=self._cfg.vault_path,
            max_turns=self._cfg.max_turns,
            permission_mode="dontAsk",
            setting_sources=[],
            mcp_servers=self._mcp_servers(),
            tools=list(BUILTIN_TOOLS),
            allowed_tools=list(ALLOWED_TOOLS),
            disallowed_tools=list(DISALLOWED_TOOLS),
            resume=session_id,
        )

    def reset(self, conversation: Conversation) -> bool:
        return self._sessions.pop(conversation, None) is not None

    def active_sessions(self) -> int:
        return len(self._sessions)

    def _persist_session(self, conversation: Conversation, session_id: str) -> None:
        self._sessions[conversation] = (session_id, time.monotonic())

    def _report_steps(self, message: AssistantMessage, on_step: StepCallback) -> None:
        """Meldet jeden Werkzeugaufruf der Nachricht als `ToolStep`.

        Synchron und fehlertolerant: Fortschrittsanzeige ist Kosmetik, ein Fehler
        darin darf einen laufenden Agent-Lauf niemals abbrechen. `TextBlock` und
        `ThinkingBlock` werden bewusst ignoriert — die Zwischen-Prosa des Modells
        sprengt eine editierte Handy-Nachricht.
        """
        for block in message.content:
            if not isinstance(block, ToolUseBlock):
                continue
            raw = block.input
            step = ToolStep(name=block.name, input=raw if isinstance(raw, Mapping) else {})
            try:
                on_step(step)
            except Exception:
                log.debug("Fortschrittsmeldung fehlgeschlagen", exc_info=True)

    async def run(
        self, conversation: Conversation, prompt: str, on_step: StepCallback | None = None
    ) -> str:
        options = self.build_options(self._live_session(conversation))
        parts: list[str] = []
        error_reply: str | None = None

        async for message in query(prompt=prompt, options=options):
            if isinstance(message, SystemMessage) and message.subtype == "init":
                # Weakest available source for the session id (Finding 3): only
                # kept as a fallback in case the stream fails before a
                # ResultMessage arrives. Persisted immediately (Finding 1) so a
                # later transport error doesn't discard a brand-new session.
                candidate = message.data.get("session_id")
                if isinstance(candidate, str):
                    self._persist_session(conversation, candidate)
            elif isinstance(message, AssistantMessage):
                if on_step is not None:
                    self._report_steps(message, on_step)
            elif isinstance(message, ResultMessage):
                # ResultMessage.session_id is required and SDK-validated, so it
                # supersedes whatever the init message carried.
                self._persist_session(conversation, message.session_id)
                if message.is_error:
                    log.error(
                        "Claude-Lauf für Chat %s, Topic %s fehlgeschlagen: subtype=%s "
                        "errors=%s api_error_status=%s",
                        conversation[0],
                        conversation[1],
                        message.subtype,
                        message.errors,
                        message.api_error_status,
                    )
                    error_reply = _ERROR_REPLIES.get(message.subtype, FALLBACK_ERROR)
                elif isinstance(message.result, str):
                    parts.append(message.result)

        if error_reply is not None:
            return error_reply

        text = "\n".join(p for p in parts if p.strip())
        return text or FALLBACK_EMPTY
