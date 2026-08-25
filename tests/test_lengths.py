"""The length grammar the tier thresholds and the waiting filters share."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from oss_dashboard.lengths import LENGTH_PATTERN, length_text, parse_length


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("30m", timedelta(minutes=30)),
        ("2h", timedelta(hours=2)),
        ("10d", timedelta(days=10)),
        ("3w", timedelta(weeks=3)),
        ("1y", timedelta(days=365)),
        ("  10D  ", timedelta(days=10)),
    ],
)
def test_every_unit_reads_as_itself(text: str, expected: timedelta) -> None:
    assert parse_length(text) == expected


def test_m_is_minutes_on_both_pages() -> None:
    """The insights filter used to spell 30 days `1m`. It no longer does: one
    grammar, and a month is written out."""
    assert parse_length("1m") == timedelta(minutes=1)
    assert length_text(timedelta(days=30)) == "30d"


@pytest.mark.parametrize(
    "text", ["", "  ", "soon", "1mo", "3 days", "-1d", "1.5d", "0d", "d", "10"]
)
def test_junk_and_zero_are_refused(text: str) -> None:
    with pytest.raises(ValueError):
        parse_length(text)


@pytest.mark.parametrize(
    ("delta", "expected"),
    [
        (timedelta(days=3), "3d"),
        (timedelta(days=7), "1w"),
        (timedelta(days=21), "3w"),
        (timedelta(days=30), "30d"),
        (timedelta(days=365), "1y"),
        (timedelta(hours=36), "36h"),
        (timedelta(minutes=90), "90m"),
    ],
)
def test_the_spelling_is_the_largest_unit_that_divides_exactly(
    delta: timedelta, expected: str
) -> None:
    assert length_text(delta) == expected


@pytest.mark.parametrize("text", ["1m", "36h", "10d", "3w", "1y"])
def test_reading_and_spelling_are_inverses(text: str) -> None:
    assert length_text(parse_length(text)) == text


@pytest.mark.parametrize(
    "text",
    ["30m", "2h", "10d", "3w", "1y", "  10D  ", "", "soon", "1mo", "-1d", "0d", "10"],
)
def test_the_field_refuses_exactly_what_the_parser_refuses(text: str) -> None:
    """The typed slot validates itself against `LENGTH_PATTERN` before it
    submits, so the two must agree on every string or a field would let through
    what the parser then drops without saying so."""
    matched = re.fullmatch(LENGTH_PATTERN, text) is not None
    try:
        parse_length(text)
    except ValueError:
        readable = False
    else:
        readable = True

    assert matched is readable
