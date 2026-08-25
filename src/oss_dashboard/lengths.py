"""The length grammar: a whole number and one unit, `2h`, `10d`, `3w`.

The same text in three places — a wait clock tier's threshold in the settings
file, the "waiting longer than" filter in a URL, and the length I type into that
filter — so a value copied between them means the same thing. There is no month
unit: `m` is minutes on both pages, and a month is `30d` or `4w`.
"""

from __future__ import annotations

import re
from datetime import timedelta

__all__ = ["LENGTH_PATTERN", "LENGTH_UNITS", "length_text", "parse_length"]

#: Every unit the grammar knows, smallest first.
LENGTH_UNITS: tuple[tuple[str, timedelta], ...] = (
    ("m", timedelta(minutes=1)),
    ("h", timedelta(hours=1)),
    ("d", timedelta(days=1)),
    ("w", timedelta(weeks=1)),
    ("y", timedelta(days=365)),
)

_UNITS = dict(LENGTH_UNITS)

#: The grammar as one expression, for a field to validate itself against before
#: it submits. Written so a browser reads it the same way this module does:
#: no flags, both cases spelled out, and a count that cannot be zero.
LENGTH_PATTERN = r"\s*[0-9]*[1-9][0-9]*\s*[mhdwyMHDWY]\s*"

_PATTERN = re.compile(r"^\s*(\d+)\s*([mhdwy])\s*$", re.IGNORECASE)


def parse_length(text: str) -> timedelta:
    """Read a length, or raise `ValueError` saying what the grammar is."""
    match = _PATTERN.match(text or "")
    if match is None:
        raise ValueError(
            f"{text!r} is not a length: write a whole number and one of "
            f"m, h, d, w, y — 2h, 10d, 3w"
        )
    count = int(match.group(1))
    if count == 0:
        raise ValueError("a length cannot be zero")
    return _UNITS[match.group(2).lower()] * count


def length_text(delta: timedelta) -> str:
    """The canonical spelling: the largest unit that divides the length exactly."""
    seconds = int(delta.total_seconds())
    if seconds <= 0:
        return "0m"
    for suffix, unit in reversed(LENGTH_UNITS):
        step = int(unit.total_seconds())
        if seconds % step == 0:
            return f"{seconds // step}{suffix}"
    return f"{seconds // 60}m"
