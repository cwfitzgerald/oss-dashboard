"""Snooze presets and their resolution to an absolute instant.

A preset resolves once, at the moment of snoozing, and the resulting UTC instant
is what gets stored. Presets are never re-resolved, so editing or deleting a
preset does not move anything already asleep.
"""

from __future__ import annotations

import datetime as _dt
import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

__all__ = [
    "DEFAULT_SNOOZE_PRESETS",
    "DEFAULT_WAKE_TIME",
    "NamedDayPreset",
    "OffsetPreset",
    "OffsetUnit",
    "PresetKind",
    "SnoozePreset",
    "Weekday",
    "local_timezone",
    "parse_preset",
    "parse_time_of_day",
    "preset_to_dict",
    "resolve_explicit",
    "resolve_preset",
]


class PresetKind(StrEnum):
    OFFSET = "offset"
    NAMED_DAY = "named_day"


class OffsetUnit(StrEnum):
    MINUTES = "minutes"
    HOURS = "hours"
    DAYS = "days"
    WEEKS = "weeks"

    @property
    def preserves_wall_clock(self) -> bool:
        """Units of a day or longer preserve wall-clock time across a DST boundary."""
        return self in (OffsetUnit.DAYS, OffsetUnit.WEEKS)


class Weekday(IntEnum):
    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6

    @classmethod
    def parse(cls, value: str | int) -> Weekday:
        if isinstance(value, int) and not isinstance(value, bool):
            return cls(value)
        return cls[str(value).strip().upper()]

    @property
    def label(self) -> str:
        return self.name.capitalize()


DEFAULT_WAKE_TIME: time = time(9, 0)


@dataclass(frozen=True, slots=True)
class OffsetPreset:
    """A duration from now, e.g. `4 hours from now`."""

    label: str
    amount: int
    unit: OffsetUnit

    kind: PresetKind = PresetKind.OFFSET

    def __post_init__(self) -> None:
        if self.amount <= 0:
            raise ValueError("offset preset amount must be positive")


@dataclass(frozen=True, slots=True)
class NamedDayPreset:
    """The next occurrence of a weekday, with an optional time of day."""

    label: str
    weekday: Weekday
    at_time: time | None = None

    kind: PresetKind = PresetKind.NAMED_DAY


SnoozePreset = OffsetPreset | NamedDayPreset


#: Shipped defaults, in menu order.
DEFAULT_SNOOZE_PRESETS: tuple[SnoozePreset, ...] = (
    OffsetPreset(label="4 hours from now", amount=4, unit=OffsetUnit.HOURS),
    OffsetPreset(label="1 day from now", amount=1, unit=OffsetUnit.DAYS),
    OffsetPreset(label="3 days from now", amount=3, unit=OffsetUnit.DAYS),
    OffsetPreset(label="1 week from now", amount=1, unit=OffsetUnit.WEEKS),
    NamedDayPreset(label="Next Monday", weekday=Weekday.MONDAY, at_time=None),
)


def local_timezone() -> tzinfo:
    """The system local timezone.

    A real `ZoneInfo` where the system names one, so that day-or-longer offsets
    can do wall-clock arithmetic across DST. Falls back to the current fixed
    offset, which is the best available when no zone name can be found.
    """
    try:
        return ZoneInfo(_system_zone_name())
    except (LookupError, OSError, ValueError):  # pragma: no cover
        return _dt.datetime.now().astimezone().tzinfo or timezone.utc


def _system_zone_name() -> str:
    env = os.environ.get("TZ")
    if env:
        return env
    localtime = Path("/etc/localtime")
    if localtime.is_symlink():
        target = str(localtime.readlink())
        marker = "zoneinfo/"
        if marker in target:
            return target.split(marker, 1)[1]
    raise LookupError("cannot determine system timezone name")


def _to_local(moment: datetime, tz: tzinfo) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("moment must be timezone-aware")
    return moment.astimezone(tz)


def resolve_preset(
    preset: SnoozePreset,
    now: datetime,
    *,
    default_wake_time: time = DEFAULT_WAKE_TIME,
    tz: tzinfo | None = None,
) -> datetime:
    """Resolve `preset` against `now` to an absolute UTC instant.

    `now` must be timezone-aware. `tz` is the local timezone used for
    wall-clock semantics; it defaults to the system local timezone.
    """
    zone = tz or local_timezone()
    local_now = _to_local(now, zone)

    match preset:
        case OffsetPreset(amount=amount, unit=unit):
            if unit.preserves_wall_clock:
                days = amount * (7 if unit is OffsetUnit.WEEKS else 1)
                naive = local_now.replace(tzinfo=None) + timedelta(days=days)
                return naive.replace(tzinfo=zone).astimezone(timezone.utc)
            delta = (
                timedelta(hours=amount)
                if unit is OffsetUnit.HOURS
                else timedelta(minutes=amount)
            )
            return (now + delta).astimezone(timezone.utc)

        case NamedDayPreset(weekday=weekday, at_time=at_time):
            wake_time = at_time if at_time is not None else default_wake_time
            delta_days = (int(weekday) - local_now.weekday()) % 7
            if delta_days == 0:
                delta_days = 7  # "next Friday" on a Friday is seven days out
            target_date: date = local_now.date() + timedelta(days=delta_days)
            naive = datetime.combine(target_date, wake_time)
            return naive.replace(tzinfo=zone).astimezone(timezone.utc)

    raise TypeError(f"unknown preset type: {type(preset)!r}")


def resolve_explicit(local_moment: datetime, *, tz: tzinfo | None = None) -> datetime:
    """Resolve an explicitly picked date and time to a UTC instant.

    A naive `local_moment` is interpreted in `tz` (default: system local).
    """
    if local_moment.tzinfo is not None:
        return local_moment.astimezone(timezone.utc)
    zone = tz or local_timezone()
    return local_moment.replace(tzinfo=zone).astimezone(timezone.utc)


def parse_preset(raw: dict[str, Any]) -> SnoozePreset:
    """Build a preset from its TOML mapping. Raises ValueError when malformed."""
    kind_raw = str(raw.get("kind", "")).strip().lower()
    label = str(raw.get("label", "")).strip()
    if not label:
        raise ValueError("snooze preset is missing a label")
    match kind_raw:
        case PresetKind.OFFSET:
            try:
                unit = OffsetUnit(str(raw["unit"]).strip().lower())
                amount = int(raw["amount"])
            except (KeyError, ValueError) as exc:
                raise ValueError(f"bad offset preset {label!r}: {exc}") from exc
            return OffsetPreset(label=label, amount=amount, unit=unit)
        case PresetKind.NAMED_DAY:
            try:
                weekday = Weekday.parse(raw["weekday"])
            except (KeyError, ValueError) as exc:
                raise ValueError(f"bad named-day preset {label!r}: {exc}") from exc
            raw_time = raw.get("time")
            at_time = _parse_time(raw_time) if raw_time not in (None, "") else None
            return NamedDayPreset(label=label, weekday=weekday, at_time=at_time)
    raise ValueError(f"unknown snooze preset kind {kind_raw!r} for {label!r}")


def preset_to_dict(preset: SnoozePreset) -> dict[str, Any]:
    """Inverse of `parse_preset`, for writing back to TOML."""
    match preset:
        case OffsetPreset(label=label, amount=amount, unit=unit):
            return {
                "label": label,
                "kind": PresetKind.OFFSET.value,
                "amount": amount,
                "unit": unit.value,
            }
        case NamedDayPreset(label=label, weekday=weekday, at_time=at_time):
            out: dict[str, Any] = {
                "label": label,
                "kind": PresetKind.NAMED_DAY.value,
                "weekday": weekday.name.lower(),
            }
            if at_time is not None:
                out["time"] = at_time.strftime("%H:%M")
            return out
    raise TypeError(f"unknown preset type: {type(preset)!r}")


def _parse_time(raw: Any) -> time:
    if isinstance(raw, time):
        return raw
    text = str(raw).strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    raise ValueError(f"cannot parse time of day {text!r}; expected HH:MM")


def parse_time_of_day(raw: Any) -> time:
    """Parse an `HH:MM` (or `HH:MM:SS`) time of day. Raises ValueError otherwise."""
    return _parse_time(raw)
