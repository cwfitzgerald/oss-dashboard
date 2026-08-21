"""The whole Insights page state, encoded in the URL query string.

A bare URL means defaults, so a bookmark is how a view is kept. Nothing here is
persisted anywhere else.

Parsing is total: an unrecognised value on any axis is dropped rather than
raising, because a hand-edited or stale URL must still render a page.

This mirrors `urlstate` for the dashboard. The two pages share no axis, so they
share no code; only the grammar is the same.
"""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from urllib.parse import urlencode

from ..insights.engine import PERCENTILES, Side, week_start
from ..insights.models import Rule

__all__ = [
    "DEFAULT_PERCENTILES",
    "INSIGHTS_PARAM_NAMES",
    "INSIGHTS_RANGE_WINDOWS",
    "INSIGHTS_STATES",
    "INSIGHTS_WAITING_THRESHOLDS",
    "RANGE_SEPARATOR",
    "SHORTCUTS",
    "UNASSIGNED",
    "ChartScale",
    "InsightsSort",
    "InsightsView",
    "StateFilter",
    "WriteFilter",
    "insights_query",
    "insights_range_window",
    "insights_set_query",
    "insights_shortcut_active",
    "insights_shortcut_query",
    "insights_to_params",
    "insights_toggle_query",
    "parse_insights_view",
]


class StateFilter(StrEnum):
    """The State axis. `READY` is open and not draft, which is the default view."""

    READY = "ready"
    DRAFT = "draft"
    CLOSED = "closed"
    MERGED = "merged"
    ALL = "all"


class WriteFilter(StrEnum):
    """The Author axis: has write access, or does not."""

    WRITE = "write"
    NO_WRITE = "nowrite"


class InsightsSort(StrEnum):
    """Longest current wait first, or by the date the PR was opened."""

    WAITING = "waiting"
    NEWEST = "newest"
    OLDEST = "oldest"


class ChartScale(StrEnum):
    """The chart's y-axis: asinh, which is the default, or plain linear."""

    ASINH = "asinh"
    LINEAR = "linear"


#: The concrete states, in the order the menu offers them and the URL writes
#: them. `ALL` is not one of them: it is how a URL spells every state at once.
INSIGHTS_STATES: tuple[StateFilter, ...] = (
    StateFilter.READY,
    StateFilter.DRAFT,
    StateFilter.CLOSED,
    StateFilter.MERGED,
)
_DEFAULT_STATES: frozenset[StateFilter] = frozenset({StateFilter.READY})
_ALL_STATES: frozenset[StateFilter] = frozenset(INSIGHTS_STATES)

#: The "waiting longer than" axis offers exactly these. `1m` is 30 days.
INSIGHTS_WAITING_THRESHOLDS: dict[str, timedelta] = {
    "1d": timedelta(days=1),
    "3d": timedelta(days=3),
    "1w": timedelta(weeks=1),
    "1m": timedelta(days=30),
}

#: The Assignee axis value for "nobody shepherds this". A GitHub login may not
#: hold a `*`, so this can never be read as one.
UNASSIGNED = "*none"

#: Percentile chips on by default.
DEFAULT_PERCENTILES: tuple[int, ...] = (25, 50, 95)

#: The windows the chart's range selector offers as chips, each with its label.
#: The `Nm` keys count months back from the last week with data; `ytd` starts at
#: January 1. A range may instead name a custom window, `START..END`. No range
#: means all time.
INSIGHTS_RANGE_WINDOWS: dict[str, str] = {
    "1m": "1m",
    "3m": "3m",
    "6m": "6m",
    "12m": "12m",
    "ytd": "YTD",
}

#: What separates the two ends of a custom range.
RANGE_SEPARATOR = ".."

#: Every parameter this page reads, one per axis plus the view controls.
INSIGHTS_PARAM_NAMES: tuple[str, ...] = (
    "repo",
    "state",
    "for",
    "waiting",
    "author",
    "assignee",
    "approved",
    "q",
    "rule",
    "sort",
    "cmp",
    "week",
    "range",
    "pct",
    "scale",
)

#: A week names an instant in one repository's history, so it cannot survive a
#: change of repository.
_PER_REPO_PARAMS = ("cmp", "week")


@dataclass(frozen=True, slots=True)
class InsightsView:
    """One rendering of the page: which repository, which rows, which baseline."""

    repo: str | None = None
    #: Values within an axis OR. Every state, which the URL spells `all`.
    states: frozenset[StateFilter] = _DEFAULT_STATES
    waiting_for: frozenset[Side] = frozenset()
    waiting_longer_than: timedelta | None = None
    author_access: frozenset[WriteFilter] = frozenset()
    #: Logins, and `UNASSIGNED` for the ones nobody shepherds.
    assignees: frozenset[str] = frozenset()
    approved: bool = False
    title_contains: str | None = None
    rule: Rule = Rule.ASSIGNEE
    sort: InsightsSort = InsightsSort.WAITING
    #: Monday 00:00 UTC. None means "four weeks back", which needs a clock.
    comparison_week: datetime | None = None
    #: Monday 00:00 UTC. Set means the list reads as that week's history.
    snapshot_week: datetime | None = None
    #: A window key or a custom `START..END`. None means all time.
    chart_range: str | None = None
    percentiles: tuple[int, ...] = DEFAULT_PERCENTILES
    #: How the chart draws its y-axis.
    chart_scale: ChartScale = ChartScale.ASINH

    def for_repo(self, repo: str) -> InsightsView:
        return replace(self, repo=repo)

    @property
    def range_is_all(self) -> bool:
        """All time: no range, which is what an unreadable one parses to."""
        return self.chart_range is None

    @property
    def range_is_custom(self) -> bool:
        """A dragged window, which no preset chip can say."""
        return (
            self.chart_range is not None
            and self.chart_range not in INSIGHTS_RANGE_WINDOWS
        )

    @property
    def every_state(self) -> bool:
        """Every state selected, which constrains nothing and reads as `all`."""
        return not self.states or self.states >= _ALL_STATES


# --- parsing ------------------------------------------------------------------


def _first(values: list[str]) -> str | None:
    for raw in values:
        if raw.strip():
            return raw.strip()
    return None


def _enum(raw: str | None, ctor: type, fallback):
    if raw is None:
        return fallback
    try:
        return ctor(raw)
    except ValueError:
        return fallback


def _enum_set(values: list[str], ctor: type) -> frozenset:
    """Every value the axis names that the enum can read; duplicates collapse."""
    out = set()
    for raw in values:
        try:
            out.add(ctor(raw.strip()))
        except ValueError:
            continue
    return frozenset(out)


def _parse_states(values: list[str]) -> frozenset[StateFilter]:
    """`all` names every state, and junk alone leaves the default standing."""
    written = [raw.strip() for raw in values if raw.strip()]
    if not written:
        return _DEFAULT_STATES
    if StateFilter.ALL in written:
        return _ALL_STATES
    return _enum_set(written, StateFilter) or _DEFAULT_STATES


def _parse_week(raw: str | None) -> datetime | None:
    """The Monday of the week a date names, or None when it names no date."""
    if raw is None:
        return None
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None
    return week_start(datetime(day.year, day.month, day.day, tzinfo=timezone.utc))


def _parse_range(raw: str | None) -> str | None:
    """A window key or a custom `START..END`; anything else means all time.

    Both ends are days, not weeks: the chart snaps the window it draws to whole
    weeks, so a drag can name any two days and still read back as it was drawn.
    """
    if raw is None or raw in INSIGHTS_RANGE_WINDOWS:
        return raw
    start, sep, end = raw.partition(RANGE_SEPARATOR)
    if not sep:
        return None
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        return None
    if first > last:
        return None
    return f"{first.isoformat()}{RANGE_SEPARATOR}{last.isoformat()}"


def _parse_percentiles(values: list[str]) -> tuple[int, ...]:
    """The chips the URL names, in the canonical order; defaults when none do."""
    wanted: set[int] = set()
    for raw in values:
        try:
            number = int(raw)
        except ValueError:
            continue
        if number in PERCENTILES:
            wanted.add(number)
    if not wanted:
        return DEFAULT_PERCENTILES
    return tuple(q for q in PERCENTILES if q in wanted)


def parse_insights_view(params) -> InsightsView:
    """Build an `InsightsView` from query parameters. Unknown values are ignored.

    `params` is anything with `getlist(name)` — a Starlette `QueryParams` or a
    plain mapping of name to list. The repository is carried as written; only the
    configuration can say whether it is one of mine, and this module has none.
    """
    get = params.getlist

    wanted_threshold = _first(get("waiting"))
    threshold = (
        INSIGHTS_WAITING_THRESHOLDS.get(wanted_threshold)
        if wanted_threshold is not None
        else None
    )

    repo = _first(get("repo"))
    title = _first(get("q"))

    return InsightsView(
        repo=repo.lower() if repo else None,
        states=_parse_states(get("state")),
        waiting_for=_enum_set(get("for"), Side),
        waiting_longer_than=threshold,
        author_access=_enum_set(get("author"), WriteFilter),
        # Logins, kept as written but matched without case, the way the
        # dashboard's repository axis carries a repository name.
        assignees=frozenset(a.strip().lower() for a in get("assignee") if a.strip()),
        approved=any(raw in ("1", "true", "yes") for raw in get("approved")),
        title_contains=title,
        rule=_enum(_first(get("rule")), Rule, Rule.ASSIGNEE),
        sort=_enum(_first(get("sort")), InsightsSort, InsightsSort.WAITING),
        comparison_week=_parse_week(_first(get("cmp"))),
        snapshot_week=_parse_week(_first(get("week"))),
        chart_range=_parse_range(_first(get("range"))),
        percentiles=_parse_percentiles(get("pct")),
        chart_scale=_enum(_first(get("scale")), ChartScale, ChartScale.ASINH),
    )


# --- the window a range names -------------------------------------------------


def _months_back(day: date, months: int) -> date:
    """The same day of the month, `months` earlier, held inside a real month."""
    total = day.year * 12 + day.month - 1 - months
    year, month = divmod(total, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def insights_range_window(
    view: InsightsView, last_week: date
) -> tuple[date, date] | None:
    """The first and last day the chart draws, or None for all time.

    `last_week` is the Monday of the newest week there is data for: a preset
    window is measured back from the data, not from the clock. One reading of
    the range axis, so the chips, the lines, the table and the list cannot
    disagree over what a window means.
    """
    wanted = view.chart_range
    if wanted is None:
        return None
    if view.range_is_custom:
        start, _, end = wanted.partition(RANGE_SEPARATOR)
        return date.fromisoformat(start), date.fromisoformat(end)
    if wanted == "ytd":
        return date(last_week.year, 1, 1), last_week
    if wanted.endswith("m") and wanted[:-1].isdigit():
        return _months_back(last_week, int(wanted[:-1])), last_week
    return None


# --- encoding -----------------------------------------------------------------


def _threshold_label(delta: timedelta) -> str | None:
    for label, threshold in INSIGHTS_WAITING_THRESHOLDS.items():
        if threshold == delta:
            return label
    return None


def _week_value(moment: datetime) -> str:
    return f"{moment.astimezone(timezone.utc):%Y-%m-%d}"


def insights_to_params(view: InsightsView) -> list[tuple[str, str]]:
    """The canonical parameter list for `view`, with every default omitted."""
    out: list[tuple[str, str]] = []
    if view.repo:
        out.append(("repo", view.repo))
    if view.states != _DEFAULT_STATES:
        if view.every_state:
            out.append(("state", StateFilter.ALL.value))
        else:
            out.extend(("state", s.value) for s in INSIGHTS_STATES if s in view.states)
    # Waiting for and Author hold two values each. Picking both still
    # excludes PRs with no waiting side or unknown write access, unlike an
    # absent axis, so both picks are written out rather than collapsed.
    out.extend(("for", s.value) for s in Side if s in view.waiting_for)
    if view.waiting_longer_than is not None:
        label = _threshold_label(view.waiting_longer_than)
        if label is not None:
            out.append(("waiting", label))
    out.extend(("author", w.value) for w in WriteFilter if w in view.author_access)
    out.extend(("assignee", login) for login in sorted(view.assignees))
    if view.approved:
        out.append(("approved", "1"))
    if view.title_contains:
        out.append(("q", view.title_contains))
    if view.rule is not Rule.ASSIGNEE:
        out.append(("rule", view.rule.value))
    if view.sort is not InsightsSort.WAITING:
        out.append(("sort", view.sort.value))
    if view.comparison_week is not None:
        out.append(("cmp", _week_value(view.comparison_week)))
    if view.snapshot_week is not None:
        out.append(("week", _week_value(view.snapshot_week)))
    if view.chart_range is not None:
        out.append(("range", view.chart_range))
    if tuple(view.percentiles) != DEFAULT_PERCENTILES:
        out.extend(("pct", str(q)) for q in view.percentiles)
    if view.chart_scale is not ChartScale.ASINH:
        out.append(("scale", view.chart_scale.value))
    return out


def insights_query(view: InsightsView) -> str:
    """The canonical query string for `view`; empty for the default view."""
    return urlencode(insights_to_params(view))


def insights_set_query(view: InsightsView, name: str, value: str | None) -> str:
    """Query string with one single-valued axis replaced, or cleared when None."""
    pairs = [pair for pair in insights_to_params(view) if pair[0] != name]
    if name == "repo":
        # A week is an instant in one repository's history and means nothing in
        # another's, so changing repository drops the baseline and the snapshot.
        pairs = [pair for pair in pairs if pair[0] not in _PER_REPO_PARAMS]
    if value is not None:
        pairs.append((name, value))
    return urlencode(pairs)


def insights_toggle_query(view: InsightsView, name: str, value: str) -> str:
    """Query string with one value on a multi-value axis flipped on or off.

    State's default is a selection rather than an absent axis, so a flip there
    adds to ready; flipping the last value off leaves the default.
    """
    match name:
        case "state":
            wanted = _enum_set([value], StateFilter) - {StateFilter.ALL}
            view = replace(view, states=(view.states ^ wanted) or _DEFAULT_STATES)
        case "for":
            view = replace(
                view, waiting_for=view.waiting_for ^ _enum_set([value], Side)
            )
        case "author":
            view = replace(
                view, author_access=view.author_access ^ _enum_set([value], WriteFilter)
            )
        case "assignee":
            login = value.strip().lower()
            if login:
                view = replace(view, assignees=view.assignees ^ frozenset({login}))
    return insights_query(view)


# --- the list header's shortcuts ----------------------------------------------

#: The counts the list header carries, each one a click that becomes a filter.
SHORTCUTS: tuple[str, ...] = ("ready", "reviewer", "approved", "drafts")


def insights_shortcut_query(view: InsightsView, shortcut: str) -> str:
    """The query string one of the header counts links to.

    Every other axis is kept, so a title search survives the click. A shortcut
    always leaves a snapshot: it is a filter on now, not on a past week. It
    replaces the axes it names rather than adding to them: a door, not a tick.
    """
    base = replace(
        view,
        states=_DEFAULT_STATES,
        waiting_for=frozenset(),
        approved=False,
        snapshot_week=None,
    )
    match shortcut:
        case "reviewer":
            base = replace(base, waiting_for=frozenset({Side.REVIEWER}))
        case "approved":
            base = replace(base, approved=True)
        case "drafts":
            base = replace(base, states=frozenset({StateFilter.DRAFT}))
    return insights_query(base)


def insights_shortcut_active(view: InsightsView, shortcut: str) -> bool:
    """Whether the view is standing on that shortcut, so its count reads current."""
    if view.snapshot_week is not None:
        return False
    match shortcut:
        case "ready":
            return (
                view.states == _DEFAULT_STATES
                and not view.waiting_for
                and not view.approved
            )
        case "reviewer":
            return (
                view.states == _DEFAULT_STATES
                and view.waiting_for == frozenset({Side.REVIEWER})
                and not view.approved
            )
        case "approved":
            return view.states == _DEFAULT_STATES and view.approved
        case "drafts":
            return view.states == frozenset({StateFilter.DRAFT})
    return False
