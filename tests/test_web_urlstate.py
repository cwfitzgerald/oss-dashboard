"""The URL is the whole filter state; parsing and encoding must be inverses."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest
from starlette.datastructures import QueryParams

from oss_dashboard.events import AttentionReason, ItemState, ItemType, RepoKind
from oss_dashboard.service import (
    Filters,
    GroupKey,
    ReminderFilter,
    SnoozeFilter,
    SortKey,
)
from oss_dashboard.web.urlstate import (
    View,
    default_sort,
    parse_view,
    set_query,
    toggle_query,
    view_query,
)


def parse(query: str) -> View:
    return parse_view(QueryParams(query))


def test_bare_url_is_defaults() -> None:
    view = parse("")
    assert view.filters == Filters()
    assert view.filters.states == frozenset({ItemState.ACTIVE})
    assert view.group is GroupKey.PRIORITY
    assert view.sort is SortKey.PRIORITY
    assert view.descending is False


def test_defaults_encode_to_an_empty_query() -> None:
    assert view_query(View()) == ""


@pytest.mark.parametrize(
    "query",
    [
        "state=all",
        "state=done",
        "snooze=pending",
        "snooze=pending&snooze=plain_done",
        "reminder=pending",
        "reminder=none",
        "reminder=none&reminder=pending",
        "state=all&reminder=pending&snooze=plain_done",
        "priority=high&priority=low",
        "repo=gfx-rs%2Fwgpu&repo=external",
        "kind=exclusive&kind=n%2Fa",
        "type=pr&type=todo",
        "reason=review_requested&reason=exclusive_sweep",
        "reason=reminder",
        "reason=watched_activity",
        "waiting=3d",
        "unread=1",
        "unread=1&state=all",
        "q=occlusion+query",
        "group=repository",
        "sort=waiting",
        "sort=archived&desc=1",
        "state=all&reminder=pending&priority=triage&repo=external&kind=shared&type=issue"
        "&reason=mentioned&waiting=1w&q=wayland&group=repository&sort=repository",
    ],
)
def test_round_trip(query: str) -> None:
    view = parse(query)
    assert parse(view_query(view)) == view


def test_every_axis_survives_one_trip() -> None:
    query = (
        "state=all&snooze=pending&reminder=pending&priority=high&priority=medium"
        "&repo=gfx-rs%2Fwgpu&kind=shared&type=pr&reason=assigned"
        "&waiting=1d&q=vulkan&group=repository&sort=waiting&desc=1"
    )
    f = parse(query).filters
    assert f.states == frozenset({ItemState.ACTIVE, ItemState.DONE})
    assert f.snooze == frozenset({SnoozeFilter.PENDING})
    assert f.reminders == frozenset({ReminderFilter.PENDING})
    assert f.priorities == frozenset({"high", "medium"})
    assert f.repositories == frozenset({"gfx-rs/wgpu"})
    assert f.repo_kinds == frozenset({RepoKind.SHARED})
    assert f.item_types == frozenset({ItemType.PR})
    assert f.reasons == frozenset({AttentionReason.ASSIGNED})
    assert f.waiting_longer_than == timedelta(days=1)
    assert f.title_contains == "vulkan"


def test_the_reminder_reason_is_a_value_on_the_reason_axis() -> None:
    view = parse("reason=reminder&reason=manually_added")
    assert view.filters.reasons == frozenset(
        {AttentionReason.REMINDER, AttentionReason.MANUALLY_ADDED}
    )
    # Encoded in the display order, so the URL is stable.
    assert view_query(view) == "reason=manually_added&reason=reminder"


def test_the_watched_activity_reason_is_a_value_on_the_reason_axis() -> None:
    view = parse("reason=watched_activity&reason=thread_reply")
    assert view.filters.reasons == frozenset(
        {AttentionReason.WATCHED_ACTIVITY, AttentionReason.THREAD_REPLY}
    )
    assert view_query(view) == "reason=thread_reply&reason=watched_activity"


def test_the_reminder_axis_encodes_as_reminder_values() -> None:
    view = parse("reminder=pending")
    assert view.filters.reminders == frozenset({ReminderFilter.PENDING})
    assert view_query(view) == "reminder=pending"

    both = parse("reminder=pending&reminder=none")
    assert both.filters.reminders == frozenset(
        {ReminderFilter.PENDING, ReminderFilter.NONE}
    )
    # Sorted, so the URL is stable, and kept rather than collapsed so the menu
    # can untick one of the two.
    assert view_query(both) == "reminder=none&reminder=pending"

    assert parse("reminder=someday").filters.reminders == frozenset()


def test_the_reminder_axis_implies_nothing_about_state_or_snooze() -> None:
    """Doc: a reminder can be pending on an active item or on a done one."""
    view = parse("reminder=pending")
    assert view.filters.states == frozenset({ItemState.ACTIVE})
    assert not view.filters.snooze_axis_active
    assert not view.shows_done_only
    assert view.sort is SortKey.PRIORITY

    # It survives a State choice, and a State choice survives it.
    with_state = parse(set_query(view, "state", "done"))
    assert with_state.filters.reminders == frozenset({ReminderFilter.PENDING})
    assert with_state.filters.states == frozenset({ItemState.DONE})

    # Clearing the snooze axis leaves it alone.
    snoozed = parse("snooze=pending&reminder=none")
    cleared = parse(set_query(snoozed, "state", None))
    assert not cleared.filters.snooze_axis_active
    assert cleared.filters.reminders == frozenset({ReminderFilter.NONE})


def test_waking_before_round_trips_as_an_instant() -> None:
    moment = datetime(2026, 4, 1, 9, 30, tzinfo=timezone.utc)
    view = parse(urlencode({"waking_before": moment.isoformat()}))
    assert view.filters.waking_before == moment
    assert parse(view_query(view)) == view


def test_a_naive_waking_before_becomes_aware() -> None:
    view = parse("waking_before=2026-04-01T09:30")
    assert view.filters.waking_before is not None
    assert view.filters.waking_before.tzinfo is not None


def test_unknown_values_are_dropped_not_raised() -> None:
    view = parse("kind=banana&sort=sideways&state=maybe")
    assert view.filters.repo_kinds == frozenset()
    assert view.sort is SortKey.PRIORITY
    assert view.filters.states == frozenset({ItemState.ACTIVE})


def test_the_unread_axis_is_a_flag_that_encodes_first() -> None:
    assert parse("").filters.unread is False
    assert parse("unread=1").filters.unread is True
    assert parse("unread=true").filters.unread is True
    assert parse("unread=0").filters.unread is False

    # It leads the query, the way its button leads the bar.
    assert view_query(parse("unread=yes&state=all")) == "unread=1&state=all"


def test_a_priority_token_is_kept_whatever_the_levels_are() -> None:
    """Level identifiers are configured, and this module has no configuration to
    check them against. A token naming a level that is gone selects nothing, and
    starts selecting again if that level comes back."""
    view = parse("priority=urgent")
    assert view.filters.priorities == frozenset({"urgent"})
    assert view_query(view) == "priority=urgent"


def test_any_snooze_value_implies_done() -> None:
    view = parse("state=active&snooze=pending")
    assert view.filters.snooze_axis_active
    assert view.shows_done_only
    # The snooze axis overrides State, so the view is an archive view and takes
    # the archive sort by default.
    assert view.sort is SortKey.ARCHIVED


def test_done_only_defaults_to_archive_sort() -> None:
    assert default_sort(parse("state=done").filters) is SortKey.ARCHIVED
    assert default_sort(parse("state=all").filters) is SortKey.PRIORITY
    assert parse("state=done").sort is SortKey.ARCHIVED
    assert parse("state=done&sort=waiting").sort is SortKey.WAITING


def test_toggle_adds_and_removes_one_value() -> None:
    view = parse("")
    with_high = toggle_query(view, "priority", "high")
    assert parse(with_high).filters.priorities == frozenset({"high"})
    both = toggle_query(parse(with_high), "priority", "low")
    assert parse(both).filters.priorities == frozenset({"high", "low"})
    back = toggle_query(parse(both), "priority", "high")
    assert parse(back).filters.priorities == frozenset({"low"})


def test_setting_state_clears_the_snooze_axis() -> None:
    view = parse("snooze=pending&priority=high")
    cleared = parse(set_query(view, "state", None))
    assert not cleared.filters.snooze_axis_active
    assert cleared.filters.priorities == frozenset({"high"})


def test_set_query_replaces_a_single_valued_axis() -> None:
    view = parse("waiting=1d")
    assert parse(set_query(view, "waiting", "1w")).filters.waiting_longer_than == (
        timedelta(weeks=1)
    )
    assert parse(set_query(view, "waiting", None)).filters.waiting_longer_than is None


# --- the waiting axis ---------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("waiting=36h", timedelta(hours=36)),
        ("waiting=10d", timedelta(days=10)),
        ("waiting=2w", timedelta(weeks=2)),
        ("waiting=1y", timedelta(days=365)),
    ],
)
def test_any_length_selects_not_only_the_ones_the_menu_offers(
    query: str, expected: timedelta
) -> None:
    """The menu offers the configured tiers; the slot beside it takes anything."""
    assert parse(query).filters.waiting_longer_than == expected


def test_a_length_re_encodes_as_itself() -> None:
    assert view_query(parse("waiting=36h")) == "waiting=36h"
    # The canonical spelling is the largest unit that divides it exactly, so a
    # length written the long way comes back short.
    assert view_query(parse("waiting=14d")) == "waiting=2w"


@pytest.mark.parametrize("query", ["waiting=soon", "waiting=1mo", "waiting=", "waiting=0d"])
def test_a_length_that_does_not_read_selects_nothing(query: str) -> None:
    assert parse(query).filters.waiting_longer_than is None
    assert view_query(parse(query)) == ""


def test_clearing_an_axis_that_spans_two_parameters() -> None:
    """The Snooze axis holds its ticks and its waking bound, so "any" on it is
    not `set_query` with a None."""
    from oss_dashboard.web.urlstate import clear_query

    view = parse("snooze=pending&waking_before=2026-09-01T09:00:00+00:00&priority=high")
    cleared = parse(clear_query(view, "snooze", "waking_before"))
    assert not cleared.filters.snooze_axis_active
    assert cleared.filters.priorities == frozenset({"high"})
