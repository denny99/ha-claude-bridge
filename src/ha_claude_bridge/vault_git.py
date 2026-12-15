"""Git-Anbindung für den Obsidian-Vault. Der Agent bekommt kein Git — nur dieses Modul."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .config import Config

log = logging.getLogger(__name__)

MSG_PREFIX = "docs(vault): "
MSG_MAX = 60
PULL_COOLDOWN_SECONDS = 60.0


def commit_message(prompt: str) -> str:
    """Baut aus der auslösenden Anfrage eine einzeilige Commit-Message."""
    flat = " ".join(prompt.split())
    if not flat:
        return f"{MSG_PREFIX}Aktualisierung durch Agent"
    if len(flat) > MSG_MAX:
        flat = flat[: MSG_MAX - 1].rstrip() + "…"
    return f"{MSG_PREFIX}{flat}"


class VaultGit:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._path = Path(cfg.vault_path)
        # None heißt "noch nie gepullt" und nicht "vor sehr langer Zeit gepullt". 0.0 als
        # Sentinel war falsch, weil `time.monotonic()` ab Boot zählt: auf einer Maschine mit
        # weniger als PULL_COOLDOWN_SECONDS Uptime verschluckte `now - 0.0 < 60` den ersten
        # Pull komplett.
        self._last_pull: float | None = None
        self._ready = False

    @property
    def enabled(self) -> bool:
        return self._cfg.vault_enabled

    @property
    def ready(self) -> bool:
        """Ob `setup()` durchgelaufen ist und unter `_path` ein brauchbares Repo liegt.

        Absichtlich getrennt von `enabled`: konfiguriert (`enabled`) heißt nicht
        einsatzbereit. Scheitert der Clone — etwa weil der Bind-Mount root gehört —
        bleibt das hier false, und Aufrufer wie der Shutdown-Hook können den Push
        überspringen, statt auf einem Nicht-Repository zu scheitern und damit die
        eigentliche Fehlermeldung im Log zu überdecken.
        """
        return self._ready

    async def _git(self, *args: str, check: bool = True) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(self._path),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        raw, _ = await proc.communicate()
        out = raw.decode(errors="replace").strip()
        code = proc.returncode or 0
        if check and code != 0:
            raise RuntimeError(f"git {' '.join(args)} fehlgeschlagen ({code}): {out}")
        return code, out

    def _write_credentials(self) -> None:
        """Token in eine 0600-Datei, damit es nie in argv oder einer Remote-URL landet.

        Öffnet die Datei mit 0600 von Anfang an (statt write_text + chmod danach), damit
        es kein Zeitfenster gibt, in dem das Token unter umask-Rechten sichtbar ist.
        Ein evtl. vorhandenes ~/.git-credentials wird dabei absichtlich kommentarlos
        überschrieben — bewusste Entscheidung für diesen Single-purpose-Container,
        kein Oversight.
        """
        split = urlsplit(self._cfg.vault_git_url)
        origin = urlunsplit((split.scheme, split.netloc, "", "", ""))
        cred_line = origin.replace("://", f"://x-access-token:{self._cfg.vault_git_token}@", 1)
        cred_file = Path.home() / ".git-credentials"
        fd = os.open(cred_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (cred_line + "\n").encode("utf-8"))
        finally:
            os.close(fd)

    async def setup(self) -> None:
        if not self.enabled:
            log.info("Vault-Git deaktiviert (VAULT_GIT_URL leer)")
            return
        self._write_credentials()
        self._path.mkdir(parents=True, exist_ok=True)
        if not (self._path / ".git").is_dir():
            log.info("Klone Vault nach %s", self._path)
            proc = await asyncio.create_subprocess_exec(
                "git",
                "-c",
                "credential.helper=store",
                "clone",
                "--branch",
                self._cfg.vault_git_branch,
                self._cfg.vault_git_url,
                str(self._path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            raw, _ = await proc.communicate()
            if proc.returncode != 0:
                raise RuntimeError(f"clone fehlgeschlagen: {raw.decode(errors='replace')}")
        await self._git("config", "credential.helper", "store")
        await self._git("config", "user.name", self._cfg.vault_git_author_name)
        await self._git("config", "user.email", self._cfg.vault_git_author_email)
        await self._git("config", "pull.rebase", "true")
        await self.pull(force=True)
        self._ready = True

    async def pull(self, *, force: bool = False) -> bool:
        """Pullt den Vault, außer der Aufruf schließt kurz (deaktiviert oder Cooldown).

        Der Rückgabewert sagt, ob tatsächlich **erfolgreich** gepullt wurde. `dispatch()`
        in `bot.py` nutzt das, um die „aktualisiere Vault"-Statuszeile nur zu zeigen, wenn
        wirklich etwas passiert ist — sonst würde sie bei jeder Rückfrage innerhalb der
        Karenzzeit fälschlich Arbeit behaupten, die nie geschah. Ein fehlgeschlagener
        Pull zählt dabei als „nichts passiert": er hat den Vault nicht aktualisiert, und
        die Statuszeile darf nicht behaupten, was der Log-Eintrag daneben widerlegt.

        Der Cooldown wird trotzdem gesetzt, auch bei einem Fehlversuch — sonst hämmert
        jede Rückfrage auf ein kaputtes Remote. Der Rückgabewert beschreibt den Erfolg,
        die Bremse den Versuch.
        """
        if not self.enabled:
            return False
        now = time.monotonic()
        if (
            not force
            and self._last_pull is not None
            and now - self._last_pull < PULL_COOLDOWN_SECONDS
        ):
            return False
        self._last_pull = now
        code, out = await self._git("pull", "--rebase", check=False)
        if code != 0:
            log.warning("Vault-Pull fehlgeschlagen: %s", out)
            return False
        return True

    async def has_changes(self) -> bool:
        """Günstiger Vorab-Check: gibt es etwas zu sichern?

        Dieselbe Prüfung, die `commit_and_push` intern sowieso macht — hier separat
        nutzbar, damit `dispatch()` die „sichere Vault"-Statuszeile nur zeigt, wenn
        tatsächlich etwas gesichert wird.
        """
        if not self.enabled:
            return False
        _, dirty = await self._git("status", "--porcelain")
        return bool(dirty.strip())

    async def commit_and_push(self, prompt: str) -> bool:
        if not await self.has_changes():
            return False
        await self._git("add", "-A")
        await self._git("commit", "-m", commit_message(prompt))
        code, out = await self._git("push", check=False)
        if code != 0:
            log.warning("Push abgelehnt, versuche rebase: %s", out)
            await self._git("pull", "--rebase", check=False)
            code, out = await self._git("push", check=False)
            if code != 0:
                raise RuntimeError(f"Vault-Push fehlgeschlagen: {out}")
        self._last_pull = time.monotonic()
        return True

    async def status(self) -> str:
        if not self.enabled:
            return "deaktiviert"
        _, branch = await self._git("rev-parse", "--abbrev-ref", "HEAD", check=False)
        _, dirty = await self._git("status", "--porcelain", check=False)
        code, counts = await self._git(
            "rev-list", "--left-right", "--count", "@{upstream}...HEAD", check=False
        )
        state = "dirty" if dirty.strip() else "clean"
        if code != 0:
            # Kein Upstream konfiguriert (oder ein anderer git-Fehler) -> git's
            # eigene Fehlermeldung ("fatal: ...") NICHT in die Ausgabe durchreichen.
            return f"{branch} ({state}, upstream unbekannt)"
        # `@{upstream}...HEAD` puts upstream on the left, HEAD on the right:
        # left  = commits only in upstream (not in HEAD) -> how far we are BEHIND
        # right = commits only in HEAD (not in upstream) -> how far we are AHEAD
        behind, _, ahead = counts.partition("\t")
        return f"{branch} ({state}, {ahead.strip() or 0} ahead, {behind.strip() or 0} behind)"
