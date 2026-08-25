"""Presentation helpers for the templates.

Formatting only. Nothing here decides what an item *is*; it decides how a
projection is spelled on screen. Every rule that changes behaviour lives in
`evaluate`, `service`, or `snooze`.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from ..config import (
    DEFAULT_PRIORITY_SCHEME,
    NEUTRAL_BACKGROUND,
    NEUTRAL_FOREGROUND,
    PriorityLevel,
    PriorityScheme,
    WaitTier,
    is_colour,
)
from ..evaluate import Projection
from ..events import (
    AttentionReason,
    Event,
    EventKind,
    ItemType,
    RepoKind,
)
from ..insights.engine import PhaseKind, Side
from ..insights.history import HistoryBlock, HistoryRow, WaitHistory
from ..logbook import ChangeOutcome, ClusterClass, ClusterEntry, ItemChange, RunEntry
from ..runs import RunKind, SourceReport
from ..service import (
    EXTERNAL_REPOSITORY_BUCKET,
    TODO_REPOSITORY_BUCKET,
    TODO_REPOSITORY_LABEL,
    Filters,
    GroupKey,
    ReminderFilter,
    SortKey,
)
from ..snooze import local_timezone
from ..store import RateLimitObservation
from .insights_urlstate import INSIGHTS_STATES, InsightsView, StateFilter
from .urlstate import View, default_sort, view_query

__all__ = [
    "ICONS",
    "ActView",
    "BlockView",
    "HistoryPanel",
    "INSIGHTS_STATE_LABELS",
    "ITEM_TYPE_LABELS",
    "PILL_BACKGROUND_MIX",
    "PILL_BORDER_MIX",
    "PILL_TEXT_MIX",
    "REASON_LABELS",
    "REMINDER_FILTER_LABELS",
    "GroupInfo",
    "avatar_url",
    "change_detail",
    "change_detail_class",
    "change_group_title",
    "cluster_summary",
    "cluster_title",
    "cluster_verb",
    "cluster_when",
    "collapse_key",
    "day_label",
    "days_text",
    "delta_days",
    "embed_json",
    "format_count",
    "RowView",
    "Stamp",
    "format_days",
    "total_days",
    "format_duration",
    "format_stamp",
    "format_waiting",
    "format_when",
    "group_descriptor",
    "history_line",
    "icon_for",
    "insights_state_label",
    "insights_states_label",
    "insights_wait_style",
    "item_anchor",
    "item_href",
    "item_list_href",
    "item_type_label",
    "priority_style",
    "rate_limit_label",
    "reason_class",
    "reason_label",
    "reminder_filter_label",
    "run_foot",
    "run_headline",
    "run_label",
    "sort_descending",
    "sort_key_string",
    "search_backfill_note",
    "source_class",
    "source_line",
    "wait_style",
    "history_panel",
    "legend_name",
    "utc_date",
    "utc_stamp",
    "week_label",
    "write_class",
]

# --- durations and timestamps -------------------------------------------------


def format_waiting(delta: timedelta | None) -> str:
    """A compact `6h` / `4d` / `3w` clock, as in the approved row layout."""
    if delta is None:
        return "—"
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "now"
    minutes = seconds // 60
    if minutes < 1:
        return "now"
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h"
    days = hours // 24
    if days < 7:
        return f"{days}d"
    weeks = days // 7
    if days < 365:
        return f"{weeks}w"
    return f"{days // 365}y"


def _reached(delta: timedelta | None, tiers: Sequence[WaitTier]) -> int:
    """Which tier a clock has reached, as an index, or -1 for none.

    The list runs lowest threshold first, so the last one it passes is the one
    it takes.
    """
    if delta is None:
        return -1
    found = -1
    for index, tier in enumerate(tiers):
        if delta >= tier.threshold:
            found = index
    return found


def wait_style(delta: timedelta | None, tiers: Sequence[WaitTier] = ()) -> str:
    """A clock's colour, inline, and nothing at all below the lowest tier.

    Mixed against the theme's foreground the way a priority pill's text is, so
    one configured colour reads in light and dark alike. A value that is not a
    colour draws nothing: this is a style attribute, and a hand-edited config
    holding `red;position:fixed;…` would otherwise inject arbitrary CSS.

    The highest tier is also the heavier one, which is how the clock has always
    drawn the far end of the scale.
    """
    index = _reached(delta, tiers)
    if index < 0 or not is_colour(tiers[index].color):
        return ""
    colour = tiers[index].color.strip()
    style = f"color:color-mix(in srgb,{colour} {PILL_TEXT_MIX}%,var(--fg))"
    return f"{style};font-weight:500" if index == len(tiers) - 1 else style


def format_when(moment: datetime | None) -> str:
    """An absolute local timestamp, for history lines and wake times."""
    if moment is None:
        return "—"
    return moment.astimezone(local_timezone()).strftime("%Y-%m-%d %H:%M")


def local_form_value(moment: datetime | None) -> str:
    """A local `datetime-local` input value."""
    if moment is None:
        return ""
    return moment.astimezone(local_timezone()).strftime("%Y-%m-%dT%H:%M")


def _day_text(local: datetime) -> str:
    """`Aug 18`, carrying the year when it is not the current one."""
    base = f"{local:%b} {local.day}"
    if local.year != datetime.now(local.tzinfo).year:
        return f"{base}, {local.year}"
    return base


def format_stamp(moment: datetime | None) -> str:
    """`Aug 18, 14:02` — what a Log entry's header is dated with."""
    if moment is None:
        return "—"
    local = moment.astimezone(local_timezone())
    return f"{_day_text(local)}, {local:%H:%M}"


def format_clock(moment: datetime | None) -> str:
    """`14:02`, for entries the date separator has already dated."""
    if moment is None:
        return "—"
    return moment.astimezone(local_timezone()).strftime("%H:%M")


def day_label(moment: datetime | None) -> str:
    """`Aug 18` — the Log page's date separator."""
    if moment is None:
        return "—"
    return _day_text(moment.astimezone(local_timezone()))


def format_duration(seconds: float | None) -> str:
    """`28s` / `4m 12s` — how long a run took."""
    if seconds is None:
        return "—"
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, rest = divmod(total, 60)
    return f"{minutes}m {rest}s"


def format_count(value: int) -> str:
    """A rate-limit number, grouped as GitHub writes it."""
    return f"{value:,}"


def rate_limit_label(
    observation: RateLimitObservation | None, now: datetime
) -> str:
    """`rate limit 3,214/5,000 · resets 14:32` — the top bar's budget line.

    Past the reset instant the budget is full again, and saying so takes no
    request: the reading names the moment it comes back.
    """
    if observation is None:
        return ""
    limit = format_count(observation.limit)
    reset_at = observation.reset_at
    if reset_at is not None and now >= reset_at:
        return f"rate limit {limit}/{limit}"
    text = f"rate limit {format_count(observation.remaining)}/{limit}"
    if reset_at is None:
        return text
    return f"{text} · resets {format_clock(reset_at)}"


# --- the insights page --------------------------------------------------------
#
# Durations there read in one unit: days, and hours under a day. Formatting
# only; every waiting rule lives in `insights.engine`.

def _js_round(value: float) -> int:
    """`Math.round`: the nearest whole number, ties rounding up."""
    whole = math.floor(value)
    return whole + 1 if value - whole >= 0.5 else whole


def days_text(days: float) -> str:
    """`4.3d`, `23d` from ten days up, `11h` under a day, `7m` under an hour.

    Must match the chart script's `fmtDays`: same arithmetic, same double.
    """
    days = max(0.0, days)
    if days < 1 / 1440:
        return "<1m"
    if days < 1 / 24:
        return f"{_js_round(days * 1440)}m"
    if days < 1:
        return f"{_js_round(days * 24)}h"
    if days >= 10:
        return f"{_js_round(days)}d"
    whole, tenth = divmod(_js_round(days * 10), 10)
    return f"{whole}.{tenth}d" if tenth else f"{whole}d"


def format_days(delta: timedelta | None) -> str:
    if delta is None:
        return "—"
    return days_text(delta.total_seconds() / 86400)


def total_days(delta: timedelta) -> str:
    """One of the panel's whole-life totals. No time at all reads as a dash,
    because a side a pull request never waited on did not wait a minute."""
    return "\u2014" if not delta else days_text(delta.total_seconds() / 86400)


def delta_days(now: float | None, then: float | None) -> tuple[str, str]:
    """`(−1d)` and the class that colours it, for the percentile row.

    Same rule and threshold as the chart script's hover preview.
    """
    if now is None:
        return "", ""
    if then is None:
        return "(new)", ""
    change = now - then
    if change > 0.05:
        return f"(+{days_text(change)})", "up"
    if change < -0.05:
        return f"(−{days_text(-change)})", "down"
    return "(±0d)", ""


def insights_wait_style(
    delta: timedelta | None, side: Side | None, tiers: Sequence[WaitTier] = ()
) -> str:
    """A wait clock's colour on the insights list.

    Only a reviewer wait is coloured: a long author wait is not the project's
    neglect.
    """
    if side is not Side.REVIEWER:
        return ""
    return wait_style(delta, tiers)


# -- the wait history panel ---------------------------------------------------


@dataclass(frozen=True, slots=True)
class Stamp:
    """One timestamp as four fixed columns, and its whole value for a tooltip.

    An empty cell is one the row below already printed. Every cell answers for
    the whole stamp on hover, so a bare time still says which day it was.
    """

    year: str
    month: str
    day: str
    time: str
    full: str


class _Stamper:
    """Prints a date once and holds it for the rows above.

    The rows are already in strict order, so a timestamp is not carrying the
    sequence: it only says roughly when, and repeating it says nothing. Called
    oldest first, the direction the panel is read in. Each column of times
    keeps its own memory and may start it already holding a year.
    """

    __slots__ = ("_day", "_year", "_years")

    def __init__(self, years: bool, year: int | None = None) -> None:
        self._years = years
        self._year = year
        self._day: tuple[int, int, int] | None = None

    def __call__(self, moment: datetime) -> Stamp:
        utc = moment.astimezone(timezone.utc)
        day = (utc.year, utc.month, utc.day)
        fresh_day, fresh_year = day != self._day, utc.year != self._year
        self._day, self._year = day, utc.year
        time = f"{utc:%H:%M}"
        return Stamp(
            year=str(utc.year) if self._years and fresh_year else "",
            month=f"{utc:%b}" if fresh_day else "",
            day=str(utc.day) if fresh_day else "",
            time=time,
            full=f"{utc_date(utc)}, {time}",
        )


def _anchor(moment: datetime, now: datetime) -> Stamp:
    """The newest row's stamp: the whole date, and the year only when it is not
    the current one.

    The panel is read from the top, so the row at the top has to say when it is
    on its own. It holds nothing from the row below it.
    """
    utc = moment.astimezone(timezone.utc)
    time = f"{utc:%H:%M}"
    return Stamp(
        year="" if utc.year == now.astimezone(timezone.utc).year else str(utc.year),
        month=f"{utc:%b}",
        day=str(utc.day),
        time=time,
        full=f"{utc_date(utc)}, {time}",
    )


@dataclass(frozen=True, slots=True)
class ActView:
    """One line of an itemised list."""

    label: str
    stamp: Stamp


@dataclass(frozen=True, slots=True)
class RowView:
    """One row of the panel. `acts` runs newest first, the way it is drawn."""

    actor: str
    #: Which of the three colours the name wears.
    name_class: str
    phrase: str
    stamp: Stamp
    acts: tuple[ActView, ...]

    @property
    def count(self) -> int:
        return len(self.acts)


@dataclass(frozen=True, slots=True)
class BlockView:
    """One state as the panel draws it. `rows` runs newest first."""

    #: The index the bar segment and the block share, so pointing at one lifts
    #: the other.
    index: int
    #: The word the cell shows, which is also the class the rail and the bar
    #: key on.
    kind: str
    #: The state's own length, empty for the closed stretch a pull request ends
    #: in: that stretch is over, and the bar stops at the close.
    length: str
    #: The length's colour, inline. Only a reviewer length carries one.
    style: str
    running: bool
    #: The share of the bar this state takes, as a percentage.
    share: float
    rows: tuple[RowView, ...]


@dataclass(frozen=True, slots=True)
class HistoryPanel:
    """The whole panel. `blocks` runs newest first, `bar` oldest first."""

    blocks: tuple[BlockView, ...]
    bar: tuple[BlockView, ...]
    #: The bar's two ends and its middle.
    axis: tuple[str, str, str]
    #: Which kinds the legend names, in the legend's own order.
    legend: tuple[str, ...]


#: What the cell calls each state.
_BLOCK_NAMES: dict[PhaseKind, str] = {
    PhaseKind.REVIEWER: "reviewer",
    PhaseKind.AUTHOR: "author",
    PhaseKind.DRAFT: "draft",
    PhaseKind.CLOSED: "closed",
}

#: How the legend spells each kind, in the order the legend reads them.
_LEGEND_NAMES: dict[str, str] = {
    "reviewer": "waiting for reviewer",
    "author": "waiting for author",
    "draft": "draft",
    "closed": "closed",
    "merged": "merged",
}


def legend_name(kind: str) -> str:
    return _LEGEND_NAMES.get(kind, kind)


def _block_kind(block: HistoryBlock) -> str:
    """The class the rail, the bar and the legend all key on."""
    if block.kind is PhaseKind.CLOSED and block.merged:
        return "merged"
    return _BLOCK_NAMES[block.kind]


def utc_date(moment: datetime) -> str:
    """`Jun 15, 2025` — a date, year always: the data spans years."""
    utc = moment.astimezone(timezone.utc)
    return f"{utc:%b} {utc.day}, {utc.year}"


def utc_stamp(moment: datetime | None) -> str:
    """`Jun 15, 2025, 14:02`. UTC, because every stamp in the panel is.

    The row stamps are UTC and a panel that read two clocks would be lying
    about one of them.
    """
    if moment is None:
        return "\u2014"
    utc = moment.astimezone(timezone.utc)
    return f"{utc_date(utc)}, {utc:%H:%M}"


def history_panel(
    history: WaitHistory, now: datetime, tiers: Sequence[WaitTier] = ()
) -> HistoryPanel:
    """One wait history as the template draws it, stamps and shares included.

    The stamps are assigned oldest first and the blocks are drawn newest first,
    so the held dates flow the way the panel is read.
    """
    stop = history.end or now
    years = history.start.year != stop.year
    at = _Stamper(years)
    drawn = [
        block.elapsed.total_seconds()
        for block in history.blocks
        if block.elapsed is not None
    ]
    span = sum(drawn) or 1.0
    newest = len(history.blocks) - 1
    blocks: list[BlockView] = []
    for index, block in enumerate(history.blocks):
        views = [_row_view(row, years, at) for row in block.rows]
        if index == newest and views:
            views[-1] = replace(views[-1], stamp=_anchor(block.rows[-1].when, now))
        rows = tuple(views)
        blocks.append(
            BlockView(
                index=index,
                kind=_block_kind(block),
                length="" if block.elapsed is None else format_days(block.elapsed),
                style=insights_wait_style(
                    block.elapsed,
                    Side.REVIEWER if block.kind is PhaseKind.REVIEWER else None,
                    tiers,
                ),
                running=block.running,
                share=0.0
                if block.elapsed is None
                else block.elapsed.total_seconds() * 100 / span,
                rows=tuple(reversed(rows)),
            )
        )
    bar = tuple(block for block in blocks if block.length)
    drawn_kinds = {block.kind for block in bar}
    legend = tuple(kind for kind in _LEGEND_NAMES if kind in drawn_kinds)
    middle = history.start + (stop - history.start) / 2
    return HistoryPanel(
        blocks=tuple(reversed(blocks)),
        bar=bar,
        axis=(
            utc_date(history.start),
            utc_date(middle),
            "now" if history.end is None else utc_date(history.end),
        ),
        legend=legend,
    )


def _row_view(row: HistoryRow, years: bool, at: _Stamper) -> RowView:
    """One row, its own stamp, and its itemised list with its own memory.

    The list starts already holding the year the row below it stated, so a year
    appears inside a list only where the sitting crossed one — which a sitting
    that runs from one evening into the next morning does.
    """
    listed = _Stamper(years, row.when.astimezone(timezone.utc).year)
    acts = [ActView(act.label, listed(act.when)) for act in row.acts]
    return RowView(
        actor=row.actor,
        name_class="author" if row.author else write_class(row.write),
        phrase=row.phrase,
        stamp=at(row.when),
        acts=tuple(reversed(acts)),
    )


#: How the State axis spells its values. The set itself lives in
#: `insights_urlstate.INSIGHTS_STATES`, so the menu iterates that.
INSIGHTS_STATE_LABELS: dict[StateFilter, str] = {
    StateFilter.READY: "ready",
    StateFilter.DRAFT: "draft",
    StateFilter.CLOSED: "closed",
    StateFilter.MERGED: "merged",
    StateFilter.ALL: "all",
}


def insights_state_label(state: StateFilter) -> str:
    return INSIGHTS_STATE_LABELS.get(state, str(state))


def insights_states_label(view: InsightsView) -> str:
    """The State axis as its summary reads it: every value it holds, or `all`."""
    if view.every_state:
        return INSIGHTS_STATE_LABELS[StateFilter.ALL]
    return " or ".join(
        INSIGHTS_STATE_LABELS[state]
        for state in INSIGHTS_STATES
        if state in view.states
    )


def write_class(has_write: bool | None) -> str:
    """Green with write access, yellow without, and nothing when unknown."""
    if has_write is None:
        return ""
    return "write" if has_write else "nowrite"


def avatar_url(login: str | None) -> str | None:
    """A login's avatar on GitHub's CDN. Read at render time, never stored.

    No login means no avatar, not a broken image.
    """
    if not login:
        return None
    return f"https://github.com/{quote(login, safe='')}.png?size=40"


def week_label(moment: datetime) -> str:
    """`Jul 20, 2025` — how a week is named, year always: the data spans years.
    Weeks are UTC, so this does not localise."""
    utc = moment.astimezone(timezone.utc)
    return f"{utc:%b} {utc.day}, {utc.year}"


def embed_json(value: object) -> str:
    """JSON safe to put inside a `<script type="application/json">` element.

    A script element is raw text: escaping `<`, `>`, `&` as HTML entities
    would corrupt the JSON. They are escaped as JSON string escapes instead.
    """
    return (
        json.dumps(value, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


# --- reasons and priorities ---------------------------------------------------

REASON_LABELS: dict[AttentionReason, str] = {
    AttentionReason.REVIEW_REQUESTED: "review requested",
    AttentionReason.ASSIGNED: "assigned",
    AttentionReason.MENTIONED: "mentioned",
    AttentionReason.THREAD_REPLY: "thread reply",
    AttentionReason.WATCHED_ACTIVITY: "watched activity",
    AttentionReason.MANUALLY_ADDED: "manually added",
    AttentionReason.REMINDER: "reminder",
    AttentionReason.EXCLUSIVE_SWEEP: "exclusive sweep",
    AttentionReason.AUTHORED: "authored",
}

_REASON_CLASSES: dict[AttentionReason, str] = {
    AttentionReason.REVIEW_REQUESTED: "review",
    AttentionReason.REMINDER: "reminder",
    AttentionReason.EXCLUSIVE_SWEEP: "sweep",
}

def reason_label(reason: AttentionReason) -> str:
    return REASON_LABELS.get(reason, str(reason))


def reason_class(reason: AttentionReason) -> str:
    return _REASON_CLASSES.get(reason, "")


#: How the Reminder axis spells its two values. The set itself lives in
#: `service.ReminderFilter`, so the menu iterates that rather than listing them.
REMINDER_FILTER_LABELS: dict[ReminderFilter, str] = {
    ReminderFilter.PENDING: "Has a pending reminder",
    ReminderFilter.NONE: "None",
}


def reminder_filter_label(value: ReminderFilter) -> str:
    return REMINDER_FILTER_LABELS.get(value, str(value))


#: How the pill is mixed from a level's one colour. The background is mostly the
#: theme's canvas, so it is a light tint in light and a dark one in dark; the
#: text is mostly the colour, pulled far enough toward the theme's foreground to
#: stay readable on that background in either. The dot is `currentColor`, so the
#: text mix carries it. The percentages are the ones that hold up across the
#: shipped levels and a garish custom colour in both themes.
PILL_TEXT_MIX = 65
PILL_BACKGROUND_MIX = 15
PILL_BORDER_MIX = 35


def priority_style(level: PriorityLevel) -> str:
    """The pill's colours, inline.

    Mixed against theme tokens rather than fixed values, so the browser
    resolves it again under whichever theme is showing.

    A value that is not a colour falls back to the neutral tokens: this is a
    style attribute, and a hand-edited config holding `red;position:fixed;…`
    would otherwise inject arbitrary CSS.
    """
    if not is_colour(level.color):
        return (
            f"color:{NEUTRAL_FOREGROUND};background:{NEUTRAL_BACKGROUND};"
            f"border-color:color-mix(in srgb,{NEUTRAL_FOREGROUND} "
            f"{PILL_BORDER_MIX}%,transparent)"
        )
    colour = level.color.strip()
    return (
        f"color:color-mix(in srgb,{colour} {PILL_TEXT_MIX}%,var(--fg));"
        f"background:color-mix(in srgb,{colour} {PILL_BACKGROUND_MIX}%,var(--canvas));"
        f"border-color:color-mix(in srgb,{colour} {PILL_BORDER_MIX}%,transparent)"
    )


# --- icons --------------------------------------------------------------------

#: Octicon paths, taken from the approved row layout. `unknown` is the outer
#: ring of `issue-opened` without its centre dot: a GitHub item whose type is
#: not fetched yet must not be drawn as an issue.
ICONS: dict[str, str] = {
    "pr": (
        '<path d="M1.5 3.25a2.25 2.25 0 1 1 3 2.122v5.256a2.251 2.251 0 1 1-1.5 0V5.372A2.25 '
        '2.25 0 0 1 1.5 3.25Zm5.677-.177L9.573.677A.25.25 0 0 1 10 .854V2.5h1A2.5 2.5 0 0 1 '
        '13.5 5v5.628a2.251 2.251 0 1 1-1.5 0V5a1 1 0 0 0-1-1h-1v1.646a.25.25 0 0 1-.427.177L7.177 '
        '3.427a.25.25 0 0 1 0-.354ZM3.75 2.5a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5Zm0 9.5a.75.75 0 '
        '1 0 0 1.5.75.75 0 0 0 0-1.5Zm8.25.75a.75.75 0 1 0 1.5 0 .75.75 0 0 0-1.5 0Z"/>'
    ),
    "merged": (
        '<path d="M5.45 5.154A4.25 4.25 0 0 0 9.25 7.5h1.378a2.251 2.251 0 1 1 0 1.5H9.25A5.734 '
        '5.734 0 0 1 5 7.123v3.505a2.25 2.25 0 1 1-1.5 0V5.372a2.25 2.25 0 1 1 1.95-.218ZM4.25 '
        '13.5a.75.75 0 1 0 0-1.5.75.75 0 0 0 0 1.5Zm8.5-4.5a.75.75 0 1 0 0-1.5.75.75 0 0 0 0 '
        '1.5ZM5 3.25a.75.75 0 1 0-1.5 0 .75.75 0 0 0 1.5 0Z"/>'
    ),
    "pr-closed": (
        '<path d="M3.25 1A2.25 2.25 0 0 1 4 5.372v5.256a2.251 2.251 0 1 1-1.5 '
        '0V5.372A2.251 2.251 0 0 1 3.25 1Zm9.5 5.5a.75.75 0 0 1 .75.75v3.378a2.251 '
        '2.251 0 1 1-1.5 0V7.25a.75.75 0 0 1 .75-.75Zm-2.03-5.273a.75.75 0 0 1 1.06 '
        '0l.97.97.97-.97a.748.748 0 0 1 1.265.332.75.75 0 0 1-.205.729l-.97.97.97.97a.751.751 '
        '0 0 1-.018 1.042.751.751 0 0 1-1.042.018l-.97-.97-.97.97a.749.749 0 0 '
        '1-1.275-.326.749.749 0 0 1 .215-.734l.97-.97-.97-.97a.75.75 0 0 1 0-1.06ZM2.5 '
        '3.25a.75.75 0 1 0 1.5 0 .75.75 0 0 0-1.5 0ZM3.25 12a.75.75 0 1 0 0 1.5.75.75 '
        '0 0 0 0-1.5Zm9.5 0a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5Z"/>'
    ),
    "draft": (
        '<path d="M3.25 1A2.25 2.25 0 0 1 4 5.372v5.256a2.251 2.251 0 1 1-1.5 0V5.372A2.251 '
        '2.251 0 0 1 3.25 1Zm9.5 14a2.25 2.25 0 1 1 0-4.5 2.25 2.25 0 0 1 0 4.5ZM2.5 '
        '3.25a.75.75 0 1 0 1.5 0 .75.75 0 0 0-1.5 0ZM3.25 12a.75.75 0 1 0 0 1.5.75.75 0 0 '
        '0 0-1.5Zm9.5 0a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5ZM14 7.5a1.25 1.25 0 1 1-2.5 0 '
        '1.25 1.25 0 0 1 2.5 0Zm-4.5-4a1.25 1.25 0 1 1-2.5 0 1.25 1.25 0 0 1 2.5 0Z"/>'
    ),
    "issue": (
        '<path d="M8 9.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3Z"/>'
        '<path d="M8 0a8 8 0 1 1 0 16A8 8 0 0 1 8 0ZM1.5 8a6.5 6.5 0 1 0 13 0 6.5 6.5 0 0 0-13 0Z"/>'
    ),
    "issue-closed": (
        '<path d="M11.28 6.78a.75.75 0 0 0-1.06-1.06L7.25 8.69 5.78 7.22a.75.75 0 0 '
        '0-1.06 1.06l2 2a.75.75 0 0 0 1.06 0l3.5-3.5Z"/>'
        '<path d="M16 8A8 8 0 1 1 0 8a8 8 0 0 1 16 0Zm-1.5 0a6.5 6.5 0 1 0-13 0 6.5 6.5 0 0 0 13 0Z"/>'
    ),
    "todo": (
        '<path d="M2 2.75C2 1.784 2.784 1 3.75 1h8.5c.966 0 1.75.784 1.75 1.75v10.5A1.75 1.75 0 0 '
        '1 12.25 15h-8.5A1.75 1.75 0 0 1 2 13.25Zm1.75-.25a.25.25 0 0 0-.25.25v10.5c0 .138.112.25.25.25h8.5a.25.25 '
        '0 0 0 .25-.25V2.75a.25.25 0 0 0-.25-.25Z"/>'
    ),
    "unknown": (
        '<path d="M8 0a8 8 0 1 1 0 16A8 8 0 0 1 8 0ZM1.5 8a6.5 6.5 0 1 0 13 0 6.5 6.5 0 0 0-13 0Z"/>'
    ),
    "history": (
        '<path d="m.427 1.927 1.215 1.215a8.002 8.002 0 1 1-1.6 5.702.75.75 0 1 1 1.493-.154 6.5 '
        '6.5 0 1 0 1.18-4.458l1.358 1.358A.25.25 0 0 1 3.896 6H.25A.25.25 0 0 1 0 5.75V2.104a.25.25 '
        '0 0 1 .427-.177ZM7.75 4a.75.75 0 0 1 .75.75v2.992l2.028.812a.75.75 0 0 1-.557 1.392l-2.5-1A.75.75 '
        '0 0 1 7 8.25v-3.5A.75.75 0 0 1 7.75 4Z"/>'
    ),
    "snooze": (
        '<path d="M8 1.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13ZM0 8a8 8 0 1 1 16 0A8 8 0 0 1 0 '
        '8Zm8.75-4.25v3.5l2.25 1.5-.75 1.25L7.25 8V3.75Z"/>'
    ),
    "bell": (
        '<path d="M8 16a2 2 0 0 0 1.985-1.75c.017-.137-.097-.25-.235-.25h-3.5c-.138 '
        '0-.252.113-.235.25A2 2 0 0 0 8 16ZM3 5a5 5 0 0 1 10 0v2.947c0 .05.015.098.042.139l1.703 '
        '2.555A1.519 1.519 0 0 1 13.482 13H2.518a1.516 1.516 0 0 1-1.263-2.36l1.703-2.554A.255.255 '
        '0 0 0 3 7.947Zm5-3.5A3.5 3.5 0 0 0 4.5 5v2.947c0 .346-.102.683-.294.97l-1.703 '
        '2.556a.017.017 0 0 0-.003.01l.001.006.004.006.006.004.007.001h10.964l.007-.001.006-.004.004-.006.001-.007-.003-.01-1.703-2.554a1.745 '
        '1.745 0 0 1-.294-.97V5A3.5 3.5 0 0 0 8 1.5Z"/>'
    ),
    "done": (
        '<path d="M13.78 4.22a.75.75 0 0 1 0 1.06l-7.25 7.25a.75.75 0 0 1-1.06 0L2.22 9.28a.75.75 '
        '0 0 1 1.06-1.06L6 10.94l6.72-6.72a.75.75 0 0 1 1.06 0Z"/>'
    ),
    "copy": (
        '<path d="M0 6.75C0 5.784.784 5 1.75 5h1.5a.75.75 0 0 1 0 1.5h-1.5a.25.25 0 0 '
        '0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-1.5a.75.75 0 0 1 1.5 '
        '0v1.5A1.75 1.75 0 0 1 9.25 16h-7.5A1.75 1.75 0 0 1 0 14.25Z"/><path d="M5 '
        '1.75C5 .784 5.784 0 6.75 0h7.5C15.216 0 16 .784 16 1.75v7.5A1.75 1.75 0 0 1 '
        '14.25 11h-7.5A1.75 1.75 0 0 1 5 9.25Zm1.75-.25a.25.25 0 0 0-.25.25v7.5c0 '
        '.138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-7.5a.25.25 0 0 0-.25-.25Z"/>'
    ),
    "refresh": (
        '<path d="M8 2.5a5.5 5.5 0 1 0 5.5 5.5.75.75 0 0 1 1.5 0A7 7 0 1 1 8 1v1.5Z"/>'
        '<path d="M8 4.466V.534a.25.25 0 0 1 .41-.192l2.36 1.966c.12.1.12.284 0 .384L8.41 '
        '4.658A.25.25 0 0 1 8 4.466Z"/>'
    ),
    "chevron-down": (
        '<path d="M12.78 5.22a.749.749 0 0 1 0 1.06l-4.25 4.25a.749.749 0 0 1-1.06 '
        '0L3.22 6.28a.749.749 0 1 1 1.06-1.06L8 8.939l3.72-3.719a.749.749 0 0 1 1.06 0Z"/>'
    ),
    "check-circle": (
        '<path d="M8 0a8 8 0 1 0 0 16A8 8 0 0 0 8 0Zm0 1.5a6.5 6.5 0 1 1 0 13 6.5 6.5 0 0 1 '
        '0-13Zm2.28 4.22a.75.75 0 0 1 0 1.06l-3 3a.75.75 0 0 1-1.06 0l-1.5-1.5a.75.75 0 1 1 '
        '1.06-1.06l.97.97 2.47-2.47a.75.75 0 0 1 1.06 0Z"/>'
    ),
    "alert": (
        '<path d="M6.457 1.047c.659-1.234 2.427-1.234 3.086 0l6.082 11.378A1.75 1.75 0 0 1 '
        '14.082 15H1.918a1.75 1.75 0 0 1-1.543-2.575Zm1.763.707a.25.25 0 0 0-.44 0L1.698 '
        '13.132a.25.25 0 0 0 .22.368h12.164a.25.25 0 0 0 .22-.368Zm.53 3.996v2.5a.75.75 0 0 '
        '1-1.5 0v-2.5a.75.75 0 0 1 1.5 0ZM9 11a1 1 0 1 1-2 0 1 1 0 0 1 2 0Z"/>'
    ),
    "person": (
        '<path d="M10.561 8.073a6.005 6.005 0 0 1 3.432 5.142.75.75 0 1 1-1.498.07 4.5 4.5 0 '
        '0 0-8.99 0 .75.75 0 0 1-1.498-.07 6.004 6.004 0 0 1 3.431-5.142A3.999 3.999 0 0 1 8 '
        '1a4 4 0 0 1 2.561 7.073ZM10.5 5a2.5 2.5 0 1 0-5 0 2.5 2.5 0 0 0 5 0Z"/>'
    ),
    "mark-github": (
        '<path d="M8 0c4.42 0 8 3.58 8 8a8.013 8.013 0 0 1-5.45 7.59c-.4.08-.55-.17-.55-.38 '
        '0-.27.01-1.13.01-2.2 0-.75-.25-1.23-.54-1.48 1.78-.2 3.65-.88 3.65-3.95 '
        '0-.88-.31-1.59-.82-2.15.08-.2.36-1.02-.08-2.12 0 0-.67-.22-2.2.82-.64-.18-1.32-.27-2-.27-.68 '
        '0-1.36.09-2 .27-1.53-1.03-2.2-.82-2.2-.82-.44 1.1-.16 1.92-.08 '
        '2.12-.51.56-.82 1.28-.82 2.15 0 3.06 1.86 3.75 3.64 3.95-.23.2-.44.55-.51 '
        '1.07-.46.21-1.61.55-2.33-.66-.15-.24-.6-.83-1.23-.82-.67.01-.27.38.01.53.34.19.73.9.82 '
        '1.13.16.45.68 1.31 2.69.94 0 .67.01 1.3.01 1.49 0 .21-.15.45-.55.38A7.995 7.995 0 0 1 '
        '0 8c0-4.42 3.58-8 8-8Z"/>'
    ),
}


@dataclass(frozen=True, slots=True)
class Icon:
    name: str
    css: str


def icon_for(projection: Projection) -> Icon:
    """The type icon and its colour class.

    A draft is drawn the way GitHub draws one, and only while it is open: a
    draft that closes or merges takes the closed or merged icon like any other
    pull request.
    """
    item_type = projection.item_type
    if item_type is None:
        return Icon("unknown", "unknown")
    if item_type is ItemType.TODO:
        return Icon("todo", "todo")
    if item_type is ItemType.PR:
        if projection.is_open:
            if projection.is_draft:
                return Icon("draft", "draft")
            return Icon("pr", "open")
        if projection.is_merged:
            return Icon("merged", "merged")
        return Icon("pr-closed", "closed")
    if projection.is_open:
        return Icon("issue", "open")
    return Icon("issue-closed", "completed")


# --- references and links -----------------------------------------------------


def item_reference(projection: Projection) -> str:
    """`owner/name#number` for a GitHub item, an em dash for a plain TODO."""
    identity = projection.identity
    if identity.full_name is None or identity.number is None:
        return "—"
    return f"{identity.full_name}#{identity.number}"


def item_repository_filter(projection: Projection) -> str | None:
    """The Repository filter value the reference's repository half toggles.

    None when the reference has no repository half. An external one-off gives
    the external bucket rather than its own name: the Repository axis matches a
    configured repository by name and everything else only by its bucket, so
    the name would select nothing.
    """
    identity = projection.identity
    if identity.full_name is None or identity.number is None:
        return None
    if projection.repo_kind is RepoKind.EXTERNAL:
        return EXTERNAL_REPOSITORY_BUCKET
    return identity.full_name


def item_title(projection: Projection) -> str:
    """What the row's link says.

    Falls back to the reference (not the internal item id) until a refresh
    fetches a title.
    """
    return projection.title or projection.text or item_reference(projection)


def item_href(projection: Projection) -> str | None:
    """Where clicking the title goes on github.com, or None for a plain TODO.

    Falls back to the `/issues/N` form when no refresh has recorded the real
    URL yet; GitHub redirects that to the pull request when it is one.
    """
    if projection.item_type is ItemType.TODO:
        return None
    if projection.url:
        return projection.url
    identity = projection.identity
    if identity.full_name is None or identity.number is None:
        return None
    return f"https://github.com/{identity.full_name}/issues/{identity.number}"


def item_anchor(projection: Projection) -> str:
    """The row's element id, so a link can name one row of the list."""
    return f"item-{projection.item_id}"


def item_list_href(projection: Projection) -> str:
    """The item's own row in the list, as it stands now.

    Only the state axis is set, so no other filter can hide the row. The
    fragment is percent-encoded because an item id carries `:`, `/`, and `#`.
    """
    filters = Filters(states=frozenset({projection.state}))
    query = view_query(View(filters=filters, sort=default_sort(filters)))
    anchor = quote(item_anchor(projection), safe="")
    return f"/?{query}#{anchor}" if query else f"/#{anchor}"


# --- grouping and ordering ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class GroupInfo:
    key: str
    label: str
    sort: str


def group_descriptor(
    projection: Projection,
    key: GroupKey,
    priorities: PriorityScheme = DEFAULT_PRIORITY_SCHEME,
) -> GroupInfo:
    """Which group a projection belongs to, matching `Service.group_items`."""
    if key is GroupKey.PRIORITY:
        level = priorities.level(projection.priority)
        return GroupInfo(
            key=level.id,
            label=level.name,
            sort=f"{priorities.rank(level.id):02d}",
        )
    name = projection.identity.full_name
    if name is None:
        return GroupInfo(
            key=TODO_REPOSITORY_BUCKET,
            label=TODO_REPOSITORY_LABEL,
            sort=TODO_REPOSITORY_BUCKET,
        )
    return GroupInfo(key=name, label=name, sort=name)


_FAR_PAST = datetime.min.replace(tzinfo=timezone.utc)
_FAR_FUTURE = datetime.max.replace(tzinfo=timezone.utc)


#: Separator between the segments of a sort key. Below every character legal in
#: an owner or repository name, so `gfx-rs/wgpu` sorts before `gfx-rs/wgpu-native`
#: in the browser exactly as it does in `Service.sort_items`.
_SORT_SEPARATOR = "!"


def sort_key_string(
    projection: Projection,
    key: SortKey,
    priorities: PriorityScheme = DEFAULT_PRIORITY_SCHEME,
) -> str:
    """An ascending, lexicographically comparable form of the server's sort key.

    The browser uses it to slot a live-updated row into the right place without
    re-fetching the list.
    """
    waiting = (projection.waiting_since or _FAR_FUTURE).isoformat()
    match key:
        case SortKey.PRIORITY:
            rank = priorities.rank(projection.priority)
            return f"{rank:02d}{_SORT_SEPARATOR}{waiting}"
        case SortKey.REPOSITORY:
            name = projection.identity.full_name or "￿"
            return f"{name}{_SORT_SEPARATOR}{waiting}"
        case SortKey.WAITING:
            return waiting
        case SortKey.ARCHIVED:
            return (projection.archive_sort_at or _FAR_PAST).isoformat()
    return waiting


def sort_descending(key: SortKey, descending: bool) -> bool:
    """Whether the rendered order runs backwards through `sort_key_string`."""
    return (key is SortKey.ARCHIVED) != descending


def collapse_key(group: GroupKey, group_key: str) -> str:
    """What the browser remembers a collapsed section under.

    The axis plus the group's identifier (not label), so a same-named group
    under a different axis doesn't collide, and renaming a level doesn't
    reset its collapsed state.
    """
    return f"{GroupKey(group).value}:{group_key}"


# --- history ------------------------------------------------------------------


def _actor(event: Event) -> str:
    if event.by_me:
        return "you"
    return event.actor or "someone"


def history_line(
    event: Event, priorities: PriorityScheme = DEFAULT_PRIORITY_SCHEME
) -> str:
    """One human-readable sentence for an event in the history modal.

    A priority line resolves its stored identifier through the levels as they
    stand now, so renaming a level renames it in every past entry too.
    """
    payload = event.payload
    who = _actor(event)
    match event.kind:
        case EventKind.ITEM_CREATED:
            return f"Opened by {who}"
        case EventKind.ITEM_METADATA:
            return "Details updated"
        case EventKind.COMMENT:
            return "You commented" if event.by_me else f"{who} commented"
        case EventKind.REVIEW:
            return "You reviewed" if event.by_me else f"{who} reviewed"
        case EventKind.REVIEW_REQUESTED:
            return f"Review requested by {who}"
        case EventKind.REVIEW_REQUEST_REMOVED:
            return "Review request withdrawn"
        case EventKind.ASSIGNED:
            return f"Assigned to you by {who}"
        case EventKind.UNASSIGNED:
            return "Unassigned"
        case EventKind.MENTIONED:
            return f"Mentioned by {who}"
        case EventKind.PUSHED:
            return "You pushed" if event.by_me else f"{who} pushed commits"
        case EventKind.CLOSED:
            return f"Closed by {who}"
        case EventKind.MERGED:
            return f"Merged by {who}"
        case EventKind.REOPENED:
            return f"Reopened by {who}"
        case EventKind.ITEM_ADDED:
            return "Added to the list by hand"
        case EventKind.MARKED_DONE:
            return "Marked done"
        case EventKind.SYNTHETIC_DONE:
            return "Nothing was waiting; filed as done"
        case EventKind.SNOOZED:
            raw = payload.get("wake_at")
            when = format_when(_as_datetime(raw))
            return f"Snoozed until {when}"
        case EventKind.SNOOZE_WOKE:
            return "Snooze expired; back on the list"
        case EventKind.REMINDER_SET:
            when = format_when(_as_datetime(payload.get("wake_at")))
            if payload.get("also_snooze"):
                return f"Reminder set for {when}, asleep until then"
            return f"Reminder set for {when}"
        case EventKind.REMINDER_FIRED:
            return "Reminder fired; back on the list"
        case EventKind.REMINDER_CANCELLED:
            return "Reminder cancelled"
        case EventKind.PRIORITY_CHANGED:
            raw = str(payload.get("priority", "")).strip()
            return f"Priority set to {priorities.label(raw) if raw else 'unknown'}"
        case EventKind.MADE_ACTIVE:
            return "Made active again"
        case EventKind.MARKED_READ:
            return "Marked read"
        case EventKind.KEPT_UNREAD:
            return "Kept unread"
    return event.kind.value


def _as_datetime(raw: object) -> datetime | None:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None
    return None


# --- the Log page -------------------------------------------------------------
#
# Wording only. What a run changed and how events cluster is decided in
# `logbook`; this is how the answer is spelled on the page.

_RUN_LABELS: dict[RunKind, str] = {
    RunKind.REFRESH: "Refresh",
    RunKind.ITEM_FETCH: "Item fetch",
}

_CHANGE_TITLES: dict[ChangeOutcome, str] = {
    ChangeOutcome.BECAME_ACTIVE: "Became active",
    ChangeOutcome.FILED_DONE: "Filed done",
    ChangeOutcome.CLOSED_OR_MERGED: "Closed or merged",
    ChangeOutcome.NEWLY_TRACKED: "Newly tracked",
    ChangeOutcome.OBSERVED: "Observed, no state change",
}

#: Singular and plural nouns for observed activity on an item that did not move.
_ACTIVITY_NOUNS: dict[EventKind, tuple[str, str]] = {
    EventKind.COMMENT: ("comment", "comments"),
    EventKind.REVIEW: ("review", "reviews"),
    EventKind.PUSHED: ("push", "pushes"),
    EventKind.REVIEW_REQUESTED: ("review request", "review requests"),
    EventKind.REVIEW_REQUEST_REMOVED: (
        "withdrawn review request",
        "withdrawn review requests",
    ),
    EventKind.ASSIGNED: ("assignment", "assignments"),
    EventKind.UNASSIGNED: ("unassignment", "unassignments"),
    EventKind.MENTIONED: ("mention", "mentions"),
    EventKind.REOPENED: ("reopen", "reopens"),
    EventKind.CLOSED: ("close", "closes"),
    EventKind.MERGED: ("merge", "merges"),
    EventKind.ITEM_CREATED: ("opening", "openings"),
}

_CLUSTER_TITLES: dict[ClusterClass, str] = {
    ClusterClass.ACTIONS: "You",
    ClusterClass.WAKES: "Wakes",
}


def run_label(kind: RunKind) -> str:
    return _RUN_LABELS.get(RunKind(kind), str(kind))


def run_headline(entry: RunEntry) -> str:
    """The grey half of a run's header, after its name.

    Reports both how much moved and how much was looked at, so a quiet run
    reads as quiet, not as a failure.
    """
    stamp = format_stamp(entry.run.started_at)
    if not entry.run.ok:
        return f"· {stamp} · failed — {entry.run.outcome.error}"
    duration = format_duration(entry.run.duration)
    changed = entry.changed
    if changed == 0:
        return f"· {stamp} · {duration} · nothing changed"
    items = "item" if changed == 1 else "items"
    return f"· {stamp} · {duration} · {changed} {items} changed, {entry.seen} seen"


def run_foot(entry: RunEntry) -> str:
    """The footer line: what the run looked at and left alone, and the budget."""
    parts: list[str] = []
    if entry.seen:
        unchanged = entry.unchanged
        items = "item" if unchanged == 1 else "items"
        parts.append(f"{unchanged} {items} unchanged")
    rate_limit = entry.run.outcome.rate_limit
    if rate_limit and "remaining" in rate_limit:
        parts.append(f"rate limit {format_count(rate_limit['remaining'])} remaining")
    return " · ".join(parts)


def source_line(source: SourceReport) -> str:
    """One line for what a source did, as the run reported it.

    A source that failed or gave up part way must not read as a quiet zero, and
    it must not promise a reread it will not do: a search that stored an
    updated-time boundary reads an older range next press, not the same one.
    """
    detail = source.detail.strip() or f"{source.count} items"
    if not source.ok or source.error:
        return f"{source.name} — failed: {source.error or detail}"
    if source.incomplete:
        resume = source.next_press or "read again next refresh"
        return f"{source.name} — {detail} (incomplete; {resume})"
    return f"{source.name} — {detail}"


#: How the top bar spells each search source.
_SEARCH_SOURCE_NAMES = {
    "assigned": "assigned to me",
    "review_requested": "review requested from me",
    "authored": "authored by me",
}


def search_backfill_note(held: Mapping[str, datetime]) -> str:
    """The top bar's line while a search is reading older matches.

    A search past GitHub's result cap walks backwards through the matches the
    cap hid, and while it does the query excludes everything updated since. A
    source that cannot see a new item is a state I have to know I am in, so it
    is named here until it drains. Empty when nothing is behind.
    """
    if not held:
        return ""
    named = sorted(
        (_SEARCH_SOURCE_NAMES.get(source, source), boundary)
        for source, boundary in held.items()
    )
    oldest = min(boundary for _, boundary in named)
    names = [name for name, _ in named]
    subjects = (
        names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
    )
    verb = "is" if len(names) == 1 else "are"
    return (
        f"{subjects} {verb} reading older matches, back to "
        f"{utc_date(oldest)} — new items may not appear until this finishes"
    )


def source_class(source: SourceReport) -> str:
    """`bad` / `warn` / nothing, so a source that fell short is visible."""
    if not source.ok or source.error:
        return "bad"
    return "warn" if source.incomplete else ""


def change_group_title(outcome: ChangeOutcome) -> str:
    return _CHANGE_TITLES.get(ChangeOutcome(outcome), str(outcome))


def change_detail(change: ItemChange) -> str:
    """The tail of one changed item's line, saying what happened to it."""
    match change.outcome:
        case ChangeOutcome.BECAME_ACTIVE:
            reasons = ", ".join(reason_label(reason) for reason in change.reasons)
            return reasons or "became active"
        case ChangeOutcome.FILED_DONE:
            return "nothing was waiting" if change.filed_synthetically else "filed done"
        case ChangeOutcome.CLOSED_OR_MERGED:
            verb = "merged" if change.is_merged else "closed"
            return f"{verb} by {change.closed_by}" if change.closed_by else verb
        case ChangeOutcome.NEWLY_TRACKED:
            return "now tracked"
    return activity_summary(change.activity) or "no new activity"


def change_detail_class(change: ItemChange) -> str:
    """Which of the three tail colours the line takes."""
    if change.outcome is ChangeOutcome.CLOSED_OR_MERGED and change.is_merged:
        return "merged"
    if (
        change.outcome is ChangeOutcome.BECAME_ACTIVE
        and AttentionReason.REVIEW_REQUESTED in change.reasons
    ):
        return "review"
    return ""


def activity_summary(activity: tuple[tuple[EventKind, int], ...]) -> str:
    """`3 comments, 1 push` — what a run saw on an item that did not move."""
    parts: list[str] = []
    for kind, count in activity:
        singular, plural = _ACTIVITY_NOUNS.get(kind, (kind.value, kind.value))
        parts.append(f"{count} {singular if count == 1 else plural}")
    return ", ".join(parts)


def cluster_title(entry: ClusterEntry) -> str:
    return _CLUSTER_TITLES.get(entry.cluster, str(entry.cluster))


def cluster_when(entry: ClusterEntry) -> str:
    """`13:05–13:09`, or one time when the burst was an instant."""
    start = format_clock(entry.started_at)
    if not entry.spans_time:
        return start
    return f"{start}–{format_clock(entry.finished_at)}"


def cluster_summary(entry: ClusterEntry) -> str:
    """`marked 5 done · reprioritized 3`, or `2 snoozes woke, 1 reminder fired`."""
    if entry.cluster is ClusterClass.WAKES:
        return ", ".join(_wake_phrase(kind, n) for kind, n in entry.counts)
    return " · ".join(_action_phrase(kind, n) for kind, n in entry.counts)


def _action_phrase(kind: EventKind, count: int) -> str:
    match kind:
        case EventKind.MARKED_DONE:
            return f"marked {count} done"
        case EventKind.PRIORITY_CHANGED:
            return f"reprioritized {count}"
        case EventKind.SNOOZED:
            return f"snoozed {count}"
        case EventKind.REMINDER_SET:
            return f"set {count} {'reminder' if count == 1 else 'reminders'}"
        case EventKind.REMINDER_CANCELLED:
            return f"cancelled {count} {'reminder' if count == 1 else 'reminders'}"
        case EventKind.MADE_ACTIVE:
            return f"made {count} active"
        case EventKind.ITEM_ADDED:
            return f"added {count}"
    return f"{count} × {kind.value}"


def _wake_phrase(kind: EventKind, count: int) -> str:
    if kind is EventKind.SNOOZE_WOKE:
        return f"{count} {'snooze woke' if count == 1 else 'snoozes woke'}"
    return f"{count} {'reminder' if count == 1 else 'reminders'} fired"


def cluster_verb(
    event: Event, priorities: PriorityScheme = DEFAULT_PRIORITY_SCHEME
) -> str:
    """What one line inside an expanded cluster says happened."""
    payload = event.payload
    match event.kind:
        case EventKind.ITEM_ADDED:
            return "added"
        case EventKind.MARKED_DONE:
            return "marked done"
        case EventKind.SNOOZED:
            return f"snoozed until {day_label(_as_datetime(payload.get('wake_at')))}"
        case EventKind.REMINDER_SET:
            return f"reminder set for {day_label(_as_datetime(payload.get('wake_at')))}"
        case EventKind.REMINDER_CANCELLED:
            return "reminder cancelled"
        case EventKind.PRIORITY_CHANGED:
            raw = str(payload.get("priority", "")).strip()
            return f"priority → {priorities.label(raw) if raw else 'unknown'}"
        case EventKind.MADE_ACTIVE:
            return "made active"
        case EventKind.SNOOZE_WOKE:
            return "snooze ended"
        case EventKind.REMINDER_FIRED:
            return "reminder fired"
    return event.kind.value


def repo_kind_label(kind: RepoKind) -> str:
    """`TODO` in capitals; the rest as they read."""
    if kind is RepoKind.TODO:
        return TODO_REPOSITORY_LABEL
    return kind.value


#: How the Item type axis spells its values. The set itself lives in
#: `events.ItemType`, so the menu iterates that rather than listing them.
ITEM_TYPE_LABELS: dict[ItemType, str] = {
    ItemType.PR: "PR",
    ItemType.ISSUE: "Issue",
    ItemType.TODO: "TODO",
}


def item_type_label(item_type: ItemType) -> str:
    return ITEM_TYPE_LABELS.get(item_type, str(item_type))
