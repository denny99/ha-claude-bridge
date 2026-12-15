"""Tests for the entrypoint: fail-fast config validation, heartbeat liveness, shutdown hook.

`run_polling` itself is never exercised here — it would reach the Telegram network.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from telegram.ext import Application

import ha_claude_bridge.__main__ as m
from ha_claude_bridge.agent import AgentRunner
from ha_claude_bridge.config import Config
from ha_claude_bridge.hermes import HermesRunner
from ha_claude_bridge.vault_git import VaultGit

CFG_ENV = {
    "TELEGRAM_BOT_TOKEN": "t",
    "TELEGRAM_ALLOWED_CHAT_IDS": "1",
    "ANTHROPIC_API_KEY": "k",
    "HA_URL": "http://ha:8123",
    "HA_TOKEN": "h",
}

# ---------------------------------------------------------------------------
# main(): fail fast on bad config
# ---------------------------------------------------------------------------


def test_main_exits_1_with_clear_message_on_missing_env_var(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(os, "environ", {})

    with pytest.raises(SystemExit) as exc_info:
        m.main()

    assert exc_info.value.code == 1
    err = capsys.readouterr().err
    assert "TELEGRAM_BOT_TOKEN" in err
    assert "Konfigurationsfehler" in err


def test_main_exits_1_on_malformed_env_var(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": "t",
        "TELEGRAM_ALLOWED_CHAT_IDS": "not-a-number",
        "ANTHROPIC_API_KEY": "k",
        "HA_URL": "http://ha:8123",
        "HA_TOKEN": "h",
    }
    monkeypatch.setattr(os, "environ", env)

    with pytest.raises(SystemExit) as exc_info:
        m.main()

    assert exc_info.value.code == 1
    assert "TELEGRAM_ALLOWED_CHAT_IDS" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# _load_ha_tools: Home Assistant comes up ~45s after this container
# ---------------------------------------------------------------------------


def _booting_rpc(fail_times: int) -> Callable[[str, dict[str, object]], object]:
    """An RPC that refuses `fail_times` times, then serves a usable listing."""
    calls = 0

    async def rpc(method: str, params: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        if calls <= fail_times:
            raise RuntimeError("Home Assistant lauscht noch nicht")
        return {
            "tools": [{"name": "get_state", "description": "d", "inputSchema": {"type": "object"}}]
        }

    return rpc


def _filter_is_active(runner: AgentRunner) -> bool:
    """True once the in-process filtered server replaced the raw HTTP one."""
    servers = runner.build_options(None).mcp_servers
    assert isinstance(servers, dict)
    server = servers["ha"]
    return not (isinstance(server, dict) and server.get("type") == "http")


async def test_ha_tools_load_retries_until_home_assistant_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole point of the fix: one failed attempt must not cost the filter forever.

    On a joint stack restart this container is up ~45s before Home Assistant finishes
    starting, so the very first `tools/list` is guaranteed to fail. Giving up there left
    the unfiltered server attached for the entire process lifetime — 67 tool schemas
    instead of 10, ~19.3k instead of ~5.8k prefix tokens per cold question.
    """
    cfg = Config.from_env(CFG_ENV)
    runner = AgentRunner(cfg)
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(m, "http_rpc", lambda _cfg: _booting_rpc(2))

    assert not _filter_is_active(runner)

    ok = await m._load_ha_tools(cfg, runner, sleep=fake_sleep, clock=lambda: 0.0)

    assert ok is True
    assert _filter_is_active(runner), "the filtered server must replace the HTTP one"
    assert len(slept) == 2, "waited once per failed attempt, not more"


async def test_ha_tools_load_gives_up_after_the_deadline_and_keeps_the_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A permanently broken endpoint must not retry forever — but must stay usable.

    Returning False keeps the unfiltered HTTP server attached, which is the documented
    degraded mode. The final attempt is the loud one: it runs with `quiet=False` so the
    actual reason lands in the log at WARNING instead of only at DEBUG.
    """
    import logging

    cfg = Config.from_env(CFG_ENV)
    runner = AgentRunner(cfg)
    ticks = iter([0.0, 0.0, 500.0, 500.0, 9999.0, 9999.0])

    async def fake_sleep(_seconds: float) -> None:
        pass

    monkeypatch.setattr(m, "http_rpc", lambda _cfg: _booting_rpc(1000))

    with caplog.at_level(logging.WARNING):
        ok = await m._load_ha_tools(
            cfg, runner, sleep=fake_sleep, clock=lambda: next(ticks), deadline=600.0
        )

    assert ok is False
    assert not _filter_is_active(runner)
    assert any("unfiltriert" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# _heartbeat
# ---------------------------------------------------------------------------


async def test_heartbeat_creates_file_and_advances_mtime(tmp_path: Path) -> None:
    path = tmp_path / "alive"
    clock_values = iter([100.0, 200.0])
    sleep_calls = 0
    alive_flags = iter([True, False])  # stay alive through iteration 1, die before 2

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1

    def is_alive() -> bool:
        return next(alive_flags)

    await m._heartbeat(
        is_alive,
        path=path,
        sleep=fake_sleep,
        clock=lambda: next(clock_values),
    )

    assert path.exists()
    assert sleep_calls == 2
    assert path.stat().st_mtime == 200.0


async def test_heartbeat_stops_immediately_once_not_alive(tmp_path: Path) -> None:
    """No real interval must elapse: the loop must return as soon as `is_alive` is False."""
    path = tmp_path / "alive"
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1

    def is_alive() -> bool:
        return False

    await m._heartbeat(is_alive, path=path, sleep=fake_sleep, clock=lambda: 42.0)

    assert sleep_calls == 1  # touched once, slept once, then stopped on the next check
    assert path.stat().st_mtime == 42.0


# ---------------------------------------------------------------------------
# _heartbeat: reachability probe (bot.get_me)
# ---------------------------------------------------------------------------


class _ScriptedProbe:
    """Fake async probe that succeeds (None) or raises, per a scripted list of outcomes."""

    def __init__(self, outcomes: list[Exception | None]) -> None:
        self._outcomes = iter(outcomes)
        self.call_count = 0

    async def __call__(self) -> None:
        self.call_count += 1
        outcome = next(self._outcomes)
        if outcome is not None:
            raise outcome


def _always_true_then_false(n_true: int) -> Callable[[], bool]:
    flags = iter([True] * n_true + [False] * 1000)

    def is_alive() -> bool:
        return next(flags)

    return is_alive


async def test_heartbeat_successful_probe_touches_file(tmp_path: Path) -> None:
    path = tmp_path / "alive"
    probe = _ScriptedProbe([None])

    async def fake_sleep(_seconds: float) -> None:
        pass

    await m._heartbeat(
        _always_true_then_false(0),  # False on the first post-touch check -> one iteration
        path=path,
        sleep=fake_sleep,
        clock=lambda: 111.0,
        probe=probe,
    )

    assert path.exists()
    assert path.stat().st_mtime == 111.0
    assert probe.call_count == 1


async def test_heartbeat_single_probe_failure_touches_and_continues(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    path = tmp_path / "alive"
    probe = _ScriptedProbe([RuntimeError("boom"), None])
    clock_calls = 0

    def clock() -> float:
        nonlocal clock_calls
        clock_calls += 1
        return 200.0

    async def fake_sleep(_seconds: float) -> None:
        pass

    with caplog.at_level(logging.WARNING):
        await m._heartbeat(
            _always_true_then_false(1),  # True after iter 1 (continue), False after iter 2 (stop)
            path=path,
            sleep=fake_sleep,
            clock=clock,
            probe=probe,
        )

    assert probe.call_count == 2
    # Both iterations touch: the failed one because it is still below the threshold and
    # therefore explicitly *not* a death, the successful one as usual.
    assert clock_calls == 2
    assert path.stat().st_mtime == 200.0
    assert any("RuntimeError" in r.message for r in caplog.records)


async def test_heartbeat_keeps_the_file_fresh_while_below_the_failure_threshold(
    tmp_path: Path,
) -> None:
    """A single blip must not let the healthcheck's staleness window run out.

    The file's mtime is the only thing the container healthcheck reads. Touching solely
    on success means that window counts from the last *successful* probe — so two failed
    probes (~76s including their own runtime) plus a slow third one cross the 120s mark
    long before `HEARTBEAT_FAILURE_THRESHOLD` is reached, and the counter never gets to
    have its say. Below the threshold a failure means "not dead yet", so the file stays
    fresh and the threshold is what decides.
    """
    path = tmp_path / "alive"
    probe = _ScriptedProbe([RuntimeError("blip")])

    async def fake_sleep(_seconds: float) -> None:
        pass

    await m._heartbeat(
        _always_true_then_false(0),  # stop after the single failing iteration
        path=path,
        sleep=fake_sleep,
        clock=lambda: 500.0,
        probe=probe,
    )

    assert probe.call_count == 1
    assert path.exists(), "a sub-threshold failure must still refresh the heartbeat file"
    assert path.stat().st_mtime == 500.0


async def test_heartbeat_hands_the_declared_death_to_its_caller(tmp_path: Path) -> None:
    """Reaching the threshold must notify the caller, not just stop the loop quietly."""
    path = tmp_path / "alive"
    probe = _ScriptedProbe([RuntimeError("a"), RuntimeError("b"), RuntimeError("c")])
    deaths = 0

    def on_death() -> None:
        nonlocal deaths
        deaths += 1

    clocks = iter([10.0, 20.0, 30.0])

    async def fake_sleep(_seconds: float) -> None:
        pass

    await m._heartbeat(
        lambda: True,
        path=path,
        sleep=fake_sleep,
        clock=lambda: next(clocks),
        probe=probe,
        on_death=on_death,
    )

    assert probe.call_count == 3
    assert deaths == 1
    # The threshold failure is the one that must NOT refresh the file: from here on the
    # healthcheck has to be able to watch it go stale.
    assert path.stat().st_mtime == 20.0


async def test_heartbeat_three_consecutive_failures_stop_permanently(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    path = tmp_path / "alive"
    probe = _ScriptedProbe([RuntimeError("a"), RuntimeError("b"), RuntimeError("c")])
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1

    with caplog.at_level(logging.WARNING):
        await m._heartbeat(
            lambda: True,  # updater stays "running" throughout, per the finding
            path=path,
            sleep=fake_sleep,
            clock=lambda: 999.0,
            probe=probe,
        )

    assert probe.call_count == m.HEARTBEAT_FAILURE_THRESHOLD == 3
    # The first two failures stay below the threshold and keep the file fresh; only the
    # third stops touching it, which is what lets the healthcheck see it go stale.
    assert path.exists()
    assert sleep_calls == 2  # no sleep after the failure that crosses the threshold
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    assert any("tot" in r.message for r in caplog.records if r.levelno == logging.ERROR)


async def test_heartbeat_success_after_failures_resets_counter(tmp_path: Path) -> None:
    path = tmp_path / "alive"
    # fail, fail, SUCCESS (reset), fail, fail, fail (3 fresh consecutive -> stop)
    probe = _ScriptedProbe(
        [
            RuntimeError("1"),
            RuntimeError("2"),
            None,
            RuntimeError("3"),
            RuntimeError("4"),
            RuntimeError("5"),
        ]
    )
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1

    await m._heartbeat(
        lambda: True,
        path=path,
        sleep=fake_sleep,
        clock=lambda: 42.0,
        probe=probe,
    )

    # If the counter had NOT reset after the lone success, cumulative failures would
    # already hit the threshold on the 4th probe call. Reaching all 6 proves the reset.
    assert probe.call_count == 6
    assert sleep_calls == 5
    assert path.exists()  # the one success in the middle did touch it


async def test_heartbeat_updater_not_running_stops_loop_even_with_healthy_probe(
    tmp_path: Path,
) -> None:
    """Step 1 of the finding's fix: `is_alive() is False` must stop the loop regardless
    of what the reachability probe would have reported."""
    path = tmp_path / "alive"
    probe = _ScriptedProbe([None])  # would keep succeeding forever if asked

    async def fake_sleep(_seconds: float) -> None:
        pass

    await m._heartbeat(
        lambda: False,
        path=path,
        sleep=fake_sleep,
        clock=lambda: 7.0,
        probe=probe,
    )

    assert probe.call_count == 1
    assert path.stat().st_mtime == 7.0


# ---------------------------------------------------------------------------
# _polling_alive
# ---------------------------------------------------------------------------


class _FakeUpdater:
    def __init__(self, running: bool) -> None:
        self.running = running


class _FakeApp:
    def __init__(self, updater: _FakeUpdater | None) -> None:
        self.updater = updater


def _app(updater: _FakeUpdater | None) -> Application:  # type: ignore[type-arg]
    return cast(Application, _FakeApp(updater))  # type: ignore[type-arg]


def test_polling_alive_true_when_updater_running() -> None:
    assert m._polling_alive(_app(_FakeUpdater(running=True))) is True


def test_polling_alive_false_when_updater_stopped() -> None:
    assert m._polling_alive(_app(_FakeUpdater(running=False))) is False


def test_polling_alive_false_when_no_updater() -> None:
    assert m._polling_alive(_app(None)) is False


# ---------------------------------------------------------------------------
# _on_shutdown
# ---------------------------------------------------------------------------


class _RecordingVault:
    def __init__(self, ready: bool = True) -> None:
        self.calls: list[str] = []
        self.ready = ready

    async def commit_and_push(self, prompt: str) -> bool:
        self.calls.append(prompt)
        return True


class _FailingVault:
    ready = True

    async def commit_and_push(self, prompt: str) -> bool:
        raise RuntimeError("push kaputt")


_DUMMY_APP = cast(Application, _FakeApp(None))  # type: ignore[type-arg]


async def test_on_shutdown_commits_and_pushes_final_state() -> None:
    vault = _RecordingVault()

    await m._on_shutdown(_DUMMY_APP, cast(VaultGit, vault), [])

    assert vault.calls == ["Abschluss vor Shutdown"]


async def test_on_shutdown_logs_but_does_not_raise_on_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    with caplog.at_level(logging.ERROR):
        await m._on_shutdown(_DUMMY_APP, cast(VaultGit, _FailingVault()), [])

    assert any("fehlgeschlagen" in r.message for r in caplog.records)


async def test_on_shutdown_skips_push_when_setup_never_completed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scheitert `setup()`, ist /vault kein Repository — ein Push dort erzeugt nur einen
    zweiten, irrefuehrenden Traceback ueber der eigentlichen Ursache im Log."""
    import logging

    vault = _RecordingVault(ready=False)

    with caplog.at_level(logging.ERROR):
        await m._on_shutdown(_DUMMY_APP, cast(VaultGit, vault), [])

    assert vault.calls == []
    assert not any("Vault-Push fehlgeschlagen" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Task-Lifecycle: der Heartbeat gehoert uns, nicht PTB
# ---------------------------------------------------------------------------


class _AppWithCreateTask:
    """Faehrt mit, ob `Application.create_task` benutzt wird — genau das loest die
    PTBUserWarning aus, weil `post_init` laeuft, bevor die Application laeuft."""

    def __init__(self) -> None:
        self.updater = _FakeUpdater(running=True)
        self.created: list[object] = []
        self.bot = _FakeBot()
        self.stop_running_calls = 0

    def create_task(self, coro: object) -> None:
        self.created.append(coro)

    def stop_running(self) -> None:
        self.stop_running_calls += 1


class _FakeBot:
    async def get_me(self) -> None:
        return None


class _SetupOnlyVault:
    def __init__(self) -> None:
        self.setup_calls = 0
        self.ready = False

    async def setup(self) -> None:
        self.setup_calls += 1
        self.ready = True


async def test_on_startup_owns_the_heartbeat_task_instead_of_ptb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _AppWithCreateTask()
    vault = _SetupOnlyVault()
    tasks: list[asyncio.Task[None]] = []

    async def never_ending(*args: object, **kwargs: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(m, "_heartbeat", never_ending)
    # Der HA-MCP-Filter ist hier nicht das Thema — und `_load_ha_tools` darf nicht echt
    # laufen: ein leeres Listing liefert None, was die Wiederholschleife (korrekt) zehn
    # Minuten lang mit echten Wartezeiten weiterversuchen liesse.
    monkeypatch.setattr(m, "_load_ha_tools", never_ending)
    cfg = Config.from_env(CFG_ENV)
    runner = AgentRunner(cfg)

    await m._on_startup(
        cast("Application", app),  # type: ignore[type-arg]
        cast(VaultGit, vault),
        tasks,
        cfg,
        runner,
    )

    assert vault.setup_calls == 1
    assert app.created == [], "app.create_task() ist die Ursache der PTBUserWarning"
    assert len(tasks) == 2, "Heartbeat und HA-Werkzeugladen, beide selbst gehalten"

    await m._on_shutdown(cast(Application, app), cast(VaultGit, vault), tasks)  # type: ignore[type-arg]


async def test_on_startup_does_not_block_polling_on_the_ha_tool_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Polling must start even while Home Assistant is still booting.

    `_on_startup` is PTB's `post_init`, which runs strictly *before* `start_polling`.
    Awaiting a Home Assistant that needs another 45s — or minutes after a cold boot —
    would keep the bot deaf for exactly that long. So the load runs as an owned task and
    swaps the filter in whenever it succeeds; `build_options` reads the server config per
    run, so the swap takes effect on the next question without a restart.
    """
    app = _AppWithCreateTask()
    vault = _SetupOnlyVault()
    tasks: list[asyncio.Task[None]] = []

    async def never_finishes(*args: object, **kwargs: object) -> bool:
        await asyncio.Event().wait()
        return False

    async def never_ending_heartbeat(*args: object, **kwargs: object) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(m, "_load_ha_tools", never_finishes)
    monkeypatch.setattr(m, "_heartbeat", never_ending_heartbeat)
    cfg = Config.from_env(CFG_ENV)

    # Returns at all = did not await the pending load.
    await asyncio.wait_for(
        m._on_startup(
            cast("Application", app),  # type: ignore[type-arg]
            cast(VaultGit, vault),
            tasks,
            cfg,
            AgentRunner(cfg),
        ),
        timeout=1.0,
    )

    assert len(tasks) == 2
    await m._on_shutdown(cast(Application, app), cast(VaultGit, vault), tasks)  # type: ignore[type-arg]


async def test_on_startup_wires_the_heartbeat_to_stop_the_application(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without this wiring the entire heartbeat is decorative.

    Docker only *marks* a container with a failing HEALTHCHECK as `unhealthy` — it never
    restarts it — and `restart: unless-stopped` reacts to process exit, not to health.
    There is no autoheal sidecar on the host either. So a declared death has to end the
    process itself: `stop_running()` makes `run_polling` fall through to its graceful
    shutdown (vault push included), and the restart policy brings the bridge back.
    """
    captured: dict[str, object] = {}

    async def capture_kwargs(*args: object, **kwargs: object) -> None:
        captured.update(kwargs)
        await asyncio.Event().wait()

    app = _AppWithCreateTask()
    vault = _SetupOnlyVault()
    tasks: list[asyncio.Task[None]] = []

    monkeypatch.setattr(m, "_heartbeat", capture_kwargs)
    # Nicht das Thema hier, muss aber stillgelegt werden: sonst wiederholt die echte
    # Schleife zehn Minuten lang mit echten Wartezeiten.
    monkeypatch.setattr(m, "_load_ha_tools", capture_kwargs)
    cfg = Config.from_env(CFG_ENV)

    await m._on_startup(
        cast("Application", app),  # type: ignore[type-arg]
        cast(VaultGit, vault),
        tasks,
        cfg,
        AgentRunner(cfg),
    )

    # `_on_startup` only *creates* the task; an async function's body does not run until
    # it is awaited, so yield once to let it start and record its arguments.
    await asyncio.sleep(0)

    on_death = captured.get("on_death")
    assert callable(on_death)
    on_death()
    assert app.stop_running_calls == 1

    await m._on_shutdown(cast(Application, app), cast(VaultGit, vault), tasks)  # type: ignore[type-arg]


async def test_on_shutdown_cancels_and_awaits_owned_tasks() -> None:
    started = asyncio.Event()

    async def never_ending() -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(never_ending())
    await started.wait()
    tasks = [task]

    await m._on_shutdown(_DUMMY_APP, cast(VaultGit, _RecordingVault()), tasks)

    assert task.done()
    assert task.cancelled()
    assert tasks == []


async def test_on_shutdown_cancels_tasks_even_when_the_final_push_fails() -> None:
    """Der Heartbeat darf nicht weiterlaufen, nur weil der Abschluss-Push stirbt."""

    async def never_ending() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(never_ending())
    await asyncio.sleep(0)

    await m._on_shutdown(_DUMMY_APP, cast(VaultGit, _FailingVault()), [task])

    assert task.cancelled()


async def test_on_shutdown_logs_task_exception_without_raising(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    async def exploding() -> None:
        raise RuntimeError("heartbeat kaputt")

    task = asyncio.create_task(exploding())
    await asyncio.sleep(0)
    vault = _RecordingVault()

    with caplog.at_level(logging.ERROR):
        await m._on_shutdown(_DUMMY_APP, cast(VaultGit, vault), [task])

    assert any("Heartbeat" in r.message for r in caplog.records)
    assert vault.calls == ["Abschluss vor Shutdown"], "der Push laeuft trotzdem"


async def test_on_startup_skips_the_ha_tool_filter_for_hermes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mit Hermes als Backend filtert Hermes selbst — die Bridge lädt keine Werkzeugliste."""
    app = _AppWithCreateTask()
    vault = _SetupOnlyVault()
    tasks: list[asyncio.Task[None]] = []

    async def never_ending(*args: object, **kwargs: object) -> None:
        await asyncio.Event().wait()

    async def must_not_run(*args: object, **kwargs: object) -> bool:
        raise AssertionError("_load_ha_tools darf mit Hermes nicht laufen")

    monkeypatch.setattr(m, "_heartbeat", never_ending)
    monkeypatch.setattr(m, "_load_ha_tools", must_not_run)
    cfg = Config.from_env({**CFG_ENV, "HERMES_URL": "http://hermes:8642", "HERMES_API_KEY": "k"})

    await m._on_startup(
        cast("Application", app),  # type: ignore[type-arg]
        cast(VaultGit, vault),
        tasks,
        cfg,
        HermesRunner(cfg),
    )

    assert len(tasks) == 1, "nur der Heartbeat"
    await m._on_shutdown(cast(Application, app), cast(VaultGit, vault), tasks)  # type: ignore[type-arg]


def test_build_runner_picks_backend_from_config() -> None:
    claude = Config.from_env(CFG_ENV)
    hermes = Config.from_env({**CFG_ENV, "HERMES_URL": "http://h:8642", "HERMES_API_KEY": "k"})
    assert isinstance(m._build_runner(claude), AgentRunner)
    assert isinstance(m._build_runner(hermes), HermesRunner)
