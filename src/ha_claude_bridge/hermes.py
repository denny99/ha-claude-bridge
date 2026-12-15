"""Hermes Agent als Backend: Schnittstelle wie `AgentRunner`, der Agent läuft aber woanders.

Mit gesetztem `HERMES_URL` beantwortet nicht mehr der eingebaute Claude-Agent die Fragen, sondern
Hermes Agent (Container `hermes` auf dem Pi) über seine OpenAI-kompatible Responses-API. Telegram
und HA Voice teilen sich damit ein Gedächtnis, dieselben Skills und denselben Vault — Hermes
pflegt den Vault selbst, die Bridge muss dann nicht mehr committen.

Gesprächszustand hält Hermes serverseitig: jede Anfrage nennt `conversation`, Hermes knüpft an die
letzte Antwort dieses Gesprächs an. Die Bridge merkt sich nur, welcher Schlüssel zu welchem
Chat/Topic gehört; `/reset` und der Ablauf nach `SESSION_TTL_MINUTES` wählen einfach einen neuen.

Doku: https://hermes-agent.nousresearch.com/docs/user-guide/features/api-server
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from typing import Any

import httpx

from .agent import FALLBACK_EMPTY, Conversation, StepCallback, ToolStep
from .config import Config

log = logging.getLogger(__name__)

INSTRUCTIONS_PATH = Path(__file__).parent / "prompts" / "hermes.md"

FALLBACK_ERROR = "Bei Hermes ist ein Fehler aufgetreten. Bitte versuch es gleich noch einmal."
FALLBACK_AUTH = "Hermes lehnt den API-Key der Bridge ab (HERMES_API_KEY prüfen)."
FALLBACK_BUSY = "Hermes ist gerade ausgelastet. Bitte versuch es gleich noch einmal."
FALLBACK_UNREACHABLE = "Hermes ist gerade nicht erreichbar."
FALLBACK_TIMEOUT = "Hermes hat zu lange gebraucht, ich habe abgebrochen."


class HermesRunner:
    def __init__(
        self,
        cfg: Config,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._transport = transport
        self._clock = clock
        self._instructions = INSTRUCTIONS_PATH.read_text(encoding="utf-8")
        # Pro Prozessstart neu: nach einem Neustart der Bridge beginnen die Gespräche frisch,
        # wie beim Claude-Agenten, dessen Sessions nur im Speicher lagen.
        self._boot = secrets.token_hex(3)
        self._generation: dict[Conversation, int] = {}
        self._last_seen: dict[Conversation, float] = {}

    # --- Sitzungen ---------------------------------------------------------------------------

    def _expired(self, conversation: Conversation) -> bool:
        seen = self._last_seen.get(conversation)
        return seen is None or self._clock() - seen > self._cfg.session_ttl_minutes * 60

    def _key(self, conversation: Conversation) -> str:
        if self._expired(conversation):
            if conversation in self._last_seen:
                log.info(
                    "Session für Chat %s, Topic %s abgelaufen", conversation[0], conversation[1]
                )
            self._new_generation(conversation)
        self._last_seen[conversation] = self._clock()
        chat_id, thread_id = conversation
        topic = "general" if thread_id is None else str(thread_id)
        return f"tg-{chat_id}-{topic}-{self._boot}-{self._generation[conversation]}"

    def _new_generation(self, conversation: Conversation) -> None:
        self._generation[conversation] = self._generation.get(conversation, 0) + 1
        self._last_seen.pop(conversation, None)

    def reset(self, conversation: Conversation) -> bool:
        had = not self._expired(conversation)
        self._new_generation(conversation)
        return had

    def active_sessions(self) -> int:
        return sum(1 for conversation in self._last_seen if not self._expired(conversation))

    # --- Lauf ------------------------------------------------------------------------------

    def _payload(self, conversation: Conversation, prompt: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": "hermes",
            "input": prompt,
            "instructions": self._instructions,
            "conversation": self._key(conversation),
            "stream": True,
        }
        if self._cfg.hermes_effort is not None:
            payload["model_options"] = {"reasoning_effort": self._cfg.hermes_effort}
        return payload

    async def run(
        self, conversation: Conversation, prompt: str, on_step: StepCallback | None = None
    ) -> str:
        payload = self._payload(conversation, prompt)
        headers = {
            "Authorization": f"Bearer {self._cfg.hermes_api_key}",
            "X-Hermes-Session-Key": f"telegram-{conversation[0]}",
            "Accept": "text/event-stream",
        }
        # `read` greift, wenn Hermes zu lange gar nichts schickt — solange der Agent arbeitet,
        # sendet er alle 10 s ein Keepalive. `HERMES_TIMEOUT_SECONDS` begrenzt den ganzen Lauf.
        timeout = httpx.Timeout(self._cfg.hermes_timeout_seconds, connect=10.0, read=120.0)
        try:
            async with (
                httpx.AsyncClient(transport=self._transport, timeout=timeout) as client,
                client.stream(
                    "POST", f"{self._cfg.hermes_url}/v1/responses", json=payload, headers=headers
                ) as resp,
            ):
                if resp.status_code >= 400:
                    body = (await resp.aread())[:300]
                    log.error("Hermes antwortet HTTP %s: %r", resp.status_code, body)
                    return {401: FALLBACK_AUTH, 429: FALLBACK_BUSY}.get(
                        resp.status_code, FALLBACK_ERROR
                    )
                return await self._collect(_events(resp.aiter_lines()), on_step)
        except httpx.TimeoutException:
            log.warning("Hermes-Lauf für Chat %s: Zeitüberschreitung", conversation[0])
            return FALLBACK_TIMEOUT
        except httpx.TransportError as exc:
            log.warning("Hermes nicht erreichbar: %s", exc)
            return FALLBACK_UNREACHABLE

    async def _collect(
        self, events: AsyncIterator[Mapping[str, Any]], on_step: StepCallback | None
    ) -> str:
        parts: list[str] = []
        async for event in events:
            kind = event.get("type")
            if kind == "response.output_text.delta":
                text = event.get("delta")
                if isinstance(text, str):
                    parts.append(text)
            elif kind == "response.output_item.added":
                item = event.get("item")
                if on_step is not None and isinstance(item, Mapping):
                    _report_step(item, on_step)
            elif kind == "response.completed":
                if not parts:
                    parts.append(_output_text(event.get("response")))
                break
            elif kind in ("response.failed", "response.incomplete", "error"):
                log.error("Hermes-Lauf fehlgeschlagen: %s", json.dumps(event)[:500])
                return FALLBACK_ERROR
        text = "".join(parts).strip()
        return text or FALLBACK_EMPTY


async def _events(lines: AsyncIterator[str]) -> AsyncIterator[Mapping[str, Any]]:
    """SSE-Zeilen → JSON-Events. Hermes schreibt `type` in jedes `data:`-Objekt."""
    async for line in lines:
        if not line.startswith("data:"):
            continue  # `event:`-Zeilen, Leerzeilen, `: keepalive`
        data = line.removeprefix("data:").strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(event, Mapping):
            yield event


def _report_step(item: Mapping[str, Any], on_step: StepCallback) -> None:
    """Meldet einen Werkzeugaufruf. Fortschritt ist Kosmetik und darf den Lauf nie abbrechen."""
    if item.get("type") != "function_call" or not isinstance(item.get("name"), str):
        return
    try:
        raw = json.loads(item.get("arguments") or "{}")
    except (json.JSONDecodeError, TypeError):
        raw = {}
    try:
        on_step(ToolStep(name=item["name"], input=raw if isinstance(raw, Mapping) else {}))
    except Exception:
        log.debug("Fortschrittsmeldung fehlgeschlagen", exc_info=True)


def _output_text(response: object) -> str:
    if not isinstance(response, Mapping):
        return ""
    texts = [
        content.get("text", "")
        for item in response.get("output") or []
        if isinstance(item, Mapping) and item.get("type") == "message"
        for content in item.get("content") or []
        if isinstance(content, Mapping) and content.get("type") == "output_text"
    ]
    return "".join(t for t in texts if isinstance(t, str))
