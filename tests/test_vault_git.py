import asyncio
import stat
from pathlib import Path

import pytest

from ha_claude_bridge.config import Config
from ha_claude_bridge.vault_git import VaultGit, commit_message

BASE = {
    "TELEGRAM_BOT_TOKEN": "t",
    "TELEGRAM_ALLOWED_CHAT_IDS": "1",
    "ANTHROPIC_API_KEY": "k",
    "HA_URL": "http://ha:8123",
    "HA_TOKEN": "h",
}


def test_commit_message_has_conventional_prefix() -> None:
    assert commit_message("Kurz").startswith("docs(vault): ")


def test_commit_message_is_truncated() -> None:
    msg = commit_message("w" * 200)
    assert len(msg) <= len("docs(vault): ") + 60
    assert msg.endswith("…")


def test_commit_message_collapses_newlines() -> None:
    assert "\n" not in commit_message("a\nb\nc")


def test_commit_message_falls_back_when_blank() -> None:
    assert commit_message("   ") == "docs(vault): Aktualisierung durch Agent"


def test_disabled_vault_is_noop(tmp_path: Path) -> None:
    cfg = Config.from_env(BASE)
    vault = VaultGit(cfg)
    assert vault.enabled is False


@pytest.mark.asyncio
async def test_disabled_vault_commit_returns_false() -> None:
    vault = VaultGit(Config.from_env(BASE))
    assert await vault.commit_and_push("egal") is False


@pytest.mark.asyncio
async def test_disabled_vault_pull_returns_false() -> None:
    """`bot.py`s `dispatch` zeigt die „aktualisiere Vault"-Zeile nur bei `True` —
    ein deaktivierter Vault darf hier nie etwas anderes als `False` liefern."""
    vault = VaultGit(Config.from_env(BASE))
    assert await vault.pull() is False


@pytest.mark.asyncio
async def test_disabled_vault_has_changes_returns_false() -> None:
    vault = VaultGit(Config.from_env(BASE))
    assert await vault.has_changes() is False


@pytest.mark.asyncio
async def test_clean_worktree_produces_no_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config.from_env(
        {
            **BASE,
            "VAULT_GIT_URL": "https://github.com/x/y.git",
            "VAULT_GIT_TOKEN": "p",
            "VAULT_PATH": str(tmp_path),
        }
    )
    vault = VaultGit(cfg)
    calls: list[tuple[str, ...]] = []

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        calls.append(args)
        if args[:1] == ("status",):
            return 0, ""  # sauberer worktree
        return 0, ""

    monkeypatch.setattr(vault, "_git", fake_git)
    assert await vault.has_changes() is False
    assert await vault.commit_and_push("test") is False
    assert not any(a[:1] == ("commit",) for a in calls)


@pytest.mark.asyncio
async def test_dirty_worktree_commits_and_pushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config.from_env(
        {
            **BASE,
            "VAULT_GIT_URL": "https://github.com/x/y.git",
            "VAULT_GIT_TOKEN": "p",
            "VAULT_PATH": str(tmp_path),
        }
    )
    vault = VaultGit(cfg)
    calls: list[tuple[str, ...]] = []

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        calls.append(args)
        if args[:1] == ("status",):
            return 0, " M note.md"
        return 0, ""

    monkeypatch.setattr(vault, "_git", fake_git)
    assert await vault.has_changes() is True
    assert await vault.commit_and_push("Auto geprüft") is True
    verbs = [a[0] for a in calls]
    assert verbs.index("add") < verbs.index("commit") < verbs.index("push")


@pytest.mark.asyncio
async def test_push_conflict_triggers_one_rebase_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config.from_env(
        {
            **BASE,
            "VAULT_GIT_URL": "https://github.com/x/y.git",
            "VAULT_GIT_TOKEN": "p",
            "VAULT_PATH": str(tmp_path),
        }
    )
    vault = VaultGit(cfg)
    calls: list[tuple[str, ...]] = []
    pushes = 0

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        nonlocal pushes
        calls.append(args)
        if args[:1] == ("status",):
            return 0, " M note.md"
        if args[:1] == ("push",):
            pushes += 1
            return (1, "rejected") if pushes == 1 else (0, "")
        return 0, ""

    monkeypatch.setattr(vault, "_git", fake_git)
    assert await vault.commit_and_push("x") is True
    assert pushes == 2
    assert ("pull", "--rebase") in [a[:2] for a in calls]


class _FakeProc:
    def __init__(self, returncode: int = 0, output: bytes = b"") -> None:
        self.returncode = returncode
        self._output = output

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._output, b""


def _cfg_with_vault(vault_path: Path, **overrides: str) -> Config:
    return Config.from_env(
        {
            **BASE,
            "VAULT_GIT_URL": "https://github.com/x/y.git",
            "VAULT_GIT_TOKEN": "p",
            "VAULT_PATH": str(vault_path),
            **overrides,
        }
    )


@pytest.mark.asyncio
async def test_setup_fresh_checkout_clones_with_credential_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 1: the clone itself must carry `-c credential.helper=store`,
    otherwise git never consults ~/.git-credentials during the clone."""
    monkeypatch.setenv("HOME", str(tmp_path))
    vault_path = tmp_path / "vault"
    vault = VaultGit(_cfg_with_vault(vault_path))

    clone_calls: list[tuple[str, ...]] = []

    async def fake_create_subprocess_exec(*args: str, **kwargs: object) -> _FakeProc:
        clone_calls.append(args)
        return _FakeProc()

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        return 0, ""

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(vault, "_git", fake_git)

    await vault.setup()

    assert len(clone_calls) == 1
    args = clone_calls[0]
    assert "clone" in args
    idx = args.index("clone")
    assert "-c" in args[:idx]
    assert "credential.helper=store" in args[:idx]


@pytest.mark.asyncio
async def test_setup_existing_checkout_skips_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    vault_path = tmp_path / "vault"
    (vault_path / ".git").mkdir(parents=True)
    vault = VaultGit(_cfg_with_vault(vault_path))

    clone_calls: list[tuple[str, ...]] = []

    async def fake_create_subprocess_exec(*args: str, **kwargs: object) -> _FakeProc:
        clone_calls.append(args)
        return _FakeProc()

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        return 0, ""

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(vault, "_git", fake_git)

    await vault.setup()

    assert clone_calls == []


@pytest.mark.asyncio
async def test_ready_is_false_before_setup(tmp_path: Path) -> None:
    assert VaultGit(_cfg_with_vault(tmp_path / "vault")).ready is False


@pytest.mark.asyncio
async def test_ready_is_true_after_successful_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    vault = VaultGit(_cfg_with_vault(tmp_path / "vault"))

    async def fake_create_subprocess_exec(*args: str, **kwargs: object) -> _FakeProc:
        return _FakeProc()

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        return 0, ""

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(vault, "_git", fake_git)

    await vault.setup()

    assert vault.ready is True


@pytest.mark.asyncio
async def test_ready_stays_false_when_clone_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Der Fall vom ersten Pi-Deployment: /vault gehoert root, `git clone` scheitert.

    `ready` muss false bleiben, damit der Shutdown-Hook keinen Push auf einem
    Verzeichnis versucht, das nie ein Repository geworden ist.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    vault = VaultGit(_cfg_with_vault(tmp_path / "vault"))

    async def failing_clone(*args: str, **kwargs: object) -> _FakeProc:
        return _FakeProc(returncode=128, output=b"/vault/.git: Permission denied")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", failing_clone)

    with pytest.raises(RuntimeError, match="clone fehlgeschlagen"):
        await vault.setup()

    assert vault.ready is False


@pytest.mark.asyncio
async def test_ready_stays_false_for_disabled_vault() -> None:
    vault = VaultGit(Config.from_env(BASE))

    await vault.setup()

    assert vault.ready is False


def test_write_credentials_creates_0600_file_with_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    vault = VaultGit(_cfg_with_vault(tmp_path / "vault", VAULT_GIT_TOKEN="s3cr3t"))

    vault._write_credentials()

    cred_file = Path.home() / ".git-credentials"
    assert cred_file.exists()
    assert stat.S_IMODE(cred_file.stat().st_mode) == 0o600
    content = cred_file.read_text(encoding="utf-8")
    assert content.startswith("https://x-access-token:s3cr3t@github.com")


@pytest.mark.asyncio
async def test_status_no_upstream_does_not_leak_raw_git_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = VaultGit(_cfg_with_vault(Path("/vault")))

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        if args[:1] == ("rev-parse",):
            return 0, "main"
        if args[:1] == ("status",):
            return 0, ""
        if args[:1] == ("rev-list",):
            return 128, "fatal: no upstream configured for branch 'main'"
        return 0, ""

    monkeypatch.setattr(vault, "_git", fake_git)
    result = await vault.status()
    assert "fatal" not in result.lower()
    assert "no upstream configured" not in result


@pytest.mark.asyncio
async def test_status_ahead_behind_mapping_is_not_flipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin the verified-correct mapping: left of the tab is behind, right is ahead."""
    vault = VaultGit(_cfg_with_vault(Path("/vault")))

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        if args[:1] == ("rev-parse",):
            return 0, "main"
        if args[:1] == ("status",):
            return 0, ""
        if args[:1] == ("rev-list",):
            return 0, "2\t1"
        return 0, ""

    monkeypatch.setattr(vault, "_git", fake_git)
    result = await vault.status()
    assert "1 ahead" in result
    assert "2 behind" in result


@pytest.mark.asyncio
async def test_first_pull_runs_on_a_freshly_booted_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`time.monotonic()` zaehlt ab Boot, nicht ab Prozessstart.

    Mit 0.0 als "noch nie gepullt"-Sentinel fiel der allererste Pull deshalb in die
    Cooldown-Bremse, solange die Maschine weniger als PULL_COOLDOWN_SECONDS Uptime hatte:
    `now - 0.0 < 60`. In CI reproduzierbar (frischer Runner), auf dem Pi nach einem
    Stromausfall genauso — der Container startet dort Sekunden nach dem Boot.
    """
    monkeypatch.setattr("ha_claude_bridge.vault_git.time.monotonic", lambda: 3.0)
    vault = VaultGit(_cfg_with_vault(Path("/vault")))
    calls: list[tuple[str, ...]] = []

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        calls.append(args)
        return 0, ""

    monkeypatch.setattr(vault, "_git", fake_git)

    assert await vault.pull() is True
    assert len(calls) == 1, "der erste Pull darf nie von der Cooldown-Bremse verschluckt werden"

    assert await vault.pull() is False
    assert len(calls) == 1, "der zweite Pull liegt im Cooldown-Fenster"


@pytest.mark.asyncio
async def test_failed_pull_reports_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ein `git pull` mit Fehler hat nichts aktualisiert — der Rückgabewert muss das sagen.

    `dispatch()` haengt die Statuszeile „aktualisiere Vault" an diesen Wert. Meldete ein
    fehlgeschlagener Pull `True`, behauptete die Anzeige Arbeit, die gerade schiefgegangen
    ist — und der Log-Eintrag daneben widerspraeche ihr.
    """
    monkeypatch.setattr("ha_claude_bridge.vault_git.time.monotonic", lambda: 3.0)
    vault = VaultGit(_cfg_with_vault(Path("/vault")))

    async def failing_git(*args: str, check: bool = True) -> tuple[int, str]:
        return 1, "fatal: konnte nicht pullen"

    monkeypatch.setattr(vault, "_git", failing_git)

    assert await vault.pull() is False


@pytest.mark.asyncio
async def test_failed_pull_still_arms_the_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auch ein Fehlversuch setzt die Bremse, sonst haemmert jede Rueckfrage auf ein
    kaputtes Remote — der Rueckgabewert beschreibt den Erfolg, nicht den Versuch."""
    monkeypatch.setattr("ha_claude_bridge.vault_git.time.monotonic", lambda: 3.0)
    vault = VaultGit(_cfg_with_vault(Path("/vault")))
    calls: list[tuple[str, ...]] = []

    async def failing_git(*args: str, check: bool = True) -> tuple[int, str]:
        calls.append(args)
        return 1, "fatal: konnte nicht pullen"

    monkeypatch.setattr(vault, "_git", failing_git)

    assert await vault.pull() is False
    assert await vault.pull() is False
    assert len(calls) == 1, "der zweite Versuch liegt im Cooldown-Fenster"


@pytest.mark.asyncio
async def test_pull_respects_cooldown_and_force_bypasses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault = VaultGit(_cfg_with_vault(Path("/vault")))
    calls: list[tuple[str, ...]] = []

    async def fake_git(*args: str, check: bool = True) -> tuple[int, str]:
        calls.append(args)
        return 0, ""

    monkeypatch.setattr(vault, "_git", fake_git)

    assert await vault.pull() is True
    assert len(calls) == 1

    assert await vault.pull() is False  # inside the cooldown window -> skipped
    assert len(calls) == 1

    assert await vault.pull(force=True) is True  # force bypasses the cooldown
    assert len(calls) == 2
