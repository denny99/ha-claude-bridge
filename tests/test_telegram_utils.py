import pytest

from ha_claude_bridge.telegram_utils import split_message


def test_short_text_stays_one_part() -> None:
    assert split_message("hallo") == ["hallo"]


def test_exactly_at_limit_stays_one_part() -> None:
    text = "a" * 4096
    assert split_message(text) == [text]


def test_one_over_limit_splits() -> None:
    parts = split_message("a" * 4097)
    assert len(parts) == 2
    assert "".join(parts) == "a" * 4097


def test_splits_on_newline_when_possible() -> None:
    text = "\n".join(["zeile"] * 20)
    parts = split_message(text, limit=30)
    assert all(len(p) <= 30 for p in parts)
    assert all(not p.startswith("\n") for p in parts)
    assert "".join(p if p.endswith("\n") else p + "\n" for p in parts).strip() == text


def test_single_long_line_is_hard_split() -> None:
    parts = split_message("x" * 100, limit=30)
    assert all(len(p) <= 30 for p in parts)
    assert "".join(parts) == "x" * 100


def test_empty_text_yields_no_parts() -> None:
    assert split_message("") == []


def test_whitespace_only_yields_no_parts() -> None:
    assert split_message("   \n  ") == []


def test_long_whitespace_run_between_content_is_preserved() -> None:
    text = "A" * 4096 + " " * 4096 + "B"
    parts = split_message(text, limit=4096)
    assert "".join(parts) == text
    assert not any("A" * 4096 + "B" in p for p in parts)


def test_limit_zero_raises_value_error() -> None:
    with pytest.raises(ValueError):
        split_message("hello world", limit=0)


def test_limit_negative_raises_value_error() -> None:
    with pytest.raises(ValueError):
        split_message("hello world", limit=-1)
