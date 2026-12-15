"""Gefilterter Zugang zum Home-Assistant-MCP-Server.

Der HA-MCP-Server bietet 67 Werkzeuge an — Automations- und Scene-CRUD, Dashboards,
Config-Dateien, Backups, KNX. Deren Schemas wandern in den Prompt-Prefix und werden
bei **jeder** kalten Frage neu in den Prompt-Cache geschrieben. Gemessen: ~18.000
Tokens, die den Preis einer Frage von ~2 auf ~10 Cent heben.

Über Telegram wird davon fast nichts gebraucht: Werte lesen, Verläufe auswerten,
mal etwas schalten. Schreibende Arbeit an Automations, Scripten und Dashboards
passiert in Claude Desktop — das weiter **direkt** am Server hängt und alle 67
Werkzeuge sieht.

Deshalb hängt der Bot nicht am Server, sondern an einem In-Prozess-MCP-Server, der
beim Start die echte Werkzeugliste holt, sie auf die Allowlist reduziert und Aufrufe
unverändert weiterleitet. Kein zusätzlicher Container, kein zweiter Ausfallpunkt,
und keine kopierten Schemas: sie kommen vom Server, wir lassen nur weg.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server

from .config import Config

log = logging.getLogger(__name__)

# Sortiert, und das ist wichtig: Tool-Schemas stehen an Position 0 des Prompt-Prefix.
# Eine wechselnde Reihenfolge ändert den Cache-Key und macht jede Frage zum Miss.
#
# `call_service` ist der einzige schreibende Eintrag — damit werden Werte gesetzt und
# geschaltet. Alles darüber hinaus (Automations, Scripte, Scenes, Dashboards, Config)
# gehört bewusst nicht hierher.
TELEGRAM_TOOLS: tuple[str, ...] = (
    "batch_get_state",
    "call_service",
    "get_history",
    "get_logbook",
    "get_state",
    "get_statistics",
    "list_areas",
    "list_entities",
    "render_template",
    "search_entities",
)

SERVER_NAME = "ha"

Rpc = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class HaMcp:
    """Baut aus der Werkzeugliste des Servers einen reduzierten In-Prozess-Server."""

    def __init__(self, cfg: Config, rpc: Rpc) -> None:
        self._cfg = cfg
        self._rpc = rpc

    async def load(self, *, quiet: bool = False) -> list[SdkMcpTool[Any]] | None:
        """Die gefilterten Werkzeuge, oder None wenn der Filter nicht aufgebaut werden kann.

        None heißt für den Aufrufer: hänge den Server direkt an. Das ist teurer, aber
        ein Bot ohne Home-Assistant-Zugang wäre der schlechtere Tausch — deshalb ist
        jeder Fehlerpfad hier ein `None` mit Logeintrag, kein Abbruch.

        `quiet=True` schiebt diese Logeinträge auf DEBUG. Gedacht für Aufrufer, die es
        gleich noch einmal versuchen: beim gemeinsamen Start des Stacks ist Home
        Assistant ~45s später oben als dieser Container, ein Fehlschlag also der
        Normalfall und kein Zwischenfall. Auf WARNING mit `exc_info` legte jeder Versuch
        einen vollständigen Traceback ab. Ob überhaupt noch ein Versuch folgt, weiß nur
        der Aufrufer — deshalb entscheidet er über die Lautstärke, siehe
        `__main__._load_ha_tools`.
        """
        report = log.debug if quiet else log.warning
        try:
            listing = await self._rpc("tools/list", {})
        except Exception:
            report(
                "Werkzeugliste des HA-MCP-Servers nicht abrufbar — Server wird "
                "unfiltriert angehängt",
                exc_info=True,
            )
            return None

        raw = listing.get("tools") if isinstance(listing, Mapping) else None
        if not isinstance(raw, list):
            report("Werkzeugliste hat unerwartete Form: %r", listing)
            return None

        by_name = {
            entry["name"]: entry
            for entry in raw
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
        }
        tools = [self._build(by_name[name]) for name in TELEGRAM_TOOLS if name in by_name]
        if not tools:
            # Auch das ist beim Start wiederholbar: HA meldet seine Werkzeuge erst,
            # wenn die zugehörigen Integrationen geladen sind, und kann davor eine
            # leere oder unvollständige Liste liefern.
            report(
                "Kein Werkzeug der Allowlist im Server gefunden (angeboten: %s) — "
                "Server wird unfiltriert angehängt",
                sorted(by_name)[:10],
            )
            return None

        fehlend = [n for n in TELEGRAM_TOOLS if n not in by_name]
        if fehlend:
            # Kein Abbruch: der Bot kommt mit weniger Werkzeugen aus, aber es ist ein
            # Hinweis darauf, dass der Server umbenannt hat.
            log.info("Werkzeuge der Allowlist fehlen im Server: %s", fehlend)
        log.info("HA-MCP gefiltert: %d von %d Werkzeugen", len(tools), len(by_name))
        return tools

    def _build(self, entry: Mapping[str, Any]) -> SdkMcpTool[Any]:
        name = entry["name"]

        async def handler(args: Any) -> dict[str, Any]:
            """Leitet unverändert weiter.

            Fehler werden als Werkzeugfehler zurückgegeben, nicht geworfen: das Modell
            kann darauf umplanen, eine Exception würde den Lauf abbrechen und die
            Antwort kosten.
            """
            try:
                return await self._rpc(
                    "tools/call",
                    {"name": name, "arguments": args if isinstance(args, Mapping) else {}},
                )
            except Exception as exc:
                log.warning("HA-MCP-Aufruf %s fehlgeschlagen: %s", name, exc, exc_info=True)
                return {
                    "content": [
                        {"type": "text", "text": f"Werkzeug {name} nicht erreichbar: {exc}"}
                    ],
                    "isError": True,
                }

        return SdkMcpTool(
            name=name,
            description=str(entry.get("description") or name),
            # Direkt vom Server übernommen — kein Duplizieren, kein Auseinanderlaufen.
            input_schema=entry.get("inputSchema") or {"type": "object", "properties": {}},
            handler=handler,
        )


def http_rpc(cfg: Config) -> Rpc:
    """JSON-RPC über HTTP gegen den echten HA-MCP-Server.

    Der Server antwortet zustandslos — kein `initialize`-Handshake, keine Session-ID —
    also genügt ein POST pro Aufruf. `Accept` muss beide Typen nennen, sonst lehnt die
    Streamable-HTTP-Transportschicht die Anfrage ab.
    """
    import httpx

    url = cfg.mcp_url
    headers = {
        "Authorization": f"Bearer {cfg.ha_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }

    async def rpc(method: str, params: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(
                url,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise RuntimeError(f"HA-MCP meldet Fehler: {body['error']}")
        result = body.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"HA-MCP-Antwort ohne result: {body!r}")
        return result

    return rpc


def as_server(tools: list[SdkMcpTool[Any]]) -> McpSdkServerConfig:
    """Verpackt die gefilterten Werkzeuge als In-Prozess-Server unter dem Namen `ha`.

    Der Name muss `ha` bleiben: `ALLOWED_TOOLS` und die Label in `progress.py` hängen
    am Prefix `mcp__ha__`.
    """
    return create_sdk_mcp_server(name=SERVER_NAME, tools=tools)
