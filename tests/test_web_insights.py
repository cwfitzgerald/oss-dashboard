"""The Insights page: its URL state, its rows, its counts, and its one button.

The app is driven in-process over `httpx.ASGITransport`, so the store's single
SQLite connection stays on the thread that opened it. The insights store is
seeded directly: nothing on this page may contact GitHub, so there is no fetch
to seed through.

The clock is fixed, because every number the page prints is a duration.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from starlette.datastructures import QueryParams

from oss_dashboard.bus import Bus
from oss_dashboard.config import DEFAULT_INSIGHTS_TIERS, Config
from oss_dashboard.events import RepoKind
from oss_dashboard.insights.engine import (
    PERCENTILES,
    Side,
    derive_repository,
    weekly_samples,
)
from oss_dashboard.insights.models import (
    EventKind,
    FetchBound,
    PrSnapshot,
    PrState,
    RepoFetchState,
    Rule,
    TimelineEvent,
)
from oss_dashboard.insights.store import InsightsStore
from oss_dashboard.insights.transfer import export_repo
from oss_dashboard.service import Service
from oss_dashboard.store import Store
from oss_dashboard.web import create_app
from oss_dashboard.web.display import wait_style
from oss_dashboard.web.insights_urlstate import (
    DEFAULT_PERCENTILES,
    INSIGHTS_RANGE_WINDOWS,
    SHORTCUTS,
    UNASSIGNED,
    ChartScale,
    InsightsSort,
    InsightsView,
    StateFilter,
    WriteFilter,
    insights_query,
    insights_set_query,
    insights_shortcut_query,
    insights_toggle_query,
    parse_insights_view,
)

REPO = "gfx-rs/wgpu"
OTHER = "connorf/solo"

#: The clock the page is rendered against, and the origin every seeded
#: timestamp is measured back from.
NOW = datetime(2026, 8, 19, 12, 0, tzinfo=timezone.utc)


def ago(**offset: float) -> datetime:
    return NOW - timedelta(**offset)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Harness:
    app: object
    service: Service
    config: Config
    insights: InsightsStore
    presses: list[tuple[str, str]]


def build(
    tmp_path: Path,
    *,
    wire_refresh: bool = False,
    gate: asyncio.Event | None = None,
) -> Harness:
    config = Config.defaults()
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED, make_default=True)
    config.add_repository("connorf", "solo", RepoKind.EXCLUSIVE)
    store = Store(tmp_path / "data.db")
    service = Service(store, config, Bus(), clock=lambda: NOW)
    presses: list[tuple[str, str]] = []

    async def insights_refresh_fn(owner: str, name: str) -> object:
        presses.append((owner, name))
        if gate is not None:
            await gate.wait()
        return None

    return Harness(
        app=create_app(
            service,
            insights_refresh_fn=insights_refresh_fn if wire_refresh else None,
        ),
        service=service,
        config=config,
        insights=InsightsStore(store),
        presses=presses,
    )


@pytest.fixture
def web(tmp_path: Path) -> Harness:
    return build(tmp_path)


@pytest.fixture
def wired(tmp_path: Path) -> Harness:
    return build(tmp_path, wire_refresh=True)


def client(harness: Harness) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=harness.app), base_url="http://dash"
    )


# --- seeding ------------------------------------------------------------------


def snap(number: int, **overrides: object) -> PrSnapshot:
    fields: dict[str, object] = {
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"pull request {number}",
        "author": "quartzvale",
        "author_association": "CONTRIBUTOR",
        "state": PrState.OPEN,
        "is_draft": False,
        "created_at": ago(days=24),
        "updated_at": ago(days=1),
        "closed_at": None,
        "merged_at": None,
        "assignees": (),
    }
    fields.update(overrides)
    return PrSnapshot(**fields)  # type: ignore[arg-type]


def tev(
    key: str,
    number: int,
    kind: EventKind,
    when: datetime,
    *,
    actor: str = "reviewer-one",
    association: str = "MEMBER",
    review_state: str | None = None,
    subject: str | None = None,
) -> TimelineEvent:
    return TimelineEvent(
        key=key,
        number=number,
        kind=kind,
        actor=actor,
        actor_association=association,
        review_state=review_state,
        subject=subject,
        occurred_at=when,
    )


def seed(harness: Harness) -> None:
    """One repository with a row for each shape the list has to draw.

    #1  never reviewed, unassigned, waiting on a reviewer for 24 days.
    #2  approved, assigned to a maintainer, waiting on a reviewer for 12 days.
    #3  changes requested, so it waits on its author.
    #4  a draft.
    #5  merged.
    """
    store = harness.insights
    store.upsert_pr(REPO, snap(1, title="mipmap generation for compressed formats"))
    store.upsert_pr(
        REPO,
        snap(
            2,
            title="WGSL const-assert diagnostics",
            author="jmartin-dev",
            author_association="MEMBER",
            created_at=ago(days=42),
            assignees=("cwfitzgerald",),
        ),
    )
    store.upsert_pr(
        REPO,
        snap(
            3,
            title="occlusion query support on Metal",
            created_at=ago(days=21),
            assignees=("erichdg",),
        ),
    )
    store.upsert_pr(REPO, snap(4, title="suballocation rework", is_draft=True))
    store.upsert_pr(
        REPO,
        snap(
            5,
            title="timestamp period on the adapter",
            state=PrState.MERGED,
            created_at=ago(days=60),
            closed_at=ago(days=50),
            merged_at=ago(days=50),
        ),
    )
    store.replace_events(
        REPO,
        2,
        [
            tev(
                "r2",
                2,
                EventKind.REVIEW,
                ago(days=12),
                review_state="APPROVED",
            )
        ],
    )
    store.replace_events(
        REPO,
        3,
        [
            tev(
                "r3",
                3,
                EventKind.REVIEW,
                ago(days=5),
                review_state="CHANGES_REQUESTED",
            )
        ],
    )
    store.replace_events(
        REPO,
        5,
        [tev("m5", 5, EventKind.MERGED, ago(days=50), actor="cwfitzgerald")],
    )
    store.set_permissions(
        REPO,
        {"cwfitzgerald": "admin", "erichdg": "read", "jmartin-dev": "write"},
        NOW,
    )


def rows_of(page: str) -> list[str]:
    """The rendered rows, in order, so the topbar cannot answer for one."""
    body = page[page.index('id="insights-list"') :]
    return re.findall(r'<div class="row" data-number="(\d+)"', body)


#: The shipped tiers under the names these tests call them by, and "" for the
#: clock no tier colours.
CLOCK_STYLES = {
    "": "",
    "warn": wait_style(timedelta(days=3), DEFAULT_INSIGHTS_TIERS),
    "bad": wait_style(timedelta(days=21), DEFAULT_INSIGHTS_TIERS),
}


def clocked(area: str, tier: str, text: str) -> bool:
    """Whether a clock button in `area` reads `text` in `tier`'s colour."""
    style = re.escape(CLOCK_STYLES[tier])
    wanted = rf'<button class="wclock" style="{style}"[^>]*>{re.escape(text)}</button>'
    return bool(re.search(wanted, area))


def list_area(page: str) -> str:
    return page[page.index('id="insights-list"') :]


def filter_area(page: str) -> str:
    """The filter bar on its own, so no other link can answer for it."""
    return page[page.index('class="filters"') : page.index('id="insights-list"')]


def marked(area: str) -> set[str]:
    """The label of every menu item that reads as chosen."""
    return set(re.findall(r'<a class="mi on"[^>]*>([^<]+)</a>', area))


def clocks_of(page: str) -> dict[str, str]:
    """Each rendered row's number and the text its clock slot carries."""
    return dict(
        re.findall(
            r'data-number="(\d+)".*?<button class="wclock[^"]*"[^>]*>([^<]*)</button>',
            list_area(page),
            re.S,
        )
    )


def icons_of(page: str) -> dict[str, str]:
    """Each rendered row's number and the colour class of its type icon."""
    return dict(
        re.findall(
            r'data-number="(\d+)".*?<svg class="icon ([a-z]+)"',
            list_area(page),
            re.S,
        )
    )


# --- url state ----------------------------------------------------------------


def parse(query: str) -> InsightsView:
    return parse_insights_view(QueryParams(query))


def test_a_bare_url_is_the_default_view() -> None:
    view = parse("")
    assert view.repo is None
    assert view.states == frozenset({StateFilter.READY})
    assert view.waiting_for == frozenset({Side.REVIEWER})
    assert view.waiting_longer_than is None
    assert view.author_access == frozenset()
    assert view.assignees == frozenset()
    assert view.approved is False
    assert view.title_contains is None
    assert view.rule is Rule.ASSIGNEE
    assert view.sort is InsightsSort.WAITING
    assert view.comparison_week is None
    assert view.snapshot_week is None
    assert view.chart_range is None
    assert view.percentiles == DEFAULT_PERCENTILES
    assert view.chart_scale is ChartScale.LINEAR


def test_a_bare_url_opens_on_reviewer_linear_and_every_percentile() -> None:
    """The three defaults a bookmark-less URL lands on, written out as values
    rather than as names, so a change to any of them has to be deliberate."""
    view = parse("")
    assert view.waiting_for == frozenset({Side.REVIEWER})
    assert view.chart_scale is ChartScale.LINEAR
    assert view.percentiles == (25, 50, 90, 95, 99, 100)
    assert DEFAULT_PERCENTILES == PERCENTILES


def test_the_default_view_encodes_to_an_empty_query() -> None:
    assert insights_query(InsightsView()) == ""


@pytest.mark.parametrize(
    "query",
    [
        "repo=gfx-rs%2Fwgpu",
        "state=draft",
        "state=merged",
        "state=all",
        "state=ready&state=merged",
        "state=draft&state=closed&state=merged",
        "for=any",
        "for=author",
        "state=merged&for=reviewer",
        "waiting=1d",
        "waiting=1m",
        "waiting=36h",
        "author=write",
        "author=nowrite",
        "author=write&author=nowrite",
        "assignee=cwfitzgerald",
        "assignee=cwfitzgerald&assignee=erichdg",
        f"assignee={UNASSIGNED}&assignee=erichdg".replace("*", "%2A"),
        "approved=1",
        "q=mipmap",
        "rule=write",
        "rule=reviews",
        "sort=newest",
        "sort=oldest",
        "cmp=2026-07-20",
        "week=2026-07-20",
        "range=3m",
        "range=ytd",
        "range=2026-01-05..2026-06-15",
        "pct=25&pct=99",
        "scale=asinh",
        "repo=gfx-rs%2Fwgpu&state=all&for=author&waiting=1w&author=write"
        "&assignee=erichdg&q=metal&rule=reviews&sort=oldest&cmp=2026-07-20"
        "&week=2026-06-22&range=12m&pct=50&pct=90&scale=asinh",
    ],
)
def test_parsing_and_encoding_are_inverses(query: str) -> None:
    assert insights_query(parse(query)) == query


def test_junk_is_dropped_rather_than_raising() -> None:
    view = parse(
        "state=sideways&for=nobody&waiting=3f&author=perhaps&rule=vibes"
        "&sort=alphabetical&cmp=not-a-date&week=2026-13-99&range=last-year"
        "&pct=42&pct=nine&scale=logarithmic"
    )
    assert view == InsightsView()
    assert insights_query(view) == ""


def test_a_repeated_single_valued_axis_takes_the_first_value_it_can_read() -> None:
    """A threshold and a scalar read the same way: the first value written, and
    junk there is junk rather than a reason to read the next one."""
    assert parse("waiting=1d&waiting=1w").waiting_longer_than == timedelta(days=1)
    assert parse("waiting=3f&waiting=1d").waiting_longer_than is None
    assert parse("waiting=&waiting=1w").waiting_longer_than == timedelta(weeks=1)
    assert parse("sort=newest&sort=oldest").sort is InsightsSort.NEWEST
    assert parse("rule=reviews&rule=write").rule is Rule.REVIEWS
    assert parse("q=metal&q=vulkan").title_contains == "metal"
    assert parse("for=reviewer&for=author").waiting_for == frozenset({Side.REVIEWER})
    assert parse("for=nobody&for=author").waiting_for == frozenset({Side.AUTHOR})


def test_a_repeated_multi_value_axis_ors_its_values() -> None:
    """Values within an axis OR, so a repeat widens the axis rather than losing
    every value but the first."""
    assert parse("state=draft&state=merged").states == frozenset(
        {StateFilter.DRAFT, StateFilter.MERGED}
    )
    assert parse("author=write&author=nowrite").author_access == frozenset(
        {WriteFilter.WRITE, WriteFilter.NO_WRITE}
    )
    assert parse(f"assignee=erichdg&assignee={UNASSIGNED}").assignees == frozenset(
        {"erichdg", UNASSIGNED}
    )


def test_a_repeated_value_collapses_and_junk_beside_a_good_one_drops() -> None:
    """Each axis is a set, so a value written twice is one value; a value the
    axis cannot read is dropped and the ones beside it still select."""
    assert parse("state=draft&state=draft").states == frozenset({StateFilter.DRAFT})
    assert parse("state=draft&state=sideways").states == frozenset({StateFilter.DRAFT})
    assert parse("for=author&for=author&for=nobody").waiting_for == frozenset(
        {Side.AUTHOR}
    )
    assert parse("author=perhaps&author=write").author_access == frozenset(
        {WriteFilter.WRITE}
    )
    assert parse("assignee=erichdg&assignee=ERICHDG&assignee=").assignees == frozenset(
        {"erichdg"}
    )
    # Junk on its own leaves the State default standing rather than nothing.
    assert parse("state=sideways&state=").states == frozenset({StateFilter.READY})


def test_every_state_selected_is_the_same_as_all() -> None:
    """`all` is what the URL calls every state, and the axis collapses to it."""
    every = parse("state=ready&state=draft&state=closed&state=merged")
    assert every.states == parse("state=all").states
    assert every.every_state
    assert insights_query(every) == "state=all"
    assert not parse("state=ready&state=draft").every_state


def test_the_default_state_is_spelled_ready() -> None:
    """`ready` is open and not draft. The old spelling is junk, which reads as
    no state at all and so lands on the same view."""
    from oss_dashboard.web.display import INSIGHTS_STATE_LABELS

    assert StateFilter.READY.value == "ready"
    assert INSIGHTS_STATE_LABELS[StateFilter.READY] == "ready"
    assert parse("state=ready").states == frozenset({StateFilter.READY})
    assert insights_query(parse("state=ready&state=merged")) == (
        "state=ready&state=merged"
    )
    assert parse("state=open").states == frozenset({StateFilter.READY})
    assert insights_query(parse("state=open")) == ""


def test_the_author_axis_keeps_both_values_as_picked() -> None:
    """Both values together constrain nothing, which is what an absent axis
    already means, but the menu has to show what I ticked."""
    assert insights_query(parse("author=write&author=nowrite")) == (
        "author=write&author=nowrite"
    )


def test_the_waiting_for_axis_picks_exactly_one_value() -> None:
    """Exactly one of reviewer, author, or any; the menu replaces the axis
    rather than ticking it."""
    view = parse("for=author")
    assert insights_query(parse(insights_set_query(view, "for", "reviewer"))) == ""
    assert insights_query(parse(insights_set_query(view, "for", "any"))) == "for=any"


def test_the_waiting_for_default_turns_with_the_state_axis() -> None:
    """Reviewer while State sits on ready alone; any other State choice
    defaults to any, because closed and merged PRs wait on nobody. A choice
    written in the URL always stands."""
    assert parse("state=merged").waiting_for == frozenset()
    assert parse("state=all").waiting_for == frozenset()
    assert parse("state=merged&for=reviewer").waiting_for == (
        frozenset({Side.REVIEWER})
    )
    assert insights_query(parse("state=merged&for=reviewer")) == (
        "state=merged&for=reviewer"
    )
    # Widening State from the bare default lifts the implicit reviewer, and
    # narrowing back to ready alone restores it.
    added = insights_toggle_query(parse(""), "state", "merged")
    assert added == "state=ready&state=merged"
    assert parse(added).waiting_for == frozenset()
    assert insights_toggle_query(parse(added), "state", "merged") == ""
    # An explicit choice rides a State change untouched.
    held = insights_toggle_query(parse("state=merged&for=reviewer"), "state", "draft")
    assert parse(held).waiting_for == frozenset({Side.REVIEWER})


def test_a_week_snaps_to_the_monday_of_the_week_it_names() -> None:
    # 2026-07-23 is a Thursday; its week starts on the Monday.
    assert insights_query(parse("week=2026-07-23")) == "week=2026-07-20"
    assert parse("week=2026-07-20").snapshot_week == datetime(
        2026, 7, 20, tzinfo=timezone.utc
    )


def test_the_range_is_a_window_key_or_a_custom_pair_of_dates() -> None:
    """The chart's range axis. A window no chip offers, and anything that is no
    pair of dates, are both read as all time."""
    assert parse("range=1m").chart_range == "1m"
    assert parse("range=12m").chart_range == "12m"
    assert parse("range=ytd").chart_range == "ytd"
    assert parse("range=5m").chart_range is None
    assert parse("range=last-year").chart_range is None
    assert insights_query(parse("range=nonsense")) == ""
    # A calendar year is no longer a range, so an old bookmark means all time.
    assert parse("range=2025").chart_range is None
    assert parse("range=0000").chart_range is None


def test_a_custom_range_names_both_its_ends_as_days() -> None:
    """A drag names days, not weeks: the chart snaps the window it draws. Both
    ends are written back in one spelling, so the URL round-trips."""
    view = parse("range=2026-01-05..2026-06-15")
    assert view.chart_range == "2026-01-05..2026-06-15"
    assert view.range_is_custom and not view.range_is_all
    assert insights_query(view) == "range=2026-01-05..2026-06-15"
    # Mid-week days stand as written; only the drawing snaps.
    assert parse("range=2026-01-07..2026-06-18").chart_range == (
        "2026-01-07..2026-06-18"
    )
    # One day is a window of one week.
    assert parse("range=2026-01-05..2026-01-05").chart_range == (
        "2026-01-05..2026-01-05"
    )
    # One spelling comes back out, whatever spelling of a day went in.
    assert parse("range=20260105..20260615").chart_range == "2026-01-05..2026-06-15"


def test_the_y_scale_is_linear_until_the_url_names_asinh() -> None:
    """One more axis of the same shape as the rest: the default is absent from
    the URL, the other value round-trips, and a scale nobody can read is the
    default rather than an error."""
    assert parse("scale=asinh").chart_scale is ChartScale.ASINH
    assert insights_query(parse("scale=asinh")) == "scale=asinh"
    # Writing the default out is not wrong, but it is not how it comes back.
    assert parse("scale=linear").chart_scale is ChartScale.LINEAR
    assert insights_query(parse("scale=linear")) == ""
    assert parse("scale=log").chart_scale is ChartScale.LINEAR
    assert insights_query(parse("scale=log")) == ""
    # It survives every other move, and setting it keeps the rest.
    kept = insights_set_query(parse("range=3m&scale=asinh"), "week", "2026-07-20")
    assert kept == "range=3m&scale=asinh&week=2026-07-20"
    assert insights_set_query(parse("range=3m"), "scale", "asinh") == (
        "range=3m&scale=asinh"
    )
    assert insights_set_query(parse("range=3m&scale=asinh"), "scale", None) == (
        "range=3m"
    )


def test_a_malformed_custom_range_means_all_time() -> None:
    """Half a window, a day that is no day, and a window that ends before it
    begins are all dropped, the way every other axis drops what it cannot read."""
    for junk in (
        "2026-06-15..",
        "..2026-06-15",
        "2026-06-15",
        "2026-13-99..2026-06-15",
        "2026-06-15..tomorrow",
        "2026-06-15..2026-06-01",
        "2026-06-15..2026-06-22..2026-07-06",
    ):
        view = parse(f"range={quote(junk)}")
        assert view.chart_range is None, junk
        assert view.range_is_all and not view.range_is_custom, junk


def test_a_preset_range_is_neither_custom_nor_all_time() -> None:
    for key in INSIGHTS_RANGE_WINDOWS:
        view = parse(f"range={key}")
        assert not view.range_is_custom and not view.range_is_all, key
    assert InsightsView().range_is_all
    assert not InsightsView().range_is_custom


def test_a_repeated_range_takes_the_first_value_it_can_read() -> None:
    assert parse("range=3m&range=12m").chart_range == "3m"
    assert parse("range=vibes&range=3m").chart_range is None
    assert parse("range=&range=6m").chart_range == "6m"


def test_the_range_survives_a_change_of_repository() -> None:
    """A window names no instant in one repository's history, so unlike a week it
    means the same thing in another's."""
    view = parse("repo=gfx-rs%2Fwgpu&range=2026-01-05..2026-06-15&cmp=2026-07-20")
    query = insights_set_query(view, "repo", "connorf/solo")
    assert "range=2026-01-05..2026-06-15" in query
    assert "cmp=" not in query


def test_changing_repository_drops_the_weeks_of_the_old_one() -> None:
    """A week is an instant in one repository's history and means nothing in
    another's."""
    view = parse("repo=gfx-rs%2Fwgpu&cmp=2026-07-20&week=2026-06-22&q=metal")
    query = insights_set_query(view, "repo", "connorf/solo")
    assert "cmp=" not in query
    assert "week=" not in query
    assert "q=metal" in query
    assert "repo=connorf%2Fsolo" in query


def test_setting_an_axis_keeps_the_others() -> None:
    view = parse("repo=gfx-rs%2Fwgpu&q=metal&rule=reviews")
    query = insights_set_query(view, "for", "reviewer")
    assert insights_query(parse(query)) == insights_query(
        parse("repo=gfx-rs%2Fwgpu&q=metal&rule=reviews&for=reviewer")
    )


def test_setting_one_axis_carries_the_repeats_on_the_others() -> None:
    """Every link on the page is built this way, so a multi-value axis has to
    survive a click on any other one."""
    view = parse(
        "state=draft&state=merged&for=reviewer&author=write"
        "&author=nowrite&assignee=erichdg&assignee=cwfitzgerald"
    )
    for name, value in (("rule", "reviews"), ("sort", "oldest"), ("range", "6m")):
        carried = parse(insights_set_query(view, name, value))
        assert carried.states == view.states
        assert carried.waiting_for == view.waiting_for
        assert carried.author_access == view.author_access
        assert carried.assignees == view.assignees


def test_setting_an_axis_replaces_every_value_it_held() -> None:
    """A single-valued click on a multi-value axis is a replacement: `None`
    clears the axis, and a value stands alone."""
    view = parse("state=draft&state=merged&assignee=erichdg&assignee=cwfitzgerald")
    assert parse(insights_set_query(view, "state", "all")).states == frozenset(
        {StateFilter.READY, StateFilter.DRAFT, StateFilter.CLOSED, StateFilter.MERGED}
    )
    assert parse(insights_set_query(view, "assignee", None)).assignees == frozenset()
    assert parse(insights_set_query(view, "assignee", "erichdg")).assignees == (
        frozenset({"erichdg"})
    )


def test_toggling_a_state_adds_to_the_default_rather_than_replacing_it() -> None:
    """The State default is a selection and not an absent axis, so ticking a
    second state widens it; unticking the last one leaves the default."""
    added = insights_toggle_query(parse(""), "state", "merged")
    assert parse(added).states == frozenset({StateFilter.READY, StateFilter.MERGED})
    every = added
    for value in ("draft", "closed"):
        every = insights_toggle_query(parse(every), "state", value)
    assert every == "state=all"
    assert insights_toggle_query(parse(""), "state", "open") == ""
    narrowed = parse(insights_toggle_query(parse("state=all"), "state", "draft"))
    assert narrowed.states == frozenset(
        {StateFilter.READY, StateFilter.CLOSED, StateFilter.MERGED}
    )


def test_toggling_an_assignee_reads_the_login_without_case() -> None:
    view = parse("assignee=erichdg")
    assert insights_toggle_query(view, "assignee", "ERICHDG") == ""
    assert parse(insights_toggle_query(view, "assignee", UNASSIGNED)).assignees == (
        frozenset({"erichdg", UNASSIGNED})
    )


def test_toggling_a_value_the_axis_cannot_read_changes_nothing() -> None:
    """`all` is not one of the values either: it is how the URL spells every
    state, and the menu offers it as its own choice."""
    for query in ("", "state=draft&for=author&author=write&assignee=erichdg"):
        view = parse(query)
        for name, value in (
            ("state", "sideways"),
            ("state", "all"),
            ("for", "nobody"),
            ("author", "perhaps"),
            ("assignee", " "),
        ):
            assert insights_toggle_query(view, name, value) == insights_query(view)


def test_a_shortcut_replaces_the_axes_it_names() -> None:
    """A header count is a one-click door, not a tick: it sets its axis to one
    value rather than adding to what is already on."""
    view = parse("state=draft&state=merged&for=reviewer&q=metal")
    assert insights_shortcut_query(view, "ready") == "for=any&q=metal"
    assert insights_shortcut_query(view, "reviewer") == "q=metal"
    assert insights_shortcut_query(view, "approved") == "for=any&approved=1&q=metal"
    # Drafts wait on nobody, so `any` is already that door's default.
    assert insights_shortcut_query(view, "drafts") == "state=draft&q=metal"


def test_toggling_one_axis_keeps_the_others() -> None:
    view = parse("repo=gfx-rs%2Fwgpu&q=metal&state=draft&assignee=erichdg&pct=99")
    toggled = parse(insights_set_query(view, "for", "reviewer"))
    assert toggled.repo == "gfx-rs/wgpu"
    assert toggled.title_contains == "metal"
    assert toggled.states == frozenset({StateFilter.DRAFT})
    assert toggled.assignees == frozenset({"erichdg"})
    assert toggled.percentiles == (99,)


# --- every URL renders --------------------------------------------------------

#: One entry per axis, given what a hand-edited or stale URL gives it: junk, an
#: empty value, a repeat, and the two ends of the calendar on the week axes.
INSANE_QUERIES: tuple[str, ...] = (
    "week=9999-12-31",
    "week=9999-12-27",
    "week=0001-01-01",
    "week=0001-01-02",
    "week=2026-13-99",
    "week=",
    "week=+",
    "week=9999-12-31&week=2026-07-20",
    "cmp=9999-12-31",
    "cmp=0001-01-01",
    "cmp=not-a-date",
    "cmp=",
    "cmp=0001-01-01&cmp=9999-12-31",
    "week=9999-12-31&cmp=0001-01-01",
    "repo=",
    "repo=%2F",
    "repo=nobody%2Fnothing",
    "repo=GFX-RS%2FWGPU",
    "repo=connorf%2Fsolo&repo=gfx-rs%2Fwgpu",
    "repo=" + "x" * 300,
    "state=sideways",
    "state=",
    "state=draft&state=merged",
    "state=all&state=draft",
    "state=draft&state=sideways",
    "state=ready&state=draft&state=closed&state=merged",
    "for=nobody",
    "for=",
    "for=reviewer&for=author",
    "for=reviewer&for=nobody",
    "waiting=3f",
    "waiting=",
    "waiting=3f&waiting=1d",
    "waiting=1d&waiting=3f",
    "author=perhaps",
    "author=",
    "author=write&author=perhaps",
    "author=write&author=nowrite",
    "range=last-year",
    "range=0000",
    "range=",
    "range=9999",
    "range=2025",
    "range=vibes&range=3m",
    "range=2026-06-15..",
    "range=..2026-06-15",
    "range=2026-06-15..2026-13-99",
    "range=2026-06-15..2026-06-01",
    "assignee=",
    "assignee=%2A%2A%2A",
    f"assignee={UNASSIGNED}",
    f"assignee={UNASSIGNED}&assignee=erichdg",
    "assignee=&assignee=erichdg&assignee=ERICHDG",
    "approved=",
    "approved=maybe",
    "approved=1&approved=0",
    "q=",
    "q=%00",
    "q=%3Cscript%3E",
    "rule=vibes",
    "rule=",
    "sort=alphabetical",
    "sort=",
    "pct=",
    "pct=-1",
    "pct=nine",
    "pct=99999999999999999999",
    "pct=25&pct=nine",
    # Every axis junk at once, which is what a truly stale bookmark looks like.
    "repo=nobody%2Fnothing&state=sideways&for=nobody&waiting=3f&author=perhaps"
    "&assignee=&approved=maybe&q=&rule=vibes&sort=alphabetical&cmp=0001-01-01"
    "&week=9999-12-31&pct=nope",
)


@pytest.mark.anyio
@pytest.mark.parametrize("query", INSANE_QUERIES)
async def test_any_url_renders_a_page(web: Harness, query: str) -> None:
    """Parsing is total, and so is everything derived from what it parsed. Every
    route renders; none raises, on a seeded repository or an empty one."""
    # The panel needs something to draw, and a repeated single-valued axis takes
    # the first value it can read, so the leading pair stands whatever follows.
    panel_query = f"repo={quote(REPO, safe='')}&number=1&{query}"
    async with client(web) as http:
        empty_page = await http.get(f"/insights?{query}")
        empty_fragment = await http.get(f"/insights/list?{query}")
        seed(web)
        page = await http.get(f"/insights?{query}")
        fragment = await http.get(f"/insights/list?{query}")
        panel = await http.get(f"/insights/history?{panel_query}")
    for response in (empty_page, empty_fragment, page, fragment, panel):
        assert response.status_code == 200, query


@pytest.mark.anyio
async def test_a_week_past_the_end_of_the_calendar_is_read_at_now(
    web: Harness,
) -> None:
    """A week outside the history is read at its end, and the last week the
    calendar holds cannot take that addition. It is read at now instead."""
    seed(web)
    async with client(web) as http:
        far = (await http.get("/insights?week=9999-12-31")).text
        # 2026-08-17 is the Monday of the week the clock stands in, and that one
        # is sampled at now.
        current = (await http.get("/insights?week=2026-08-17")).text
    assert "<b>History.</b>" in list_area(far)
    assert rows_of(far) == rows_of(current)


# --- the page -----------------------------------------------------------------


@pytest.mark.anyio
async def test_the_page_renders_with_the_shared_chrome(web: Harness) -> None:
    async with client(web) as http:
        page = await http.get("/insights")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    # The nav link is between Dashboard and Log, and marks itself current.
    assert '<a href="/insights" aria-current="page">Insights</a>' in page.text
    assert page.text.index('href="/insights"') < page.text.index('href="/log"')
    for marker in (
        'id="insights-page"',
        'class="repohead"',
        'class="rulebar"',
        'id="insights-refresh"',
        'id="insights-list"',
        'class="chartcard"',
        'class="astable"',
        'id="insights-weeks"',
        'id="pctstats"',
    ):
        assert marker in page.text, marker


@pytest.mark.anyio
async def test_a_bare_url_shows_the_default_repository(web: Harness) -> None:
    """Selecting a repository is a read; the suggestions are the Settings table
    plus whatever the store holds."""
    async with client(web) as http:
        bare = (await http.get("/insights")).text
        named = (await http.get("/insights", params={"repo": OTHER})).text
        stale = (await http.get("/insights", params={"repo": "not a repo"})).text
    assert 'data-repo="gfx-rs/wgpu"' in bare
    assert 'data-repo="connorf/solo"' in named
    # Both configured repositories are offered, exclusive and shared alike.
    assert "connorf/solo" in bare and "gfx-rs/wgpu" in bare
    # A name that is no owner/name at all reads as no name at all.
    assert 'data-repo="gfx-rs/wgpu"' in stale


@pytest.mark.anyio
async def test_any_owner_name_stands_as_itself(web: Harness) -> None:
    """An unconfigured repository shows whatever the store holds — nothing,
    until a refresh or an import fills it — and never lands on the default."""
    async with client(web) as http:
        page = (await http.get("/insights", params={"repo": "bevyengine/bevy"})).text
    assert 'value="bevyengine/bevy"' in page
    assert "0 PRs tracked" in page
    # The unconfigured name is typed, not suggested, until the store holds it.
    combo = page[page.index('id="insights-repo-combo"') :]
    combo = combo[: combo.index("</form>")]
    assert 'data-repo="bevyengine/bevy"' not in combo


@pytest.mark.anyio
async def test_stored_repositories_join_the_suggestions(web: Harness) -> None:
    """One flat set: the configured repositories, then what the store already
    holds from a refresh of an unconfigured repo or from an import."""
    web.insights.upsert_pr("bevyengine/bevy", snap(1))
    async with client(web) as http:
        page = (await http.get("/insights")).text
    combo = page[page.index('id="insights-repo-combo"') :]
    combo = combo[: combo.index("</form>")]
    assert 'data-repo="bevyengine/bevy"' in combo
    assert combo.index('data-repo="gfx-rs/wgpu"') < combo.index(
        'data-repo="bevyengine/bevy"'
    )


def _bare_harness(tmp_path: Path) -> Harness:
    """No repositories configured at all."""
    store = Store(tmp_path / "data.db")
    service = Service(store, Config.defaults(), Bus(), clock=lambda: NOW)
    return Harness(
        app=create_app(service),
        service=service,
        config=service.config,
        insights=InsightsStore(store),
        presses=[],
    )


@pytest.mark.anyio
async def test_no_repositories_configured_still_names_and_imports(
    tmp_path: Path,
) -> None:
    """With nothing configured the box and Import stand, so a repository can be
    named or a file can name one. Everything that needs a repository waits."""
    async with client(_bare_harness(tmp_path)) as http:
        page = await http.get("/insights")
    assert page.status_code == 200
    assert 'id="insights-repo-combo"' in page.text
    assert 'id="insights-import"' in page.text
    assert 'id="insights-no-repo"' in page.text
    assert 'id="insights-refresh"' not in page.text
    assert 'id="insights-export"' not in page.text
    assert 'id="insights-list"' not in page.text
    # With no Refresh there is no line below it, so Import stands on the box's
    # own line rather than on a bar of its own.
    head = page.text[page.text.index('class="repohead"') :]
    assert 'id="insights-import"' in head[: head.index("\n</div>")]
    assert 'class="rulebar"' not in page.text


@pytest.mark.anyio
async def test_a_named_repository_stands_with_nothing_configured(
    tmp_path: Path,
) -> None:
    """The named one is the page's subject, configured or not, so the whole view
    is there and a refresh can fill it."""
    async with client(_bare_harness(tmp_path)) as http:
        page = await http.get("/insights", params={"repo": "bevyengine/bevy"})
    assert 'value="bevyengine/bevy"' in page.text
    assert "0 PRs tracked" in page.text
    assert 'id="insights-refresh"' in page.text
    assert 'id="insights-no-repo"' not in page.text


@pytest.mark.anyio
async def test_import_with_nothing_configured_lands_on_the_file(
    tmp_path: Path,
) -> None:
    """The file names the repository, so Import pressed with none selected fills
    the store and the page lands on what it filled."""
    other = _bare_harness(tmp_path / "source")
    other.insights.upsert_pr("bevyengine/bevy", snap(1))
    blob = export_repo(other.service.store, "bevyengine/bevy")
    harness = _bare_harness(tmp_path / "here")
    async with client(harness) as http:
        posted = await http.post(
            "/insights/import", files={"file": ("bevy.insights", blob)}
        )
        assert posted.status_code == 303
        page = (await http.get(posted.headers["location"])).text
    assert 'value="bevyengine/bevy"' in page
    assert "1 PR tracked" in page
    # The store holds it now, so the box offers it without it being typed.
    combo = page[page.index('id="insights-repo-combo"') :]
    combo = combo[: combo.index("</form>")]
    assert 'data-repo="bevyengine/bevy"' in combo


@pytest.mark.anyio
async def test_the_repository_line_reports_what_is_stored(web: Harness) -> None:
    seed(web)
    web.insights.set_repo_state(
        REPO, RepoFetchState(last_refreshed_at=ago(hours=2), backfill_done=True)
    )
    async with client(web) as http:
        page = (await http.get("/insights")).text
    assert "5 PRs tracked" in page
    assert "refreshed" in page
    assert "never" not in page


@pytest.mark.anyio
async def test_an_unreadable_pull_request_is_left_out_of_the_page(
    web: Harness,
) -> None:
    seed(web)
    web.insights.mark_unreadable(REPO, 1)

    async with client(web) as http:
        page = (await http.get("/insights?state=all")).text

    assert "1" not in rows_of(page)
    assert "mipmap generation for compressed formats" not in page
    assert "4 PRs tracked" in page


def seed_merge_queue(harness: Harness) -> None:
    """Two merge queue drafts beside `seed`'s rows: one whole, one unreadable."""
    for number, title in ((6, "merge queue: checking #2"), (7, "merge queue: checking #3")):
        harness.insights.upsert_pr(
            REPO,
            snap(
                number,
                title=title,
                author="mergify",
                author_association="NONE",
                is_draft=True,
                state=PrState.CLOSED,
                created_at=ago(days=3),
                closed_at=ago(days=3) + timedelta(minutes=40),
            ),
        )
    harness.insights.replace_events(
        REPO,
        6,
        [tev("c6", 6, EventKind.CLOSED, ago(days=3) + timedelta(minutes=40))],
    )
    harness.insights.mark_unreadable(REPO, 7)


@pytest.mark.anyio
async def test_an_excluded_author_is_left_out_of_the_page(web: Harness) -> None:
    seed(web)
    seed_merge_queue(web)

    async with client(web) as http:
        page = (await http.get("/insights?state=all&q=merge")).text
        everything = (await http.get("/insights?state=all")).text
        panel = await http.get("/insights/history?number=6")

    assert rows_of(page) == []
    assert "merge queue" not in everything
    assert "mergify" not in everything
    # Neither the tracked count nor the skipped count names them.
    assert "5 PRs tracked" in everything
    assert 'id="insights-unreadable"' not in everything
    assert panel.status_code == 404


@pytest.mark.anyio
async def test_a_change_to_the_excluded_list_recomputes_the_page(
    web: Harness,
) -> None:
    seed(web)
    seed_merge_queue(web)

    async with client(web) as http:
        before = (await http.get("/insights?state=all")).text
        web.config.set_insights_excluded_authors([])
        after = (await http.get("/insights?state=all")).text

    assert "6" not in rows_of(before)
    assert "6" in rows_of(after)
    assert "6 PRs tracked" in after


@pytest.mark.anyio
async def test_a_repository_never_refreshed_says_so(web: Harness) -> None:
    async with client(web) as http:
        page = (await http.get("/insights")).text
    assert "0 PRs tracked · refreshed never" in page


# --- rows ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_seeded_rows_render_their_court_clock_note_and_badge(
    web: Harness,
) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?for=any")).text
    body = list_area(page)

    # Ready, either side, longest current wait first: an author-waiting row has
    # to be on screen for its pill and its uncoloured clock to be readable.
    assert rows_of(page) == ["1", "2", "3"]

    assert "mipmap generation for compressed formats" in body
    assert '<span class="court reviewer">reviewer</span>' in body
    assert '<span class="court author">author</span>' in body
    assert '<span class="approved">approved</span>' in body
    assert "no review yet" in body
    assert "changes requested" in body
    # 24d on the reviewer is past the bad tier; 12d is only a warning.
    assert clocked(body, "bad", "24d")
    assert clocked(body, "warn", "12d")
    # An author wait is never coloured: the project does not owe that one.
    assert clocked(body, "", "5d")
    # The title links to the pull request on GitHub, and nowhere else; the
    # copy button beside it carries the same URL.
    assert 'href="https://github.com/gfx-rs/wgpu/pull/1"' in body
    assert 'data-copy="https://github.com/gfx-rs/wgpu/pull/1"' in body


@pytest.mark.anyio
async def test_names_are_coloured_by_write_access(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        # Either side: erichdg only shepherds an author-waiting row.
        page = (await http.get("/insights?for=any")).text
    body = list_area(page)
    # admin in the permission cache, so green.
    assert '<span class="user write">cwfitzgerald</span>' in body
    # read in the cache, so yellow.
    assert '<span class="user nowrite">erichdg</span>' in body
    # A CONTRIBUTOR author has no write access, so yellow too.
    assert '<span class="user nowrite">quartzvale</span>' in body
    # Nobody shepherds #1, and that has to pop.
    assert '<span class="assignee none">unassigned</span>' in body
    # Avatars are read at render time from GitHub's CDN, never stored.
    assert 'src="https://github.com/quartzvale.png?size=40"' in body


@pytest.mark.anyio
async def test_an_unknown_write_access_is_muted(web: Harness) -> None:
    """Approximate colours never masquerade as exact."""
    web.insights.upsert_pr(
        REPO, snap(9, author="ghost", author_association="")
    )
    async with client(web) as http:
        body = list_area((await http.get("/insights")).text)
    assert '<span class="user ">ghost</span>' in body


def test_no_login_is_no_avatar() -> None:
    """`https://github.com/.png` is not an avatar, it is a broken image."""
    from oss_dashboard.web.display import avatar_url

    assert avatar_url("quartzvale") == "https://github.com/quartzvale.png?size=40"
    assert avatar_url("") is None
    assert avatar_url(None) is None


@pytest.mark.anyio
async def test_a_row_with_no_author_carries_no_avatar(web: Harness) -> None:
    """Both row shapes name the author `unknown`; neither may put a broken image
    beside the word."""
    web.insights.upsert_pr(REPO, snap(9, author="", created_at=ago(days=20)))
    async with client(web) as http:
        live = list_area((await http.get("/insights")).text)
        history = list_area((await http.get("/insights?week=2026-08-10")).text)
    for body in (live, history):
        assert 'src="https://github.com/.png' not in body
        assert "<img" not in body
        assert ">unknown</span>" in body


def seed_history(harness: Harness) -> None:
    """A closed and a merged PR, each with two finished reviewer waits.

    #7 waited 2d, then 10d, and was closed. #8 waited 2d, then 25d, and merged.
    """
    store = harness.insights
    store.upsert_pr(
        REPO,
        snap(
            7,
            title="surface configuration validation",
            state=PrState.CLOSED,
            created_at=ago(days=30),
            closed_at=ago(days=10),
        ),
    )
    store.replace_events(
        REPO,
        7,
        [
            tev(
                "a7",
                7,
                EventKind.REVIEW,
                ago(days=28),
                review_state="CHANGES_REQUESTED",
            ),
            tev("b7", 7, EventKind.PUSH, ago(days=20), actor="quartzvale"),
            tev("c7", 7, EventKind.CLOSED, ago(days=10), actor="quartzvale"),
        ],
    )
    store.upsert_pr(
        REPO,
        snap(
            8,
            title="bind group layout deduplication",
            state=PrState.MERGED,
            created_at=ago(days=40),
            closed_at=ago(days=5),
            merged_at=ago(days=5),
        ),
    )
    store.replace_events(
        REPO,
        8,
        [
            tev(
                "a8",
                8,
                EventKind.REVIEW,
                ago(days=38),
                review_state="CHANGES_REQUESTED",
            ),
            tev("b8", 8, EventKind.PUSH, ago(days=30), actor="quartzvale"),
            tev("c8", 8, EventKind.MERGED, ago(days=5), actor="cwfitzgerald"),
        ],
    )


@pytest.mark.anyio
async def test_a_closed_or_merged_row_clocks_the_total_it_waited(
    web: Harness,
) -> None:
    """History stays visible: the clock is the whole time the PR spent waiting
    for a reviewer, over every finished wait."""
    seed_history(web)
    async with client(web) as http:
        # A finished PR owes neither side now, so only an unconstrained
        # waiting-for axis holds one.
        closed = (await http.get("/insights?state=closed&for=any")).text
        merged = (await http.get("/insights?state=merged&for=any")).text

    assert clocks_of(closed) == {"7": "12d"}
    assert clocks_of(merged) == {"8": "27d"}
    # No waiting-for pill: neither side owes anything now.
    assert 'class="court' not in list_area(closed)
    assert 'class="court' not in list_area(merged)


@pytest.mark.anyio
async def test_an_open_row_still_clocks_its_current_wait(web: Harness) -> None:
    """The total is history's number; an open row keeps the running one."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?for=any")).text

    assert clocks_of(page) == {"1": "24d", "2": "12d", "3": "5d"}


@pytest.mark.anyio
async def test_a_draft_row_wears_the_draft_icon(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?state=all&for=any")).text

    assert icons_of(page)["4"] == "draft"
    # Every other state keeps the glyph it had.
    assert icons_of(page)["1"] == "open"
    assert icons_of(page)["5"] == "merged"
    assert '<svg class="icon draft" viewBox="0 0 16 16"' in list_area(page)
    # The draft glyph is the muted one GitHub draws.
    assert ".type .draft { fill:var(--muted); }" in _static("app.css")


@pytest.mark.anyio
async def test_a_closed_pull_request_is_red_everywhere(
    web: Harness,
) -> None:
    """GitHub draws a closed pull request red and a completed issue purple; the
    shared rules follow, so the dashboard and Insights agree."""
    seed_history(web)
    async with client(web) as http:
        page = (await http.get("/insights?state=all&for=any")).text
    assert icons_of(page) == {"7": "closed", "8": "merged"}
    css = _static("app.css")
    assert ".type .closed { fill:var(--danger); }" in css
    assert ".type .todo, .type .unknown { fill:var(--muted); }" in css
    assert ".type .open { fill:var(--success); }" in css
    assert ".type .merged, .type .completed { fill:var(--done); }" in css
    assert ".type .draft { fill:var(--muted); }" in css


@pytest.mark.anyio
async def test_the_page_spells_the_default_state_ready(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?for=any")).text
        named = (await http.get("/insights?state=ready&for=any")).text
        stale = (await http.get("/insights?state=open&for=any")).text
    assert "State: ready " in filter_area(page)
    assert "open · non-draft" not in page
    assert "<b>3</b> ready" in head_area(page)
    assert "every ready PR waiting on a reviewer that week" in page
    # The spelling the URL names round-trips, and the old one is junk.
    assert rows_of(named) == rows_of(page)
    assert rows_of(stale) == rows_of(page)
    assert "State: ready " in filter_area(stale)


# --- counts -------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_header_counts_are_filter_shortcuts(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
    head = head_area(page)
    # A bare URL already stands on the reviewer door, so that is the bold one.
    assert '<span class="num">3</span> ready' in head
    assert "<b>2</b> waiting for reviewer" in head
    assert '<span class="num">1</span> approved' in head
    assert '<span class="num">1</span> drafts' in head
    # Each count is the filter that would select it, and the current one says so.
    # The ready and approved doors widen the waiting-for axis, which reads as
    # `any`; drafts wait on nobody, so `any` is that door's own default.
    assert 'href="?for=any"' in head
    assert 'href="?for=any&amp;approved=1"' in head
    assert 'href="?state=draft"' in head
    assert re.search(r'href="\?"[^>]*aria-current="true"', head)


@pytest.mark.anyio
async def test_the_current_shortcut_is_the_one_marked(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        body = list_area((await http.get("/insights?for=any")).text)
    marked = re.findall(r'href="\?([^"]*)"[^>]*aria-current="true"', body)
    assert marked == ["for=any"]


def head_area(page: str) -> str:
    """The header row of counts, so the stat block cannot answer for it."""
    body = page[page.index('class="listhead"') :]
    return body[: body.index("</div>")]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "bold"),
    [
        ("for=any", "3"),
        ("for=reviewer", "2"),
        ("approved=1", "1"),
        ("state=draft", "1"),
    ],
)
async def test_only_the_count_matching_the_view_is_bold(
    web: Harness, query: str, bold: str
) -> None:
    """One count is bold and it is the one the view is standing on."""
    seed(web)
    async with client(web) as http:
        head = head_area((await http.get(f"/insights?{query}")).text)
    assert re.findall(r"<b>(\d+)</b>", head) == [bold]
    # The other three are plain, and bold is a real step in weight.
    assert len(re.findall(r'<span class="num">\d+</span>', head)) == 3
    css = _static("app.css")
    assert ".listhead .cnt { color:var(--muted); font-weight:400; }" in css
    assert ".listhead .cnt b { color:inherit; font-weight:700;" in css


@pytest.mark.anyio
async def test_a_view_on_no_shortcut_bolds_no_count(web: Harness) -> None:
    """`all` is not one of the four doors, so no count matches the view."""
    seed(web)
    async with client(web) as http:
        head = head_area((await http.get("/insights?state=all")).text)
    assert re.findall(r"<b>(\d+)</b>", head) == []
    assert "aria-current" not in head


@pytest.mark.anyio
async def test_the_stat_row_restates_the_counts(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
    assert "<b>3</b> open + 1 drafts" in page
    assert "<b>2</b> waiting for reviewer (67%)" in page
    assert "<b>1</b> approved unmerged, oldest 12d" in page


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("association", "gated"),
    [("MEMBER", True), ("CONTRIBUTOR", False), ("NONE", False)],
)
async def test_only_an_approval_with_write_access_counts_as_approved(
    web: Harness, association: str, gated: bool
) -> None:
    """Without write access — or with none known — an approval is an ordinary
    reviewer action, so it hands the PR to its author and earns no badge."""
    web.insights.upsert_pr(REPO, snap(11, created_at=ago(days=20)))
    web.insights.replace_events(
        REPO,
        11,
        [
            tev(
                "a11",
                11,
                EventKind.REVIEW,
                ago(days=6),
                actor="drifter",
                association=association,
                review_state="APPROVED",
            )
        ],
    )
    async with client(web) as http:
        # Either side: without write access the approval hands #11 to its author.
        page = (await http.get("/insights?for=any")).text
    body = list_area(page)

    assert ('<span class="approved">approved</span>' in body) is gated
    assert f"<b>{1 if gated else 0}</b> approved" in body
    assert clocks_of(page) == {"11": "6d"}
    if gated:
        assert '<span class="court reviewer">reviewer</span>' in body
        assert "<b>1</b> waiting for reviewer" in body
        assert "approved</span>" in body
    else:
        assert '<span class="court author">author</span>' in body
        assert "<b>0</b> waiting for reviewer" in body
        assert "review left" in body


# --- filters ------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # A bare URL waits on a reviewer, so #3 is out until the axis is widened.
        ("", ["1", "2"]),
        ("for=any", ["1", "2", "3"]),
        ("state=draft&for=any", ["4"]),
        ("state=merged&for=any", ["5"]),
        ("state=closed", []),
        # #5 merged after ten days of reviewer wait, which is the clock it shows
        # and the wait it sorts by: between #2's twelve days and #3's five.
        ("state=all&for=any", ["1", "2", "5", "3", "4"]),
        ("for=reviewer", ["1", "2"]),
        ("for=author", ["3"]),
        ("waiting=1d&for=any", ["1", "2", "3"]),
        ("waiting=1w", ["1", "2"]),
        ("waiting=30d", []),
        ("author=write", ["2"]),
        ("author=nowrite&for=any", ["1", "3"]),
        ("assignee=cwfitzgerald", ["2"]),
        ("assignee=erichdg&for=any", ["3"]),
        (f"assignee={UNASSIGNED}", ["1"]),
        ("approved=1", ["2"]),
        ("q=metal&for=any", ["3"]),
        ("q=METAL&for=any", ["3"]),
        # The search reads the author, the assignees and the number as well as
        # the title. #2 is the one PR another login wrote.
        ("q=jmartin-dev", ["2"]),
        ("q=QUARTZVALE&for=any", ["1", "3"]),
        ("q=erichdg&for=any", ["3"]),
        ("q=%233&for=any", ["3"]),
        ("q=3&for=any", ["3"]),
        ("q=nothing here", []),
        ("for=reviewer&author=nowrite", ["1"]),
    ],
)
async def test_every_filter_axis_filters(
    web: Harness, query: str, expected: list[str]
) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?{query}")).text
    assert rows_of(page) == expected


@pytest.mark.anyio
async def test_the_search_does_not_read_the_repository(web: Harness) -> None:
    """The page is one repository, so its name is on every row and would be a
    needle that selects everything."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?q=wgpu&for=any")).text
    assert rows_of(page) == []


@pytest.mark.anyio
async def test_no_search_match_crosses_two_fields(web: Harness) -> None:
    """The fields are joined, so a needle spanning the join must not match: the
    title's last word and the author's first are not adjacent text."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?q=metalquartzvale&for=any")).text
        spaced = (await http.get("/insights?q=metal+quartzvale&for=any")).text
    assert rows_of(page) == []
    assert rows_of(spaced) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("needle", "expected"),
    [
        ("owing", ["23"]),
        ("jmartin-dev", ["24"]),
        ("%2324", ["24"]),
        ("nothing here", []),
    ],
)
async def test_a_snapshot_row_searches_the_same_fields(
    web: Harness, needle: str, expected: list[str]
) -> None:
    """One bar, both list shapes: a week's rows answer title, author and number
    exactly as the live rows do."""
    seed_week(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?{WEEK}&state=all&for=any&q={needle}")).text
    assert rows_of(page) == expected


@pytest.mark.anyio
async def test_a_snapshot_search_reads_the_assignee_it_had_then(web: Harness) -> None:
    """The search reads the same assignees the row draws and the axis filters
    on, which for a week are the ones the entry held."""
    seed_assigned(web)
    async with client(web) as http:
        week = (await http.get(f"/insights?{WEEK}&state=all&q=erichdg")).text
        live = (await http.get("/insights?state=all&q=erichdg")).text
    assert rows_of(week) == ["30"]
    assert rows_of(live) == ["31"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("state=draft&state=merged&for=any", ["5", "4"]),
        ("state=ready&state=draft&for=any", ["1", "2", "3", "4"]),
        (
            "state=ready&state=draft&state=closed&state=merged&for=any",
            ["1", "2", "5", "3", "4"],
        ),
        # A non-ready State choice lifts the waiting-for default on its own.
        ("state=draft&state=merged", ["5", "4"]),
        ("state=merged", ["5"]),
        ("author=write&author=nowrite&for=any", ["1", "2", "3"]),
        ("assignee=cwfitzgerald&assignee=erichdg&for=any", ["2", "3"]),
        # A named user or nobody: the sentinel is a value on the axis like any
        # login, so the two OR.
        (f"assignee=erichdg&assignee={UNASSIGNED}&for=any", ["1", "3"]),
        (f"assignee=cwfitzgerald&assignee={UNASSIGNED}", ["1", "2"]),
        ("assignee=CWFITZGERALD&assignee=nobody-here", ["2"]),
        # Axes still AND across the OR within each one.
        ("state=all&assignee=cwfitzgerald&assignee=erichdg&for=author", ["3"]),
        (f"state=draft&state=merged&assignee={UNASSIGNED}&for=any", ["5", "4"]),
        ("state=draft&state=merged&assignee=erichdg", []),
    ],
)
async def test_values_within_an_axis_or(
    web: Harness, query: str, expected: list[str]
) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?{query}")).text
    assert rows_of(page) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("sort", "expected"),
    [
        ("", ["1", "2", "3"]),
        ("sort=waiting", ["1", "2", "3"]),
        ("sort=newest", ["3", "1", "2"]),
        ("sort=oldest", ["2", "1", "3"]),
    ],
)
async def test_the_sort_orders(web: Harness, sort: str, expected: list[str]) -> None:
    """Either side, so all three open rows are on screen and an order can be
    read off them."""
    seed(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?for=any&{sort}")).text
    assert rows_of(page) == expected


@pytest.mark.anyio
async def test_a_closed_row_sorts_by_the_wait_it_shows(web: Harness) -> None:
    """A closed or merged row shows the whole time it spent waiting for a
    reviewer, and the default sort reads that same clock. Sorting on a stopped
    clock instead would collapse a closed view to pull-request order while every
    row displays a wait."""
    seed(web)
    # The shorter wait carries the lower number, so pull-request order and wait
    # order disagree and only one of them can be what the list shows.
    web.insights.upsert_pr(
        REPO,
        snap(
            7,
            title="closed the day after it was filed",
            state=PrState.CLOSED,
            created_at=ago(days=40),
            closed_at=ago(days=39),
        ),
    )
    web.insights.replace_events(
        REPO, 7, [tev("c7", 7, EventKind.CLOSED, ago(days=39), actor="cwfitzgerald")]
    )
    web.insights.upsert_pr(
        REPO,
        snap(
            8,
            title="long neglect, closed unmerged",
            state=PrState.CLOSED,
            created_at=ago(days=100),
            closed_at=ago(days=30),
        ),
    )
    web.insights.replace_events(
        REPO, 8, [tev("c8", 8, EventKind.CLOSED, ago(days=30), actor="cwfitzgerald")]
    )
    async with client(web) as http:
        page = (await http.get("/insights?state=closed&for=any")).text
    assert rows_of(page) == ["8", "7"]
    assert clocks_of(page) == {"7": "1d", "8": "70d"}


@pytest.mark.anyio
async def test_the_assignee_menu_offers_the_logins_in_the_data(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
    assert 'href="?assignee=cwfitzgerald"' in page
    assert 'href="?assignee=erichdg"' in page
    assert "assignee=someone-else" not in page


@pytest.mark.anyio
async def test_an_author_whose_access_is_unknown_matches_neither_value(
    web: Harness,
) -> None:
    """Write access that is unknown is neither of the two, so no Author filter
    selects it, both values ticked included."""
    seed(web)
    web.insights.upsert_pr(
        REPO, snap(6, title="unknown access", author="ghost", author_association="")
    )
    async with client(web) as http:
        bare = rows_of((await http.get("/insights")).text)
        write = rows_of((await http.get("/insights?author=write")).text)
        both = rows_of((await http.get("/insights?author=write&author=nowrite")).text)
    assert "6" in bare
    assert "6" not in write
    assert "6" not in both


@pytest.mark.anyio
async def test_a_widened_axis_stands_on_no_shortcut(web: Harness) -> None:
    """A count reads current only where the view is what the click builds, so an
    axis holding two values is standing on none of them."""
    seed(web)
    async with client(web) as http:
        both = list_area((await http.get("/insights?state=ready&state=draft")).text)
    assert 'aria-current="true"' not in both


@pytest.mark.anyio
async def test_the_filter_bar_marks_every_value_an_axis_holds(web: Harness) -> None:
    """The dashboard's dropdown grammar: each chosen value marked, and the count
    of them on the summary of an axis that is unfiltered by default."""
    seed(web)
    async with client(web) as http:
        page = (
            await http.get(
                f"/insights?state=draft&state=merged&assignee=erichdg"
                f"&assignee={UNASSIGNED}&for=author"
            )
        ).text
    bar = filter_area(page)
    assert marked(bar) == {
        "draft",
        "merged",
        "author",
        "Unassigned",
        "erichdg",
        "waiting",
    }
    # State and Waiting for always carry a value, so their summaries name it.
    assert "State: draft or merged" in bar
    assert "Waiting for: author " in bar
    assert 'Assignee <span class="badge">2</span>' in bar


@pytest.mark.anyio
async def test_a_filter_menu_item_is_a_toggle_on_what_is_already_chosen(
    web: Harness,
) -> None:
    """A click adds to the axis or takes one value off it, and never disturbs
    another axis.

    The waiting-for axis is held on `author` rather than on its default, so the
    axis a click does not name is one the URL actually has to carry.
    """
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?state=draft&for=author")).text
    bar = filter_area(page)
    assert 'href="?state=draft&amp;state=closed&amp;for=author">closed</a>' in bar
    # Waiting for replaces rather than ticks, so its entries name themselves.
    assert 'href="?state=draft&amp;for=author">author</a>' in bar
    assert 'href="?state=draft&amp;for=any">any</a>' in bar


@pytest.mark.anyio
async def test_the_search_form_carries_every_value_of_a_multi_axis(
    web: Harness,
) -> None:
    """A GET form drops whatever it does not carry, so its hidden fields repeat
    the way the URL does."""
    seed(web)
    async with client(web) as http:
        page = (
            await http.get("/insights?state=draft&state=merged&for=reviewer")
        ).text
    form = filter_area(page)
    form = form[form.index('class="search"') :]
    assert form.count('name="state"') == 2
    assert form.count('name="for"') == 1


@pytest.mark.anyio
async def test_one_repositorys_rows_never_show_under_another(web: Harness) -> None:
    seed(web)
    web.insights.upsert_pr(OTHER, snap(1, title="solo work"))
    async with client(web) as http:
        mine = (await http.get("/insights", params={"repo": OTHER})).text
    assert "solo work" in mine
    assert "mipmap generation" not in mine


# --- the response rule --------------------------------------------------------


@pytest.mark.anyio
async def test_the_rule_changes_the_derived_answer_and_fetches_nothing(
    web: Harness,
) -> None:
    """A comment by an assignee is a reviewer action under the default rule and
    is not one under reviews-only, so the same stored timeline reads differently
    and nothing is fetched to say so."""
    web.insights.upsert_pr(
        REPO, snap(7, title="rule sensitive", assignees=("erichdg",))
    )
    web.insights.replace_events(
        REPO,
        7,
        [
            tev(
                "a7",
                7,
                EventKind.ASSIGNED,
                ago(days=20),
                actor="cwfitzgerald",
                subject="erichdg",
            ),
            tev(
                "c7",
                7,
                EventKind.COMMENT,
                ago(days=6),
                actor="erichdg",
                association="CONTRIBUTOR",
            ),
        ],
    )
    async with client(web) as http:
        # Either side: the rule is what moves #7 between them, so the axis may
        # not be the thing that decides whether it is on screen.
        default = list_area((await http.get("/insights?for=any")).text)
        reviews = list_area((await http.get("/insights?for=any&rule=reviews")).text)
        writes = list_area((await http.get("/insights?for=any&rule=write")).text)

    assert '<span class="court author">author</span>' in default
    assert clocked(default, "", "6d")
    # Reviews only: the comment is not a reviewer action, so the PR still waits
    # on a reviewer, from the day it was filed.
    assert '<span class="court reviewer">reviewer</span>' in reviews
    assert clocked(reviews, "bad", "24d")
    # Write-access comments: this commenter is a CONTRIBUTOR, so it reads the
    # same as reviews only.
    assert '<span class="court reviewer">reviewer</span>' in writes
    assert web.presses == []


@pytest.mark.anyio
async def test_the_rulebar_marks_the_active_frame(web: Harness) -> None:
    async with client(web) as http:
        default = (await http.get("/insights")).text
        reviews = (await http.get("/insights?rule=reviews")).text
        writes = (await http.get("/insights?rule=write")).text
    assert '<a href="?" aria-pressed="true">Assignees</a>' in default
    assert '<a href="?rule=write" aria-pressed="true">Write access</a>' in writes
    assert '<a href="?rule=reviews" aria-pressed="true">Reviews only</a>' in reviews
    # The labels were renamed and the stored values were not.
    assert 'href="?rule=write"' in default and 'href="?rule=reviews"' in default


# --- the chart ----------------------------------------------------------------


def embedded_weeks(page: str) -> dict:
    match = re.search(
        r'<script type="application/json" id="insights-weeks">(.*?)</script>',
        page,
        re.S,
    )
    assert match is not None
    return json.loads(match.group(1))


@pytest.mark.anyio
async def test_the_weekly_data_is_embedded_for_the_chart(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
    data = embedded_weeks(page)
    assert data["percentiles"] == [25, 50, 90, 95, 99, 100]
    # Every chip is on by default, so the two lists agree until the URL says so.
    assert data["visible"] == [25, 50, 90, 95, 99, 100]
    # The first week holds the earliest PR creation, the last one holds now.
    assert data["weeks"][0]["start"] == "2026-06-15"
    assert data["weeks"][-1]["start"] == "2026-08-17"
    last = data["weeks"][-1]
    assert last["count"] == 2
    assert last["label"] == "Aug 17, 2026"
    # Fractional days, so one axis reads in one unit.
    assert last["p"]["50"] == pytest.approx(18.0, abs=0.01)
    # Four weeks back by default.
    assert data["cmp"] == "2026-07-20"


@pytest.mark.anyio
async def test_the_visible_chips_and_the_baseline_come_from_the_url(
    web: Harness,
) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?pct=90&pct=99&cmp=2026-06-22")).text
    data = embedded_weeks(page)
    assert data["visible"] == [90, 99]
    assert data["cmp"] == "2026-06-22"
    assert 'data-pct="90" style="--pc:var(--chart-p90)" aria-pressed="true"' in page
    assert 'data-pct="25" style="--pc:var(--chart-p25)" aria-pressed="false"' in page


@pytest.mark.anyio
async def test_a_baseline_outside_the_history_is_clamped_into_it(
    web: Harness,
) -> None:
    """A bookmark from before a backfill still names a real week."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?cmp=2019-01-07")).text
    assert embedded_weeks(page)["cmp"] == "2026-06-15"


def range_area(page: str) -> str:
    """The preset chips and the Custom chip beside them, before the scale."""
    seg = page[page.index('id="rangeseg"') :]
    return seg[: seg.index('id="scaleseg"')]


@pytest.mark.anyio
async def test_the_range_selector_offers_the_windows_and_all_time(
    web: Harness,
) -> None:
    """The chips are fixed: the relative windows, the year to date, all time,
    and the Custom chip that opens the date inputs."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
    seg = range_area(page)
    for key, label in INSIGHTS_RANGE_WINDOWS.items():
        assert f'data-range="{key}"' in seg
        assert f">{label}</a>" in seg
    assert [key for key in INSIGHTS_RANGE_WINDOWS] == ["1m", "3m", "6m", "12m", "ytd"]
    assert ">YTD</a>" in seg
    # All time is the default, so it is the pressed one and it names no range.
    assert '<a data-range="" href="?" aria-pressed="true">All</a>' in seg
    # No custom window stands, so the chip is unpressed and names none.
    assert '<summary class="btn" aria-pressed="false">Custom…</summary>' in seg
    assert 'name="rf"' in seg and 'name="rt"' in seg


@pytest.mark.anyio
async def test_the_range_the_url_names_is_the_pressed_one(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?range=3m")).text
        ytd = range_area((await http.get("/insights?range=ytd")).text)
    seg = range_area(page)
    assert 'aria-pressed="true">3m</a>' in seg
    assert 'aria-pressed="false">All</a>' in seg
    assert 'aria-pressed="true">YTD</a>' in ytd
    # Every week still travels: the window is drawn client-side.
    assert len(embedded_weeks(page)["weeks"]) == 10


@pytest.mark.anyio
async def test_a_custom_range_gets_its_own_chip_and_a_way_to_clear_it(
    web: Harness,
) -> None:
    """A dragged or typed window is no preset, so no preset reads pressed; the
    Custom chip says one is standing, opens on its two ends, and carries the
    way out."""
    seed(web)
    async with client(web) as http:
        seg = range_area(
            (await http.get("/insights?range=2026-06-15..2026-07-20")).text
        )
    assert 'title="2026-06-15..2026-07-20"' in seg
    assert 'aria-pressed="true"' in seg and ">Custom…</summary>" in seg
    assert 'name="rf" value="2026-06-15"' in seg
    assert 'name="rt" value="2026-07-20"' in seg
    # Clearing it names no range, and nothing else reads pressed.
    assert seg.count('aria-pressed="true"') == 1
    assert '<a class="mi quiet" data-range="" href="?">Clear</a>' in seg
    assert '<a data-range="" href="?" aria-pressed="false">All</a>' in seg


@pytest.mark.anyio
async def test_the_date_inputs_write_the_same_window_without_a_script(
    web: Harness,
) -> None:
    """The form submits its two ends as `rf` and `rt` and the server reads them
    as the canonical custom window, so the inputs work where a drag cannot."""
    seed(web)
    async with client(web) as http:
        pair = (await http.get("/insights?rf=2026-06-15&rt=2026-07-20")).text
        mixed = (await http.get("/insights?range=1m&rf=2026-06-15&rt=2026-07-20")).text
        reversed_pair = (await http.get("/insights?rf=2026-07-20&rt=2026-06-15")).text
    assert chip_verdict(pair) == "2026-06-15..2026-07-20"
    # A written range outranks the pair, and a reversed pair reads as all time.
    assert chip_verdict(mixed) == "1m"
    assert chip_verdict(reversed_pair) is None


def scale_area(page: str) -> str:
    seg = page[page.index('id="scaleseg"') :]
    return seg[: seg.index("\n    </span>")]


@pytest.mark.anyio
async def test_the_scale_toggle_is_pressed_by_the_url(web: Harness) -> None:
    """Two chips beside the window chips, each a link the server presses. Linear
    is the default, so it names no scale, and either link keeps the window."""
    seed(web)
    async with client(web) as http:
        default = scale_area((await http.get("/insights")).text)
        asinh = scale_area((await http.get("/insights?range=3m&scale=asinh")).text)
    assert '<a data-scale="" href="?" aria-pressed="true">Linear</a>' in default
    assert (
        '<a data-scale="asinh" href="?scale=asinh" aria-pressed="false">Asinh</a>'
        in default
    )
    assert default.count('aria-pressed="true"') == 1
    assert 'aria-pressed="true">Asinh</a>' in asinh
    assert '<a data-scale="" href="?range=3m" aria-pressed="false">Linear</a>' in asinh
    assert asinh.count('aria-pressed="true"') == 1


@pytest.mark.anyio
async def test_the_payload_carries_the_scale_the_server_read(web: Harness) -> None:
    """The chart mounts on the scale the server read, not on a second reading of
    the query the script makes."""
    seed(web)
    async with client(web) as http:
        assert embedded_weeks((await http.get("/insights")).text)["scale"] == "linear"
        asinh = (await http.get("/insights?scale=asinh")).text
        junk = (await http.get("/insights?scale=sideways")).text
    assert embedded_weeks(asinh)["scale"] == "asinh"
    assert embedded_weeks(junk)["scale"] == "linear"


def chip_verdict(page: str) -> object:
    """Which range the rendered chips say is standing: a key, a window, or None."""
    seg = range_area(page)
    pressed = re.findall(r'data-range="([^"]*)"[^>]*aria-pressed="true"', seg)
    custom = re.search(r'<summary[^>]*aria-pressed="true"[^>]*title="([^"]*)"', seg)
    if custom:
        assert not pressed, seg
        return custom.group(1)
    assert len(pressed) == 1, seg
    return pressed[0] or None


def drawn_weeks(page: str) -> list[str]:
    """The weeks the payload says the drawn window holds, in order."""
    return [
        week["start"] for week in embedded_weeks(page)["weeks"] if week.get("win")
    ]


def table_weeks(page: str, which: int = 0) -> list[str]:
    """The weeks one accessible table carries, by the label each row leads with.

    `which` picks the table: the wait chart's first, the throughput chart's
    second. Each is read alone, so one cannot answer for the other.
    """
    body = page
    for _ in range(which + 1):
        body = body[body.index('class="astable"') + 1 :]
    return re.findall(r"<td>([A-Z][a-z]{2} \d+, \d{4})</td>", body[: body.index("</table>")])


# The seeded repository holds the ten weeks from Jun 15 to Aug 17, 2026.
ALL_WEEKS = [
    "2026-06-15",
    "2026-06-22",
    "2026-06-29",
    "2026-07-06",
    "2026-07-13",
    "2026-07-20",
    "2026-07-27",
    "2026-08-03",
    "2026-08-10",
    "2026-08-17",
]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("raw", "chip", "window"),
    [
        # The four the script used to read differently from the server.
        ("2024-06-01..2024-01-01", None, ALL_WEEKS),
        ("20260615..20260720", "2026-06-15..2026-07-20", ALL_WEEKS[:6]),
        ("2026-W25..2026-W30", "2026-06-15..2026-07-20", ALL_WEEKS[:6]),
        ("%201m", "1m", ALL_WEEKS[5:]),
        # And the ones both already agreed on.
        ("", None, ALL_WEEKS),
        ("1m", "1m", ALL_WEEKS[5:]),
        ("ytd", "ytd", ALL_WEEKS),
        ("2026-06-15..2026-07-20", "2026-06-15..2026-07-20", ALL_WEEKS[:6]),
        ("sideways", None, ALL_WEEKS),
    ],
)
async def test_the_payload_carries_the_window_the_server_read(
    web: Harness, raw: str, chip: str | None, window: list[str]
) -> None:
    """One reading, one answer. Every week travels, each saying whether the drawn
    window holds it, so the chips, the lines and the table agree on a reversed,
    compact or ill-spelled range instead of each reading it again."""
    seed(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?range={raw}")).text
    assert chip_verdict(page) == chip
    assert drawn_weeks(page) == window
    # The table is the same weeks, by their labels.
    assert len(table_weeks(page)) == len(window)


@pytest.mark.anyio
async def test_a_range_no_chip_offers_reads_as_all_time(web: Harness) -> None:
    """The chart draws every week for a range that cannot be read — a stale
    bookmark, a calendar year from before the ranges changed — so All is the
    chip that says what is drawn, and no custom chip appears."""
    web.insights.upsert_pr(REPO, snap(9, created_at=ago(days=1300)))
    async with client(web) as http:
        stale = range_area((await http.get("/insights?range=1999")).text)
        year = range_area((await http.get("/insights?range=2025")).text)
        half = range_area((await http.get("/insights?range=2026-06-15..")).text)
    for seg in (stale, year, half):
        assert 'aria-pressed="true">All</a>' in seg
        assert '<summary class="btn" aria-pressed="false">Custom…</summary>' in seg


@pytest.mark.anyio
async def test_a_range_is_carried_by_the_links_around_it(web: Harness) -> None:
    """The range is a filter like every other, so a shortcut, a repository
    change and the way out of a snapshot all keep it."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?range=6m&week=2026-07-20")).text
    assert "range=6m" in list_area(page)
    async with client(web) as http:
        fragment = (await http.get("/insights/list?range=6m&week=2026-07-20")).text
    assert "range=6m" in fragment


def week_button(page: str) -> str:
    button = page[page.index('id="insights-weekbtn"') :]
    return button[: button.index("</a>")]


@pytest.mark.anyio
async def test_the_way_back_shows_only_while_a_week_is_open(web: Harness) -> None:
    """A click opens a week's snapshot outright, so there is nothing to arm: the
    button is the way back, hidden until there is somewhere to come back from."""
    seed(web)
    async with client(web) as http:
        live = (await http.get("/insights")).text
        history = (await http.get("/insights?week=2026-07-20&cmp=2026-07-20")).text
    assert "hidden" in week_button(live)
    assert "Back to now" in week_button(live)
    back = week_button(history)
    assert "hidden" not in back
    # It leaves the baseline standing and only closes the snapshot.
    assert 'href="?cmp=2026-07-20"' in back


def pct_area(page: str) -> str:
    body = page[page.index('id="pctstats"') :]
    return body[: body.index("\n  </div>")]


@pytest.mark.anyio
async def test_the_percentile_row_is_server_rendered_with_its_baseline_link(
    web: Harness,
) -> None:
    """The row exists without a script: the baseline is a real link into that
    week's snapshot, and every percentile carries a value and a delta."""
    seed(web)
    async with client(web) as http:
        row = pct_area((await http.get("/insights")).text)
    # Four weeks back by default, and the label is the door into that week.
    assert (
        '<a href="?week=2026-07-20" class="cmplabel" '
        "title=\"Open this week's snapshot\">vs week of Jul 20, 2026 · 4w ago</a>" in row
    )
    for entry in (
        '<span class="sw" style="--pc:var(--chart-p25)"></span>p25 <b>15d</b>'
        ' <span class="delta up">(+10d)</span>',
        "p50 <b>18d</b>",
        "p90 <b>23d</b>",
        "p95 <b>23d</b>",
        "p99 <b>24d</b>",
        "p100 <b>24d</b>",
    ):
        assert entry in row, entry
    # Every one of them, whether its chip is on or not.
    assert len(re.findall(r"<b>[^<]*</b>", row)) == len(PERCENTILES)


@pytest.mark.anyio
async def test_the_baseline_link_carries_the_week_the_url_names(web: Harness) -> None:
    """The URL is the state, so the row compares against the week it names and
    the link opens that one — the rest of the view kept."""
    seed(web)
    async with client(web) as http:
        row = pct_area((await http.get("/insights?cmp=2026-06-22&for=author")).text)
    assert "vs week of Jun 22, 2026 · 8w ago" in row
    assert 'href="?for=author&amp;cmp=2026-06-22&amp;week=2026-06-22"' in row


@pytest.mark.anyio
async def test_an_empty_repository_renders_no_percentile_row(web: Harness) -> None:
    """Nothing stored is no baseline to compare against, so the row is empty
    rather than inventing a week."""
    async with client(web) as http:
        page = (await http.get("/insights")).text
    assert pct_area(page).strip() == 'id="pctstats">'


@pytest.mark.anyio
async def test_a_fragment_swap_leaves_one_percentile_row(web: Harness) -> None:
    """The row travels inside the fragment the browser replaces wholesale, so a
    press that lands rows cannot leave a second one behind."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
        fragment = (await http.get("/insights/list")).text
    assert page.count('id="pctstats"') == 1
    assert fragment.count('id="pctstats"') == 1
    assert pct_area(fragment) == pct_area(page)


@pytest.mark.anyio
async def test_the_baseline_the_url_names_keeps_its_own_door_open(
    web: Harness,
) -> None:
    """A click writes the week into the URL, so the way into that week's snapshot
    survives a reload: the row's baseline label is it."""
    seed(web)
    async with client(web) as http:
        armed = (await http.get("/insights?cmp=2026-06-22")).text
    assert 'href="?cmp=2026-06-22&amp;week=2026-06-22"' in pct_area(armed)
    assert "hidden" in week_button(armed)


def test_a_click_sets_the_baseline_and_opens_that_week_at_once() -> None:
    """One gesture: the week becomes the baseline and the list becomes its
    snapshot, in place. Nothing arms a second step."""
    js = _static("app.js")
    handler = js[js.index("function pickWeek(at)") :]
    handler = handler[: handler.index("\n    }")]
    assert "params.set('cmp', cmpWeek.start);" in handler
    assert "params.set('week', cmpWeek.start);" in handler
    assert handler.count("goInPlace(params)") == 1
    assert "armSnapshot" not in js
    # Either chart's click is that one gesture; neither has a second road.
    assert "if (!dragged) pickWeek(plot.cursor.idx);" in js
    assert "flowPlot.over.addEventListener('click', () => pickWeek(flowPlot.cursor.idx));" in js


def test_a_time_period_changes_where_it_stands() -> None:
    """A range chip and the way back out of a week move the window, not the
    page: one history entry, the view swapped, the scroll where it was. The rule
    toggle and the filters are no time period, so they still navigate."""
    js = _static("app.js")
    move = js[js.index("function goInPlace(params)") :]
    move = move[: move.index("\n  }")]
    assert "history.pushState(null, '', queryHref(params));" in move
    assert "insightsRelist(true);" in move
    assert "if (insightsPage) insightsRelist(true);" in js
    assert "#insights-rule" not in js


def test_only_the_newest_relist_may_write_the_list() -> None:
    """Two quick moves are two fetches and they can land out of order. A stale
    answer is dropped rather than allowed to bury the newer one, which would
    leave the list on one week and the URL on another."""
    js = _static("app.js")
    relist = js[js.index("async function insightsRelist(force)") :]
    relist = relist[: relist.index("\n  }\n")]
    assert "const gen = ++relistGen;" in relist
    # Checked after both awaits: the response and its body.
    assert "if (!res.ok || gen !== relistGen) return;" in relist
    assert "const html = await res.text();" in relist
    assert relist.count("if (gen !== relistGen) return;") == 1
    assert relist.index("if (gen !== relistGen) return;") < relist.index(
        "insightsPage.innerHTML = html;"
    )


def test_the_view_already_on_screen_is_not_a_move() -> None:
    """Pressing the chip that is already pressed may not stack a history entry,
    and parameter order is not state, so the same axes reordered are the same
    view."""
    js = _static("app.js")
    move = js[js.index("function goInPlace(params)") :]
    move = move[: move.index("\n  }")]
    assert "if (sameQuery(params)) return;" in move
    assert move.index("if (sameQuery(params)) return;") < move.index("pushState")
    same = js[js.index("function sameQuery(params)") :]
    same = same[: same.index("\n  }")]
    assert ".sort().join('&')" in same


def test_no_control_is_decided_by_the_script_reading_the_query() -> None:
    """Every control is the server's answer to this URL: the chips it presses,
    the way back it hides, the hrefs it builds. The script moves the URL and
    swaps the view; it reads the query for nothing but a dragged window."""
    js = _static("app.js")
    for gone in (
        "syncRangeChips",
        "syncWeekButton",
        "rangeVerdict",
        "params.has('week')",
        "PRESET_MONTHS",
        "rangecustom",
        "insights-table",
    ):
        assert gone not in js, gone
    # An in-place move takes its query from the link the server rendered, and
    # every one of them is a query the server wrote.
    assert "const IN_PLACE = 'a[href^=\"?\"]';" in js
    handler = js[js.index("insightsPage.addEventListener('click'") :]
    handler = handler[: handler.index("\n    });")]
    assert "const move = event.target.closest(IN_PLACE);" in handler
    assert (
        "goInPlace(new URL(move.href, window.location.href).searchParams);" in handler
    )
    # A drag and the typed pair are the two windows the server cannot have
    # rendered a chip for.
    assert js.count("withRange(") == 3


def test_a_drag_across_the_chart_names_a_window_of_whole_weeks() -> None:
    """The band is uPlot's; the window is the URL's. Both ends fall back to the
    Monday of the week they land in, and a drag too short to be one is a click."""
    js = _static("app.js")
    assert "drag: { x: true, y: false, setScale: false, dist: DRAG_MIN }" in js
    assert "select: { show: true }" in js
    up = js[js.index("function onUp()") :]
    up = up[: up.index("\n    }\n")]
    assert "if (!band || band.width < DRAG_MIN) {" in up
    assert "if (band && band.width) clearBand();\n        return;" in up
    assert "monday(plot.posToVal(band.left, 'x'))" in up
    assert "withRange(from + '..' + to)" in up


def test_the_drawn_window_is_the_one_the_server_read() -> None:
    """One reading decides what a range means. Each week the payload carries says
    whether the window holds it, so the chips, the lines, the table and the list
    cannot disagree about a stale bookmark."""
    js = _static("app.js")
    assert "const WEEKS = ALL.filter((week) => week.win);" in js
    assert "function windowed()" not in js
    assert "urlParams" not in js
    assert "get('range')" not in js
    # Calendar years are no longer ranges anywhere.
    assert "YEARS" not in js


def test_the_foot_only_names_a_dashed_line_that_is_drawn() -> None:
    """A baseline outside the drawn window has no line to point at, so the foot
    says where it is rather than naming a mark that is not there."""
    js = _static("app.js")
    foot = js[js.index("function updateFoot()") :]
    foot = foot[: foot.index("\n    }")]
    assert "const drawn = WEEKS.indexOf(cmpWeek) >= 0;" in foot
    assert "drawn ? '' : ' — outside this window'" in foot


def test_the_baseline_is_read_from_the_whole_history_not_the_drawn_window() -> None:
    """A range that excludes the baseline may not relocate it: the URL is the
    state. The dashed line is simply not drawn, and the deltas do not move."""
    js = _static("app.js")
    assert "function baseWeek(start)" in js
    base = js[js.index("function baseWeek(start)") :]
    base = base[: base.index("\n    }")]
    assert "ALL.findIndex((week) => week.start === start)" in base
    assert "WEEKS" not in base
    marks = js[js.index("function drawCmpLine(u)") :]
    marks = marks[: marks.index("\n    }")]
    assert "const at = WEEKS.indexOf(cmpWeek);" in marks
    assert "if (at < 0) return;" in marks


def test_every_in_place_control_is_reached_from_the_element_that_stays() -> None:
    """The whole view is swapped, so no listener may be held by a control inside
    it: the page element is the one that stays, and it carries them all."""
    js = _static("app.js")
    handler = js[js.index("insightsPage.addEventListener('click'") :]
    handler = handler[: handler.index("\n    });")]
    assert "closest('#insights-refresh')" in handler
    assert "closest('[data-pct]')" in handler
    assert "if (!move || !plainClick(event)) return;" in handler
    assert "event.preventDefault();" in handler
    # One listener: a second would toggle or move twice per click.
    assert js.count("insightsPage.addEventListener('click'") == 1
    assert "chips.addEventListener" not in js
    assert "rangeSeg" not in js


def test_the_script_rewrites_the_row_the_server_rendered() -> None:
    """The script is an updater of server markup, not its creator: it writes the
    same slots, in the same grammar, for the week a hover previews."""
    js = _static("app.js")
    stats = js[js.index("function updateStats(base)") :]
    stats = stats[: stats.index("\n    }")]
    assert "$('#pctstats')" in stats
    assert "class=\"cmplabel\" '" in stats
    assert "target.innerHTML = parts.join('');" in stats
    assert js.count("$('#pctstats')") == 1


@pytest.mark.anyio
async def test_the_same_data_is_a_table_without_a_script(web: Harness) -> None:
    """The accessible alternative is server-rendered, so it is there when the
    library is not: the drawn weeks, one row each, captioned with the window they
    are — and the chart's own label names that window as well."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?range=1m")).text
    label = "Weekly percentiles of reviewer wait, 5 weeks from Jul 20, 2026 to Aug 17, 2026"
    assert f"<caption>{label}</caption>" in page
    assert f'aria-label="{label}"' in page
    body = page[page.index('class="astable"') :]
    assert '<th scope="col">Week</th>' in body
    assert '<th scope="col">p100</th>' in body
    assert '<th scope="col">PRs waiting</th>' in body
    assert table_weeks(page) == ["Jul 20, 2026", "Jul 27, 2026", "Aug 3, 2026", "Aug 10, 2026", "Aug 17, 2026"]
    # The same numbers the percentile row and the chart read.
    assert body.count("<td>18d</td>") >= 1
    # The library is not what draws it.
    assert "insights-table" not in _static("app.js")


@pytest.mark.anyio
async def test_the_table_names_a_window_that_holds_nothing(web: Harness) -> None:
    """A window outside the history draws no weeks, and says so rather than
    captioning an empty table with a stretch of time it does not hold."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?range=2020-01-01..2020-02-01")).text
        one = (await http.get("/insights?range=2026-08-17..2026-08-17")).text
    assert "<caption>Weekly percentiles of reviewer wait, no weeks to draw" in page
    assert table_weeks(page) == []
    assert drawn_weeks(page) == []
    assert (
        "<caption>Weekly percentiles of reviewer wait, the week of Aug 17, 2026</caption>"
        in one
    )
    assert table_weeks(one) == ["Aug 17, 2026"]


# --- the throughput chart ------------------------------------------------------


@pytest.mark.anyio
async def test_the_throughput_counts_ride_on_the_weeks_the_chart_reads(
    web: Harness,
) -> None:
    """One payload, one set of weeks: what was filed, what left, and the peak
    open non-draft count the week held."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
    weeks = embedded_weeks(page)["weeks"]
    counts = [(w["start"], w["opened"], w["closed"], w["maxopen"]) for w in weeks]
    assert counts == [
        # #5 was filed here, and merged two weeks on.
        ("2026-06-15", 1, 0, 1),
        ("2026-06-22", 0, 0, 1),
        ("2026-06-29", 0, 1, 1),
        ("2026-07-06", 1, 0, 1),
        ("2026-07-13", 0, 0, 1),
        # #1 and the draft #4 were both filed here; only #1 is open non-draft.
        ("2026-07-20", 2, 0, 2),
        ("2026-07-27", 1, 0, 3),
        ("2026-08-03", 0, 0, 3),
        ("2026-08-10", 0, 0, 3),
        ("2026-08-17", 0, 0, 3),
    ]
    # Every seeded PR is filed exactly once over the history.
    assert sum(week["opened"] for week in weeks) == 5


@pytest.mark.anyio
async def test_the_throughput_chart_draws_the_window_the_chart_above_draws(
    web: Harness,
) -> None:
    """One range control governs both, so the second chart's table is the same
    weeks as the first one's, named after itself."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?range=1m")).text
    label = "Weekly PR throughput, 5 weeks from Jul 20, 2026 to Aug 17, 2026"
    assert f"<caption>{label}</caption>" in page
    assert f'aria-label="{label}"' in page
    assert table_weeks(page, 1) == table_weeks(page)
    body = page[page.index('id="flowbox"') :]
    assert '<th scope="col">Opened</th>' in body
    assert '<th scope="col">Closed or merged</th>' in body
    assert '<th scope="col">Max open</th>' in body
    # The second card carries no window of its own to disagree with the first.
    assert "data-range" not in body


@pytest.mark.anyio
async def test_the_throughput_table_names_a_window_that_holds_nothing(
    web: Harness,
) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?range=2020-01-01..2020-02-01")).text
    assert "<caption>Weekly PR throughput, no weeks to draw</caption>" in page
    assert table_weeks(page, 1) == []


@pytest.mark.anyio
async def test_the_throughput_legend_names_its_three_lines(web: Harness) -> None:
    """The lines are told apart by colour, so the colours are named in words."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
    legend = page[page.index('class="chartlegend"') :]
    legend = legend[: legend.index("</div>")]
    for colour, label in (
        ("opened", "Opened"),
        ("closed", "Closed or merged"),
        ("maxopen", "Max open"),
    ):
        assert f'--pc:var(--chart-{colour})"><span class="sw"></span>{label}<' in legend


def test_the_throughput_chart_is_the_same_weeks_and_the_same_baseline() -> None:
    """It is mounted from the drawn weeks the chart above reads, and the dashed
    baseline is one line on two charts: a move on either redraws both."""
    js = _static("app.js")
    assert "const flowData = [data[0]].concat(" in js
    assert "flow.map((s) => WEEKS.map((week, i) => countAt(i, s))));" in js
    assert "drawCmpLine(u);" in js
    move = js[js.index("function pickWeek(at)") :]
    move = move[: move.index("\n    }")]
    assert "for (const each of plots) each.redraw(false);" in move
    # Counts are whole PRs from zero, whatever scale the wait chart is on.
    assert "range: (u, min, max) => [0, max > 0 ? max * 1.15 : 1]," in js
    assert "incrs: COUNT_INCRS," in js


def test_the_percentile_row_is_rewritten_only_when_its_baseline_moves() -> None:
    """`setCursor` fires on every mouse frame and the row depends on nothing but
    the week it names, so an unmoved baseline rewrites nothing."""
    js = _static("app.js")
    stats = js[js.index("function updateStats(base)") :]
    stats = stats[: stats.index("\n    }")]
    assert "if (!target || base === statsBase) return;" in stats
    assert "statsBase = base;" in stats
    assert "let statsBase = null;" in js


def test_the_baseline_lookup_keeps_no_arithmetic_of_its_own() -> None:
    """The server clamps the baseline into the history it sent, so the script has
    no second answer for how far back the default is."""
    js = _static("app.js")
    base = js[js.index("function baseWeek(start)") :]
    base = base[: base.index("\n    }")]
    assert "return ALL[found < 0 ? 0 : found];" in base
    assert "NOW_WEEK - 4" not in js


@pytest.mark.anyio
async def test_an_empty_repository_embeds_no_weeks(web: Harness) -> None:
    async with client(web) as http:
        page = (await http.get("/insights")).text
    assert embedded_weeks(page)["weeks"] == []


# --- the snapshot -------------------------------------------------------------


@pytest.mark.anyio
async def test_a_week_snapshot_reads_as_history_with_a_way_back(
    web: Harness,
) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?week=2026-07-20")).text
    body = list_area(page)
    assert "<b>History.</b>" in body
    assert "week of Jul 20, 2026" in body
    assert "PRs that match the filters" in body
    assert "longest wait that week" in body
    assert 'class="backnow" href="?"' in body
    # #2 had been waiting 18 days by then and #1 half a day. #3 was not filed
    # yet, #4 is a draft, and #5 had already merged.
    assert rows_of(page) == ["2", "1"]
    assert "<b>2</b> matching" in body
    # The filter shortcuts are not what a history view offers.
    assert "waiting for reviewer</a>" not in body


WEEK = "week=2026-07-20"
#: The instant that week is read at, which is where a running wait is measured to.
WEEK_END = datetime(2026, 7, 27, tzinfo=timezone.utc)


def seed_week(harness: Harness) -> None:
    """One PR for every shape the week of Jul 20 — Jul 20 to Jul 27 — can hold.

    #20 open all week and closed inside it, #21 filed and closed inside it, #22
    a draft, #23 owing its author, #24 approved by then, #25 approved only
    since, #26 merged since, #27 not filed until August, #28 ready then and a
    draft now, #29 merged inside the week.
    """
    store = harness.insights
    store.upsert_pr(
        REPO,
        snap(
            20,
            title="closed inside the week",
            created_at=ago(days=49),
            state=PrState.CLOSED,
            closed_at=ago(days=28),
        ),
    )
    store.replace_events(REPO, 20, [tev("c20", 20, EventKind.CLOSED, ago(days=28))])
    store.upsert_pr(
        REPO,
        snap(
            21,
            title="filed inside the week",
            created_at=ago(days=27),
            state=PrState.CLOSED,
            closed_at=ago(days=25),
        ),
    )
    store.replace_events(REPO, 21, [tev("c21", 21, EventKind.CLOSED, ago(days=25))])
    store.upsert_pr(
        REPO, snap(22, title="draft all along", created_at=ago(days=40), is_draft=True)
    )
    store.upsert_pr(
        REPO,
        snap(
            23,
            title="owing its author",
            created_at=ago(days=50),
            assignees=("erichdg",),
        ),
    )
    store.replace_events(
        REPO,
        23,
        [
            tev(
                "r23",
                23,
                EventKind.REVIEW,
                ago(days=32),
                review_state="CHANGES_REQUESTED",
            )
        ],
    )
    store.upsert_pr(
        REPO,
        snap(
            24,
            title="approved by then",
            author="jmartin-dev",
            author_association="MEMBER",
            created_at=ago(days=45),
            assignees=("cwfitzgerald",),
        ),
    )
    store.replace_events(
        REPO,
        24,
        [
            tev(
                "r24",
                24,
                EventKind.REVIEW,
                ago(days=35),
                actor="cwfitzgerald",
                review_state="APPROVED",
            )
        ],
    )
    store.upsert_pr(
        REPO, snap(25, title="approved only since", created_at=ago(days=45))
    )
    store.replace_events(
        REPO,
        25,
        [
            tev(
                "r25",
                25,
                EventKind.REVIEW,
                ago(days=10),
                actor="cwfitzgerald",
                review_state="APPROVED",
            )
        ],
    )
    store.upsert_pr(
        REPO,
        snap(
            26,
            title="merged since",
            created_at=ago(days=60),
            state=PrState.MERGED,
            closed_at=ago(days=3),
            merged_at=ago(days=3),
        ),
    )
    store.replace_events(
        REPO,
        26,
        [tev("m26", 26, EventKind.MERGED, ago(days=3), actor="cwfitzgerald")],
    )
    store.upsert_pr(REPO, snap(27, title="filed in August", created_at=ago(days=20)))
    store.upsert_pr(
        REPO,
        snap(28, title="a draft only now", created_at=ago(days=50), is_draft=True),
    )
    store.replace_events(
        REPO, 28, [tev("d28", 28, EventKind.DRAFT, ago(days=5), actor="quartzvale")]
    )
    store.upsert_pr(
        REPO,
        snap(
            29,
            title="merged inside the week",
            created_at=ago(days=40),
            state=PrState.MERGED,
            closed_at=ago(days=24),
            merged_at=ago(days=24),
        ),
    )
    store.replace_events(
        REPO,
        29,
        [tev("m29", 29, EventKind.MERGED, ago(days=24), actor="cwfitzgerald")],
    )
    store.set_permissions(
        REPO,
        {"cwfitzgerald": "admin", "erichdg": "read", "jmartin-dev": "write"},
        NOW,
    )


@pytest.mark.anyio
async def test_a_snapshot_holds_every_pr_open_at_any_point_in_the_week(
    web: Harness,
) -> None:
    """Not one instant: a PR closed inside the week is there with the wait it
    ran, and one filed and closed inside it too. August's PR is not."""
    seed_week(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?{WEEK}&state=all&for=any")).text
    assert rows_of(page) == ["26", "28", "25", "20", "29", "24", "23", "21", "22"]
    body = list_area(page)
    # #20 waited from Jul 1 to its close on Jul 22, and #21 for its two days.
    assert clocks_of(page)["20"] == "21d"
    assert clocks_of(page)["21"] == "2d"
    # #26 merged in August: the week counts the wait it had reached by Jul 27.
    assert clocks_of(page)["26"] == "37d"
    assert "closed inside the week" in body
    assert "filed inside the week" in body
    assert "filed in August" not in body


@pytest.mark.anyio
async def test_a_snapshot_row_wears_the_week_it_names(web: Harness) -> None:
    """The clock and the pill are the week's longest wait; the icon, the badge
    and the assignees are what the week's end left."""
    from oss_dashboard.web.display import format_stamp

    seed_week(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?{WEEK}&state=all&for=any")).text
        live = list_area((await http.get("/insights?state=all&for=any")).text)
    rows = dict(re.findall(r'data-number="(\d+)"(.*?)\n</div>', list_area(page), re.S))
    # A draft all week: it ran no wait, so no pill, no clock, nothing to colour.
    assert 'class="court' not in rows["22"]
    assert clocked(rows["22"], "", "—")
    assert '<svg class="icon draft"' in rows["22"]
    assert "wait ended" not in rows["22"] and "still waiting" not in rows["22"]
    # The side each PR's longest wait ran on, and the reviewer tier with it.
    assert '<span class="court author">author</span>' in rows["23"]
    assert '<span class="court reviewer">reviewer</span>' in rows["20"]
    assert clocked(rows["20"], "bad", "21d")
    # History or not, the title keeps its copy button.
    assert 'data-copy="https://github.com/gfx-rs/wgpu/pull/20"' in rows["20"]
    # A wait that ended inside the week says when; one still running says where
    # it was read.
    assert f"wait ended {format_stamp(ago(days=28))}" in rows["20"]
    assert f"still waiting at {format_stamp(WEEK_END)}" in rows["26"]
    # Approved by then wears the badge; approved only since does not.
    assert '<span class="approved">approved</span>' in rows["24"]
    assert '<span class="approved">' not in rows["25"]
    # Nobody shepherded #26 that week or since, and that has to pop here too.
    assert '<span class="assignee none">unassigned</span>' in rows["26"]
    # #25 is approved now, so the badge is the entry's and not the PR's.
    assert '<span class="approved">approved</span>' in live
    # The icon is the state the week ended in: #29 merged inside it, #26 only
    # in August, so the week left #26 open.
    assert icons_of(page) == {
        "20": "closed",
        "21": "closed",
        "22": "draft",
        "23": "open",
        "24": "open",
        "25": "open",
        "26": "open",
        "28": "open",
        "29": "merged",
    }


@pytest.mark.anyio
async def test_a_snapshot_judges_ready_and_draft_at_the_entrys_moment(
    web: Harness,
) -> None:
    """#28 was ready that week and is a draft now, so `ready` holds it and
    `draft` does not — and #22, a draft then, the other way about."""
    seed_week(web)
    async with client(web) as http:
        ready = (await http.get(f"/insights?{WEEK}&for=any")).text
        drafts = (await http.get(f"/insights?{WEEK}&state=draft&for=any")).text
    assert "28" in rows_of(ready)
    assert rows_of(drafts) == ["22"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # State reads the week's end, so what closed inside it is not ready.
        ("for=any", ["26", "28", "25", "24", "23"]),
        ("state=draft&for=any", ["22"]),
        ("state=closed", ["20", "21"]),
        ("state=merged", ["29"]),
        ("state=closed&state=merged", ["20", "29", "21"]),
        ("state=all&for=reviewer", ["26", "28", "25", "20", "29", "24", "21"]),
        ("for=author", ["23"]),
        ("waiting=30d", ["26"]),
        ("waiting=1w&for=any", ["26", "28", "25", "24", "23"]),
        ("author=write", ["24"]),
        ("author=nowrite&for=any", ["26", "28", "25", "23"]),
        # The assignee axis reads the entry's own moment, so it is exercised
        # against a timeline of assignment changes instead — see below.
        ("approved=1", ["24"]),
        ("state=all&q=INSIDE", ["20", "29", "21"]),
        ("q=nothing here", []),
        # Axes AND across the values that OR within each one.
        ("state=all&for=reviewer&author=nowrite", ["26", "28", "25", "20", "29", "21"]),
        ("sort=oldest&for=any", ["26", "23", "28", "24", "25"]),
    ],
)
async def test_every_filter_axis_filters_a_snapshot(
    web: Harness, query: str, expected: list[str]
) -> None:
    """The filters apply to a snapshot the way they apply to now."""
    seed_week(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?{WEEK}&{query}")).text
    assert rows_of(page) == expected


def seed_both_sides(harness: Harness) -> None:
    """#32 ran a wait on each side inside the week of Jul 20.

    Filed Jun 25, changes requested Jul 21 — which ends a 26d reviewer wait —
    and pushed Jul 26, which ends a 5d author wait and starts a 12h reviewer
    one. The week's longest reviewer wait is the 26d one.
    """
    store = harness.insights
    store.upsert_pr(REPO, snap(32, title="both sides", created_at=ago(days=55)))
    store.replace_events(
        REPO,
        32,
        [
            tev(
                "r32",
                32,
                EventKind.REVIEW,
                ago(days=29),
                review_state="CHANGES_REQUESTED",
            ),
            tev("p32", 32, EventKind.PUSH, ago(days=24), actor="quartzvale"),
        ],
    )


@pytest.mark.anyio
async def test_a_waiting_for_filter_switches_the_clock_and_the_pill(
    web: Harness,
) -> None:
    """The filtered side's longest wait in the week, so the clock, the pill and
    the axis all name one side."""
    from oss_dashboard.web.display import format_stamp

    seed_both_sides(web)
    async with client(web) as http:
        plain = (await http.get(f"/insights?{WEEK}")).text
        author = (await http.get(f"/insights?{WEEK}&for=author")).text
        reviewer = (await http.get(f"/insights?{WEEK}&for=reviewer")).text
    assert clocks_of(plain)["32"] == "26d"
    assert '<span class="court reviewer">reviewer</span>' in list_area(plain)
    assert clocks_of(reviewer) == clocks_of(plain)
    # The author's own longest, and the line that says when that wait ended.
    assert clocks_of(author)["32"] == "5d"
    assert '<span class="court author">author</span>' in list_area(author)
    assert f"wait ended {format_stamp(ago(days=24))}" in list_area(author)


@pytest.mark.anyio
async def test_a_snapshot_drops_a_pr_that_never_waited_on_the_filtered_side(
    web: Harness,
) -> None:
    """#33 owed its author all week and ran no reviewer wait in it."""
    web.insights.upsert_pr(
        REPO, snap(33, title="its author's all week", created_at=ago(days=60))
    )
    web.insights.replace_events(
        REPO,
        33,
        [
            tev(
                "r33",
                33,
                EventKind.REVIEW,
                ago(days=45),
                review_state="CHANGES_REQUESTED",
            )
        ],
    )
    async with client(web) as http:
        author = (await http.get(f"/insights?{WEEK}&for=author")).text
        reviewer = (await http.get(f"/insights?{WEEK}&for=reviewer")).text
    assert rows_of(author) == ["33"]
    assert rows_of(reviewer) == []


def seed_assigned(harness: Harness) -> None:
    """Two PRs whose assignee then is not their assignee now.

    #30 was erichdg's through the week of Jul 20 and is nobody's now. #31 is
    erichdg's now and was nobody's then.
    """
    store = harness.insights
    store.upsert_pr(
        REPO, snap(30, title="his then, nobody's now", created_at=ago(days=60))
    )
    store.replace_events(
        REPO,
        30,
        [
            tev("a30", 30, EventKind.ASSIGNED, ago(days=50), subject="erichdg"),
            tev("u30", 30, EventKind.UNASSIGNED, ago(days=15), subject="erichdg"),
        ],
    )
    store.upsert_pr(
        REPO,
        snap(
            31,
            title="nobody's then, his now",
            created_at=ago(days=60),
            assignees=("erichdg",),
        ),
    )
    store.replace_events(
        REPO,
        31,
        [tev("a31", 31, EventKind.ASSIGNED, ago(days=10), subject="erichdg")],
    )
    store.set_permissions(REPO, {"erichdg": "read"}, NOW)


def test_a_snapshot_row_takes_its_assignees_from_the_entry() -> None:
    """Who held the PR is read as of then; what access they have is read now,
    because the permission cache is a cache of now and says so."""
    from oss_dashboard.web.routes import _snapshot_people

    class _Entry:
        assignees = ("erichdg",)

    pr = snap(40, author="jmartin-dev", author_association="MEMBER", assignees=("nyx",))
    author_write, assignees = _snapshot_people(
        _Entry(), pr, {"erichdg": "read", "jmartin-dev": "write"}
    )
    # The entry's set, not the pull request's current one.
    assert assignees == (("erichdg", False),)
    assert author_write is True


@pytest.mark.anyio
async def test_the_assignee_axis_reads_the_entrys_own_moment(web: Harness) -> None:
    """A snapshot filtered by assignee asks who held the PR that week, not who
    holds it today — otherwise the axis and the rows describe different weeks."""
    seed_assigned(web)
    async with client(web) as http:
        named = (await http.get(f"/insights?{WEEK}&assignee=erichdg")).text
        nobody = (await http.get(f"/insights?{WEEK}&assignee={UNASSIGNED}")).text
        live = (await http.get("/insights?assignee=erichdg")).text
    assert rows_of(named) == ["30"]
    assert rows_of(nobody) == ["31"]
    # Now is still now: today's assignee answers the unsnapshotted list.
    assert rows_of(live) == ["31"]


@pytest.mark.anyio
async def test_a_snapshot_row_names_the_assignee_it_had_then(web: Harness) -> None:
    """Avatar and name as the live row draws them, and `unassigned` in the
    danger colour when nobody shepherded it that week."""
    seed_assigned(web)
    async with client(web) as http:
        page = (await http.get(f"/insights?{WEEK}&state=all")).text
    rows = dict(re.findall(r'data-number="(\d+)"(.*?)\n</div>', list_area(page), re.S))
    assert 'src="https://github.com/erichdg.png?size=40"' in rows["30"]
    assert '<span class="user nowrite">erichdg</span>' in rows["30"]
    assert '<span class="assignee none">unassigned</span>' in rows["31"]
    assert "erichdg" not in rows["31"]


@pytest.mark.anyio
async def test_the_counts_and_the_stat_block_stay_now(web: Harness) -> None:
    """The snapshot replaces the list and nothing else: the block below it
    describes the present, whatever week the list is reading."""
    seed(web)
    async with client(web) as http:
        live = (await http.get("/insights")).text
        history = (await http.get("/insights?week=2026-07-20")).text
    for page in (live, history):
        assert "<b>3</b> open + 1 drafts" in page
        assert "<b>2</b> waiting for reviewer (67%)" in page
    assert pct_area(live) == pct_area(history)


@pytest.mark.anyio
async def test_a_snapshot_keeps_a_pr_closed_since(web: Harness) -> None:
    """A mass-close does not erase past neglect."""
    web.insights.upsert_pr(
        REPO,
        snap(
            8,
            title="closed since",
            state=PrState.CLOSED,
            created_at=ago(days=60),
            closed_at=ago(days=10),
        ),
    )
    web.insights.replace_events(
        REPO, 8, [tev("c8", 8, EventKind.CLOSED, ago(days=10))]
    )
    async with client(web) as http:
        now_view = (await http.get("/insights")).text
        history = (await http.get("/insights?week=2026-07-20")).text
    assert rows_of(now_view) == []
    assert rows_of(history) == ["8"]
    assert "closed since" in history


# --- the wait history panel ---------------------------------------------------


def panel_phases(panel: str) -> list[tuple[str, str]]:
    """Each phase block, newest first: the phase it names and its own length."""
    return re.findall(
        r'<div class="phase (\w+)[^"]*"[^>]*>\s*<div class="head">\s*'
        r'<span class="dur"[^>]*>([^<]*)</span>',
        panel,
    )


@pytest.mark.anyio
async def test_the_clock_is_the_control_that_opens_the_panel(web: Harness) -> None:
    """A dash opens it too: a draft owes nobody, which is when the question is
    worth asking. The number rides `data-pr`, because the row already carries
    `data-number` and neither may answer for the other."""
    seed(web)
    async with client(web) as http:
        body = list_area((await http.get("/insights?state=all&for=any")).text)
    opens = re.findall(
        r'<button class="wclock"[^>]*data-action="wait-history"'
        r' data-pr="(\d+)"[^>]*>([^<]*)</button>',
        body,
    )
    assert dict(opens) == {"1": "24d", "2": "12d", "3": "5d", "4": "—", "5": "10d"}
    assert not re.search(r"<button class=\"wclock[^>]*data-number", body)


@pytest.mark.anyio
async def test_the_panel_accounts_for_every_state_a_pull_request_reaches(
    web: Harness,
) -> None:
    """The three totals add up to the age, and a finished pull request stops when
    it finished: its age is the life the bar draws, not the time since it was
    filed. A reviewer length is coloured the way a clock is; an author length
    and a draft length never are."""
    seed(web)
    seed_history(web)
    async with client(web) as http:
        waiting = (await http.get("/insights/history?number=1")).text
        draft = (await http.get("/insights/history?number=4")).text
        closed = (await http.get("/insights/history?number=7")).text
        merged = (await http.get("/insights/history?number=8")).text

    # Never reviewed: one state, still running, and the whole age in it.
    assert "waiting for <b>reviewer</b>" in waiting
    assert "<span>reviewer <b>24d</b></span>" in waiting
    assert "<span>author <b>—</b></span>" in waiting
    assert "<span>draft <b>—</b></span>" in waiting
    assert "<span>age <b>24d</b></span>" in waiting
    assert panel_phases(waiting) == [("reviewer", "24d")]
    assert '<div class="phase reviewer running"' in waiting
    assert '<span class="live">running</span>' in waiting
    assert f'<span class="dur" style="{CLOCK_STYLES["bad"]}">24d</span>' in waiting

    # A draft waits for no one and runs no clock, so the two sides are dashes.
    assert "waiting for <b>nobody</b> · draft since Jul 26, 2026, 12:00" in draft
    assert "<span>reviewer <b>—</b></span>" in draft
    assert "<span>author <b>—</b></span>" in draft
    assert "<span>draft <b>24d</b></span>" in draft
    assert panel_phases(draft) == [("draft", "24d")]
    assert '<div class="phase draft running"' in draft
    assert '<span class="dur" style="">24d</span>' in draft

    # Closed: both reviewer waits are kept and add up to the headline. The
    # newest block holds the close, and the bar stops there, so it has no length.
    # The age is 12d + 8d and stops at the close, six days before `now`.
    assert "waiting for <b>nobody</b>" in closed
    assert "closed Aug 9, 2026, 12:00" in closed
    assert "<span>reviewer <b>12d</b></span>" in closed
    assert "<span>author <b>8d</b></span>" in closed
    assert "<span>age <b>20d</b></span>" in closed
    assert "<span>20d old</span>" in closed
    assert panel_phases(closed) == [
        ("closed", ""),
        ("reviewer", "10d"),
        ("author", "8d"),
        ("reviewer", "2d"),
    ]
    assert "closed it" in closed
    assert '<span class="dur" style="">8d</span>' in closed
    assert "running" not in closed

    assert "waiting for <b>nobody</b>" in merged
    assert "merged Aug 14, 2026, 12:00" in merged
    assert "<span>reviewer <b>27d</b></span>" in merged
    assert "<span>author <b>8d</b></span>" in merged
    assert "<span>age <b>35d</b></span>" in merged
    assert panel_phases(merged) == [
        ("merged", ""),
        ("reviewer", "25d"),
        ("author", "8d"),
        ("reviewer", "2d"),
    ]
    assert "merged it" in merged
    assert "running" not in merged


@pytest.mark.anyio
async def test_a_panel_opened_from_a_snapshot_names_its_week(web: Harness) -> None:
    """A snapshot clock is the longest wait inside one week and not a current
    wait, so the panel says which week the row it came from belongs to."""
    seed_history(web)
    async with client(web) as http:
        snapshot = (await http.get(f"/insights/history?number=7&{WEEK}")).text
        live = (await http.get("/insights/history?number=7")).text
    assert "from the week of Jul 20, 2026" in snapshot
    assert "from the week of" not in live


@pytest.mark.anyio
async def test_a_pull_request_the_store_does_not_hold_is_not_found(
    web: Harness,
) -> None:
    """The stored timeline is the panel's only source, so a number it cannot
    answer for is nothing at all."""
    seed(web)
    async with client(web) as http:
        for query in (
            "number=99",
            "number=",
            "",
            "number=abc",
            "number=-1",
            # A repository whose store is empty holds no number.
            "repo=connorf%2Fsolo&number=1",
        ):
            response = await http.get(f"/insights/history?{query}")
            assert response.status_code == 404, query


@pytest.mark.anyio
async def test_the_response_rule_decides_the_states_the_panel_draws(
    web: Harness,
) -> None:
    """The rule says what a reviewer action is, so one stored timeline cuts into
    different phases under each one. An assignment moves no side and is left out
    of every panel."""
    web.insights.upsert_pr(
        REPO, snap(7, title="rule sensitive", assignees=("erichdg",))
    )
    web.insights.replace_events(
        REPO,
        7,
        [
            tev(
                "a7",
                7,
                EventKind.ASSIGNED,
                ago(days=20),
                actor="cwfitzgerald",
                subject="erichdg",
            ),
            tev(
                "c7",
                7,
                EventKind.COMMENT,
                ago(days=6),
                actor="erichdg",
                association="CONTRIBUTOR",
            ),
        ],
    )
    async with client(web) as http:
        default = (await http.get("/insights/history?number=7")).text
        reviews = (await http.get("/insights/history?number=7&rule=reviews")).text

    # The assignee's comment hands the PR to its author, so the reviewer wait
    # ended there. Reviews only does not count it, and one state holds the life.
    assert panel_phases(default) == [("author", "6d"), ("reviewer", "18d")]
    assert "<span>reviewer <b>18d</b></span>" in default
    assert panel_phases(reviews) == [("reviewer", "24d")]
    assert "<span>reviewer <b>24d</b></span>" in reviews
    # The assignment is in neither panel, and neither is the hand that made it.
    assert "cwfitzgerald" not in default
    assert "cwfitzgerald" not in reviews


@pytest.mark.anyio
async def test_the_panel_contacts_nothing(wired: Harness) -> None:
    """Everything it draws is derived from the stored timeline."""
    seed(wired)
    seed_history(wired)
    async with client(wired) as http:
        for query in (
            "number=1",
            "number=4",
            f"number=7&{WEEK}",
            "number=8&rule=reviews",
        ):
            assert (
                await http.get(f"/insights/history?{query}")
            ).status_code == 200, query
    assert wired.presses == []


@pytest.mark.anyio
async def test_the_panel_is_never_cached(web: Harness) -> None:
    """Every length in it is read against the clock."""
    seed(web)
    async with client(web) as http:
        response = await http.get("/insights/history?number=1")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


# --- the warning --------------------------------------------------------------


@pytest.mark.anyio
async def test_missing_push_access_is_said_out_loud(web: Harness) -> None:
    async with client(web) as http:
        quiet = (await http.get("/insights")).text
        web.insights.set_repo_state(REPO, RepoFetchState(has_push_access=False))
        warned = (await http.get("/insights")).text
        web.insights.set_repo_state(REPO, RepoFetchState(has_push_access=True))
        allowed = (await http.get("/insights")).text
    assert 'id="insights-no-push"' not in quiet
    assert 'id="insights-no-push"' in warned
    assert "authorAssociation" in warned
    assert 'id="insights-no-push"' not in allowed


@pytest.mark.anyio
async def test_an_empty_permission_cache_is_said_out_loud(web: Harness) -> None:
    """Push access and nothing cached is as approximate as no access at all, so
    the page says so until the lookups land."""
    async with client(web) as http:
        unknown = (await http.get("/insights")).text
        web.insights.set_repo_state(REPO, RepoFetchState(has_push_access=True))
        empty = (await http.get("/insights")).text
        web.insights.set_permissions(REPO, {"cwfitzgerald": "admin"}, NOW)
        cached = (await http.get("/insights")).text
        web.insights.set_repo_state(REPO, RepoFetchState(has_push_access=False))
        refused = (await http.get("/insights")).text
    # Nothing is claimed before a press has said whether the token can push.
    assert 'id="insights-no-perms"' not in unknown
    assert 'class="notice warn" id="insights-no-perms"' in empty
    assert "No permission lookups are cached for gfx-rs/wgpu yet" in empty
    assert "authorAssociation" in empty and "a refresh fills them" in empty
    assert 'id="insights-no-perms"' not in cached
    # The two causes never speak at once: no access is the louder answer.
    assert 'id="insights-no-perms"' not in refused
    assert 'id="insights-no-push"' in refused


@pytest.mark.anyio
async def test_the_pull_requests_it_skips_are_counted_quietly(web: Harness) -> None:
    """A timeline GitHub will not return whole is derived from nothing, and the
    page says how many, in the muted voice and above the filters."""
    seed(web)
    async with client(web) as http:
        none = (await http.get("/insights")).text
        web.insights.mark_unreadable(REPO, 1)
        one = (await http.get("/insights")).text
        web.insights.mark_unreadable(REPO, 2)
        two = (await http.get("/insights")).text
    assert 'id="insights-unreadable"' not in none
    assert 'class="notice quiet" id="insights-unreadable"' in one
    assert "1 pull request" in one and "1 pull requests" not in one
    assert "skipped for want of a whole timeline" in one
    assert "2 pull requests" in two
    assert one.index('id="insights-unreadable"') < one.index('class="filters"')
    assert ".notice.quiet { border-color:var(--border); color:var(--muted); }" in (
        _static("app.css")
    )


# --- the fragment -------------------------------------------------------------


@pytest.mark.anyio
async def test_the_fragment_is_the_list_the_page_rendered(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        fragment = await http.get("/insights/list")
        filtered = await http.get("/insights/list", params={"for": "author"})
    assert fragment.status_code == 200
    assert "<html" not in fragment.text
    assert 'id="insights-list"' in fragment.text
    assert 'id="pctstats"' in fragment.text
    assert "mipmap generation for compressed formats" in fragment.text
    assert rows_of(filtered.text) == ["3"]


@pytest.mark.anyio
async def test_the_fragment_carries_the_weeks_its_counts_were_read_with(
    web: Harness,
) -> None:
    """The whole stat block is one read. The counts, the percentile row and the
    chart all come out of this one fragment, so a press that lands rows can
    never leave one half of the block a generation behind the other."""
    seed(web)
    async with client(web) as http:
        before = (await http.get("/insights/list")).text
        # What a press landing one more PR waiting on a reviewer looks like.
        web.insights.upsert_pr(REPO, snap(9, title="landed by the press"))
        after = (await http.get("/insights/list")).text
    assert "<b>2</b> waiting for reviewer" in list_area(before)
    assert embedded_weeks(before)["weeks"][-1]["count"] == 2
    assert "<b>3</b> waiting for reviewer" in list_area(after)
    assert embedded_weeks(after)["weeks"][-1]["count"] == 3


@pytest.mark.anyio
async def test_the_fragment_is_the_whole_page_block(web: Harness) -> None:
    """The page is a shell around this fragment: the chart library, the page
    element that holds the browser's grip, and the server's answer inside it."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
        fragment = (await http.get("/insights/list")).text
    assert fragment.strip() in page
    assert 'id="insights-page"' not in fragment
    block = page.index('id="insights-page"')
    assert block < page.index(fragment.strip())
    for marker in ('id="insights-weeks"', 'id="insights-chart"', 'class="filters"'):
        assert marker in fragment, marker


@pytest.mark.anyio
async def test_every_control_the_fragment_lands_stands_on_this_url(
    web: Harness,
) -> None:
    """A week clicked on the chart swaps the view in place, so every control that
    lands with it names that week: a filter, the search form, the rule toggle and
    the repository menu alike. One that dropped it would leave the snapshot
    without saying so."""
    seed(web)
    query = "cmp=2026-07-20&week=2026-07-20&range=3m"
    async with client(web) as http:
        fragment = (await http.get(f"/insights/list?{query}")).text
    for href in re.findall(r'href="\?([^"]*)"', filter_area(fragment)):
        assert "week=2026-07-20" in href, href
        assert "range=3m" in href, href
    form = fragment[fragment.index('class="search"') :]
    form = form[: form.index("</form>")]
    for name, value in (("cmp", "2026-07-20"), ("week", "2026-07-20"), ("range", "3m")):
        assert f'<input type="hidden" name="{name}" value="{value}">' in form
    rule = fragment[fragment.index('id="insights-rule"') :]
    assert "week=2026-07-20" in rule[: rule.index("</span>")]
    # A repository change drops the week, which is one repository's instant, and
    # keeps the window, which is not — on the suggestion links and on the form's
    # hidden fields alike.
    repos = fragment[fragment.index('id="insights-repo-combo"') :]
    repos = repos[: repos.index("</form>")]
    assert "week=" not in repos and "cmp=" not in repos
    assert "range=3m" in repos
    assert 'name="range" value="3m"' in repos


@pytest.mark.anyio
async def test_a_week_the_url_cannot_read_offers_no_way_back(web: Harness) -> None:
    """The way back is the server's reading of the week axis, so a week nobody
    can read is no snapshot to come back from — on the page, and in the fragment
    a range chip lands after it."""
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights?week=lastweek")).text
        moved = (await http.get("/insights/list?week=lastweek&range=3m")).text
        real = (await http.get("/insights/list?week=2026-07-20")).text
    assert "hidden" in week_button(page)
    assert "hidden" in week_button(moved)
    assert "<b>History.</b>" not in moved
    assert "hidden" not in week_button(real)
    assert "<b>History.</b>" in real


@pytest.mark.anyio
async def test_the_fragment_carries_what_a_press_changes(web: Harness) -> None:
    """A press lands rows, stamps a refresh time and marks pull requests
    unreadable. All three read off the fragment, so the page keeps saying how
    many it holds and how many it is skipping while the rows land."""
    seed(web)
    async with client(web) as http:
        before = (await http.get("/insights/list")).text
        web.insights.mark_unreadable(REPO, 1)
        web.insights.set_repo_state(REPO, RepoFetchState(last_refreshed_at=NOW))
        after = (await http.get("/insights/list")).text
        web.insights.set_repo_state(REPO, RepoFetchState(has_push_access=False))
        warned = (await http.get("/insights/list")).text
    assert "5 PRs tracked · refreshed never" in before
    assert 'id="insights-unreadable"' not in before
    assert "4 PRs tracked" in after
    assert "refreshed never" not in after
    assert "1 pull request" in after and "for want of a whole timeline" in after
    assert 'id="insights-no-push"' not in after
    assert 'id="insights-no-push"' in warned


@pytest.mark.anyio
async def test_the_fragment_says_a_press_cannot_start(web: Harness) -> None:
    """The button is swapped with everything else, so the fragment has to say
    what the page said: no integration wired up, nothing to press."""
    seed(web)
    async with client(web) as http:
        fragment = (await http.get("/insights/list")).text
    assert 'id="insights-refresh" data-repo="gfx-rs/wgpu" data-unavailable="1"' in (
        fragment
    )


@pytest.mark.anyio
async def test_the_fragment_says_a_press_can_start(wired: Harness) -> None:
    seed(wired)
    async with client(wired) as http:
        fragment = (await http.get("/insights/list")).text
    assert 'id="insights-refresh" data-repo="gfx-rs/wgpu">' in fragment


def test_a_swap_puts_back_what_the_person_was_holding() -> None:
    """The whole view is replaced, so a press that lands rows under an open menu
    or a half-typed search must not take either away."""
    js = _static("app.js")
    hold = js[js.index("function hold(page)") :]
    hold = hold[: hold.index("\n  }\n")]
    assert "page.querySelector('details.dd[open]')" in hold
    assert "back.value = typing.value;" in hold
    assert "back.setSelectionRange(typing.at, typing.at);" in hold
    relist = js[js.index("async function insightsRelist(force)") :]
    relist = relist[: relist.index("\n  }\n")]
    assert "const held = hold(insightsPage);" in relist
    assert relist.index("insightsPage.innerHTML = html;") < relist.index("held();")
    # Every menu the swap could land under is reachable by id.
    from oss_dashboard.web.templating import TEMPLATES_DIR

    bar = (TEMPLATES_DIR / "partials" / "insights_filters.html").read_text()
    assert bar.count("<details id=") == bar.count("<details ")


def test_a_multi_value_axis_waits_for_the_menu_to_close() -> None:
    """The dashboard's grammar, here too: ticks accumulate and the axis is
    written once. State names its own spelling for a full set, so ticking every
    one of them writes `all` rather than four values."""
    from oss_dashboard.web.templating import TEMPLATES_DIR

    bar = (TEMPLATES_DIR / "partials" / "insights_filters.html").read_text()
    assert set(re.findall(r'class="dd multi" data-axis="([^"]+)"', bar)) == {
        "state",
        "author",
        "assignee",
    }
    assert 'data-every="{{ StateFilter.ALL.value }}"' in bar
    assert 'data-pick="all"' in bar
    assert bar.count('data-pick="none"') == 2
    # The assignee axis is written lowercase, which is how the URL spells it.
    assert 'data-value="{{ login|lower }}"' in bar


def test_a_running_press_keeps_its_button_busy_across_a_swap() -> None:
    """The run says whether the button is busy, not the markup that landed."""
    js = _static("app.js")
    busy = js[js.index("function setInsightsBusy(busy)") :]
    busy = busy[: busy.index("\n  }")]
    assert "insightsBusy = busy;" in busy
    assert "const button = $('#insights-refresh');" in busy
    relist = js[js.index("async function insightsRelist(force)") :]
    relist = relist[: relist.index("\n  }\n")]
    assert "setInsightsBusy(insightsBusy);" in relist


# --- the button ---------------------------------------------------------------


@pytest.mark.anyio
async def test_the_page_load_never_fetches(wired: Harness) -> None:
    """GitHub is contacted only by the button I pressed."""
    seed(wired)
    async with client(wired) as http:
        for path in (
            "/insights",
            "/insights?repo=connorf%2Fsolo",
            "/insights?rule=reviews",
            "/insights?week=2026-07-20",
            "/insights/list",
        ):
            assert (await http.get(path)).status_code == 200
    assert wired.presses == []


@pytest.mark.anyio
async def test_without_a_fetch_wired_up_the_button_says_so(web: Harness) -> None:
    async with client(web) as http:
        page = (await http.get("/insights")).text
        response = await http.post("/insights/refresh", data={"repo": REPO})
    assert 'id="insights-refresh" data-repo="gfx-rs/wgpu" data-unavailable="1"' in page
    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"


@pytest.mark.anyio
async def test_a_press_starts_and_a_second_one_is_refused(tmp_path: Path) -> None:
    """A press already running is refused rather than doubled."""
    gate = asyncio.Event()
    harness = build(tmp_path, wire_refresh=True, gate=gate)
    async with client(harness) as http:
        first = await http.post("/insights/refresh", data={"repo": REPO})
        assert first.status_code == 200
        assert first.json() == {"status": "started", "repo": "gfx-rs/wgpu"}
        # Let the press reach its gate, so it is provably still running.
        await asyncio.sleep(0)
        second = await http.post("/insights/refresh", data={"repo": REPO})
    assert second.status_code == 409
    assert second.json()["status"] == "already_running"
    gate.set()
    await harness.app.state.insights_task
    assert harness.presses == [("gfx-rs", "wgpu")]


@pytest.mark.anyio
async def test_a_finished_press_lets_the_next_one_start(wired: Harness) -> None:
    async with client(wired) as http:
        first = await http.post("/insights/refresh", data={"repo": REPO})
        assert first.status_code == 200
        await wired.app.state.insights_task
        again = await http.post("/insights/refresh", data={"repo": OTHER})
    assert again.status_code == 200
    await wired.app.state.insights_task
    assert wired.presses == [("gfx-rs", "wgpu"), ("connorf", "solo")]


@pytest.mark.anyio
async def test_any_owner_name_may_be_pressed_and_junk_may_not(
    wired: Harness,
) -> None:
    """An unconfigured repository presses fine — that is how insights are
    gathered on repos the dashboard does not follow. Only a name that is no
    `owner/name` at all is refused."""
    async with client(wired) as http:
        unconfigured = await http.post("/insights/refresh", data={"repo": "who/what"})
        assert unconfigured.status_code == 200
        await wired.app.state.insights_task
        nothing = await http.post("/insights/refresh", data={})
        junk = await http.post("/insights/refresh", data={"repo": "no-slash"})
        cased = await http.post("/insights/refresh", data={"repo": "GFX-RS/WGPU"})
    assert nothing.status_code == 400
    assert nothing.json()["status"] == "unknown_repository"
    assert junk.status_code == 400
    assert cased.status_code == 200
    await wired.app.state.insights_task
    assert wired.presses == [("who", "what"), ("gfx-rs", "wgpu")]


@pytest.mark.anyio
async def test_export_hands_over_one_repositorys_slice(web: Harness) -> None:
    """A file, named for the repository, that import can read back. Contacts
    nothing."""
    from oss_dashboard.insights.transfer import MAGIC

    seed(web)
    async with client(web) as http:
        got = await http.get("/insights/export", params={"repo": REPO})
        junk = await http.get("/insights/export", params={"repo": "no-slash"})
    assert got.status_code == 200
    assert got.headers["content-type"] == "application/octet-stream"
    assert got.headers["content-disposition"] == (
        'attachment; filename="gfx-rs-wgpu.insights"'
    )
    assert got.content.startswith(MAGIC)
    assert junk.status_code == 400


@pytest.mark.anyio
async def test_import_replaces_the_slice_and_lands_on_it(web: Harness) -> None:
    """The file names the repository, so the page lands on what it filled, and
    what the store held for it goes."""
    seed(web)
    async with client(web) as http:
        blob = (await http.get("/insights/export", params={"repo": REPO})).content
        web.insights.upsert_pr(REPO, snap(99))
        sent = await http.post(
            "/insights/import",
            data={"repo": REPO},
            files={"file": ("gfx-rs-wgpu.insights", blob)},
        )
        assert sent.status_code == 303
        landed = (await http.get(sent.headers["location"])).text
    assert f"repo={quote(REPO, safe='')}" in sent.headers["location"]
    assert "imported" in landed
    assert 'id="insights-notice"' in landed
    assert 99 not in [pr.number for pr in web.insights.prs(REPO)]


@pytest.mark.anyio
async def test_a_file_this_build_cannot_read_imports_nothing(web: Harness) -> None:
    """The magic and the version gate the door; a refusal bounces back to the
    repository it was pressed on and says why."""
    seed(web)
    before = web.insights.pr_count(REPO)
    async with client(web) as http:
        sent = await http.post(
            "/insights/import",
            data={"repo": REPO},
            files={"file": ("junk.insights", b"not an export")},
        )
        assert sent.status_code == 303
        landed = (await http.get(sent.headers["location"])).text
    assert "nothing imported" in landed
    assert web.insights.pr_count(REPO) == before


@pytest.mark.anyio
async def test_the_rule_bar_carries_import_and_export(web: Harness) -> None:
    seed(web)
    async with client(web) as http:
        page = (await http.get("/insights")).text
    bar = page[page.index('id="insights-rule"') :]
    bar = bar[: bar.index("</div>")]
    assert 'action="/insights/import"' in bar
    assert 'enctype="multipart/form-data"' in bar
    assert f'href="/insights/export?repo={REPO}"' in bar
    assert ">Import…<input" in bar and ">Export</a>" in bar


# --- the fetch bound ------------------------------------------------------------


@pytest.mark.anyio
async def test_the_button_face_names_the_stored_bound(web: Harness) -> None:
    """The bound is remembered per repository, so the face reads it from the
    store, and its absence reads as all time."""
    seed(web)
    web.insights.set_repo_state(REPO, RepoFetchState(bound=FetchBound.ONE_YEAR))
    async with client(web) as http:
        bounded = (await http.get("/insights")).text
        unbounded = (await http.get("/insights?repo=connorf%2Fsolo")).text
    assert "Refresh repository · 1y" in bounded
    assert "Refresh repository · all" in unbounded


@pytest.mark.anyio
async def test_the_caret_menu_marks_the_stored_bound(web: Harness) -> None:
    seed(web)
    web.insights.set_repo_state(REPO, RepoFetchState(bound=FetchBound.THREE_MONTHS))
    async with client(web) as http:
        page = (await http.get("/insights")).text
    menu = page[page.index('id="boundform"') :]
    menu = menu[: menu.index("</form>")]
    assert "Fetch PRs updated in the last" in menu
    assert '<button class="mi on" name="bound" value="3m">3 months</button>' in menu
    assert '<button class="mi" name="bound" value="">All time</button>' in menu


@pytest.mark.anyio
async def test_choosing_a_bound_stores_it_and_fetches_nothing(wired: Harness) -> None:
    """The menu writes the bound and nothing else: the next press reads it."""
    seed(wired)
    wired.insights.set_repo_state(
        REPO, RepoFetchState(watermark=ago(days=3), backfill_done=True)
    )
    async with client(wired) as http:
        sent = await http.post(
            "/insights/bound", data={"repo": REPO, "bound": "5y"}
        )
    assert sent.status_code == 303
    assert sent.headers["location"] == f"/insights?repo={quote(REPO, safe='')}"
    after = wired.insights.repo_state(REPO)
    assert after is not None and after.bound == FetchBound.FIVE_YEARS
    assert after.watermark == ago(days=3) and after.backfill_done
    assert wired.presses == []


@pytest.mark.anyio
async def test_choosing_all_time_clears_the_bound(web: Harness) -> None:
    seed(web)
    web.insights.set_repo_state(REPO, RepoFetchState(bound=FetchBound.ONE_YEAR))
    async with client(web) as http:
        sent = await http.post("/insights/bound", data={"repo": REPO, "bound": ""})
    assert sent.status_code == 303
    state = web.insights.repo_state(REPO)
    assert state is not None and state.bound is None


@pytest.mark.anyio
async def test_a_script_press_gets_json_back(web: Harness) -> None:
    """`post()` asks for JSON, so the choice stays in place with no redirect."""
    async with client(web) as http:
        sent = await http.post(
            "/insights/bound",
            data={"repo": "who/what", "bound": "3m"},
            headers={"accept": "application/json"},
        )
    assert sent.status_code == 200
    assert sent.json() == {"status": "set", "repo": "who/what", "bound": "3m"}
    assert web.insights.repo_state("who/what").bound == FetchBound.THREE_MONTHS


@pytest.mark.anyio
async def test_junk_sets_no_bound(web: Harness) -> None:
    async with client(web) as http:
        no_repo = await http.post("/insights/bound", data={"bound": "3m"})
        junk = await http.post(
            "/insights/bound", data={"repo": REPO, "bound": "2w"}
        )
    assert no_repo.status_code == 400
    assert junk.status_code == 400
    assert junk.json()["status"] == "unknown_bound"
    assert web.insights.repo_state(REPO) is None


@pytest.mark.anyio
async def test_the_quiet_line_says_where_a_bound_cut_history_short(
    web: Harness,
) -> None:
    """Under the chart, only when a completed walk stopped at its cutoff."""
    seed(web)
    async with client(web) as http:
        silent = (await http.get("/insights")).text
        web.insights.set_repo_state(
            REPO,
            RepoFetchState(
                bound=FetchBound.ONE_YEAR,
                backfill_done=True,
                backfill_cutoff=datetime(2025, 8, 19, 12, 0, tzinfo=timezone.utc),
            ),
        )
        told = (await http.get("/insights")).text
    assert 'id="insights-bound-note"' not in silent
    note = told[told.index('id="insights-bound-note"') :]
    note = note[: note.index("</div>")]
    assert "stored history begins Aug 19, 2025 — the bound cut it short" in note


def test_the_bound_menu_posts_in_place() -> None:
    """With a script the choice keeps the view's filters; without one the form
    posts and the server lands back on the repository."""
    js = _static("app.js")
    handler = js[js.index("const form = event.target.closest('#boundform');") :]
    handler = handler[: handler.index("function repoMenu")]
    assert "event.preventDefault();" in handler
    assert "post('/insights/bound'" in handler
    assert "insightsRelist(true);" in handler


@pytest.mark.anyio
async def test_a_press_writes_no_run_record(wired: Harness) -> None:
    """The Log stays the dashboard's durable record; insights keeps its own."""
    async with client(wired) as http:
        pressed = await http.post("/insights/refresh", data={"repo": REPO})
        assert pressed.status_code == 200
        await wired.app.state.insights_task
        log = (await http.get("/log")).text
    assert wired.service.store.runs() == []
    assert "Nothing here yet" in log[log.index('class="feed"') :]


@pytest.mark.anyio
async def test_a_press_that_fell_over_is_logged_and_nothing_else(
    tmp_path: Path,
) -> None:
    config = Config.defaults()
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED, make_default=True)
    store = Store(tmp_path / "data.db")
    service = Service(store, config, Bus(), clock=lambda: NOW)

    async def explode(owner: str, name: str) -> object:
        raise RuntimeError("the token went away")

    harness = Harness(
        app=create_app(service, insights_refresh_fn=explode),
        service=service,
        config=config,
        insights=InsightsStore(store),
        presses=[],
    )
    async with client(harness) as http:
        assert (
            await http.post("/insights/refresh", data={"repo": REPO})
        ).status_code == 200
        await harness.app.state.insights_task
        # The page still renders, and nothing was recorded.
        assert (await http.get("/insights")).status_code == 200


# --- the stylesheet and the script -------------------------------------------


def _static(name: str) -> str:
    from oss_dashboard.web.routes import STATIC_DIR

    return (STATIC_DIR / name).read_text(encoding="utf-8")


def test_the_chart_library_is_vendored_and_loaded_by_this_page_alone() -> None:
    """One static file, no build step and no CDN."""
    from oss_dashboard.web.routes import STATIC_DIR
    from oss_dashboard.web.templating import TEMPLATES_DIR

    assert (STATIC_DIR / "vendor" / "uPlot.iife.min.js").is_file()
    assert (STATIC_DIR / "vendor" / "uPlot.min.css").is_file()
    page = (TEMPLATES_DIR / "insights.html").read_text(encoding="utf-8")
    assert '<script src="/static/vendor/uPlot.iife.min.js" defer></script>' in page
    assert '<link rel="stylesheet" href="/static/vendor/uPlot.min.css">' in page
    assert "uPlot" not in (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8")


@pytest.mark.anyio
async def test_the_library_is_loaded_before_the_script_that_mounts_the_chart(
    web: Harness,
) -> None:
    """Both are deferred, so document order is the only thing that runs the
    library first, and the mount reads `uPlot` as it goes."""
    async with client(web) as http:
        page = (await http.get("/insights")).text
    library = page.index('<script src="/static/vendor/uPlot.iife.min.js"')
    mount = page.index('<script src="/static/app.js"')
    assert library < mount


@pytest.mark.anyio
async def test_the_vendored_library_is_served(web: Harness) -> None:
    async with client(web) as http:
        res = await http.get("/static/vendor/uPlot.iife.min.js")
    assert res.status_code == 200
    assert "uPlot" in res.text


def test_the_wait_axis_is_asinh_so_hours_and_years_share_it() -> None:
    """Linear below a day and logarithmic above, and a week nothing waited in is
    still a break in the line."""
    js = _static("app.js")
    assert "const Y_LINEAR_DAYS = 1;" in js
    assert "distr: 4, asinh: Y_LINEAR_DAYS" in js
    assert "spanGaps: false" in js


def test_the_linear_scale_is_the_same_axis_without_the_ladder() -> None:
    """The scale is the server's reading, and the day formatting is the same one
    on either axis; only the tick ladder and the floor belong to asinh."""
    js = _static("app.js")
    assert "const ASINH_Y = weekData.scale !== 'linear';" in js
    assert "y: ASINH_Y" in js
    assert "? { distr: 4, asinh: Y_LINEAR_DAYS, range: yRange }" in js
    assert ": { range: yRange }," in js
    assert "axis(Object.assign({ size: Y_AXIS_SIZE }, ASINH_Y ? {" in js
    assert "} : { values: dayValues }" in js
    assert js.count("const dayValues = (u, splits) =>") == 1
    assert "if (!ASINH_Y) return [0, max * 1.15];" in js


def test_the_chart_box_holds_the_height_the_script_draws_at() -> None:
    """A remount empties the element for an instant, so the box has to be the
    same height the canvas will be or the page shortens under a scroll."""
    assert "const CHART_HEIGHT = 360;" in _static("app.js")
    assert "#insights-chart { width:100%; min-height:360px; }" in _static("app.css")


def test_every_theme_gets_the_magma_ramp() -> None:
    """The spec mandates a magma ramp everywhere; the two dark paths agree."""
    css = _static("app.css")
    assert css.count("--chart-p25:") == 3
    assert "--chart-p25:#1d1147" in css
    assert css.count("--chart-p25:#b73779") == 2
    assert css.count("--chart-p99:#fecf92") == 2


def test_the_stat_slots_are_fixed_so_a_moving_baseline_never_reflows() -> None:
    """Every span in the block, both rows, sized for its widest content and set
    in tabular numerals."""
    css = _static("app.css")
    assert "#pctstats { font-variant-numeric:tabular-nums;" in css
    assert "#pctstats .cmplabel { min-width:224px" in css
    assert "#pctstats > span:not(.cmplabel) { min-width:138px; }" in css
    assert "#genstats { font-variant-numeric:tabular-nums; }" in css
    for slot in ("st-open", "st-rev", "st-appr"):
        assert re.search(rf"#genstats \.{slot} \{{ min-width:\d+px; \}}", css), slot


def test_the_shortcut_keys_are_the_ones_the_header_renders() -> None:
    """The header's four doors, in order. A key the shortcut functions cannot
    read would render a count that filters nothing."""
    from oss_dashboard.web.templating import TEMPLATES_DIR

    body = (TEMPLATES_DIR / "partials" / "insights_list.html").read_text()
    keys = re.findall(r"\('(\w+)', counts\.\w+, '[^']+'\)", body)
    assert keys == list(SHORTCUTS)
    assert SHORTCUTS[0] == "ready"


def test_the_template_globals_are_the_ones_templates_call() -> None:
    """A global nothing calls is a name the environment carries for nothing."""
    from oss_dashboard.web.templating import TEMPLATES_DIR, build_templates

    globals_ = build_templates().env.globals
    assert "avatar_url" in globals_
    body = "".join(
        path.read_text(encoding="utf-8") for path in TEMPLATES_DIR.rglob("*.html")
    )
    for gone in ("week_label", "SHORTCUTS"):
        assert gone not in globals_, gone
        assert gone not in body, gone
    # And the context key no template read: the view's own field stays.
    assert not re.findall(r"(?<!view\.)comparison_week", body)


def test_the_stat_block_cuts_over_where_its_own_row_would_wrap() -> None:
    """The page has one cutover width; the block has none, because the width
    where the percentile row wraps is the row's own content — a percentile more
    moves it."""
    js = _static("app.js")
    assert "const NARROW_AT = 720;" in js
    assert "insightsPage.getBoundingClientRect().width < NARROW_AT" in js
    assert "STATS_COLS_AT" not in js
    want = js[js.index("function statsWantColumns(block)") :]
    want = want[: want.index("\n  }")]
    assert "block.querySelector('#pctstats')" in want
    assert "need += part.getBoundingClientRect().width + STATS_GAP;" in want
    assert "return need > block.getBoundingClientRect().width;" in want
    assert "stats.classList.toggle('is-cols', statsWantColumns(stats));" in js


def test_the_chart_never_polls_and_syncs_its_state_to_the_url() -> None:
    js = _static("app.js")
    assert "history.replaceState" in js
    assert "insightsRelist" in js
    assert "const RELIST_GAP = 2000;" in js
    assert "setInterval" not in js


def test_the_shared_panel_names_the_repository_an_insights_press_is_for() -> None:
    js = _static("app.js")
    assert "function panelWhat(repo)" in js
    assert "repo ? 'Refresh ' + repo : 'Refresh'" in js
    assert "msg.scope === 'insights'" in js
    # Named on a run's first frame, not on every frame, or the head would flip
    # between the two names while both runs stream — and again when one run ends
    # and a single one is left, so the survivor takes its own name back.
    assert (
        "if (joining || (isEnd && liveScopes.size === 1)) panelWhat(panelSubject());"
        in js
    )
    assert js.count("panelWhat(") == 2


def test_the_chart_is_mounted_again_from_the_weeks_a_swap_carries() -> None:
    """The weeks arrive inside the fragment, so the node the chart read is gone
    after a swap and the chart is built again from the new one."""
    js = _static("app.js")
    assert "function readWeeks()" in js
    assert "function mountChart()" in js
    swap = js.index("insightsPage.innerHTML = html;")
    assert "mountChart();" in js[swap : swap + 400]
    # The chips are swapped with everything else, so the toggle reaches the
    # button through the page element and the pressed marks are read back.
    assert "if (pct) { if (chart) chart.toggle(pct); return; }" in js
    assert "function syncChips()" in js
    assert "const chips = $('#pctchips');" in js


def test_two_runs_share_the_panel_without_speaking_for_each_other() -> None:
    """A dashboard refresh and an insights press can be in flight at once. Each
    locks its own button, and the panel is only torn down when the last one
    ends — otherwise the short press would close a panel still streaming and
    refetch the log feed under a run that is not finished."""
    js = _static("app.js")
    assert "const liveScopes = new Set();" in js
    assert "const scope = insights ? 'insights' : 'dashboard';" in js
    assert "if (isEnd) liveScopes.delete(scope);" in js
    assert "else liveScopes.add(scope);" in js
    assert "if (insights) setInsightsBusy(!isEnd);" in js
    assert "else setRefreshBusy(!isEnd);" in js
    assert "if (isEnd && liveScopes.size === 0) {" in js
    teardown = js.index("if (isEnd && liveScopes.size === 0) {")
    for line in ("liveMark(false, isError);", "liveEnd();"):
        assert line in js[teardown : teardown + 400], line
    # A reconnect knows of no run until the next frame says so.
    assert "liveScopes.clear();" in js


def test_a_run_starting_into_a_streaming_panel_joins_it() -> None:
    """The panel holds one stream. A press starting while a refresh streams must
    not wipe the lines that refresh has written; it joins the stream the way a
    tab that arrived mid-run does. Only the first live run opens the panel."""
    js = _static("app.js")
    assert (
        "if (msg.type === 'refresh_started' && liveScopes.size === 1) liveStart(msg);"
        in js
    )
    assert "else if (!isEnd) liveJoin();" in js
    # Clearing the stream is `liveStart` and nothing else, so a joining run has
    # no other way to reach it.
    assert js.count("logBody.textContent = '';") == 1
    start = js.index("function liveStart(msg)")
    assert "logBody.textContent = '';" in js[start : start + 200]


@pytest.mark.anyio
async def test_a_notice_on_its_own_is_not_a_run_in_flight(web: Harness) -> None:
    """The notices this page writes into the shared panel — the press is not
    wired up, the repository is not one of mine — are lines with no run behind
    them. The card ships plain; only the script marks it live."""
    async with client(web) as http:
        page = (await http.get("/insights")).text
    assert '<div class="entry run refresh-panel" id="log" hidden>' in page
    assert '<span class="live-dot" hidden></span>' in page
    css = _static("app.css")
    assert ".entry.run.live { border-left-color:var(--accent); }" in css
    js = _static("app.js")
    assert "log.classList.toggle('live', running);" in js
    assert "if (logDot) logDot.hidden = !running;" in js


# --- durations ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("delta", "text"),
    [
        (None, "—"),
        (timedelta(0), "<1m"),
        (timedelta(seconds=59), "<1m"),
        (timedelta(seconds=60), "1m"),
        (timedelta(minutes=20), "20m"),
        (timedelta(seconds=3599), "60m"),
        (timedelta(seconds=3600), "1h"),
        (timedelta(hours=11), "11h"),
        (timedelta(hours=23, minutes=40), "24h"),
        (timedelta(days=1), "1d"),
        (timedelta(days=4, hours=6), "4.3d"),
        (timedelta(days=4, hours=7), "4.3d"),
        (timedelta(days=9, hours=23), "10d"),
        (timedelta(days=10), "10d"),
        (timedelta(days=12, hours=13), "13d"),
        (timedelta(days=23), "23d"),
    ],
)
def test_a_wait_is_spelled_the_way_the_chart_spells_it(
    delta: timedelta | None, text: str
) -> None:
    """One decimal under ten days, then hours, then minutes, then `<1m`.
    Server-rendered clocks and chart labels are the same rule, so every number
    on the page compares at a glance."""
    from oss_dashboard.web.display import format_days

    assert format_days(delta) == text


#: Waits landing exactly on half a tenth of a day, where rounding the decimal
#: string and rounding the double part ways. Each one used to be spelled two
#: ways: `1.15d` of waiting read as `1.2d` on a row and `1.1d` on a chart label.
HALF_TENTH_WAITS: tuple[tuple[int, str], ...] = (
    (99360, "1.2d"),
    (125280, "1.5d"),
    (142560, "1.7d"),
    (168480, "2d"),
    (177120, "2.1d"),
    (185760, "2.2d"),
    (220320, "2.6d"),
    (228960, "2.7d"),
    (263520, "3.1d"),
    (272160, "3.2d"),
    (306720, "3.6d"),
    (315360, "3.7d"),
    (349920, "4.1d"),
    (375840, "4.4d"),
    (393120, "4.6d"),
    (419040, "4.9d"),
    (436320, "5.1d"),
    (462240, "5.4d"),
    (479520, "5.6d"),
    (505440, "5.9d"),
    (522720, "6.1d"),
    (548640, "6.4d"),
    (565920, "6.6d"),
    (591840, "6.9d"),
    (609120, "7.1d"),
    (635040, "7.4d"),
    (652320, "7.6d"),
    (678240, "7.9d"),
    (721440, "8.4d"),
    (730080, "8.5d"),
    (764640, "8.9d"),
    (773280, "9d"),
    (807840, "9.4d"),
    (816480, "9.5d"),
    (851040, "9.9d"),
    (859680, "10d"),
)


@pytest.mark.parametrize(("seconds", "text"), HALF_TENTH_WAITS)
def test_a_wait_on_an_exact_half_tenth_of_a_day_rounds_up(
    seconds: int, text: str
) -> None:
    """The tie goes up, and it goes up on both sides. These are the values a
    sweep of every whole second found the two implementations disagreeing on."""
    from oss_dashboard.web.display import format_days

    assert format_days(timedelta(seconds=seconds)) == text


def test_the_scripts_wait_format_is_that_same_arithmetic() -> None:
    """One rule is not enough: both sides have to round the same double the same
    way. `toFixed` rounds the decimal string instead, which is what made the
    ties above disagree, so it may not come back."""
    js = _static("app.js")
    fmt = js[js.index("function fmtDays(v) {") :]
    fmt = fmt[: fmt.index("\n    }")]
    assert "toFixed" not in fmt
    assert "if (v < 1) return Math.round(v * 24) + 'h';" in fmt
    assert "if (v >= 10) return Math.round(v) + 'd';" in fmt
    assert "const tenths = Math.round(v * 10);" in fmt
    assert "return Math.floor(tenths / 10) + (tenth ? '.' + tenth : '') + 'd';" in fmt


# --- what a render holds between renders --------------------------------------


@pytest.fixture
def timeline_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every repository whose timeline a render actually reads."""
    reads: list[str] = []
    original = InsightsStore.events

    def counted(self: InsightsStore, repo: str) -> list[TimelineEvent]:
        reads.append(repo)
        return original(self, repo)

    monkeypatch.setattr(InsightsStore, "events", counted)
    return reads


@pytest.mark.anyio
async def test_a_second_render_reads_the_timeline_once(
    web: Harness, timeline_reads: list[str]
) -> None:
    seed(web)
    async with client(web) as http:
        first = (await http.get("/insights")).text
        second = (await http.get("/insights")).text

    assert first == second
    assert timeline_reads == [REPO]


@pytest.mark.anyio
async def test_a_write_between_two_renders_shows_in_the_second(
    web: Harness, timeline_reads: list[str]
) -> None:
    """What the relist during a press depends on: any write is read again."""
    seed(web)
    async with client(web) as http:
        before = (await http.get("/insights?for=any")).text
        web.insights.upsert_pr(REPO, snap(9, title="wgsl abstract int"))
        web.insights.replace_events(
            REPO, 9, [tev("r9", 9, EventKind.REVIEW, ago(days=2))]
        )
        after = (await http.get("/insights?for=any")).text

    assert "9" not in rows_of(before)
    assert "9" in rows_of(after)
    assert timeline_reads == [REPO, REPO]


@pytest.mark.anyio
async def test_each_rule_derives_its_own_answer(
    web: Harness, timeline_reads: list[str]
) -> None:
    seed(web)
    # An assignee's comment, which only one of the two rules counts.
    web.insights.upsert_pr(REPO, snap(9, assignees=("cwfitzgerald",)))
    web.insights.replace_events(
        REPO,
        9,
        [
            tev("a9", 9, EventKind.ASSIGNED, ago(days=20), subject="cwfitzgerald"),
            tev("c9", 9, EventKind.COMMENT, ago(days=10), actor="cwfitzgerald"),
        ],
    )
    async with client(web) as http:
        by_assignee = (await http.get("/insights?state=all")).text
        by_review = (await http.get("/insights?state=all&rule=reviews")).text
        again = (await http.get("/insights?state=all")).text

    assert embedded_weeks(by_assignee) != embedded_weeks(by_review)
    assert again == by_assignee
    # One read a rule, and the first rule was not read a second time.
    assert timeline_reads == [REPO, REPO]


@pytest.mark.anyio
async def test_the_page_reads_what_the_engine_derives(web: Harness) -> None:
    """The golden: the rows, the counts and the samples of the plain derivation.

    Held against `derive_repository`, which the read path no longer calls: what
    it holds between renders and what it computes off the loop have to come back
    to the same numbers.
    """
    seed(web)
    prs = web.insights.prs(REPO)
    expected = derive_repository(
        prs,
        web.insights.events(REPO),
        Rule.ASSIGNEE,
        web.insights.permissions(REPO),
        NOW,
    )
    samples = weekly_samples(prs, expected, NOW)
    ended = {PrState.CLOSED, PrState.MERGED}
    by_number = {pr.number: pr for pr in prs}
    # The clock a row shows is the clock it sorts by: the running one while the
    # PR is open, the whole life's total once it is closed or merged.
    clock = {
        row.number: row.total_waited
        if by_number[row.number].state in ended
        else (row.waited or timedelta(0))
        for row in expected
    }

    async with client(web) as http:
        page = (await http.get("/insights?state=all&for=any")).text

    assert rows_of(page) == [
        str(pr.number)
        for pr in sorted(prs, key=lambda pr: (-clock[pr.number], pr.number))
    ]
    weeks = embedded_weeks(page)["weeks"]
    assert [week["count"] for week in weeks] == [
        sample.count for sample in samples
    ]
    assert [week["start"] for week in weeks] == [
        f"{sample.week_start:%Y-%m-%d}" for sample in samples
    ]
    assert [week["p"] for week in weeks] == [
        {
            str(q): pytest.approx(delta.total_seconds() / 86400, abs=0.0005)
            for q, delta in sample.percentiles.items()
        }
        for sample in samples
    ]
