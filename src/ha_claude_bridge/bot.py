"""Telegram-Frontend."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, Protocol

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, RetryAfter
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from .agent import Conversation, StepCallback
from .config import Config
from .progress import StatusMessage
from .telegram_utils import split_message

log = logging.getLogger(__name__)

TYPING_INTERVAL_SECONDS = 4.0
Reply = Callable[[str], Awaitable[None]]


def _retry_after_seconds(exc: RetryAfter) -> float:
    """Liest `exc.retry_after` genau einmal und liefert die Wartezeit als Sekunden.

    PTB deprecatet das Attribut als `int`: aktuell liefert es Sekunden, künftig ein
    `datetime.timedelta` (per `PTB_TIMEDELTA`-Env-Var schon heute optional, hier aber
    bewusst nicht gesetzt — keine neue Env-Variable für dieses Projekt). Jeder Zugriff
    auf die noch-`int`-Variante löst PTBs `PTBDeprecationWarning` aus; ein einziges
    Lesen hier statt mehrfacher Zugriffe hält das auf eine Warnung pro Aufruf begrenzt
    und funktioniert unverändert, sobald PTB auf `timedelta` umstellt.
    """
    retry_after = exc.retry_after
    if isinstance(retry_after, timedelta):
        return retry_after.total_seconds()
    return float(retry_after)


class RunnerLike(Protocol):
    async def run(
        self, conversation: Conversation, prompt: str, on_step: StepCallback | None = None
    ) -> str: ...
    def reset(self, conversation: Conversation) -> bool: ...
    def active_sessions(self) -> int: ...


class VaultLike(Protocol):
    # Kein `enabled` mehr: die Statuszeilen hängen an den Rückgabewerten von `pull()`
    # und `has_changes()`, nicht am Konfigurationszustand. Ein deaktivierter Vault
    # liefert aus beiden `False` und ist damit vom Fall „aktiv, aber nichts zu tun"
    # nicht zu unterscheiden — genau richtig, denn die Anzeige soll Ergebnisse melden,
    # nicht Konfiguration.
    async def pull(self, *, force: bool = False) -> bool: ...
    async def has_changes(self) -> bool: ...
    async def commit_and_push(self, prompt: str) -> bool: ...
    async def status(self) -> str: ...


class _StatusSink:
    """Telegram-Seite der Statusnachricht.

    Hält die gesendete Nachricht, damit `StatusMessage` sie editieren und löschen
    kann, ohne python-telegram-bot zu kennen. Die Nachricht geht stumm raus:
    `disable_notification=True` erzeugt keinen Push, die Gruppe wird also nicht
    für jeden Zwischenstand geweckt.
    """

    def __init__(self, msg: Any) -> None:
        self._msg = msg
        self._sent: Any | None = None

    async def send(self, text: str) -> None:
        self._sent = await self._msg.reply_text(
            text, parse_mode=ParseMode.HTML, disable_notification=True
        )

    async def edit(self, text: str) -> None:
        if self._sent is not None:
            await self._sent.edit_text(text, parse_mode=ParseMode.HTML)

    async def delete(self) -> None:
        if self._sent is not None:
            await self._sent.delete()


class Bridge:
    def __init__(self, cfg: Config, runner: RunnerLike, vault: VaultLike) -> None:
        self._cfg = cfg
        self._runner = runner
        self._vault = vault
        self._locks: dict[int, asyncio.Lock] = {}
        # `pull()`/`commit_and_push()` operate on one shared git checkout on disk.
        # The per-chat lock in `_lock()` only serialises messages within a single
        # chat, so two different allowlisted chats dispatching concurrently could
        # otherwise interleave `git add`/`commit`/`push` against the same working
        # tree. This lock is instance-wide (one Bridge == one vault checkout) and
        # is always acquired *after* the per-chat lock, never the other way round,
        # so the two locks can never deadlock against each other.
        #
        # This only protects the git subprocesses, not the agent run in between:
        # `dispatch()` releases `_vault_lock` for the duration of `runner.run()`,
        # so while one chat's agent is writing files into the shared vault working
        # tree, a second allowlisted chat's `run()` could be doing the same at the
        # same time — nothing here stops their file writes from interleaving, only
        # their git operations. That is safe today only because deployment allows
        # exactly one allowlisted chat ID. If `TELEGRAM_ALLOWED_CHAT_IDS` is ever
        # given a second chat, this locking must be widened to hold `_vault_lock`
        # across the whole `runner.run()` call too (not restructured piecemeal —
        # see the review notes for this file), or the two chats' agents can sweep
        # up each other's half-written files via `commit_and_push()`'s `git add -A`.
        self._vault_lock = asyncio.Lock()
        self._started = time.monotonic()

    def is_allowed(self, chat_id: int) -> bool:
        return chat_id in self._cfg.allowed_chat_ids

    def should_handle(self, text: str) -> bool:
        """Slash-Commands gehören dem HA-Bot in derselben Gruppe — nur Freitext ist unserer."""
        return bool(text.strip()) and not text.lstrip().startswith("/")

    def _lock(self, chat_id: int) -> asyncio.Lock:
        return self._locks.setdefault(chat_id, asyncio.Lock())

    async def dispatch(
        self,
        chat_id: int,
        text: str,
        reply: Reply,
        status: StatusMessage | None = None,
        thread_id: int | None = None,
    ) -> None:
        if not self.is_allowed(chat_id):
            log.warning("Nachricht von nicht erlaubter Chat-ID %s verworfen", chat_id)
            return
        # Der Lock bleibt bewusst **pro Chat**, nicht pro Topic: `pull()` und
        # `commit_and_push()` arbeiten auf einem gemeinsamen Git-Checkout, und zwei
        # Topics sind derselbe Chat. Nur die Agent-Session wird pro Topic geführt —
        # getrennte Kontexte bei serialisierter Ausführung.
        async with self._lock(chat_id):
            try:
                async with self._vault_lock:
                    pulled = await self._vault.pull()
                if status is not None and pulled:
                    status.add("aktualisiere Vault")
                answer = await self._runner.run(
                    (chat_id, thread_id), text, status.add_step if status is not None else None
                )
                async with self._vault_lock:
                    # `has_changes()` und der Push laufen im selben Lock-Block: das
                    # hält zwei Chats' Git-Operationen davon ab, sich zu verschränken.
                    # Die Zeile wird vor `commit_and_push` hinzugefügt, nicht danach:
                    # der Push ist eine Netzoperation und damit oft der längste
                    # Einzelschritt. Erst danach gemeldet, wäre die Zeile im nächsten
                    # Atemzug wieder gelöscht und hätte nie jemand gesehen.
                    if status is not None and await self._vault.has_changes():
                        status.add("sichere Vault")
                    await self._vault.commit_and_push(text)
                # Der Status verschwindet vor der Antwort, damit die Antwort die
                # letzte Nachricht im Verlauf ist.
                if status is not None:
                    await status.clear()
                for part in split_message(answer):
                    await reply(part)
            except Exception:
                log.exception("Agent-Lauf für Chat %s fehlgeschlagen", chat_id)
                if status is not None:
                    await status.clear()
                await reply("Da ist was schiefgelaufen. Details stehen im Log.")
                return

    async def _keepalive_loop(
        self, bot: Any, chat_id: int, thread_id: int | None, status: StatusMessage
    ) -> None:
        """Ein Task für beides: Tipp-Indikator und Statusaktualisierung.

        Der Tickabstand ist gleichzeitig die Drosselung der Editfrequenz, ohne eine
        zweite Zeitachse. Das begrenzt nur die Edit-*Rate*; ein Telegram-429 kommt
        trotzdem vor, wenn ein anderer Prozess im selben Chat gleichzeitig sendet
        (siehe `_send_html`s `RetryAfter`-Behandlung für die Antwort selbst).
        `status.refresh()` wirft nie, deshalb steht hier kein `try`.

        Bewusst *ein* Task, nicht zwei: ein zweiter Task mit eigenem Timer für
        `status.refresh()` wäre eine zweite Zeitachse und würde genau die
        Flood-Limit-Drosselung wieder aufheben, die der gemeinsame Tickabstand
        oben herstellt. Das ist ein Design-Invariant, den kein Test erzwingt —
        von außen sind „ein Task, der beides tut" und „zwei Tasks im selben
        Intervall" ununterscheidbar, ein Test darauf wäre entweder gegen
        `asyncio.all_tasks()`-Zählungen brüchig oder könnte gar nicht scheitern.
        """
        while True:
            try:
                await bot.send_chat_action(
                    chat_id=chat_id, action=ChatAction.TYPING, message_thread_id=thread_id
                )
            except Exception:
                log.debug("send_chat_action fehlgeschlagen", exc_info=True)
            await status.refresh()
            await asyncio.sleep(TYPING_INTERVAL_SECONDS)

    async def handle_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None or msg.text is None or not self.should_handle(msg.text):
            return
        chat_id = msg.chat_id
        if not self.is_allowed(chat_id):
            log.warning("Nachricht von nicht erlaubter Chat-ID %s verworfen", chat_id)
            return

        status = StatusMessage(_StatusSink(msg))
        keepalive = asyncio.create_task(
            self._keepalive_loop(ctx.bot, chat_id, msg.message_thread_id, status)
        )
        try:
            await self.dispatch(
                chat_id, msg.text, self._reply_to(msg), status, msg.message_thread_id
            )
        finally:
            keepalive.cancel()
            # Zweites Aufräumen: `dispatch` löscht selbst, aber falls es auf
            # unerwartetem Weg verlassen wurde, bleibt hier keine Statusnachricht
            # stehen. Ein zweiter `clear()` ist ein No-op.
            await status.clear()

    def _reply_to(self, msg: Any) -> Reply:
        async def reply(text: str) -> None:
            await self._send_html(msg, text)

        return reply

    async def _reply_with_retry_after(self, msg: Any, text: str, **kwargs: Any) -> Any:
        """Sendet, wiederholt bei einem `RetryAfter` (Telegram-429) genau einmal.

        Es ist kein `AIORateLimiter` konfiguriert, also erreicht ein 429 sonst
        ungebremst `dispatch`s `except Exception` und kostet im schlimmsten Fall die
        Antwort, wenn auch der Fallback-Reply dort auf dasselbe Limit trifft. Ein
        einziger Retry nach der von Telegram vorgegebenen Wartezeit reicht für den
        Normalfall; hält das Limit danach noch an, propagiert der zweite Fehler wie
        jeder andere Netzwerkfehler weiter zur aufrufenden Fehlerbehandlung.
        """
        try:
            return await msg.reply_text(text, **kwargs)
        except RetryAfter as exc:
            wait = _retry_after_seconds(exc)
            log.warning(
                "Telegram-Flood-Limit erreicht (429), warte %.1fs und wiederhole einmal", wait
            )
            await asyncio.sleep(wait)
            return await msg.reply_text(text, **kwargs)

    async def _send_html(self, msg: Any, text: str) -> None:
        """Sendet `text` als Telegram-HTML, mit Rückfall auf Klartext bei Ablehnung.

        Das Modell wird auf eine kleine, erlaubte Menge an HTML-Tags festgelegt, kann
        aber trotzdem ein fehlerhaftes oder nicht unterstütztes Tag (oder ein nacktes
        `<`) liefern, was Telegram vollständig per `BadRequest` ablehnt. Die Antwort
        deshalb ganz zu verlieren wäre schlimmer als eine unformatierte Nachricht zu
        zeigen, daher wird bei `BadRequest` geloggt (gekürzt, damit der Prompt später
        verbessert werden kann) und derselbe Text ohne `parse_mode` erneut gesendet.

        `split_message` zerlegt bei 4096 Zeichen an Zeilenumbrüchen; ein Schnitt kann
        mitten in einem HTML-Tag oder zwischen öffnendem und schließendem Tag landen
        und einen unausgewogenen Happen erzeugen, den Telegram ebenfalls ablehnt. Wir
        bauen bewusst keinen tag-bewussten Splitter dafür — das wäre viel filigraner
        Code für einen Bot, dessen Antworten handygroß sein sollen. Dieser
        Pro-Happen-Rückfall begrenzt den Schaden schon auf „dieser eine Happen kommt
        unformatiert an", ein akzeptabler Kompromiss.

        `RetryAfter` (Telegrams 429) behandelt `_reply_with_retry_after` separat: eine
        Wartezeit, ein Retry, dann weiter wie jeder andere Fehler. Ohne konfigurierten
        `AIORateLimiter` hätte ein 429 sonst die Antwort gekostet — und der
        Keepalive-Tick, der während jedes länger laufenden Laufs regelmäßig
        `editMessageText` aufruft, macht das nicht mehr rein theoretisch.

        Nur `BadRequest` wird hier gefangen (und `RetryAfter` innerhalb von
        `_reply_with_retry_after`): ein Netzwerkfehler ist kein Formatierungsproblem
        und muss weiter zu `dispatch`s Fehlerbehandlung durchschlagen.
        """
        try:
            await self._reply_with_retry_after(msg, text, parse_mode=ParseMode.HTML)
            return
        except BadRequest:
            log.warning(
                "Telegram lehnte HTML-Formatierung ab, sende Klartext-Fallback: %s",
                text[:200],
            )
        try:
            await self._reply_with_retry_after(msg, text)
        except BadRequest:
            log.error("Klartext-Fallback wurde von Telegram ebenfalls abgelehnt: %s", text[:200])

    async def cmd_reset(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None or not self.is_allowed(msg.chat_id):
            return
        # Same per-chat lock as `dispatch()` (never the vault lock — see its
        # definition above): without it, a `/reset` landing while a run is in
        # flight for this chat gets applied immediately, then silently undone
        # once that run persists its (now stale) session id afterwards. Taking
        # the lock here forces the reset to land either strictly before the
        # run starts or strictly after it — and after its own persistence.
        async with self._lock(msg.chat_id):
            had = self._runner.reset((msg.chat_id, msg.message_thread_id))
        await self._send_html(msg, "Kontext verworfen." if had else "Es lief keine Session.")

    async def cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        if msg is None or not self.is_allowed(msg.chat_id):
            return
        uptime = int(time.monotonic() - self._started)
        ha = await self._probe_ha()
        vault = await self._vault.status()
        # Consistent with `_reply_to`/`cmd_reset`: every user-facing reply goes through
        # `_send_html`, sparingly using `<code>` for the technical model identifier.
        backend = (
            f"Backend: Hermes <code>{html.escape(self._cfg.hermes_url)}</code>"
            if self._cfg.hermes_enabled
            else f"Modell: <code>{html.escape(self._cfg.claude_model)}</code>"
        )
        await self._send_html(
            msg,
            f"{backend}\n"
            f"Uptime: {uptime // 3600}h {(uptime % 3600) // 60}m\n"
            f"HA: {ha}\n"
            f"Vault: {vault}\n"
            f"Aktive Sessions: {self._runner.active_sessions()}",
        )

    async def _probe_ha(self) -> str:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get(
                    f"{self._cfg.ha_url.rstrip('/')}/api/",
                    headers={"Authorization": f"Bearer {self._cfg.ha_token}"},
                )
            return "erreichbar" if r.status_code == 200 else f"HTTP {r.status_code}"
        except Exception as exc:
            return f"nicht erreichbar ({type(exc).__name__})"

    def build_application(self) -> Application:  # type: ignore[type-arg]
        app = Application.builder().token(self._cfg.telegram_bot_token).build()
        app.add_handler(CommandHandler("reset", self.cmd_reset))
        app.add_handler(CommandHandler("status", self.cmd_status))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_text))
        return app
