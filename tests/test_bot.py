"""Tests for the Telegram frontend: allowlist, trigger rules, command routing."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, RetryAfter
from telegram.ext import ContextTypes

from ha_claude_bridge.agent import Conversation, StepCallback
from ha_claude_bridge.bot import Bridge, _retry_after_seconds, _StatusSink
from ha_claude_bridge.config import Config

BASE = {
    "TELEGRAM_BOT_TOKEN": "t",
    "TELEGRAM_ALLOWED_CHAT_IDS": "-123456789",
    "ANTHROPIC_API_KEY": "k",
    "HA_URL": "http://ha:8123",
    "HA_TOKEN": "h",
}

ALLOWED_CHAT_ID = -123456789
FOREIGN_CHAT_ID = 999


class FakeRunner:
    """Concrete stand-in for AgentRunner.

    `run_override`, rather than reassigning the bound `run` method after
    construction, lets tests simulate a failing agent run without triggering
    mypy's `method-assign` check and without needing the real class to be
    typed as anything other than itself.
    """

    def __init__(
        self,
        run_override: Callable[[int, str], Awaitable[str]] | None = None,
        reset_result: bool = True,
    ) -> None:
        # `calls` haelt die vollstaendige Conversation, nicht nur die Chat-ID: nur so
        # ist ueberhaupt beobachtbar, ob das Topic durchgereicht wurde.
        self.calls: list[tuple[Conversation, str]] = []
        self.on_steps: list[StepCallback | None] = []
        self.reset_calls: list[Conversation] = []
        self._run_override = run_override
        self._reset_result = reset_result

    async def run(
        self, conversation: Conversation, prompt: str, on_step: StepCallback | None = None
    ) -> str:
        self.calls.append((conversation, prompt))
        self.on_steps.append(on_step)
        if self._run_override is not None:
            return await self._run_override(conversation[0], prompt)
        return "antwort"

    def reset(self, conversation: Conversation) -> bool:
        self.reset_calls.append(conversation)
        return self._reset_result

    def active_sessions(self) -> int:
        return 0


class FakeVault:
    enabled = False

    async def pull(self, *, force: bool = False) -> bool:
        return False

    async def has_changes(self) -> bool:
        return False

    async def commit_and_push(self, prompt: str) -> bool:
        return False

    async def status(self) -> str:
        return "deaktiviert"


class SlowVault:
    """Records the order git ops start/finish in, so tests can prove they never interleave.

    `pull()`/`has_changes()` return `False` (nothing happened / clean tree), independent
    of `enabled` — this simulates the common "short-circuited, no changes" case.
    `EnabledActiveVault` below overrides both to simulate an active vault that actually
    did something, for the tests that need the status lines to appear.
    """

    enabled = False

    def __init__(self) -> None:
        self.events: list[str] = []

    async def pull(self, *, force: bool = False) -> bool:
        self.events.append("pull-start")
        await asyncio.sleep(0.01)
        self.events.append("pull-end")
        return False

    async def has_changes(self) -> bool:
        return False

    async def commit_and_push(self, prompt: str) -> bool:
        self.events.append("commit-start")
        await asyncio.sleep(0.01)
        self.events.append("commit-end")
        return True

    async def status(self) -> str:
        return "x"


class EnabledActiveVault(SlowVault):
    """Wie `SlowVault`, aber aktiviert und mit tatsächlicher Arbeit: `pull()` findet
    etwas und `has_changes()` meldet einen schmutzigen Baum — nur so haben die beiden
    Vault-Statuszeilen überhaupt eine Chance zu erscheinen."""

    enabled = True

    async def pull(self, *, force: bool = False) -> bool:
        await super().pull(force=force)
        return True

    async def has_changes(self) -> bool:
        return True


def make() -> Bridge:
    return Bridge(Config.from_env(BASE), FakeRunner(), FakeVault())


def make_with_runner() -> tuple[Bridge, FakeRunner]:
    runner = FakeRunner()
    return Bridge(Config.from_env(BASE), runner, FakeVault()), runner


def _collect(sink: list[str]) -> Callable[[str], Awaitable[None]]:
    async def reply(text: str) -> None:
        sink.append(text)

    return reply


@dataclass
class FakeSentMessage:
    """Was `reply_text` zurückgibt: die Nachricht, die der Status-Sink weiter bearbeitet.

    `events` ist die gemeinsame Zeitleiste mit der `FakeMessage`, aus der diese
    Nachricht entstand. Nur damit lässt sich belegen, dass der Status *vor* der
    Antwort verschwindet und nicht irgendwann danach.
    """

    text: str
    events: list[str] = field(default_factory=list)
    edits: list[str] = field(default_factory=list)
    edit_parse_modes: list[str | None] = field(default_factory=list)
    deleted: bool = False

    async def edit_text(self, text: str, parse_mode: str | None = None) -> None:
        self.edits.append(text)
        self.edit_parse_modes.append(parse_mode)
        self.events.append("status-edit")

    async def delete(self) -> None:
        self.deleted = True
        self.events.append("status-delete")


@dataclass
class FakeMessage:
    """Concrete stand-in for `telegram.Message`: only the attributes `Bridge` touches.

    `fail_html_for`/`fail_always_for` simulate Telegram's `BadRequest` on a `reply_text`
    call whose `text` is in the given set: `fail_html_for` only when attempted with
    `parse_mode` set (i.e. the HTML attempt), `fail_always_for` regardless of
    `parse_mode` (i.e. the plain-text retry fails too). `fail_exception` lets tests
    swap in a non-`BadRequest` error to prove it is not swallowed.

    `retry_after_once_for` raises `RetryAfter` on the first attempt for a matching
    `text`, then succeeds on the next — simulating a 429 that clears after the wait.
    `retry_after_always_for` keeps raising it every time, so tests can prove the
    single retry in `_reply_with_retry_after` does not loop forever.
    """

    chat_id: int
    text: str | None
    message_thread_id: int | None = None
    replies: list[str] = field(default_factory=list)
    reply_parse_modes: list[str | None] = field(default_factory=list)
    fail_html_for: frozenset[str] = frozenset()
    fail_always_for: frozenset[str] = frozenset()
    fail_exception: type[Exception] = BadRequest
    retry_after_once_for: frozenset[str] = frozenset()
    retry_after_always_for: frozenset[str] = frozenset()
    retry_after_seconds: int = 3
    silent_flags: list[bool] = field(default_factory=list)
    sent_messages: list[FakeSentMessage] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    _retry_after_used: set[str] = field(default_factory=set, repr=False)

    async def reply_text(
        self,
        text: str,
        parse_mode: str | None = None,
        disable_notification: bool | None = None,
    ) -> FakeSentMessage:
        self.reply_parse_modes.append(parse_mode)
        self.silent_flags.append(bool(disable_notification))
        if text in self.retry_after_always_for or (
            text in self.retry_after_once_for and text not in self._retry_after_used
        ):
            self._retry_after_used.add(text)
            raise RetryAfter(self.retry_after_seconds)
        if text in self.fail_always_for or (parse_mode is not None and text in self.fail_html_for):
            raise self.fail_exception("Telegram lehnt diese Nachricht ab")
        self.replies.append(text)
        self.events.append("status-send" if disable_notification else "reply")
        sent = FakeSentMessage(text=text, events=self.events)
        self.sent_messages.append(sent)
        return sent


@dataclass
class FakeUpdate:
    """Concrete stand-in for `telegram.Update`: only `effective_message`."""

    effective_message: FakeMessage | None


class FakeBot:
    """Concrete stand-in for the bot exposed on `ctx.bot`: only `send_chat_action`."""

    def __init__(self, raise_on_action: bool = False) -> None:
        self.action_calls: list[tuple[int, ChatAction]] = []
        self.action_thread_ids: list[int | None] = []
        self._raise = raise_on_action

    async def send_chat_action(
        self, chat_id: int, action: ChatAction, message_thread_id: int | None = None
    ) -> None:
        self.action_calls.append((chat_id, action))
        self.action_thread_ids.append(message_thread_id)
        if self._raise:
            raise RuntimeError("send_chat_action kaputt")


@dataclass
class FakeContext:
    """Concrete stand-in for `ContextTypes.DEFAULT_TYPE`: only `bot`."""

    bot: FakeBot


def _update(msg: FakeMessage | None) -> Update:
    """`Bridge` handlers are typed against `telegram.Update`; `cast` tells mypy to trust
    that the fake carries every attribute the handler actually reads (see FakeUpdate/
    FakeMessage above) instead of widening the handler signatures or the fakes to `Any`.
    """
    return cast(Update, FakeUpdate(effective_message=msg))


def _ctx(bot: FakeBot | None = None) -> ContextTypes.DEFAULT_TYPE:
    return cast("ContextTypes.DEFAULT_TYPE", FakeContext(bot=bot or FakeBot()))


def test_allowed_chat_passes() -> None:
    assert make().is_allowed(-123456789) is True


def test_foreign_chat_rejected() -> None:
    assert make().is_allowed(12345) is False


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Wie warm ist es im Wohnzimmer?", True),
        ("", False),
        ("   ", False),
        ("/nera_start", False),
        ("/status", False),
        ("/reset", False),
        ("/irgendwas@ha_bot", False),
        ("Preis/Leistung ist okay", True),
    ],
)
def test_trigger_rules(text: str, expected: bool) -> None:
    assert make().should_handle(text) is expected


async def test_foreign_chat_never_reaches_agent(caplog: pytest.LogCaptureFixture) -> None:
    bridge, runner = make_with_runner()
    with caplog.at_level(logging.WARNING):
        await bridge.dispatch(chat_id=999, text="hallo", reply=_collect([]))
    assert runner.calls == []
    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_allowed_chat_reaches_agent() -> None:
    bridge, runner = make_with_runner()
    sent: list[str] = []
    await bridge.dispatch(chat_id=-123456789, text="hallo", reply=_collect(sent))
    assert runner.calls == [((-123456789, None), "hallo")]
    assert sent == ["antwort"]


async def test_agent_error_is_reported_not_raised() -> None:
    async def boom(chat_id: int, prompt: str) -> str:
        raise RuntimeError("kaputt")

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=boom), FakeVault())
    sent: list[str] = []
    await bridge.dispatch(chat_id=-123456789, text="hallo", reply=_collect(sent))
    assert len(sent) == 1
    assert "schiefgelaufen" in sent[0]


async def test_vault_ops_are_serialized_across_chats() -> None:
    """Two different allowed chats dispatching concurrently must not interleave git ops.

    The per-chat lock in `Bridge` only serialises messages within one chat. `pull()`
    and `commit_and_push()` operate on a single shared git checkout, so a second,
    instance-wide lock must additionally serialise vault git operations across chats.
    """
    cfg = Config.from_env({**BASE, "TELEGRAM_ALLOWED_CHAT_IDS": "-123456789,555"})
    vault = SlowVault()
    bridge = Bridge(cfg, FakeRunner(), vault)

    await asyncio.gather(
        bridge.dispatch(chat_id=-123456789, text="a", reply=_collect([])),
        bridge.dispatch(chat_id=555, text="b", reply=_collect([])),
    )

    pairs = list(zip(vault.events[::2], vault.events[1::2], strict=True))
    assert len(pairs) == 4
    for start, end in pairs:
        kind = start.split("-", 1)[0]
        assert start == f"{kind}-start"
        assert end == f"{kind}-end"


# ---------------------------------------------------------------------------
# handle_text
# ---------------------------------------------------------------------------


async def test_handle_text_ordinary_text_runs_agent_and_replies() -> None:
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="Wie warm ist es im Wohnzimmer?")

    await bridge.handle_text(_update(msg), _ctx())

    assert runner.calls == [((ALLOWED_CHAT_ID, None), "Wie warm ist es im Wohnzimmer?")]
    assert msg.replies == ["antwort"]


@pytest.mark.parametrize("text", ["/nera_start", "/nera_start@ha_bot"])
async def test_handle_text_ignores_foreign_slash_command(text: str) -> None:
    """Slash commands belong to the other bot sharing the group; ours must stay silent."""
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text=text)

    await bridge.handle_text(_update(msg), _ctx())

    assert runner.calls == []
    assert msg.replies == []


async def test_handle_text_from_foreign_chat_stays_silent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=FOREIGN_CHAT_ID, text="hallo")

    with caplog.at_level(logging.WARNING):
        await bridge.handle_text(_update(msg), _ctx())

    assert runner.calls == []
    assert msg.replies == []
    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_handle_text_ignores_non_text_message() -> None:
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text=None)

    await bridge.handle_text(_update(msg), _ctx())

    assert runner.calls == []
    assert msg.replies == []


async def test_handle_text_ignores_update_without_message() -> None:
    bridge, runner = make_with_runner()

    await bridge.handle_text(_update(None), _ctx())

    assert runner.calls == []


async def test_handle_text_cancels_typing_task_after_run() -> None:
    bridge, _ = make_with_runner()
    before = asyncio.all_tasks()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())
    await asyncio.sleep(0)  # let the requested cancellation actually land

    leftover = asyncio.all_tasks() - before
    assert all(t.done() for t in leftover)


async def test_handle_text_cancels_typing_task_even_if_run_raises() -> None:
    async def boom(chat_id: int, prompt: str) -> str:
        raise RuntimeError("kaputt")

    runner = FakeRunner(run_override=boom)
    bridge = Bridge(Config.from_env(BASE), runner, FakeVault())
    before = asyncio.all_tasks()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())
    await asyncio.sleep(0)

    leftover = asyncio.all_tasks() - before
    assert all(t.done() for t in leftover)
    assert len(msg.replies) == 1
    assert "schiefgelaufen" in msg.replies[0]


async def test_handle_text_reply_survives_broken_typing_indicator() -> None:
    """A cosmetic `send_chat_action` failure must never cost the user their reply."""
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx(FakeBot(raise_on_action=True)))

    assert msg.replies == ["antwort"]


async def test_typing_indicator_goes_to_the_topic_the_question_came_from() -> None:
    """Die Gruppe ist ein Forum: ohne `message_thread_id` landet „tippt…" in „General"
    statt im Topic, in dem gefragt wurde."""

    async def slow_run(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0)  # an den Typing-Task abgeben, damit er laufen kann
        return "antwort"

    runner = FakeRunner(run_override=slow_run)
    bridge = Bridge(Config.from_env(BASE), runner, FakeVault())
    bot = FakeBot()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo", message_thread_id=42)

    await bridge.handle_text(_update(msg), _ctx(bot))

    assert bot.action_thread_ids == [42]


async def test_typing_indicator_without_topic_passes_no_thread_id() -> None:

    async def slow_run(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0)  # an den Typing-Task abgeben, damit er laufen kann
        return "antwort"

    runner = FakeRunner(run_override=slow_run)
    bridge = Bridge(Config.from_env(BASE), runner, FakeVault())
    bot = FakeBot()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx(bot))

    assert bot.action_thread_ids == [None]


# ---------------------------------------------------------------------------
# HTML formatting and BadRequest fallback
# ---------------------------------------------------------------------------


async def test_reply_is_sent_as_html() -> None:
    bridge, _ = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    assert msg.replies == ["antwort"]
    assert msg.reply_parse_modes == [ParseMode.HTML]


async def test_bad_request_on_html_falls_back_to_plain_text_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge, _ = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo", fail_html_for=frozenset({"antwort"}))

    with caplog.at_level(logging.WARNING):
        await bridge.handle_text(_update(msg), _ctx())

    assert msg.replies == ["antwort"]
    assert msg.reply_parse_modes == [ParseMode.HTML, None]
    assert any(r.levelname == "WARNING" for r in caplog.records)


async def test_bad_request_on_both_html_and_plain_retry_does_not_raise_or_loop(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge, _ = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo", fail_always_for=frozenset({"antwort"}))

    with caplog.at_level(logging.ERROR):
        await bridge.handle_text(_update(msg), _ctx())  # must not raise

    assert msg.replies == []
    assert msg.reply_parse_modes == [ParseMode.HTML, None]
    assert any(r.levelname == "ERROR" for r in caplog.records)


async def test_non_bad_request_send_error_propagates_to_dispatch_error_handling(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A network error while sending is not a formatting problem: it must still
    surface via dispatch's existing `except Exception` (German error message,
    logged), not be swallowed like `BadRequest` is."""
    bridge, _ = make_with_runner()
    msg = FakeMessage(
        chat_id=ALLOWED_CHAT_ID,
        text="hallo",
        fail_html_for=frozenset({"antwort"}),
        fail_exception=RuntimeError,
    )

    with caplog.at_level(logging.ERROR):
        await bridge.handle_text(_update(msg), _ctx())

    assert msg.replies == ["Da ist was schiefgelaufen. Details stehen im Log."]
    assert any(r.levelname == "ERROR" for r in caplog.records)


async def test_multi_part_reply_one_failing_chunk_others_still_formatted() -> None:
    """`split_message` can hand `_send_html` several chunks per answer; a `BadRequest`
    on one chunk must only degrade that chunk, not the ones sent before or after it."""
    chunk_a = "a" * 4090
    chunk_b = "b" * 100
    answer = f"{chunk_a}\n{chunk_b}"  # > 4096 chars, splits into exactly these two parts

    async def run(chat_id: int, prompt: str) -> str:
        return answer

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=run), FakeVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo", fail_html_for=frozenset({chunk_a}))

    await bridge.handle_text(_update(msg), _ctx())

    assert msg.replies == [chunk_a, chunk_b]
    assert msg.reply_parse_modes == [ParseMode.HTML, None, ParseMode.HTML]


# ---------------------------------------------------------------------------
# cmd_reset
# ---------------------------------------------------------------------------


async def test_cmd_reset_allowed_chat_with_active_session() -> None:
    bridge, runner = make_with_runner()  # FakeRunner.reset() defaults to True
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="/reset")

    await bridge.cmd_reset(_update(msg), _ctx())

    assert runner.reset_calls == [(ALLOWED_CHAT_ID, None)]
    assert msg.replies == ["Kontext verworfen."]


async def test_cmd_reset_allowed_chat_without_active_session() -> None:
    runner = FakeRunner(reset_result=False)
    bridge = Bridge(Config.from_env(BASE), runner, FakeVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="/reset")

    await bridge.cmd_reset(_update(msg), _ctx())

    assert msg.replies == ["Es lief keine Session."]


async def test_cmd_reset_foreign_chat_stays_silent() -> None:
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=FOREIGN_CHAT_ID, text="/reset")

    await bridge.cmd_reset(_update(msg), _ctx())

    assert runner.reset_calls == []
    assert msg.replies == []


class SessionRaceRunner:
    """Pins the Finding-3 race: the real `AgentRunner.run()` only writes its session id
    into storage *after* the (possibly slow) agent turn completes. If `cmd_reset` does
    not take the same per-chat lock as `dispatch`, a `/reset` that lands while a run is
    in flight for that chat gets silently overwritten once that run finishes.
    """

    def __init__(self, initial_session: str | None) -> None:
        self.session: str | None = initial_session

    async def run(
        self, conversation: Conversation, prompt: str, on_step: StepCallback | None = None
    ) -> str:
        await asyncio.sleep(0.02)  # simulate the agent turn still being in flight
        self.session = "new-session-id"
        return "antwort"

    def reset(self, conversation: Conversation) -> bool:
        had = self.session is not None
        self.session = None
        return had

    def active_sessions(self) -> int:
        return 1 if self.session else 0


async def test_cmd_reset_during_run_is_not_undone_by_the_run() -> None:
    runner = SessionRaceRunner(initial_session="old-session-id")
    bridge = Bridge(Config.from_env(BASE), runner, FakeVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="/reset")

    run_task = asyncio.create_task(
        bridge.dispatch(chat_id=ALLOWED_CHAT_ID, text="hallo", reply=_collect([]))
    )
    await asyncio.sleep(0)  # let dispatch acquire the per-chat lock and enter run()
    await bridge.cmd_reset(_update(msg), _ctx())
    await run_task

    assert runner.session is None, "reset must win even though a run was in flight"


# ---------------------------------------------------------------------------
# cmd_status
# ---------------------------------------------------------------------------


async def test_cmd_status_allowed_chat_reports_model_vault_and_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge, runner = make_with_runner()

    async def fake_probe() -> str:
        return "erreichbar"

    monkeypatch.setattr(bridge, "_probe_ha", fake_probe)
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="/status")

    await bridge.cmd_status(_update(msg), _ctx())

    assert len(msg.replies) == 1
    body = msg.replies[0]
    cfg = Config.from_env(BASE)
    assert cfg.claude_model in body
    assert "deaktiviert" in body  # FakeVault.status()
    assert "Aktive Sessions: 0" in body  # FakeRunner.active_sessions()


async def test_cmd_status_foreign_chat_stays_silent_and_skips_ha_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge, runner = make_with_runner()
    probed = False

    async def fake_probe() -> str:
        nonlocal probed
        probed = True
        return "erreichbar"

    monkeypatch.setattr(bridge, "_probe_ha", fake_probe)
    msg = FakeMessage(chat_id=FOREIGN_CHAT_ID, text="/status")

    await bridge.cmd_status(_update(msg), _ctx())

    assert msg.replies == []
    assert probed is False


async def test_cmd_status_uses_html_with_code_tag_around_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/reset` and `/status` are decided to go through the same `_send_html` path as
    ordinary replies, for consistency; `/status` sparingly uses `<code>` around the
    technical model identifier."""
    bridge, _ = make_with_runner()

    async def fake_probe() -> str:
        return "erreichbar"

    monkeypatch.setattr(bridge, "_probe_ha", fake_probe)
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="/status")

    await bridge.cmd_status(_update(msg), _ctx())

    assert msg.reply_parse_modes == [ParseMode.HTML]
    cfg = Config.from_env(BASE)
    assert f"<code>{cfg.claude_model}</code>" in msg.replies[0]


async def test_cmd_reset_uses_html_parse_mode() -> None:
    bridge, _ = make_with_runner()  # FakeRunner.reset() defaults to True
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="/reset")

    await bridge.cmd_reset(_update(msg), _ctx())

    assert msg.reply_parse_modes == [ParseMode.HTML]


# ---------------------------------------------------------------------------
# _probe_ha
# ---------------------------------------------------------------------------

PROBE_TOKEN = "super-secret-ha-token-must-never-leak"  # noqa: S105 -- test fixture, not a real secret


class FakeHttpResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class FakeAsyncClient:
    """Stand-in for `httpx.AsyncClient`. No test using this may reach the network."""

    def __init__(
        self,
        status_code: int | None = None,
        exc: Exception | None = None,
        **_: Any,
    ) -> None:
        self._status_code = status_code
        self._exc = exc
        self.sent_headers: dict[str, str] | None = None

    async def __aenter__(self) -> FakeAsyncClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def get(self, url: str, *, headers: dict[str, str]) -> FakeHttpResponse:
        self.sent_headers = headers
        if self._exc is not None:
            raise self._exc
        assert self._status_code is not None
        return FakeHttpResponse(self._status_code)


def _probe_bridge() -> Bridge:
    cfg = Config.from_env({**BASE, "HA_TOKEN": PROBE_TOKEN})
    return Bridge(cfg, FakeRunner(), FakeVault())


async def test_probe_ha_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", partial(FakeAsyncClient, status_code=200))

    result = await _probe_bridge()._probe_ha()

    assert result == "erreichbar"
    assert PROBE_TOKEN not in result


async def test_probe_ha_non_200(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", partial(FakeAsyncClient, status_code=503))

    result = await _probe_bridge()._probe_ha()

    assert result == "HTTP 503"
    assert PROBE_TOKEN not in result


async def test_probe_ha_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        httpx, "AsyncClient", partial(FakeAsyncClient, exc=RuntimeError("connection kaputt"))
    )

    result = await _probe_bridge()._probe_ha()

    assert "nicht erreichbar" in result
    assert "RuntimeError" in result
    assert PROBE_TOKEN not in result


# ---------------------------------------------------------------------------
# Fortschrittsanzeige
# ---------------------------------------------------------------------------


async def test_quick_run_shows_no_status_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """Karenzzeit: bei einem Lauf, der vor dem zweiten Tick fertig ist, bleibt der
    Chat unberührt — nur Frage und Antwort.

    Der Lauf muss echte await-Punkte haben, sonst kommt der Keepalive-Task nie an
    die Reihe und der Test wäre auch bei kaputter Karenzzeit grün. Mit einem Tick
    von 50 ms und einem Lauf von ~1 ms fällt die Antwort garantiert zwischen den
    ersten und den zweiten Tick.
    """
    monkeypatch.setattr("ha_claude_bridge.bot.TYPING_INTERVAL_SECONDS", 0.05)

    async def quick(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0.001)
        return "antwort"

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=quick), FakeVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    # `sent_messages` erfasst jeden `reply_text`-Aufruf, auch den der Antwort selbst
    # (siehe `FakeMessage.reply_text`) — „nichts erscheint" heißt hier: kein
    # zusätzlicher, stiller Statuseintrag vor dem einen Antwort-Eintrag.
    assert len(msg.sent_messages) == 1, "vor dem zweiten Tick darf nichts erscheinen"
    assert msg.replies == ["antwort"]
    assert msg.silent_flags == [False], "die Antwort selbst muss benachrichtigen"


async def test_status_message_is_sent_silently_and_removed_before_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Der Status erscheint stumm (kein Push für die Gruppe) und ist wieder weg,
    bevor die Antwort kommt — die Antwort ist die letzte Nachricht im Verlauf."""
    monkeypatch.setattr("ha_claude_bridge.bot.TYPING_INTERVAL_SECONDS", 0.001)

    async def slow(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0.05)  # lange genug für mehrere Ticks
        return "antwort"

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=slow), FakeVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    status = msg.sent_messages[0]
    assert status.text.startswith("🧠 arbeite…")
    assert msg.silent_flags[0] is True, "der Status darf niemanden benachrichtigen"
    assert status.deleted is True
    assert msg.replies[-1] == "antwort"
    assert msg.silent_flags[-1] is False


async def test_status_disappears_before_the_answer_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reihenfolge, nicht nur Endzustand: die Antwort muss die letzte Nachricht im
    Verlauf sein. Würde erst geantwortet und dann aufgeräumt, stünde die
    Statusleiche unter der Antwort."""
    monkeypatch.setattr("ha_claude_bridge.bot.TYPING_INTERVAL_SECONDS", 0.001)

    async def slow(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0.05)
        return "antwort"

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=slow), FakeVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    assert msg.events.index("status-delete") < msg.events.index("reply")
    assert msg.events[-1] == "reply"


async def test_status_message_is_removed_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ha_claude_bridge.bot.TYPING_INTERVAL_SECONDS", 0.001)

    async def slow_boom(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0.05)
        raise RuntimeError("kaputt")

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=slow_boom), FakeVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    assert msg.sent_messages[0].deleted is True
    assert "schiefgelaufen" in msg.replies[-1]


async def test_dispatch_hands_the_step_callback_to_the_runner() -> None:
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    assert runner.on_steps[0] is not None, "ohne Callback meldet der Lauf keine Schritte"


async def test_dispatch_without_status_still_works() -> None:
    """`dispatch` wird auch direkt aufgerufen (Tests, künftige Aufrufer)."""
    bridge, runner = make_with_runner()
    sent: list[str] = []

    await bridge.dispatch(chat_id=ALLOWED_CHAT_ID, text="hallo", reply=_collect(sent))

    assert sent == ["antwort"]
    assert runner.on_steps == [None]


async def test_vault_phases_appear_when_the_vault_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ein Vault, der tatsächlich pullt (`pull()` -> `True`) und Änderungen hat
    (`has_changes()` -> `True`), gehört „aktualisiere Vault" in den Status.

    Die andere Hälfte — dass die Zeile fehlt, wenn nichts davon zutrifft — deckt
    `test_vault_phases_are_absent_without_a_vault` ab; dieser Test allein bewies
    das trotz seines früheren Namens nicht.
    """
    monkeypatch.setattr("ha_claude_bridge.bot.TYPING_INTERVAL_SECONDS", 0.001)

    async def slow(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0.05)
        return "antwort"

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=slow), EnabledActiveVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    shown = msg.sent_messages[0].text + "\n".join(msg.sent_messages[0].edits)
    assert "aktualisiere Vault" in shown


async def test_vault_phases_are_absent_without_a_vault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ein deaktivierter Vault liefert `pull()` -> `False` und `has_changes()` ->
    `False` (`SlowVault` simuliert das mit `enabled = False`) — beide Zeilen sind
    an diese Rückgabewerte gekoppelt, nicht mehr an `.enabled` selbst. Das ist die
    negative Hälfte, die `test_vault_phases_appear_when_the_vault_is_enabled` nicht
    abdeckt: der bloße Wegfall der Gating-Bedingung in `dispatch` lässt jenen Test
    unberührt, weil er nie einen Vault ohne Ergebnis durchspielt."""
    monkeypatch.setattr("ha_claude_bridge.bot.TYPING_INTERVAL_SECONDS", 0.001)

    async def slow(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0.05)
        return "antwort"

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=slow), SlowVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    shown = msg.sent_messages[0].text + "\n".join(msg.sent_messages[0].edits)
    assert "aktualisiere Vault" not in shown
    assert "sichere Vault" not in shown


async def test_vault_phases_are_absent_when_enabled_but_nothing_happened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Die neu erreichbare Lücke: ein aktivierter Vault, dessen `pull()` im Cooldown
    kurzschließt (`False`) und dessen Baum sauber ist (`has_changes()` -> `False`),
    darf keine der beiden Zeilen zeigen — sonst behauptet der Status Arbeit, die nie
    geschah, obwohl der Vault durchaus konfiguriert ist."""
    monkeypatch.setattr("ha_claude_bridge.bot.TYPING_INTERVAL_SECONDS", 0.001)

    class EnabledButIdleVault(SlowVault):
        enabled = True

    async def slow(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0.05)
        return "antwort"

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=slow), EnabledButIdleVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    shown = msg.sent_messages[0].text + "\n".join(msg.sent_messages[0].edits)
    assert "aktualisiere Vault" not in shown
    assert "sichere Vault" not in shown


class SlowCommitVault:
    """Vault, dessen `commit_and_push` lange genug dauert, damit garantiert ein
    Keepalive-Tick währenddessen feuert.

    Nur so lässt sich beobachten, ob „sichere Vault" vor dem Push hinzugefügt
    wurde (dann sichtbar) oder danach (dann hinzugefügt und im nächsten Atemzug
    von `clear()` wieder gelöscht, ohne dass je ein Tick sie gerendert hätte).
    `enabled = True` und `has_changes() = True`, weil die Vault-Phasenzeile sonst
    gar nicht erst entsteht.
    """

    enabled = True

    async def pull(self, *, force: bool = False) -> bool:
        return False

    async def has_changes(self) -> bool:
        return True

    async def commit_and_push(self, prompt: str) -> bool:
        # 0.02 s bei einem auf 0.001 s gepatchten Tick — 20-facher Sicherheitsabstand,
        # damit mehrere Ticks sicher hineinfallen und der Test nicht von Scheduling
        # abhängt.
        await asyncio.sleep(0.02)
        return True

    async def status(self) -> str:
        return "x"


async def test_sichere_vault_line_is_visible_during_the_push(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """„sichere Vault" wird *vor* `commit_and_push` hinzugefügt, nicht danach — nur
    so hat ein Keepalive-Tick während des Pushs überhaupt eine Chance, sie zu
    rendern. Käme die Zeile erst nach `commit_and_push`, würde sie im selben
    Atemzug von `status.clear()` wieder entfernt, ohne dass je ein Tick sie
    gezeigt hätte — kein bestehender Test hätte das bemerkt."""
    monkeypatch.setattr("ha_claude_bridge.bot.TYPING_INTERVAL_SECONDS", 0.001)

    async def slow(chat_id: int, prompt: str) -> str:
        await asyncio.sleep(0.02)  # lang genug für mehrere Ticks vor dem Push
        return "antwort"

    bridge = Bridge(Config.from_env(BASE), FakeRunner(run_override=slow), SlowCommitVault())
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")

    await bridge.handle_text(_update(msg), _ctx())

    shown = msg.sent_messages[0].text + "\n".join(msg.sent_messages[0].edits)
    assert "sichere Vault" in shown


# ---------------------------------------------------------------------------
# _StatusSink
# ---------------------------------------------------------------------------


async def test_status_sink_sends_and_edits_as_html() -> None:
    """`_StatusSink` ist die einzige neue Klasse ohne eigene Abdeckung und die
    einzige Stelle, an der der HTML-Vertrag der Fortschrittsanzeige auf Telegram
    trifft: fehlt `parse_mode` bei `send()` oder `edit()`, rendert im echten Chat
    `<code>sensor.pv_leistung</code>` als Klartext für die gesamte Laufzeit."""
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="hallo")
    sink = _StatusSink(msg)

    await sink.send("🧠 arbeite… 4s")
    await sink.edit("🧠 arbeite… 8s\n📊 frage Zustand <code>sensor.x</code> ab")

    assert msg.reply_parse_modes == [ParseMode.HTML]
    assert msg.sent_messages[0].edit_parse_modes == [ParseMode.HTML]


# ---------------------------------------------------------------------------
# RetryAfter (Telegram-429) beim Senden der Antwort
# ---------------------------------------------------------------------------


async def test_retry_after_on_the_answer_is_retried_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ein einzelner 429 auf die Antwort darf sie nicht kosten: `_send_html` wartet
    die von Telegram vorgegebene Zeit ab und wiederholt genau einmal."""
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("ha_claude_bridge.bot.asyncio.sleep", fake_sleep)
    bridge, _ = make_with_runner()
    msg = FakeMessage(
        chat_id=ALLOWED_CHAT_ID,
        text="hallo",
        retry_after_once_for=frozenset({"antwort"}),
        retry_after_seconds=3,
    )

    await bridge._send_html(msg, "antwort")

    assert msg.replies == ["antwort"]
    assert sleeps == [3.0]


async def test_retry_after_persisting_propagates_to_dispatch_error_handling(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hält das Flood-Limit auch nach dem einen Retry noch an, darf `_send_html`
    nicht endlos weiterversuchen — der Fehler muss wie jeder andere Netzwerkfehler
    zu `dispatch`s Fehlerbehandlung durchschlagen, statt die Antwort zu verschlucken.

    `retry_after_seconds=0` hält den einen tatsächlich ausgeführten Retry-Sleep bei
    null, ohne `asyncio.sleep` patchen zu müssen — das spart den sonst nötigen
    globalen Patch, der mit dem Keepalive-Task in `handle_text` interferieren könnte.
    """
    bridge, _ = make_with_runner()
    msg = FakeMessage(
        chat_id=ALLOWED_CHAT_ID,
        text="hallo",
        retry_after_always_for=frozenset({"antwort"}),
        retry_after_seconds=0,
    )

    with caplog.at_level(logging.ERROR):
        await bridge.handle_text(_update(msg), _ctx())

    assert msg.replies == ["Da ist was schiefgelaufen. Details stehen im Log."]
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_retry_after_seconds_reads_the_current_int_type() -> None:
    """Die installierte PTB-Version liefert `retry_after` noch als `int` (Sekunden),
    solange die env var `PTB_TIMEDELTA` nicht gesetzt ist -- die dieses Projekt bewusst
    nicht setzt, siehe Global Constraints (keine neuen Env-Variablen)."""
    assert _retry_after_seconds(RetryAfter(3)) == 3.0


def test_retry_after_seconds_reads_the_future_timedelta_type() -> None:
    """Pinnt den Pfad, den die installierte PTB-Version nie live erzeugt: sobald PTB
    `retry_after` auf `datetime.timedelta` umstellt (angekündigt für eine künftige
    Major-Version), muss `_retry_after_seconds` weiterhin die richtige Sekundenzahl
    liefern. Ohne diesen Test würde ein Upgrade genau die Regression aus Finding 5
    unbemerkt zurückbringen: `asyncio.sleep(timedelta)` wirft `TypeError`, und zwar
    innerhalb des `except`-Zweigs, der die Antwort eigentlich retten soll.

    Da sich die installierte PTB-Version nicht dazu bringen lässt, `retry_after` als
    `timedelta` auszugeben, wird hier ein minimaler Stand-in mit genau diesem Attribut
    verwendet statt eines echten `RetryAfter` -- `_retry_after_seconds` liest nur
    `.retry_after`, mehr braucht es für diesen Test nicht."""
    fake_exc = cast(RetryAfter, SimpleNamespace(retry_after=timedelta(seconds=2.5)))
    assert _retry_after_seconds(fake_exc) == 2.5


# ---------------------------------------------------------------------------
# Topics als eigene Gespraeche
# ---------------------------------------------------------------------------


async def test_handle_text_passes_the_topic_to_the_runner() -> None:
    """Der tragende Test der Topic-Umschluesselung: die `message_thread_id` muss
    beim Runner ankommen, sonst teilen alle Topics eine Session.

    Auf Agent-Ebene ist das nicht pruefbar — Python erzwingt Annotationen nicht,
    ein Tupel funktioniert als Dict-Key auch ohne jede Verdrahtung. Beobachtbar
    ist es erst hier, wo `handle_text` die ID tatsaechlich weitergibt.
    """
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="wie warm", message_thread_id=42)

    await bridge.handle_text(_update(msg), _ctx())

    assert runner.calls == [((ALLOWED_CHAT_ID, 42), "wie warm")]


async def test_two_topics_are_two_conversations() -> None:
    bridge, runner = make_with_runner()

    await bridge.handle_text(
        _update(FakeMessage(chat_id=ALLOWED_CHAT_ID, text="heizung", message_thread_id=10)), _ctx()
    )
    await bridge.handle_text(
        _update(FakeMessage(chat_id=ALLOWED_CHAT_ID, text="pv", message_thread_id=20)), _ctx()
    )

    assert [c for c, _ in runner.calls] == [(ALLOWED_CHAT_ID, 10), (ALLOWED_CHAT_ID, 20)]


async def test_reset_targets_only_the_topic_it_was_typed_in() -> None:
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="/reset", message_thread_id=10)

    await bridge.cmd_reset(_update(msg), _ctx())

    assert runner.reset_calls == [(ALLOWED_CHAT_ID, 10)]


async def test_general_topic_reaches_the_runner_as_none() -> None:
    """„General" traegt keine `message_thread_id`; `None` muss durchgereicht werden
    und darf nicht in eine 0 oder die Chat-ID umkippen."""
    bridge, runner = make_with_runner()
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="frage")

    await bridge.handle_text(_update(msg), _ctx())

    assert runner.calls == [((ALLOWED_CHAT_ID, None), "frage")]


async def test_cmd_status_names_hermes_when_it_is_the_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Config.from_env({**BASE, "HERMES_URL": "http://hermes:8642", "HERMES_API_KEY": "k"})
    runner = FakeRunner()
    bridge = Bridge(cfg, runner, FakeVault())

    async def fake_probe() -> str:
        return "erreichbar"

    monkeypatch.setattr(bridge, "_probe_ha", fake_probe)
    msg = FakeMessage(chat_id=ALLOWED_CHAT_ID, text="/status")

    await bridge.cmd_status(_update(msg), _ctx())

    assert "Backend: Hermes <code>http://hermes:8642</code>" in msg.replies[0]
    assert cfg.claude_model not in msg.replies[0]
