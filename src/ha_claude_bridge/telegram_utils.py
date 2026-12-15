"""Hilfsfunktionen fürs Telegram-Frontend."""

from __future__ import annotations

TELEGRAM_LIMIT = 4096


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Zerlegt Text in Telegram-taugliche Häppchen, bevorzugt an Zeilengrenzen."""
    if limit <= 0:
        raise ValueError(f"limit must be positive, got {limit}")
    if not text.strip():
        return []

    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n")
        if cut <= 0:
            chunk, rest = rest[:limit], rest[limit:]
        else:
            chunk, rest = rest[:cut], rest[cut + 1 :]
        parts.append(chunk)
    if rest:
        parts.append(rest)
    return [p for p in parts if p]
