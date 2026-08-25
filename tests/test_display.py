"""Presentation: the type glyph a projection gets, and the row it renders into."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from conftest import at, ev, issue, pr

from oss_dashboard.config import Config, WaitTier
from oss_dashboard.evaluate import Projection, evaluate
from oss_dashboard.insights.engine import Side
from oss_dashboard.events import Event, EventKind, ItemIdentity, ItemState
from oss_dashboard.service import Service, SortKey
from oss_dashboard.snooze import local_timezone
from oss_dashboard.runs import SourceReport
from oss_dashboard.store import RateLimitObservation
from oss_dashboard.web import display
from oss_dashboard.web.display import (
    icon_for,
    item_anchor,
    item_list_href,
    rate_limit_label,
)
from oss_dashboard.web.templating import build_templates, render_row
from oss_dashboard.web.urlstate import View

NOW = at(days=30)


def project(identity: ItemIdentity, events: list[Event], config: Config) -> Projection:
    return evaluate(identity, events, config, NOW)


def row(projection: Projection) -> str:
    return render_row(build_templates(), projection, View(), NOW)


# --- the type glyph -----------------------------------------------------------


def test_an_open_pull_request_is_the_green_pull_request_glyph(config: Config) -> None:
    item = pr(1)
    icon = icon_for(project(item, [ev(item, EventKind.ITEM_CREATED, at())], config))
    assert (icon.name, icon.css) == ("pr", "open")


def test_a_merged_pull_request_is_the_purple_merge_glyph(config: Config) -> None:
    item = pr(2)
    icon = icon_for(
        project(
            item,
            [
                ev(item, EventKind.ITEM_CREATED, at()),
                ev(item, EventKind.MERGED, at(hours=1), actor="alice"),
            ],
            config,
        )
    )
    assert (icon.name, icon.css) == ("merged", "merged")


def test_a_pull_request_closed_without_merging_wears_the_closed_glyph(
    config: Config,
) -> None:
    item = pr(3)
    icon = icon_for(
        project(
            item,
            [
                ev(item, EventKind.ITEM_CREATED, at()),
                ev(item, EventKind.CLOSED, at(hours=1), actor="alice"),
            ],
            config,
        )
    )
    assert (icon.name, icon.css) == ("pr-closed", "closed")


def test_an_open_draft_is_the_muted_draft_glyph(config: Config) -> None:
    item = pr(7)
    icon = icon_for(
        project(
            item,
            [
                ev(item, EventKind.ITEM_CREATED, at()),
                ev(item, EventKind.ITEM_METADATA, at(hours=1), is_draft=True),
            ],
            config,
        )
    )
    assert (icon.name, icon.css) == ("draft", "draft")


def test_a_draft_that_settles_wears_the_glyph_for_how_it_settled(
    config: Config,
) -> None:
    """Draft is how GitHub draws a pull request still being written, so it says
    nothing once the item is closed or merged."""
    opened = lambda item: [  # noqa: E731
        ev(item, EventKind.ITEM_CREATED, at()),
        ev(item, EventKind.ITEM_METADATA, at(hours=1), is_draft=True),
    ]

    merged = pr(8)
    icon = icon_for(
        project(
            merged,
            opened(merged) + [ev(merged, EventKind.MERGED, at(hours=2), actor="alice")],
            config,
        )
    )
    assert (icon.name, icon.css) == ("merged", "merged")

    shut = pr(9)
    icon = icon_for(
        project(
            shut,
            opened(shut) + [ev(shut, EventKind.CLOSED, at(hours=2), actor="alice")],
            config,
        )
    )
    assert (icon.name, icon.css) == ("pr-closed", "closed")


def test_issues_use_the_open_and_closed_issue_glyphs(config: Config) -> None:
    open_issue = issue(4)
    icon = icon_for(
        project(open_issue, [ev(open_issue, EventKind.ITEM_CREATED, at())], config)
    )
    assert (icon.name, icon.css) == ("issue", "open")

    shut = issue(5)
    icon = icon_for(
        project(
            shut,
            [
                ev(shut, EventKind.ITEM_CREATED, at()),
                ev(shut, EventKind.CLOSED, at(hours=1), actor="alice"),
            ],
            config,
        )
    )
    assert (icon.name, icon.css) == ("issue-closed", "completed")


def test_a_todo_and_an_unfetched_item_keep_their_own_glyphs(config: Config) -> None:
    todo = ItemIdentity.for_todo()
    added = ev(todo, EventKind.ITEM_ADDED, at(), text="write it up")
    icon = icon_for(project(todo, [added], config))
    assert (icon.name, icon.css) == ("todo", "todo")

    # Typed in by hand, no refresh has seen it: the neutral ring, not an issue.
    unfetched = ItemIdentity.for_github("gfx-rs", "wgpu", 6)
    icon = icon_for(
        project(unfetched, [ev(unfetched, EventKind.ITEM_ADDED, at())], config)
    )
    assert (icon.name, icon.css) == ("unknown", "unknown")


# --- the link into the list ---------------------------------------------------


def test_an_active_item_links_to_the_default_list(config: Config) -> None:
    item = pr(20)
    active = project(item, [ev(item, EventKind.REVIEW_REQUESTED, at())], config)
    assert active.state is ItemState.ACTIVE
    assert item_anchor(active) == "item-gh:gfx-rs/wgpu#20"
    assert item_list_href(active) == "/#item-gh%3Agfx-rs%2Fwgpu%2320"


def test_a_done_item_links_to_the_archive(config: Config) -> None:
    item = pr(21)
    done = project(
        item,
        [
            ev(item, EventKind.REVIEW_REQUESTED, at()),
            ev(item, EventKind.MARKED_DONE, at(hours=1), by_me=True),
        ],
        config,
    )
    assert done.state is ItemState.DONE
    assert item_list_href(done) == "/?state=done#item-gh%3Agfx-rs%2Fwgpu%2321"


def test_a_snoozed_item_links_where_the_archive_shows_it(config: Config) -> None:
    """Snooze is not a state, so the state axis alone still finds the row."""
    item = pr(22)
    asleep = project(
        item,
        [
            ev(item, EventKind.REVIEW_REQUESTED, at()),
            ev(
                item,
                EventKind.SNOOZED,
                at(hours=1),
                by_me=True,
                wake_at=at(days=60).isoformat(),
            ),
        ],
        config,
    )
    assert asleep.snooze is not None
    assert item_list_href(asleep) == "/?state=done#item-gh%3Agfx-rs%2Fwgpu%2322"


def test_the_row_carries_the_anchor_the_link_names(config: Config) -> None:
    item = pr(23)
    projection = project(item, [ev(item, EventKind.REVIEW_REQUESTED, at())], config)
    assert f'id="{item_anchor(projection)}"' in row(projection)


# --- the row ------------------------------------------------------------------


def test_the_row_draws_a_merged_pull_request_with_the_merge_glyph(
    config: Config,
) -> None:
    item = pr(10)
    merged = row(
        project(
            item,
            [
                ev(item, EventKind.ITEM_CREATED, at(), title="Occlusion queries"),
                ev(item, EventKind.MERGED, at(hours=1), actor="alice"),
            ],
            config,
        )
    )
    assert 'class="icon merged"' in merged

    shut = pr(11)
    closed = row(
        project(
            shut,
            [
                ev(shut, EventKind.ITEM_CREATED, at(), title="Abandoned"),
                ev(shut, EventKind.CLOSED, at(hours=1), actor="alice"),
            ],
            config,
        )
    )
    assert 'class="icon closed"' in closed
    assert "merged" not in closed


def test_the_browsers_sort_key_agrees_with_the_servers(
    service: Service, config: Config
) -> None:
    """A repo name that is another one's prefix must not sort differently.

    The browser slots a live row in by comparing the `data-sort` strings, so
    they have to order rows exactly as `Service.sort_items` does.
    """
    wgpu = pr(1, owner="gfx-rs", repo="wgpu")
    native = pr(1, owner="gfx-rs", repo="wgpu-native")
    projections = [
        project(item, [ev(item, EventKind.ITEM_CREATED, at(), actor="alice")], config)
        for item in (native, wgpu)
    ]

    server = [p.item_id for p in service.sort_items(projections, SortKey.REPOSITORY)]
    assert server == [wgpu.item_id, native.item_id]

    view = View(sort=SortKey.REPOSITORY)
    keys = {
        p.item_id: _data_sort(render_row(build_templates(), p, view, NOW))
        for p in projections
    }
    assert sorted(keys, key=keys.__getitem__) == server


def _data_sort(html: str) -> str:
    match = re.search(r'data-sort="([^"]*)"', html)
    assert match is not None
    return match.group(1)


def test_an_answered_active_row_renders_bare(config: Config) -> None:
    """Everything answered, still on the list: no pills, no clock, no separator."""
    item = pr(12)
    answered = project(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(), actor="alice", title="Handled"),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
            ev(item, EventKind.REVIEW, at(hours=2), by_me=True, actor="me"),
        ],
        config,
    )
    assert answered.state is ItemState.ACTIVE
    assert answered.reasons == ()
    assert answered.waiting_since is None

    html = row(answered)
    assert 'class="sep"' not in html
    assert 'class="reason' not in html


# --- the rate-limit line ------------------------------------------------------


def observed(remaining: int, reset_at) -> RateLimitObservation:
    return RateLimitObservation(
        remaining=remaining, limit=5000, reset_at=reset_at, observed_at=at()
    )


def test_no_reading_is_no_line() -> None:
    assert rate_limit_label(None, NOW) == ""


def test_a_reading_names_the_budget_and_when_it_comes_back() -> None:
    reset = at(days=30, minutes=32)
    local = reset.astimezone(local_timezone()).strftime("%H:%M")
    assert (
        rate_limit_label(observed(3214, reset), NOW)
        == f"rate limit 3,214/5,000 · resets {local}"
    )


def test_a_reading_without_a_reset_says_only_the_budget() -> None:
    assert rate_limit_label(observed(3214, None), NOW) == "rate limit 3,214/5,000"


def test_past_the_reset_the_budget_reads_full() -> None:
    """No fetch confirms this: the reading named the moment it comes back."""
    assert (
        rate_limit_label(observed(12, at(days=30, minutes=-1)), NOW)
        == "rate limit 5,000/5,000"
    )


# -- a search that is behind ---------------------------------------------------


def test_a_run_line_says_what_the_next_press_actually_does() -> None:
    """A repo walk resumes from its cursor and reads the same range again. A
    capped search stored a boundary and reads an older one, and a line that
    promised a reread would send me looking for items it is not going to fetch.
    """
    same = SourceReport(name="exclusive_pulls", detail="40 items", incomplete=True)
    older = SourceReport(
        name="assigned",
        detail="1000 of 3200 matches",
        incomplete=True,
        next_press="next press reads older matches",
    )

    assert display.source_line(same).endswith("(incomplete; read again next refresh)")
    assert display.source_line(older) == (
        "assigned — 1000 of 3200 matches (incomplete; next press reads older matches)"
    )
    assert display.source_class(older) == "warn"


def test_nothing_behind_says_nothing() -> None:
    assert display.search_backfill_note({}) == ""


def test_a_search_reading_older_matches_names_itself_and_how_far_back() -> None:
    """The cost of the backfill is that the source cannot see a new item, so the
    line has to say that and not only that something is in progress."""
    note = display.search_backfill_note(
        {"assigned": datetime(2026, 8, 12, tzinfo=timezone.utc)}
    )

    assert note == (
        "assigned to me is reading older matches, back to Aug 12, 2026 "
        "— new items may not appear until this finishes"
    )


def test_two_searches_behind_read_as_one_sentence_from_the_oldest() -> None:
    """One line, whatever is behind, and the date is the furthest back any of
    them has read: that is the edge of what a search can still see."""
    note = display.search_backfill_note(
        {
            "assigned": datetime(2026, 8, 12, tzinfo=timezone.utc),
            "review_requested": datetime(2026, 7, 3, tzinfo=timezone.utc),
        }
    )

    assert note.startswith("assigned to me and review requested from me are reading")
    assert "back to Jul 3, 2026" in note


# --- the wait clock's colour --------------------------------------------------

TIERS = (
    WaitTier(timedelta(days=3), "#9a6700"),
    WaitTier(timedelta(days=21), "#cf222e"),
)


def test_a_clock_takes_the_highest_tier_it_has_reached() -> None:
    assert display.wait_style(timedelta(days=2), TIERS) == ""
    assert "#9a6700" in display.wait_style(timedelta(days=3), TIERS)
    assert "#9a6700" in display.wait_style(timedelta(days=20), TIERS)
    assert "#cf222e" in display.wait_style(timedelta(days=21), TIERS)


def test_the_highest_tier_is_the_heavier_one() -> None:
    """Which is how the clock has always drawn the far end of the scale."""
    assert "font-weight" not in display.wait_style(timedelta(days=3), TIERS)
    assert display.wait_style(timedelta(days=99), TIERS).endswith("font-weight:500")


def test_no_tier_and_no_clock_both_draw_nothing() -> None:
    assert display.wait_style(timedelta(days=99), ()) == ""
    assert display.wait_style(None, TIERS) == ""


def test_the_colour_is_mixed_against_the_theme_rather_than_fixed() -> None:
    """One configured colour, read under whichever theme is showing."""
    assert display.wait_style(timedelta(days=3), TIERS) == (
        "color:color-mix(in srgb,#9a6700 65%,var(--fg))"
    )


def test_a_value_that_is_css_rather_than_a_colour_draws_nothing() -> None:
    """The refusal the priority pill makes, for the same reason: this ends up in
    a style attribute."""
    hostile = (WaitTier(timedelta(days=1), "red;position:fixed;top:0"),)

    assert display.wait_style(timedelta(days=9), hostile) == ""


def test_only_a_reviewer_wait_is_coloured_on_the_insights_list() -> None:
    """A long author wait is not the project's neglect."""
    assert display.insights_wait_style(timedelta(days=99), Side.REVIEWER, TIERS) != ""
    assert display.insights_wait_style(timedelta(days=99), Side.AUTHOR, TIERS) == ""
    assert display.insights_wait_style(timedelta(days=99), None, TIERS) == ""


def test_a_row_wears_its_tier_colour(config: Config) -> None:
    """The clock a projection carries, drawn under the tiers it is rendered with."""
    item = pr(1)
    # Created 30 days before `NOW`, so the clock is past both shipped tiers.
    waited = project(item, [ev(item, EventKind.MENTIONED, at(days=0))], config)

    coloured = render_row(build_templates(), waited, View(), NOW, wait_tiers=TIERS)
    plain = render_row(build_templates(), waited, View(), NOW, wait_tiers=())

    assert f'<span class="wait" style="{display.wait_style(timedelta(days=30), TIERS)}"' in coloured
    assert '<span class="wait" style=""' in plain
