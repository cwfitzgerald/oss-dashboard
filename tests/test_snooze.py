from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from oss_dashboard.snooze import (
    DEFAULT_SNOOZE_PRESETS,
    NamedDayPreset,
    OffsetPreset,
    OffsetUnit,
    Weekday,
    parse_preset,
    preset_to_dict,
    resolve_explicit,
    resolve_preset,
)

NY = ZoneInfo("America/New_York")


def test_hour_offsets_are_absolute() -> None:
    now = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
    preset = OffsetPreset("4 hours from now", 4, OffsetUnit.HOURS)
    assert resolve_preset(preset, now, tz=NY) == now + timedelta(hours=4)


def test_day_offsets_preserve_wall_clock_across_dst() -> None:
    # US DST starts 2026-03-08 02:00 local. 2026-03-07 09:00 EST is 14:00 UTC;
    # a day later is still 09:00 local, which is 13:00 UTC once EDT begins.
    now = datetime(2026, 3, 7, 9, 0, tzinfo=NY)
    preset = OffsetPreset("1 day from now", 1, OffsetUnit.DAYS)

    resolved = resolve_preset(preset, now, tz=NY)
    local = resolved.astimezone(NY)

    assert local.date() == datetime(2026, 3, 8).date()
    assert local.hour == 9  # wall clock preserved
    assert resolved - now == timedelta(hours=23)  # not a fixed 24 hours


def test_week_offsets_preserve_wall_clock_across_dst() -> None:
    now = datetime(2026, 3, 6, 17, 30, tzinfo=NY)
    preset = OffsetPreset("1 week from now", 1, OffsetUnit.WEEKS)
    local = resolve_preset(preset, now, tz=NY).astimezone(NY)
    assert (local.date() - now.date()).days == 7
    assert (local.hour, local.minute) == (17, 30)


def test_named_day_uses_the_default_wake_time() -> None:
    now = datetime(2026, 3, 4, 15, 0, tzinfo=NY)  # a Wednesday
    preset = NamedDayPreset("Next Friday", Weekday.FRIDAY)
    local = resolve_preset(
        preset, now, default_wake_time=time(9, 0), tz=NY
    ).astimezone(NY)
    assert local.weekday() == Weekday.FRIDAY
    assert (local.year, local.month, local.day) == (2026, 3, 6)
    assert (local.hour, local.minute) == (9, 0)


def test_next_friday_on_a_friday_is_seven_days_out() -> None:
    now = datetime(2026, 3, 6, 8, 0, tzinfo=NY)  # a Friday, before 09:00
    preset = NamedDayPreset("Next Friday", Weekday.FRIDAY)
    local = resolve_preset(
        preset, now, default_wake_time=time(9, 0), tz=NY
    ).astimezone(NY)
    assert (local.year, local.month, local.day) == (2026, 3, 13)


def test_named_day_honours_an_explicit_time() -> None:
    now = datetime(2026, 3, 2, 6, 0, tzinfo=NY)  # a Monday
    preset = NamedDayPreset("Next Wednesday at 11am", Weekday.WEDNESDAY, time(11, 0))
    local = resolve_preset(preset, now, tz=NY).astimezone(NY)
    assert (local.month, local.day, local.hour) == (3, 4, 11)


def test_resolve_explicit_localises_a_naive_moment() -> None:
    picked = datetime(2026, 6, 1, 14, 30)
    resolved = resolve_explicit(picked, tz=NY)
    assert resolved.tzinfo is timezone.utc
    assert resolved.astimezone(NY).hour == 14


def test_presets_round_trip_through_toml_shape() -> None:
    for preset in DEFAULT_SNOOZE_PRESETS:
        assert parse_preset(preset_to_dict(preset)) == preset


def test_default_presets_are_in_the_configured_order() -> None:
    assert [p.label for p in DEFAULT_SNOOZE_PRESETS] == [
        "4 hours from now",
        "1 day from now",
        "3 days from now",
        "1 week from now",
        "Next Monday",
    ]


def test_malformed_presets_raise() -> None:
    with pytest.raises(ValueError):
        parse_preset({"label": "x", "kind": "offset", "amount": 1, "unit": "fortnights"})
    with pytest.raises(ValueError):
        parse_preset({"label": "x", "kind": "named_day", "weekday": "sunsday"})
    with pytest.raises(ValueError):
        parse_preset({"kind": "offset", "amount": 1, "unit": "hours"})
