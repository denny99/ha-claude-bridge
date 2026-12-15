# Contributing

## Commits

Conventional Commits (Angular preset) are mandatory for every commit — the version is derived
from them.

| Prefix | Effect |
|---|---|
| `fix:` | patch release |
| `feat:` | minor release |
| `feat!:` / `BREAKING CHANGE:` in the body | major release |
| `chore:`, `docs:`, `test:`, `refactor:`, `ci:`, `build:`, `style:`, `perf:` | no release (except `perf:`, which triggers a patch release like `fix:`) |

A `commitlint` job in CI checks every PR against `commitlint.config.mjs` (Angular/Conventional
preset, limited to exactly the types `python-semantic-release` understands in this repo).

## Before pushing

```bash
uv run ruff check . && uv run ruff format . && uv run mypy && uv run pytest
```

## Secrets

Never commit real tokens — not in tests, fixtures or examples either. `.env` is gitignored,
`.env.example` contains placeholders only.
