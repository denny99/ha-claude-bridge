"""Startpunkt: Konfiguration prüfen, Vault klonen, Bot pollen lassen."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from telegram.ext import Application

from .agent import AgentRunner
from .bot import Bridge
from .config import Config, ConfigError
from .ha_mcp import HaMcp, http_rpc
from .hermes import HermesRunner
from .vault_git import VaultGit

HEARTBEAT = Path("/tmp/ha-claude-bridge.alive")
HEARTBEAT_INTERVAL_SECONDS = 30.0
# 3 consecutive failures declare death. The count — not the clock — is what decides,
# because `_heartbeat` keeps refreshing the file while it is below this threshold.
#
# It did not always: the file used to be touched on success only, so the healthcheck's
# 120s staleness window ran from the last *successful* probe. Two failures already cost
# ~76s (two 30s sleeps plus the probes' own runtime — a `TimedOut` burns its full HTTP
# timeout before raising), and a slow third probe pushed the file past 120s. Docker
# marked the container unhealthy at two strikes, so the third one this constant promises
# was unreachable and the counter never got to have its say.
#
# Now the window can only start running once death has actually been declared, and the
# restart no longer depends on it at all — see `_on_startup`'s `on_death` wiring.
HEARTBEAT_FAILURE_THRESHOLD = 3
log = logging.getLogger("ha_claude_bridge")


# Home Assistant braucht nach einem gemeinsamen Neustart des Stacks rund 45s länger als
# dieser Container, bis es lauscht (gemessen: 43-44s bei fünf Neustarts). Der erste
# `tools/list`-Aufruf scheitert damit zuverlässig. Ein einzelner Versuch beim Start kostete
# deshalb den Werkzeugfilter für die gesamte Prozesslaufzeit — 67 statt 10 Schemas.
#
# Die Frist ist bewusst großzügig: ein kalter Boot des Pi (SD-Karte, Recorder-Migration)
# kann HA mehrere Minuten kosten, und die Wiederholung ist billig, weil sie in einem
# Hintergrund-Task läuft und niemanden aufhält.
HA_MCP_RETRY_SECONDS = 15.0
HA_MCP_RETRY_DEADLINE_SECONDS = 600.0


async def _always_ok() -> None:
    """Default probe: used only when no reachability check is wired in.

    Keeps `_heartbeat`'s signature backward-compatible for callers/tests that only
    care about the `is_alive` gate, without silently skipping the probe machinery.
    """
    return None


def _touch_heartbeat(path: Path, now: float) -> None:
    """Creates the file if needed, then stamps it with an explicit mtime.

    Using `os.utime` with an injectable clock (rather than bare `Path.touch()`,
    which always stamps the OS's current time) is what makes the "mtime advances
    across iterations" test deterministic without waiting on real wall-clock
    resolution.
    """
    path.touch(exist_ok=True)
    os.utime(path, (now, now))


async def _heartbeat(
    is_alive: Callable[[], bool],
    *,
    path: Path = HEARTBEAT,
    interval: float = HEARTBEAT_INTERVAL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.time,
    probe: Callable[[], Awaitable[object]] = _always_ok,
    on_death: Callable[[], None] | None = None,
) -> None:
    """Keeps `path` fresh only as long as the bot looks both started AND reachable.

    Two-tier check, cheapest first:
      1. `is_alive()` (wired to `_polling_alive`) — is the updater even started. Checked
         *after* the first touch, not before: PTB's `run_polling` runs `post_init` (where
         this loop gets scheduled) strictly before `Updater.start_polling`, so on the very
         first iteration the updater has not started yet and would report "not alive" if
         asked up front. Every iteration after that re-checks, so if the updater stops
         (or never started, e.g. bad token during bootstrap), this loop gives up instead
         of touching forever.
      2. `probe()` (wired to `bot.get_me()`) — an actual authenticated round-trip to the
         Telegram API. This is the load-bearing check: `Updater.running` alone is nearly
         useless as a liveness signal (see `_polling_alive`), so a successful `is_alive()`
         does not mean the bot can actually talk to Telegram. `get_me()` is the cheapest
         authenticated call Telegram offers — it confirms the token is still valid and the
         API is reachable, and unlike a "time since last handled message" signal, it does
         NOT go stale just because nobody has messaged the bot in a few hours. This bot is
         idle most of the day by design, so that distinction is the whole point of probing
         instead of watching traffic.

    A failed probe below `HEARTBEAT_FAILURE_THRESHOLD` logs a WARNING but still refreshes
    the file: it is a blip, not a death, and leaving the file to age would let the
    healthcheck's staleness window decide the question before the counter can (see the
    constant). After that many *consecutive* failures the loop logs at ERROR, calls
    `on_death` and stops touching the file for good.

    `on_death` is what actually ends the process — wired to `Application.stop_running` in
    `_on_startup`. Docker never restarts a merely `unhealthy` container, so without it a
    dead bridge would sit there flagged and idle forever. The now-stale file is only a
    backstop for the case where the process is too wedged to shut itself down.
    """
    consecutive_failures = 0
    while True:
        try:
            await probe()
        except Exception as exc:
            consecutive_failures += 1
            log.warning(
                "Heartbeat-Probe fehlgeschlagen (%s): %s [%d/%d aufeinanderfolgende Fehlschläge]",
                type(exc).__name__,
                exc,
                consecutive_failures,
                HEARTBEAT_FAILURE_THRESHOLD,
            )
            if consecutive_failures >= HEARTBEAT_FAILURE_THRESHOLD:
                log.error(
                    "Heartbeat dauerhaft gestoppt: Bridge gilt nach %d aufeinanderfolgenden "
                    "Fehlschlägen als tot",
                    consecutive_failures,
                )
                if on_death is not None:
                    on_death()
                return
            # Noch unter der Schwelle: ein Fehlversuch ist ein Aussetzer, kein Tod. Die
            # Datei bleibt frisch, damit der Healthcheck die Frage nicht vor dem Zähler
            # entscheidet.
            _touch_heartbeat(path, clock())
        else:
            consecutive_failures = 0
            _touch_heartbeat(path, clock())
        await sleep(interval)
        if not is_alive():
            log.warning("Heartbeat gestoppt: Polling läuft nicht mehr")
            return


async def _load_ha_tools(
    cfg: Config,
    runner: AgentRunner,
    *,
    interval: float = HA_MCP_RETRY_SECONDS,
    deadline: float = HA_MCP_RETRY_DEADLINE_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Holt die Werkzeugliste und wiederholt, bis Home Assistant antwortet.

    Läuft als Hintergrund-Task, nicht im `post_init`-Pfad: der Bot soll pollen, während
    HA noch hochfährt (siehe `_on_startup`). Gelingt der Aufbau später, greift er ab der
    nächsten Frage — `AgentRunner.build_options` liest die Serverkonfiguration pro Lauf,
    ein Neustart ist dafür nicht nötig.

    Bis zur Frist laufen die Versuche mit `quiet=True`, damit nicht jeder einzelne einen
    Traceback ins Log legt. Der letzte Versuch ist der laute: er darf den tatsächlichen
    Grund auf WARNING melden, denn danach bleibt es beim unfiltrierten Server.

    Rückgabewert ist der Erfolg, damit Tests und Aufrufer den Ausgang prüfen können,
    ohne in den Runner zu greifen.
    """
    # Einmal gebaut, nicht pro Versuch: der RPC-Aufrufer ist zustandslos, und ein
    # frisches Objekt je Runde verschleiert nur, dass hier dieselbe Gegenstelle
    # wiederholt befragt wird.
    mcp = HaMcp(cfg, http_rpc(cfg))
    started = clock()
    attempts = 0
    while True:
        attempts += 1
        last = clock() - started >= deadline
        tools = await mcp.load(quiet=not last)
        if tools is not None:
            runner.use_filtered_tools(tools)
            if attempts > 1:
                log.info("HA-MCP-Filter nach %d Versuchen aktiv", attempts)
            return True
        if last:
            log.warning(
                "HA-MCP-Werkzeugliste nach %d Versuchen nicht abrufbar — der Server "
                "bleibt unfiltriert angehängt (~3x Prefix-Kosten pro Frage). Grund "
                "steht in der Zeile darüber.",
                attempts,
            )
            return False
        await sleep(interval)


def _polling_alive(app: Application) -> bool:  # type: ignore[type-arg]
    """Cheapest possible first check: does the updater exist and think it's running.

    This is NOT a sufficient liveness signal on its own, and must not be read as
    catching network/auth failures in general. PTB 22.8's `start_polling` drives its
    fetch loop through `network_retry_loop(..., max_retries=-1, repeat_on_success=True)`,
    which retries `RetryAfter`, `TimedOut`, `TelegramError`, and `Forbidden` forever
    without ever clearing `Updater.running`. So a revoked token, a bot removed from its
    group, or a lost network connection can all leave `updater.running == True`
    indefinitely while the bot silently fetches nothing. This function only catches the
    updater never having started at all (e.g. bootstrap failing outright). `_heartbeat`
    treats it as a fast pre-check and backs it with an actual `bot.get_me()`
    reachability probe for everything else.
    """
    updater = app.updater
    return updater is not None and updater.running


def _build_runner(cfg: Config) -> AgentRunner | HermesRunner:
    """Hermes, wenn `HERMES_URL` gesetzt ist — sonst der eingebaute Claude-Agent (Rückfallebene)."""
    return HermesRunner(cfg) if cfg.hermes_enabled else AgentRunner(cfg)


async def _on_startup(
    app: Application,  # type: ignore[type-arg]
    vault: VaultGit,
    tasks: list[asyncio.Task[Any]],
    cfg: Config,
    runner: AgentRunner | HermesRunner,
) -> None:
    await vault.setup()
    # Die Werkzeugliste wird NICHT hier abgewartet. `post_init` läuft strikt vor
    # `start_polling`, ein `await` auf ein noch startendes Home Assistant hielte den Bot
    # also genau so lange taub — bei einem kalten Boot Minuten. Stattdessen ein eigener
    # Task, der wiederholt und den Filter nachträglich einsetzt.
    #
    # Mit Hermes entfällt das: Hermes hängt selbst am HA-MCP und filtert dort (tools.include).
    if isinstance(runner, AgentRunner):
        tasks.append(asyncio.create_task(_load_ha_tools(cfg, runner)))
    # Nicht `app.create_task`: PTB verwaltet nur Tasks, die *während* des Laufens erzeugt
    # werden, und `post_init` läuft davor. PTB warnt dort ("won't be automatically
    # awaited") und wartet den Task beim Herunterfahren nie ab. Also halten wir die
    # Referenz selbst und canceln sie in `_on_shutdown` — deterministischer Shutdown
    # statt eines Tasks, den niemand mehr besitzt.
    # `on_death` schließt die Kette, die vorher offen war: Docker startet einen bloß als
    # `unhealthy` markierten Container nie neu, und `restart: unless-stopped` reagiert auf
    # den *Exit* des Prozesses, nicht auf seinen Gesundheitszustand. Ein Autoheal-Sidecar
    # gibt es auf dem Host nicht. Ohne diese Zeile bliebe eine tote Bridge also ewig
    # markiert und untätig stehen — genau der Fall, für den der Heartbeat gebaut wurde.
    # `stop_running()` lässt `run_polling` in sein reguläres Herunterfahren laufen, also
    # inklusive Abschluss-Push des Vaults; erst danach endet der Prozess.
    tasks.append(
        asyncio.create_task(
            _heartbeat(
                lambda: _polling_alive(app),
                probe=app.bot.get_me,
                on_death=app.stop_running,
            )
        )
    )


async def _on_shutdown(
    app: Application,  # type: ignore[type-arg]
    vault: VaultGit,
    tasks: list[asyncio.Task[Any]],
) -> None:
    # Erst die eigenen Tasks stilllegen, dann pushen: der Heartbeat darf nicht
    # weiterlaufen, wenn der Abschluss-Push scheitert.
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Heartbeat-Task endete mit einem Fehler")
    tasks.clear()

    if not vault.ready:
        # Kein Repo unter VAULT_PATH — `setup()` ist gescheitert. Ein Push würde hier nur
        # einen zweiten Traceback erzeugen, der über der eigentlichen Ursache steht.
        log.info("Kein Abschluss-Push: Vault war nie einsatzbereit")
        return
    try:
        await vault.commit_and_push("Abschluss vor Shutdown")
    except Exception:
        log.exception("Abschließender Vault-Push fehlgeschlagen")


def main() -> None:
    try:
        cfg = Config.from_env(os.environ)
    except ConfigError as exc:
        print(f"Konfigurationsfehler: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    logging.basicConfig(
        level=cfg.log_level.upper(),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if cfg.anthropic_api_key:
        os.environ["ANTHROPIC_API_KEY"] = cfg.anthropic_api_key

    vault = VaultGit(cfg)
    runner = _build_runner(cfg)
    bridge = Bridge(cfg, runner, vault)
    app = bridge.build_application()
    # PTB 22.8: `post_init`/`post_shutdown` are plain instance attributes set by
    # `Application.__init__` (not properties), so assigning them after `build()`
    # works fine — no builder-only requirement here, contrary to what one might
    # assume from `Application.builder()` also offering `.post_init(...)`.
    owned_tasks: list[asyncio.Task[Any]] = []
    app.post_init = lambda a: _on_startup(a, vault, owned_tasks, cfg, runner)
    app.post_shutdown = lambda a: _on_shutdown(a, vault, owned_tasks)

    HEARTBEAT.touch()
    log.info(
        "Bridge startet, Backend %s, erlaubte Chats %s",
        f"Hermes {cfg.hermes_url}" if cfg.hermes_enabled else f"Claude {cfg.claude_model}",
        sorted(cfg.allowed_chat_ids),
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
