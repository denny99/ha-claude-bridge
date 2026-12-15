FROM python:3.12-slim AS deps
# uv gepinnt statt `latest`: sonst zieht jeder Build potenziell eine andere Version, und die
# Konvention im Stack ist, dass Versionen festgenagelt sind.
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Nur die Fremdpakete, das Projekt selbst absichtlich NICHT (`--no-install-project`). Ein
# Editable-Install würde in .venv schreiben und damit den ~322 MB großen venv-Layer bei jeder
# Code-Änderung invalidieren. Der Import läuft stattdessen über PYTHONPATH, siehe unten.
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
# Eigenes Layer: der User hat nichts mit dem apt-Stand zu tun, und so zieht eine Änderung an
# der uid nicht die 109 MB apt-Installation mit.
RUN useradd --uid 1002 --create-home --shell /usr/sbin/nologin app
# /vault wird im Betrieb per Bind-Mount überlagert. Es hier trotzdem anzulegen ist kein
# Selbstzweck: fehlt der Mount, kann uid 1002 das Verzeichnis nicht selbst erzeugen und der
# Start scheitert an einem nichtssagenden PermissionError statt an einer klaren Meldung.
RUN mkdir -p /vault && chown app:app /vault
WORKDIR /app
# PYTHONPATH ersetzt den Editable-Install: `python -m ha_claude_bridge` findet das Paket unter
# /app/src. Nichts im Code liest seine eigene Distribution-Metadata (kein importlib.metadata,
# kein __version__), und der System-Prompt wird über Path(__file__).parent geladen — beides
# funktioniert ohne installierte Distribution.
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH=/app/src PYTHONUNBUFFERED=1
COPY --from=deps --chown=app:app /app/.venv /app/.venv
USER app
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import pathlib,time,sys; p=pathlib.Path('/tmp/ha-claude-bridge.alive'); sys.exit(0 if p.exists() and time.time()-p.stat().st_mtime < 120 else 1)"
# src als letztes: alles Teure liegt davor und bleibt über Code-Änderungen hinweg im Cache.
# Ein Release ohne Dependency-Änderung schiebt damit ~170 kB statt 322 MB.
COPY --chown=app:app src /app/src
CMD ["python", "-m", "ha_claude_bridge"]
