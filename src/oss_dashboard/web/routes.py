"""HTTP routes.

Pages are server-rendered. Actions are POSTs that return 204: the row the
action changed comes back over SSE, from the same partial the page used, so
nothing here has to reload.

Item ids carry `/` and `#`, so they travel in the form body or the query string
rather than in the path.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypeVar
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, QueryParams
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..bus import Message
from ..config import (
    DEFAULT_DASHBOARD_TIERS,
    DEFAULT_INSIGHTS_EXCLUDED_AUTHORS,
    DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR,
    DEFAULT_INSIGHTS_TIERS,
    DEFAULT_LOG_CLUSTER_WINDOW,
    DEFAULT_PRIORITY_SCHEME,
    Config,
    ConfigError,
    PriorityLevel,
    RepositoryConfig,
    Theme,
    WaitTier,
    is_colour,
)
from ..erase import erase_dashboard_data, erase_insights_data
from ..events import RepoKind, utcnow
from ..insights.derivation import DerivationKey, Derivations
from ..insights.engine import (
    PERCENTILES,
    PrTrace,
    PrWaiting,
    Side,
    SnapshotEntry,
    WeekSample,
    WeekThroughput,
    WindowWait,
    derive_traces,
    has_write,
    snapshot_of,
    waiting_now,
    weekly_samples,
    weekly_throughput,
)
from ..insights.history import wait_history
from ..insights.models import (
    FetchBound,
    PrSnapshot,
    PrState,
    RepoFetchState,
    TimelineEvent,
)
from ..insights.store import InsightsStore
from ..insights.transfer import TransferError, export_repo, import_repo
from ..lengths import parse_length
from ..logbook import build_feed
from ..routing import GitHubRef, RoutingError, RoutingErrorCode, TodoText, route
from ..runs import (
    RunKind,
    RunOutcome,
    RunRecord,
    RunReport,
    RunStart,
    SuppliesRunReport,
    begin_run,
    finish_run,
)
from ..service import TOPIC_REFRESH, TOPIC_STALE, Service
from ..snooze import (
    DEFAULT_WAKE_TIME,
    NamedDayPreset,
    OffsetPreset,
    OffsetUnit,
    SnoozePreset,
    Weekday,
    parse_time_of_day,
    resolve_explicit,
)
from ..storage import storage_report
from . import display
from .insights_urlstate import (
    RANGE_SEPARATOR,
    UNASSIGNED,
    InsightsSort,
    InsightsView,
    StateFilter,
    WriteFilter,
    insights_range_window,
    insights_set_query,
    parse_insights_view,
)
from .sse import events_endpoint
from .urlstate import View, parse_view

__all__ = ["build_routes"]

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

#: The event log can change between one page load and the next click of Back,
#: so a bfcache or history snapshot of the list is never safe to reuse.
NO_STORE_HEADERS = {"Cache-Control": "no-store"}

#: Entries per page of the Log feed. Older ones are one link away.
LOG_PAGE_SIZE = 50


# --- shared helpers -----------------------------------------------------------


def _service(request: Request) -> Service:
    return request.app.state.service


def _config(request: Request) -> Config:
    return request.app.state.service.config


def _templates(request: Request):
    return request.app.state.templates


def _derivations(request: Request) -> Derivations:
    return request.app.state.insights_derivations


def _theme_attr(config: Config) -> str | None:
    """`light` / `dark` for an explicit choice, nothing for follow-system."""
    try:
        theme = config.theme
    except ConfigError:
        theme = Theme.SYSTEM
    return None if theme is Theme.SYSTEM else theme.value


def _repositories(config: Config):
    try:
        return config.repositories
    except ConfigError:
        return ()


def _priorities(config: Config):
    """The configured levels, or the shipped ones when the file cannot be read.

    A page that cannot render its priority pills is no way to reach the settings
    screen that would fix the file.
    """
    try:
        return config.priority_scheme
    except ConfigError:
        return DEFAULT_PRIORITY_SCHEME


def _cluster_window(config: Config):
    try:
        return config.log_cluster_window
    except ConfigError:
        return DEFAULT_LOG_CLUSTER_WINDOW


def _rate_limit_floor(config: Config) -> int:
    try:
        return config.insights_rate_limit_floor
    except ConfigError:
        return DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR


def _excluded_authors(config: Config) -> tuple[str, ...]:
    try:
        return config.insights_excluded_authors
    except ConfigError:
        return DEFAULT_INSIGHTS_EXCLUDED_AUTHORS


def _item_id(request: Request, form: FormData | None = None) -> str:
    if form is not None and form.get("item_id"):
        return str(form["item_id"])
    return request.query_params.get("id", "")


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


#: What the add-repository picker starts on, and falls back to when the value
#: carried back is missing or is one of the derived kinds nobody may choose.
DEFAULT_ADD_KIND = RepoKind.EXCLUSIVE


def _add_kind(raw: str) -> RepoKind:
    try:
        kind = RepoKind(raw)
    except ValueError:
        return DEFAULT_ADD_KIND
    return kind if kind in (RepoKind.EXCLUSIVE, RepoKind.SHARED) else DEFAULT_ADD_KIND


# --- pages --------------------------------------------------------------------


def _list_context(request: Request, view: View) -> dict[str, object]:
    """Everything the list fragment renders from. Reads the log and nothing else."""
    service = _service(request)
    config = service.config
    now = service.now()
    projections = service.projections(now)
    matched = service.filter_items(projections, view.filters, now)
    ordered = service.sort_items(matched, view.sort, descending=view.descending)
    # What the Unread door would show: the same view with only that axis on,
    # so the count is honest about what the click selects.
    behind_door = (
        matched
        if view.filters.unread
        else service.filter_items(
            projections, replace(view.filters, unread=True), now
        )
    )
    return {
        "view": view,
        "groups": service.group_items(ordered, view.group),
        "unread_count": sum(1 for p in behind_door if p.unread),
        "now": now,
        "presets": service.snooze_presets,
        "priorities": _priorities(config),
        "wait_tiers": service.wait_tiers,
    }


def _view_context(request: Request, view: View) -> dict[str, object]:
    """Everything the filter bar and the list render from."""
    return {
        "repositories": _repositories(_config(request)),
        **_list_context(request, view),
    }


async def index(request: Request) -> Response:
    service = _service(request)
    config = service.config
    view = parse_view(request.query_params)

    return _templates(request).TemplateResponse(
        request,
        "index.html",
        {
            "nav": "dashboard",
            "theme_attr": _theme_attr(config),
            "refresh_available": request.app.state.refresh_fn is not None,
            "add_error": request.query_params.get("add_error"),
            "add_note": request.query_params.get("add_note"),
            "add_text": request.query_params.get("add_text", ""),
            **_view_context(request, view),
        },
        headers=NO_STORE_HEADERS,
    )


async def dash_view(request: Request) -> Response:
    """The whole view: the filter bar and the list, both read off this URL.

    What the page re-reads when a filter changes, so a complex selection lands
    in one move and no control is left standing on the URL the page was loaded
    with.
    """
    return _templates(request).TemplateResponse(
        request,
        "partials/dash_view.html",
        _view_context(request, parse_view(request.query_params)),
        headers=NO_STORE_HEADERS,
    )


async def list_fragment(request: Request) -> Response:
    """The list on its own, for the page to swap in when the stream reopens.

    An `EventSource` that reconnects has no way to replay what it missed while
    it was down, so the page re-reads the same fragment it was rendered with.
    """
    return _templates(request).TemplateResponse(
        request,
        "partials/list.html",
        _list_context(request, parse_view(request.query_params)),
        headers=NO_STORE_HEADERS,
    )


def _settings_context(
    request: Request, params: Mapping[str, str] | None = None
) -> dict[str, object]:
    """Everything the settings page and every one of its sections reads.

    One builder for both, so a section redrawn on its own says exactly what a
    fresh page load would say. `params` carries the messages a redirect would
    have put in the URL.
    """
    if params is None:
        params = request.query_params
    service = _service(request)
    config = service.config
    try:
        theme = config.theme
    except ConfigError:
        theme = Theme.SYSTEM
    try:
        wake_time = config.default_wake_time
    except ConfigError:
        wake_time = DEFAULT_WAKE_TIME
    store = service.store
    return {
            "nav": "settings",
            "dashboard_tiers": service.wait_tiers,
            "insights_tiers": service.insights_wait_tiers,
            # What each erasure would take, counted rather than guessed, so the
            # section says what it costs and reads as zero once it has run.
            "event_count": store.event_count(),
            "item_count": store.item_count(),
            "run_count": store.run_count(),
            "insights_totals": InsightsStore(store).stored_totals(),
            # Measured from the stored rows as the page loads: local SELECTs
            # over the file this tool already has open.
            "storage": storage_report(store),
            "erase_phrases": ERASE_PHRASES,
            "refresh_available": request.app.state.refresh_fn is not None,
            "theme": theme,
            "cluster_window_minutes": int(
                _cluster_window(config).total_seconds() // 60
            ),
            "rate_limit_floor": _rate_limit_floor(config),
            # Local counts over the stored rows, so a mistyped login reads 0.
            "excluded_authors": InsightsStore(store).author_counts(
                _excluded_authors(config)
            ),
            "theme_attr": _theme_attr(config),
            "repositories": _repositories(config),
            "presets": service.snooze_presets,
            "priorities": _priorities(config),
            "bot_logins_text": ", ".join(_priorities(config).bot_logins),
            "default_wake_time": wake_time,
            "weekdays": list(Weekday),
            "config_path": config.path or "(unsaved)",
            "problems": config.validate(),
            "error": params.get("error"),
            "notice": params.get("notice"),
            "repo_error": params.get("repo_error"),
            "repo_warning": params.get("repo_warning"),
            "add_name": params.get("add_name", ""),
            "add_kind": _add_kind(params.get("add_kind", "")),
            "add_default": params.get("add_default") == "1",
    }


async def settings_page(request: Request) -> Response:
    return _templates(request).TemplateResponse(
        request,
        "settings.html",
        _settings_context(request),
        headers=NO_STORE_HEADERS,
    )


# --- the log ------------------------------------------------------------------


def _log_offset(request: Request) -> int:
    try:
        return max(0, int(request.query_params.get("offset", "0")))
    except ValueError:
        return 0


def _log_feed(service: Service, offset: int, projections):
    """Build one page of the feed. Reads the log and nothing else.

    Nothing on this page contacts GitHub: every run is already recorded, and
    every cluster is derived from events that are already written.
    """
    return build_feed(
        service.store,
        service.config,
        window=_cluster_window(service.config),
        projections=projections,
        offset=offset,
        limit=LOG_PAGE_SIZE,
    )


def _log_context(request: Request) -> dict[str, object]:
    service = _service(request)
    offset = _log_offset(request)
    now = service.now()
    # Every item as it stands now. A run entry describes an item as that run
    # left it, so its links need this to point at where the item is today.
    projections = {
        projection.item_id: projection for projection in service.projections(now)
    }
    return {
        "page": _log_feed(service, offset, projections),
        "current": projections,
        "offset": offset,
        "priorities": _priorities(service.config),
    }


async def log_page(request: Request) -> Response:
    service = _service(request)
    return _templates(request).TemplateResponse(
        request,
        "log.html",
        {
            "nav": "log",
            "theme_attr": _theme_attr(service.config),
            "refresh_available": request.app.state.refresh_fn is not None,
            **_log_context(request),
        },
        headers=NO_STORE_HEADERS,
    )


async def log_feed(request: Request) -> Response:
    """The feed on its own, for the page to swap in when a run finishes.

    The same fragment the page rendered, so a run that has just landed reads
    exactly as it will after a reload.
    """
    return _templates(request).TemplateResponse(
        request,
        "partials/log_feed.html",
        _log_context(request),
        headers=NO_STORE_HEADERS,
    )


# --- insights -----------------------------------------------------------------
# A separate subsystem sharing the chrome and the SQLite file. Nothing here
# reads or writes the event log, or contacts GitHub except `POST
# /insights/refresh`.


@dataclass(frozen=True, slots=True)
class InsightsRow:
    """One pull request as the list draws it."""

    pr: PrSnapshot
    waiting: PrWaiting
    author_write: bool | None
    #: Each assignee with its write access. Empty means unassigned.
    assignees: tuple[tuple[str, bool | None], ...]

    @property
    def side(self) -> Side | None:
        return self.waiting.waiting_for

    @property
    def waited(self) -> timedelta | None:
        return self.waiting.waited

    @property
    def clock(self) -> timedelta | None:
        """The wait the row shows, which is the wait it sorts by.

        A closed or merged PR runs no clock, so it shows the whole time it spent
        waiting for a reviewer over its life.
        """
        if self.pr.state in (PrState.CLOSED, PrState.MERGED):
            return self.waiting.total_waited
        return self.waiting.waited

    @property
    def approved(self) -> bool:
        return self.waiting.approved

    def in_states(self, states: frozenset[StateFilter]) -> bool:
        return not states or any(_state_matches(self.pr, s) for s in states)


@dataclass(frozen=True, slots=True)
class SnapshotRow:
    """One pull request that was open at some point inside a week.

    `shown` is the wait the row draws: the longest it reached that week, or the
    longest on the side the waiting-for filter asks for. None means it ran no
    wait the filter would show, so the filter drops the row.
    """

    pr: PrSnapshot
    entry: SnapshotEntry
    shown: WindowWait | None
    author_write: bool | None
    assignees: tuple[tuple[str, bool | None], ...]

    @property
    def side(self) -> Side | None:
        """The side the shown wait ran on, which is what the pill names."""
        return None if self.shown is None else self.shown.side

    @property
    def waited(self) -> timedelta | None:
        return None if self.shown is None else self.shown.waited

    @property
    def clock(self) -> timedelta | None:
        """The wait the row shows, which is the wait it sorts by."""
        return self.waited

    @property
    def approved(self) -> bool:
        return self.entry.approved

    def in_states(self, states: frozenset[StateFilter]) -> bool:
        return not states or any(_snapshot_state_matches(self, s) for s in states)


#: The list has two shapes — now, and one past week — and the filter bar and the
#: sort read both the same way.
Row = InsightsRow | SnapshotRow
RowT = TypeVar("RowT", InsightsRow, SnapshotRow)


@dataclass(frozen=True, slots=True)
class InsightsCounts:
    """The list header's four counts, over the whole repository."""

    open: int = 0
    reviewer: int = 0
    approved: int = 0
    drafts: int = 0
    oldest_approved: timedelta | None = None

    @property
    def reviewer_share(self) -> int:
        return 0 if not self.open else round(self.reviewer * 100 / self.open)


def _configured_repository(config: Config, raw: str) -> RepositoryConfig | None:
    """The configured repository a name spells, exclusive and shared alike."""
    wanted = raw.strip().lower()
    if not wanted:
        return None
    for repo in _repositories(config):
        if repo.full_name.lower() == wanted:
            return repo
    return None


@dataclass(frozen=True, slots=True)
class NamedRepository:
    """A repository reached by plain `owner/name`, configured nowhere.

    Insights measures whatever the store holds for it; the kind axis and the
    dashboard's configuration have no say here.
    """

    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


_REPO_NAME = re.compile(r"^([^/\s]+)/([^/\s]+)$")


def _named_repository(raw: str) -> NamedRepository | None:
    match = _REPO_NAME.match(raw.strip())
    return NamedRepository(*match.groups()) if match else None


def _repo_suggestions(config: Config, insights: InsightsStore) -> tuple[str, ...]:
    """One flat list: the configured repositories, then whatever else the
    insights store already holds — from a refresh of an unconfigured repo or
    from an import."""
    configured = [repo.full_name for repo in _repositories(config)]
    seen = {name.lower() for name in configured}
    return tuple(configured) + tuple(
        name for name in insights.known_repos() if name not in seen
    )


def _insights_repository(
    config: Config, view: InsightsView
) -> RepositoryConfig | NamedRepository | None:
    """Which repository the page shows: the one asked for, else the default.

    Any `owner/name` stands as itself, configured or not — an unconfigured one
    shows whatever the store holds, which may be nothing until a refresh or an
    import. A name that is not one at all reads as no name, so a stale bookmark
    lands on the default rather than an error page.
    """
    if view.repo:
        found = _configured_repository(config, view.repo) or _named_repository(
            view.repo
        )
        if found is not None:
            return found
    repositories = _repositories(config)
    if not repositories:
        return None
    try:
        default = config.default_repository
    except ConfigError:
        default = None
    return default or repositories[0]


def _people(
    pr: PrSnapshot, permissions: Mapping[str, str]
) -> tuple[bool | None, tuple[tuple[str, bool | None], ...]]:
    """The author's write access and each assignee's.

    An assignee's association is not carried on the snapshot, so the permission
    cache is the only exact answer and the rest is unknown.
    """
    return (
        has_write(pr.author, pr.author_association, permissions),
        _assignees(pr.assignees, permissions),
    )


def _assignees(
    logins: Sequence[str], permissions: Mapping[str, str]
) -> tuple[tuple[str, bool | None], ...]:
    return tuple((login, has_write(login, None, permissions)) for login in logins)


def _snapshot_people(
    entry: SnapshotEntry, pr: PrSnapshot, permissions: Mapping[str, str]
) -> tuple[bool | None, tuple[tuple[str, bool | None], ...]]:
    """Who held the PR that week, and what access they have now.

    The assignees are the entry's own: who was assigned at that moment, not who
    is assigned today, so the axis and the row both read the week they claim to.
    Write access is not read as of then and cannot be: the permission cache is a
    cache of now by design, and the page already says those colours are
    approximate.
    """
    logins = entry.assignees
    return (
        has_write(pr.author, pr.author_association, permissions),
        _assignees(logins, permissions),
    )


def _insights_row(
    pr: PrSnapshot, waiting: PrWaiting, permissions: Mapping[str, str]
) -> InsightsRow:
    author_write, assignees = _people(pr, permissions)
    return InsightsRow(
        pr=pr, waiting=waiting, author_write=author_write, assignees=assignees
    )


def _state_matches(pr: PrSnapshot, state: StateFilter) -> bool:
    match state:
        case StateFilter.READY:
            return pr.state is PrState.OPEN and not pr.is_draft
        case StateFilter.DRAFT:
            return pr.state is PrState.OPEN and pr.is_draft
        case StateFilter.CLOSED:
            return pr.state is PrState.CLOSED
        case StateFilter.MERGED:
            return pr.state is PrState.MERGED
    return True


def _snapshot_state_matches(row: SnapshotRow, state: StateFilter) -> bool:
    """The four states as the week's end left the PR, not as now finds it.

    The same reading as the live list makes, against the entry instead of the
    pull request: the list is what left the week.
    """
    match state:
        case StateFilter.READY:
            return row.entry.state is PrState.OPEN and not row.entry.draft
        case StateFilter.DRAFT:
            return row.entry.state is PrState.OPEN and row.entry.draft
        case StateFilter.CLOSED:
            return row.entry.state is PrState.CLOSED
        case StateFilter.MERGED:
            return row.entry.state is PrState.MERGED
    return True


def _write_matches(access: bool | None, wanted: frozenset[WriteFilter]) -> bool:
    """Write access that is unknown is neither of the two, so it matches neither."""
    if not wanted:
        return True
    if access is None:
        return False
    return (WriteFilter.WRITE if access else WriteFilter.NO_WRITE) in wanted


def _assignee_matches(row: Row, wanted: frozenset[str]) -> bool:
    """A named user, the unassigned sentinel, or both together: they OR."""
    if not wanted:
        return True
    if UNASSIGNED in wanted and not row.assignees:
        return True
    return any(login.lower() in wanted for login, _ in row.assignees)


def _search_haystack(row: Row) -> str:
    """What the search reads on one row: title, author, assignees, number.

    The number appears bare and with a hash, so a typed "#73" matches. The
    fields join on a newline, which nothing typed into the box can cross, so no
    match can straddle two of them. The repository is not here: the page is one
    repository.
    """
    parts = (
        row.pr.title,
        row.pr.author,
        *(login for login, _ in row.assignees),
        str(row.pr.number),
        f"#{row.pr.number}",
    )
    return "\n".join(part for part in parts if part).lower()


def _filtered(rows: Sequence[RowT], view: InsightsView) -> list[RowT]:
    """Values within an axis OR, axes AND. One bar, both list shapes."""
    out: list[RowT] = []
    needle = (view.title_contains or "").lower()
    for row in rows:
        if not row.in_states(view.states):
            continue
        if view.waiting_for and row.side not in view.waiting_for:
            continue
        threshold = view.waiting_longer_than
        if threshold is not None and (row.waited is None or row.waited <= threshold):
            continue
        if not _write_matches(row.author_write, view.author_access):
            continue
        if view.approved and not row.approved:
            continue
        if not _assignee_matches(row, view.assignees):
            continue
        if needle and needle not in _search_haystack(row):
            continue
        out.append(row)
    return out


_NO_WAIT = timedelta(0)


def _opened(row: Row) -> tuple[datetime, int]:
    return (row.pr.created_at, row.pr.number)


def _ordered(rows: Sequence[RowT], view: InsightsView) -> list[RowT]:
    """Longest wait first by default, else by the date it was opened.

    The wait sorted on is the wait shown, so a closed row sorts by the total it
    displays rather than dropping to the bottom with no clock running.
    """
    if view.sort is InsightsSort.NEWEST:
        return sorted(rows, key=_opened, reverse=True)
    if view.sort is InsightsSort.OLDEST:
        return sorted(rows, key=_opened)
    return sorted(rows, key=lambda row: (-(row.clock or _NO_WAIT), row.pr.number))


def _insights_counts(rows: Sequence[InsightsRow]) -> InsightsCounts:
    live = [row for row in rows if _state_matches(row.pr, StateFilter.READY)]
    approved = [row for row in live if row.waiting.approved]
    waits = [row.waiting.waited for row in approved if row.waiting.waited is not None]
    return InsightsCounts(
        open=len(live),
        reviewer=sum(1 for row in live if row.waiting.waiting_for is Side.REVIEWER),
        approved=len(approved),
        drafts=sum(1 for row in rows if _state_matches(row.pr, StateFilter.DRAFT)),
        oldest_approved=max(waits, default=None),
    )


def _assignee_logins(prs: Sequence[PrSnapshot]) -> tuple[str, ...]:
    """Every login the repository's data names as an assignee, once each."""
    seen: dict[str, str] = {}
    for pr in prs:
        for login in pr.assignees:
            seen.setdefault(login.lower(), login)
    return tuple(seen[key] for key in sorted(seen))


_COMPARISON_WEEKS_BACK = 4


def _comparison_week(
    view: InsightsView, samples: Sequence[WeekSample]
) -> datetime | None:
    """The baseline the deltas compare against: four weeks back by default.

    A week outside the repository's history is clamped into it rather than
    dropped, so a bookmark from before a backfill still names a real week.
    """
    if not samples:
        return None
    first, last = samples[0].week_start, samples[-1].week_start
    wanted = view.comparison_week
    if wanted is None:
        wanted = last - timedelta(weeks=_COMPARISON_WEEKS_BACK)
    return min(max(wanted, first), last)


def _pct_days(sample: WeekSample, q: int) -> float | None:
    """One percentile of one week, in the fractional days the chart reads.

    Rounded here and nowhere else, so the row the server renders and the row the
    chart's script redraws on a hover stand on the same double.
    """
    delta = sample.percentiles.get(q)
    return None if delta is None else round(delta.total_seconds() / 86400, 3)


#: What each chart is, in words. The drawn window is named after it, on the
#: chart's own label and on the caption of the table that carries the same data.
_CHART_LABEL = "Weekly percentiles of reviewer wait"
_THROUGHPUT_LABEL = "Weekly PR throughput"


@dataclass(frozen=True, slots=True)
class ChartWindow:
    """The stretch of weeks the chart draws.

    `drawn` says of each sample whether the window holds it, `rows` is the same
    weeks as the accessible table reads them, and `label` names the window. One
    reading of the range axis serves all three, so the chart, the table and the
    chips cannot disagree over a reversed, compact or ill-spelled window.
    """

    drawn: tuple[bool, ...]
    rows: tuple[dict[str, object], ...]
    label: str


def _window_label(starts: Sequence[datetime], what: str = _CHART_LABEL) -> str:
    if not starts:
        return f"{what}, no weeks to draw"
    first = display.week_label(starts[0])
    if len(starts) == 1:
        return f"{what}, the week of {first}"
    last = display.week_label(starts[-1])
    return f"{what}, {len(starts)} weeks from {first} to {last}"


def _chart_window(samples: Sequence[WeekSample], view: InsightsView) -> ChartWindow:
    """Which weeks the range leaves on screen, and the table of those weeks."""
    newest = samples[-1].week_start.date() if samples else None
    window = None if newest is None else insights_range_window(view, newest)
    if window is None:
        drawn = tuple(True for _ in samples)
    else:
        first, last = window
        drawn = tuple(first <= s.week_start.date() <= last for s in samples)
    weeks = [s for s, shown in zip(samples, drawn, strict=True) if shown]
    rows = tuple(
        {
            "label": display.week_label(sample.week_start),
            "cells": tuple(_pct_text(sample, q) for q in PERCENTILES),
            "count": sample.count,
        }
        for sample in weeks
    )
    return ChartWindow(
        drawn, rows, _window_label([sample.week_start for sample in weeks])
    )


def _pct_text(sample: WeekSample, q: int) -> str:
    days = _pct_days(sample, q)
    return "—" if days is None else display.days_text(days)


def _throughput_window(
    throughput: Sequence[WeekThroughput], drawn: Sequence[bool]
) -> ChartWindow:
    """The throughput chart's own table and label, on the shared drawn window.

    The two charts read the same weeks from the same derivation, so the mask the
    wait chart's range produced is the mask this one draws under: one range
    axis, one window, two readings of the weeks inside it.
    """
    weeks = [week for week, shown in zip(throughput, drawn, strict=True) if shown]
    rows = tuple(
        {
            "label": display.week_label(week.week_start),
            "cells": (str(week.opened), str(week.closed), str(week.max_open)),
        }
        for week in weeks
    )
    return ChartWindow(
        tuple(drawn),
        rows,
        _window_label([week.week_start for week in weeks], _THROUGHPUT_LABEL),
    )


def _weeks_payload(
    samples: Sequence[WeekSample],
    view: InsightsView,
    comparison: datetime | None,
    drawn: tuple[bool, ...] = (),
    throughput: Sequence[WeekThroughput] = (),
) -> dict[str, object]:
    """What both charts draw from. Percentiles are fractional days.

    A week nothing was waiting in carries no percentiles, so the chart can draw
    the gap as a gap rather than as a fall to zero. Every week travels, each one
    saying whether the drawn window holds it: the whole history is what the
    baseline is found in, and the window is the server's reading, not a second
    one the script makes of the query.

    Throughput counts ride on the same weeks, because both charts read one
    derivation over one set of weeks and share the window and the comparison
    week drawn on them.
    """
    return {
        "weeks": [
            {
                "start": f"{sample.week_start:%Y-%m-%d}",
                "label": display.week_label(sample.week_start),
                "count": sample.count,
                "win": bool(shown),
                "p": {str(q): _pct_days(sample, q) for q in sample.percentiles},
                "opened": through.opened,
                "closed": through.closed,
                "maxopen": through.max_open,
            }
            for sample, shown, through in zip(
                samples, drawn, throughput, strict=True
            )
        ],
        "percentiles": list(PERCENTILES),
        "visible": list(view.percentiles),
        "scale": view.chart_scale.value,
        "cmp": None if comparison is None else f"{comparison:%Y-%m-%d}",
    }


def _pct_stats(
    samples: Sequence[WeekSample], comparison: datetime | None, view: InsightsView
) -> dict[str, object] | None:
    """The percentile row: the baseline, then every percentile with its delta.

    Server-rendered so the row and its baseline link exist without a script; the
    chart's script rewrites the same slots while a hover previews another week.
    """
    if not samples or comparison is None:
        return None
    latest = samples[-1]
    base = next((s for s in samples if s.week_start == comparison), None)
    if base is None:
        return None
    back = round((latest.week_start - comparison).total_seconds() / 604800)
    entries = []
    for q in PERCENTILES:
        current = _pct_days(latest, q)
        text, colour = display.delta_days(current, _pct_days(base, q))
        entries.append(
            {
                "key": f"p{q}",
                "now": "—" if current is None else display.days_text(current),
                "delta": text,
                "delta_class": colour,
            }
        )
    return {
        "label": display.week_label(comparison),
        "ago": "this week" if back == 0 else f"{back}w ago",
        "href": insights_set_query(view, "week", f"{comparison:%Y-%m-%d}"),
        "entries": entries,
    }


def _chart_range_state(view: InsightsView) -> dict[str, object]:
    """Which chip reads pressed: a preset, the custom one, or All.

    A range the URL cannot read is dropped in parsing, so All says what is
    drawn. Nothing else decides it: the chips are rendered on every answer. A
    custom window also hands the date inputs its two ends, so the form opens
    on the window it would rewrite.
    """
    start, _, end = (view.chart_range or "").partition(RANGE_SEPARATOR)
    custom = view.range_is_custom
    return {
        "chart_range_all": view.range_is_all,
        "chart_range_custom": custom,
        "custom_range_start": start if custom else "",
        "custom_range_end": end if custom else "",
    }


def _snapshot(
    week: datetime,
    prs: Sequence[PrSnapshot],
    traces: Sequence[PrTrace],
    permissions: Mapping[str, str],
    view: InsightsView,
    now: datetime,
) -> dict[str, object]:
    """The list as one past week left it, filtered the way now is filtered.

    A week past the clock is read at now: the window's end is measured from the
    earlier of the two, because adding to `datetime.max` raises and a
    hand-edited URL must be clamped rather than allowed to.

    A waiting-for filter picks which wait the row draws — that side's longest
    that week — so the clock, the pill and the axis all name one side.
    """
    by_number = {pr.number: pr for pr in prs}
    rows: list[SnapshotRow] = []
    for entry in snapshot_of(traces, week, min(week, now) + timedelta(weeks=1), now):
        pr = by_number.get(entry.number)
        if pr is None:
            continue
        author_write, assignees = _snapshot_people(entry, pr, permissions)
        rows.append(
            SnapshotRow(
                pr=pr,
                entry=entry,
                shown=entry.shown(view.waiting_for),
                author_write=author_write,
                assignees=assignees,
            )
        )
    return {
        "week": week,
        "label": display.week_label(week),
        "rows": _ordered(_filtered(rows, view), view),
    }


@dataclass(frozen=True, slots=True)
class _InsightsRead:
    """One repository's rows, read in one go before any compute.

    `traces` is reused from an earlier render over these same rows, so the
    timeline is not read again: it is the whole cost of a render, and nothing
    in a trace turns with the clock.
    """

    prs: Sequence[PrSnapshot]
    permissions: Mapping[str, str]
    state: RepoFetchState | None
    key: DerivationKey
    traces: tuple[PrTrace, ...] | None
    events: Sequence[TimelineEvent]
    #: Pull requests left out of `prs` and `events` for want of a whole timeline.
    unreadable: int


def _read_insights(
    store: InsightsStore,
    derivations: Derivations,
    name: str,
    view: InsightsView,
    excluded: Iterable[str],
) -> _InsightsRead:
    """Every query one render makes, on the thread that owns the connection.

    The version is read with the rows and nothing awaits between them, so it
    names the rows read. A write landing while the render computes moves the
    version on; the entry this render stores under the old version is never
    read again. A pull request by an `excluded` author is not read at all.
    """
    logins = tuple(sorted({login.lower() for login in excluded}))
    key = DerivationKey(name, view.rule, store.data_version(name), logins)
    traces = derivations.get(key)
    return _InsightsRead(
        prs=store.prs(name, logins),
        permissions=store.permissions(name),
        state=store.repo_state(name),
        key=key,
        traces=traces,
        events=() if traces is not None else store.events(name),
        unreadable=store.skipped_count(name, logins),
    )


def _derive_insights(
    read: _InsightsRead, view: InsightsView, now: datetime
) -> tuple[dict[str, object], tuple[PrTrace, ...]]:
    """The whole derivation, off the loop: pure, and no store in reach."""
    traces = read.traces
    if traces is None:
        traces = derive_traces(read.prs, read.events, view.rule, read.permissions)
    waiting = waiting_now(traces, now)
    rows = [
        _insights_row(pr, derived, read.permissions)
        for pr, derived in zip(read.prs, waiting, strict=True)
    ]
    samples = weekly_samples(read.prs, waiting, now)
    throughput = weekly_throughput(read.prs, traces, now)
    comparison = _comparison_week(view, samples)
    window = _chart_window(samples, view)
    flow = _throughput_window(throughput, window.drawn)
    state = read.state
    derived = {
        "pr_count": len(read.prs),
        "insights_unreadable": read.unreadable,
        "last_refreshed": None if state is None else state.last_refreshed_at,
        "no_push_access": state is not None and state.has_push_access is False,
        # The colours rest on the cache this render read, so the warning asks
        # that dict and not the store a second time.
        "no_permissions": (
            state is not None
            and state.has_push_access is True
            and not read.permissions
        ),
        "fetch_bound": None if state is None else state.bound,
        # The quiet line under the chart: where stored history begins when a
        # bound cut it short. An exhausted walk records no depth and says nothing.
        "bound_note": (
            None
            if state is None or state.backfill_cutoff is None
            else "stored history begins "
            f"{display.week_label(state.backfill_cutoff)} — the bound cut it short"
        ),
        "counts": _insights_counts(rows),
        "assignee_logins": _assignee_logins(read.prs),
        "rows": _ordered(_filtered(rows, view), view),
        "pct_stats": _pct_stats(samples, comparison, view),
        "chart_table": window.rows,
        "chart_label": window.label,
        "throughput_table": flow.rows,
        "throughput_label": flow.label,
        "weeks_json": display.embed_json(
            _weeks_payload(samples, view, comparison, window.drawn, throughput)
        ),
        **_chart_range_state(view),
        "snapshot": None
        if view.snapshot_week is None
        else _snapshot(
            view.snapshot_week, read.prs, traces, read.permissions, view, now
        ),
    }
    return derived, traces


async def _insights_context(request: Request) -> dict[str, object]:
    """Everything the list, the counts and the stats render from.

    Contacts nothing: selecting a repository and switching the response rule
    are both pure reads.

    Runs off the loop: the derivation costs hundreds of milliseconds over a
    large repository, and must not stall the press it is watching or the
    clients watching with it.
    """
    service = _service(request)
    config = service.config
    view = parse_insights_view(request.query_params)
    repo = _insights_repository(config, view)
    now = service.now()
    insights_store = InsightsStore(service.store)
    empty = _chart_window((), view)
    context: dict[str, object] = {
        "view": view,
        "wait_tiers": service.insights_wait_tiers,
        "repositories": _repositories(config),
        "repo_suggestions": _repo_suggestions(config, insights_store),
        "repo": repo,
        "now": now,
        "rows": [],
        "counts": InsightsCounts(),
        "assignee_logins": (),
        "pr_count": 0,
        "insights_unreadable": 0,
        "last_refreshed": None,
        "fetch_bound": None,
        "bound_note": None,
        "no_push_access": False,
        "no_permissions": False,
        "pct_stats": None,
        "snapshot": None,
        "chart_table": empty.rows,
        "chart_label": empty.label,
        "throughput_table": (),
        "throughput_label": _window_label((), _THROUGHPUT_LABEL),
        "weeks_json": display.embed_json(_weeks_payload((), view, None)),
        # The button belongs to the fragment, so both routes have to say whether
        # a fetch is wired up.
        "insights_refresh_available": (
            request.app.state.insights_refresh_fn is not None
        ),
        # Transient, the way Settings does it: carried once by the redirect
        # that lands here, dropped by every link the page builds.
        "notice": request.query_params.get("notice"),
        **_chart_range_state(view),
    }
    if repo is None:
        return context

    derivations = _derivations(request)
    read = _read_insights(
        insights_store,
        derivations,
        repo.full_name,
        view,
        _excluded_authors(service.config),
    )
    derived, traces = await run_in_threadpool(_derive_insights, read, view, now)
    if read.traces is None:
        derivations.put(read.key, traces)
    context.update(derived)
    return context


async def insights_page(request: Request) -> Response:
    service = _service(request)
    return _templates(request).TemplateResponse(
        request,
        "insights.html",
        {
            "nav": "insights",
            "theme_attr": _theme_attr(service.config),
            "refresh_available": request.app.state.refresh_fn is not None,
            **await _insights_context(request),
        },
        headers=NO_STORE_HEADERS,
    )


async def insights_view(request: Request) -> Response:
    """The whole view: the repository controls, the filters, the list, the stat
    block and the chart card, every one of them read off this URL.

    What the page re-reads when a press lands rows and when a click moves the
    window, so a running refresh fills the list without a reload and an in-place
    move leaves no control standing on the URL the page was loaded with.
    """
    return _templates(request).TemplateResponse(
        request,
        "partials/insights_view.html",
        await _insights_context(request),
        headers=NO_STORE_HEADERS,
    )


async def start_insights_refresh(request: Request) -> Response:
    """Kick one repository's press and return at once.

    The only thing on the Insights page that contacts GitHub. No run record: a
    press is not on the Log, which stays the dashboard's durable record.
    """
    insights_refresh_fn = request.app.state.insights_refresh_fn
    if insights_refresh_fn is None:
        return JSONResponse(
            {"status": "unavailable", "detail": "the insights refresh is not wired up"},
            status_code=503,
        )
    form = await request.form()
    named = str(form.get("repo") or request.query_params.get("repo", ""))
    # Any owner/name presses: an unconfigured repository is how insights are
    # gathered on repos the dashboard does not follow. The fetch reports a
    # repository GitHub does not know the way it reports any other failure.
    repo = _configured_repository(_config(request), named) or _named_repository(named)
    if repo is None:
        return JSONResponse(
            {
                "status": "unknown_repository",
                "detail": f"{named or 'nothing'} is not an owner/name repository",
            },
            status_code=400,
        )
    running = request.app.state.insights_task
    if running is not None and not running.done():
        return JSONResponse(
            {
                "status": "already_running",
                "detail": "an insights refresh is already running",
            },
            status_code=409,
        )
    request.app.state.insights_task = asyncio.create_task(
        _run_insights_refresh(insights_refresh_fn, repo.owner, repo.name),
        name="insights-refresh",
    )
    return JSONResponse({"status": "started", "repo": repo.full_name})


def _read_history(
    read: _InsightsRead,
    number: int,
    view: InsightsView,
    now: datetime,
    tiers: Sequence[WaitTier] = (),
) -> tuple[dict[str, object] | None, tuple[PrTrace, ...]]:
    """One pull request's wait history, off the loop: pure, no store in reach.

    The traces are the whole cost of a render and nothing in one turns with the
    clock, so this reuses the list's and leaves its own behind for the list.
    """
    traces = read.traces
    if traces is None:
        traces = derive_traces(read.prs, read.events, view.rule, read.permissions)
    found = next(
        (
            (pr, trace)
            for pr, trace in zip(read.prs, traces, strict=True)
            if pr.number == number
        ),
        None,
    )
    if found is None:
        return None, traces
    pr, trace = found
    history = wait_history(pr, trace, read.permissions, now)
    author_write, assignees = _people(pr, read.permissions)
    return {
        "pr": pr,
        "wait_tiers": tiers,
        "waiting": waiting_now((trace,), now)[0],
        "history": history,
        "panel": display.history_panel(history, now, tiers),
        "author_write": author_write,
        "assignees": assignees,
        "week": None
        if view.snapshot_week is None
        else display.week_label(view.snapshot_week),
    }, traces


async def insights_history(request: Request) -> Response:
    """Where one pull request's waiting time went. Contacts nothing.

    Everything here is derived from the stored timeline: the states, their
    lengths, and who moved inside each.
    """
    service = _service(request)
    view = parse_insights_view(request.query_params)
    repo = _insights_repository(service.config, view)
    raw = request.query_params.get("number", "")
    if repo is None or not raw.strip().isdigit():
        return Response(status_code=404)
    derivations = _derivations(request)
    read = _read_insights(
        InsightsStore(service.store),
        derivations,
        repo.full_name,
        view,
        _excluded_authors(service.config),
    )
    context, traces = await run_in_threadpool(
        _read_history,
        read,
        int(raw),
        view,
        service.now(),
        service.insights_wait_tiers,
    )
    if read.traces is None:
        derivations.put(read.key, traces)
    if context is None:
        return Response(status_code=404)
    return _templates(request).TemplateResponse(
        request,
        "partials/insights_history_modal.html",
        context,
        headers=NO_STORE_HEADERS,
    )


async def insights_export(request: Request) -> Response:
    """One repository's insights slice as a file. Contacts nothing."""
    repo = _named_repository(request.query_params.get("repo", ""))
    if repo is None:
        return JSONResponse(
            {"status": "unknown_repository", "detail": "no owner/name to export"},
            status_code=400,
        )
    blob = export_repo(_service(request).store, repo.full_name)
    filename = f"{repo.owner}-{repo.name}.insights"
    return Response(
        blob,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _insights_notice(repo: str | None, notice: str) -> RedirectResponse:
    pairs = ([] if not repo else [("repo", repo)]) + [("notice", notice)]
    return RedirectResponse(f"/insights?{urlencode(pairs)}", status_code=303)


async def insights_import(request: Request) -> Response:
    """Replace one repository's slice with an uploaded file's. Contacts nothing.

    The file names the repository, so the page lands on what it filled; a file
    this build must not read bounces back to the repository it was pressed on.
    """
    form = await request.form()
    pressed_on = str(form.get("repo") or "") or None
    upload = form.get("file")
    if upload is None or isinstance(upload, str):
        return _insights_notice(pressed_on, "nothing imported: no file arrived")
    blob = await upload.read()
    try:
        imported = import_repo(_service(request).store, blob)
    except TransferError as error:
        return _insights_notice(pressed_on, f"nothing imported: {error}")
    return _insights_notice(imported, f"{imported} imported, replaced wholesale")


async def set_insights_bound(request: Request) -> Response:
    """Remember how far back this repository's next press walks. Contacts
    nothing: the bound is read by the walk, not enforced here.
    """
    form = await request.form()
    named = str(form.get("repo") or "")
    repo = _configured_repository(_config(request), named) or _named_repository(named)
    if repo is None:
        return JSONResponse(
            {
                "status": "unknown_repository",
                "detail": f"{named or 'nothing'} is not an owner/name repository",
            },
            status_code=400,
        )
    raw = str(form.get("bound") or "")
    try:
        bound = FetchBound(raw) if raw else None
    except ValueError:
        return JSONResponse(
            {"status": "unknown_bound", "detail": f"{raw} is not a fetch bound"},
            status_code=400,
        )
    store = InsightsStore(_service(request).store)
    state = store.repo_state(repo.full_name) or RepoFetchState()
    store.set_repo_state(repo.full_name, replace(state, bound=bound))
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse(
            {"status": "set", "repo": repo.full_name, "bound": raw or None}
        )
    return RedirectResponse(
        f"/insights?{urlencode([('repo', repo.full_name)])}", status_code=303
    )


async def _run_insights_refresh(insights_refresh_fn, owner: str, name: str) -> None:
    """Run the press. The fetch publishes its own progress and its own failure,
    so a press that fell over outside itself is logged and nothing else."""
    try:
        await insights_refresh_fn(owner, name)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - a failed press must not kill the loop
        logger.exception("the insights refresh failed")


# --- the add field ------------------------------------------------------------


def _resolve_payload(result) -> dict[str, object]:
    match result:
        case GitHubRef():
            return {"kind": "github", "display": str(result)}
        case TodoText(text=text):
            return {"kind": "todo", "display": text}
        case RoutingError(code=code, message=message, candidates=candidates):
            if code is RoutingErrorCode.EMPTY_INPUT:
                return {"kind": "empty"}
            return {
                "kind": "error",
                "code": code.value,
                "message": message,
                "candidates": list(candidates),
            }
    return {"kind": "empty"}


async def api_resolve(request: Request) -> Response:
    """What the add field would do with this input. Pure; adds nothing."""
    result = route(request.query_params.get("q", ""), _config(request))
    return JSONResponse(_resolve_payload(result), headers=NO_STORE_HEADERS)


def _record_run(service: Service, start: RunStart, result: object) -> RunRecord:
    """Write the one row for a finished fetch, whatever it came back with.

    The fetch is injected, so what it hands back is read only through the
    protocol, never off attributes an injected result isn't promised to have.
    A result that answers nothing is still a run that happened.
    """
    report = (
        result.run_report()
        if isinstance(result, SuppliesRunReport)
        else RunReport(RunOutcome())
    )
    return finish_run(
        service.store,
        start,
        viewer=report.viewer,
        outcome=report.outcome,
        started_at=report.started_at,
        finished_at=report.finished_at,
    )


def _record_failed_run(service: Service, start: RunStart, message: str) -> RunRecord:
    """A fetch that fell over outside itself is still a run, and says so.

    The collector still holds whatever it had already written, so a run
    that died part way is recorded with the events it did append.
    """
    return finish_run(service.store, start, outcome=RunOutcome(error=message))


async def _fetch_added(request: Request, ref: GitHubRef) -> str | None:
    """Fetch the one item just added, and say what went wrong if it did not.

    The add has already happened and is not undone here: a failed fetch
    leaves the item tracked, to fill in on the next refresh.

    Contacts GitHub, so it is a run and is recorded as one, opened after the
    add: `tool.item_added` is my action, not the fetch's.
    """
    fetch_item_fn = request.app.state.fetch_item_fn
    if fetch_item_fn is None:
        return None
    service = _service(request)
    start = begin_run(service.store, RunKind.ITEM_FETCH)
    try:
        outcome = await fetch_item_fn(ref, start.collector)
    except Exception as exc:  # noqa: BLE001 - the add stands whatever this does
        logger.exception("fetching the added item failed")
        message = f"{type(exc).__name__}: {exc}"
        _record_failed_run(service, start, message)
        return f"added; fetch failed: {message}"
    # Read through the run record, which came through the protocol: a result
    # that answers only `run_report` must not be able to fail this route.
    record = _record_run(service, start, outcome)
    if record.ok:
        return None
    return f"added; fetch failed: {record.outcome.error}"


#: Said when the add worked but the new row cannot appear where I am standing.
HIDDEN_BY_FILTERS = "added; not shown by the current filters"


def _hidden_by_filters(request: Request, item_id: str) -> bool:
    """Whether the item just added falls outside the view the post came from.

    Nothing else would say so: a row that doesn't match this page is simply
    never sent over SSE.
    """
    service = _service(request)
    projection = service.projection(item_id)
    if projection is None:
        return False
    view = parse_view(QueryParams(urlencode(_referer_pairs(request))))
    return not service.matches(projection, view.filters)


async def add_item(request: Request) -> Response:
    service = _service(request)
    form = await request.form()
    text = str(form.get("text", ""))
    result = route(text, service.config)
    payload = _resolve_payload(result)
    fetch_error: str | None = None

    match result:
        case GitHubRef():
            # The add first, and on its own: it can never be lost to a fetch.
            added = service.add_github_item(result)
            fetch_error = await _fetch_added(request, result)
        case TodoText(text=todo):
            added = service.add_manual_item(todo)
        case _:
            if _wants_json(request):
                return JSONResponse(payload, status_code=400)
            # No-JS fallback: the error rides back on the URL for the
            # template to show under the field. Unresolved GitHub input is
            # an error, never a silent downgrade to a TODO.
            feedback = (
                [("add_error", str(payload["message"])), ("add_text", text)]
                if payload.get("kind") == "error"
                else []
            )
            return RedirectResponse(_back(request, feedback), status_code=303)

    note = (
        HIDDEN_BY_FILTERS
        if fetch_error is None and _hidden_by_filters(request, added.item_id)
        else None
    )

    # Success carrying a complaint: the item is on the list either way, and
    # the field must not hold text back for a retry that would add it twice.
    if _wants_json(request):
        if fetch_error is not None:
            payload["add_error"] = fetch_error
        if note is not None:
            payload["add_note"] = note
        return JSONResponse(payload)
    feedback = [
        (name, value)
        for name, value in (("add_error", fetch_error), ("add_note", note))
        if value is not None
    ]
    return RedirectResponse(_back(request, feedback), status_code=303)


#: Carried back to the add field after a post; never part of a view.
ADD_FEEDBACK_PARAMS = ("add_error", "add_note", "add_text")


def _referer_pairs(request: Request) -> list[tuple[str, str]]:
    """The view the post came from, read off the referer with feedback stripped.

    The add form posts to `/add` with no query string, so the referer is the
    only place the filters I was looking at can be recovered.
    """
    referer = request.headers.get("referer", "")
    return [
        pair
        for pair in parse_qsl(urlsplit(referer).query)
        if pair[0] not in ADD_FEEDBACK_PARAMS
    ]


def _back(request: Request, extra: Sequence[tuple[str, str]] = ()) -> str:
    """The list page the post came from, filters and all. The path is always the list."""
    query = urlencode([*_referer_pairs(request), *extra])
    return f"/?{query}" if query else "/"


# --- row actions --------------------------------------------------------------


async def item_done(request: Request) -> Response:
    form = await request.form()
    try:
        _service(request).mark_done(_item_id(request, form))
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


async def item_reactivate(request: Request) -> Response:
    form = await request.form()
    try:
        _service(request).make_active(_item_id(request, form))
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


async def item_read(request: Request) -> Response:
    form = await request.form()
    try:
        _service(request).mark_read(_item_id(request, form))
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


async def item_keep_unread(request: Request) -> Response:
    form = await request.form()
    try:
        _service(request).keep_unread(_item_id(request, form))
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


async def item_priority(request: Request) -> Response:
    """Move an item to a level, named by identifier.

    Only a configured level may be chosen: the log accepts any identifier, but
    an unconfigured one would put the item somewhere nothing can reach.
    """
    service = _service(request)
    form = await request.form()
    priority = str(form.get("priority", "")).strip()
    levels = _priorities(service.config).levels
    if not any(level.id == priority for level in levels):
        return JSONResponse({"error": "unknown priority"}, status_code=400)
    try:
        service.set_priority(_item_id(request, form), priority)
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


class _PickError(Exception):
    """A time menu that named nothing usable. Carries what to answer with."""

    def response(self) -> Response:
        return JSONResponse({"error": str(self)}, status_code=400)


def _picked_wake(
    form: FormData, service: Service, noun: str
) -> tuple[datetime | None, SnoozePreset | None]:
    """The instant a time menu picked: an explicit date and time, or a preset.

    Exactly one of the pair comes back. The preset is resolved by the caller, at
    click time, so editing the list never moves anything already scheduled.
    """
    raw_at = str(form.get("at", "")).strip()
    if raw_at:
        try:
            wake_at = resolve_explicit(datetime.fromisoformat(raw_at))
        except ValueError as exc:
            raise _PickError(str(exc)) from exc
        if wake_at <= service.now():
            raise _PickError(f"the {noun} must be in the future")
        return wake_at, None

    raw_preset = form.get("preset")
    if raw_preset is None:
        raise _PickError(f"no {noun} given")
    presets = service.snooze_presets
    try:
        index = int(str(raw_preset))
    except ValueError as exc:
        raise _PickError("no such preset") from exc
    if not 0 <= index < len(presets):
        raise _PickError("no such preset")
    return None, presets[index]


async def item_snooze(request: Request) -> Response:
    """Snooze by preset index, or to an explicitly picked local date and time."""
    service = _service(request)
    form = await request.form()
    item_id = _item_id(request, form)
    try:
        wake_at, preset = _picked_wake(form, service, "wake time")
        if wake_at is not None:
            service.snooze(item_id, wake_at)
        else:
            service.snooze_with_preset(item_id, preset)
    except _PickError as exc:
        return exc.response()
    except KeyError:
        return Response(status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    request.app.state.snooze_poke.set()
    return Response(status_code=204)


async def item_remind(request: Request) -> Response:
    """Schedule a return, by preset index or an explicitly picked date and time.

    `also_snooze` applies both: quiet until the instant, a guaranteed return at it.
    """
    service = _service(request)
    form = await request.form()
    item_id = _item_id(request, form)
    also_snooze = bool(str(form.get("also_snooze", "")).strip())
    try:
        wake_at, preset = _picked_wake(form, service, "reminder time")
        if wake_at is not None:
            service.set_reminder(item_id, wake_at, also_snooze=also_snooze)
        else:
            service.set_reminder_with_preset(
                item_id, preset, also_snooze=also_snooze
            )
    except _PickError as exc:
        return exc.response()
    except KeyError:
        return Response(status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    # A reminder nearer than the pending wake is missed unless the timer re-arms.
    request.app.state.snooze_poke.set()
    return Response(status_code=204)


async def item_cancel_reminder(request: Request) -> Response:
    form = await request.form()
    try:
        _service(request).cancel_reminder(_item_id(request, form))
    except KeyError:
        return Response(status_code=404)
    request.app.state.snooze_poke.set()
    return Response(status_code=204)


async def item_history(request: Request) -> Response:
    service = _service(request)
    item_id = _item_id(request)
    projection = service.projection(item_id)
    if projection is None:
        return Response(status_code=404)
    return _templates(request).TemplateResponse(
        request,
        "partials/history_modal.html",
        {
            "item": projection,
            "events": service.history(item_id),
            "now": service.now(),
            "priorities": _priorities(service.config),
        },
        headers=NO_STORE_HEADERS,
    )


async def item_modal(request: Request) -> Response:
    service = _service(request)
    projection = service.projection(_item_id(request))
    if projection is None:
        return Response(status_code=404)
    return _templates(request).TemplateResponse(
        request,
        "partials/item_modal.html",
        {
            "item": projection,
            "now": service.now(),
            "presets": service.snooze_presets,
            "priorities": _priorities(service.config),
        },
        headers=NO_STORE_HEADERS,
    )


# --- refresh ------------------------------------------------------------------


async def start_refresh(request: Request) -> Response:
    """Kick a refresh and return at once. Progress arrives over SSE."""
    refresh_fn = request.app.state.refresh_fn
    if refresh_fn is None:
        return JSONResponse(
            {"status": "unavailable", "detail": "refresh is not wired up"},
            status_code=503,
        )
    running = request.app.state.refresh_task
    if running is not None and not running.done():
        return JSONResponse(
            {"status": "already_running", "detail": "a refresh is already running"},
            status_code=409,
        )
    request.app.state.refresh_task = asyncio.create_task(
        _run_refresh(request.app, refresh_fn), name="refresh"
    )
    return JSONResponse({"status": "started"})


async def _run_refresh(app, refresh_fn) -> None:
    """Run the refresh and record it, whatever it did.

    The run is opened here and its collector handed to the refresh, so the
    row names only the events this refresh wrote — not a concurrent action,
    timer, or single-item fetch. A refresh that raised outside itself is
    still recorded, with its error and whatever it had already written: a
    gap in the Log would be indistinguishable from a refresh nobody pressed.

    A cancelled refresh writes no row; that's what shutdown does.
    """
    service = app.state.service
    start = begin_run(service.store, RunKind.REFRESH)
    try:
        result = await refresh_fn(start.collector)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("refresh failed")
        message = f"{type(exc).__name__}: {exc}"
        _record_failed_run(service, start, message)
        bus = service.bus
        if bus is not None:
            bus.publish(
                Message(
                    topic=TOPIC_REFRESH,
                    payload={
                        "type": "refresh_error",
                        "source": None,
                        "detail": message,
                        "count": None,
                        "rate_limit": None,
                        "at": utcnow().isoformat(),
                    },
                )
            )
        return
    _record_run(service, start, result)


# --- settings -----------------------------------------------------------------


def _settings_redirect(
    error: str | None = None,
    add_kind: RepoKind | None = None,
    *,
    repo_error: str | None = None,
    repo_warning: str | None = None,
    add_name: str | None = None,
    add_default: bool = False,
    notice: str | None = None,
) -> Response:
    pairs = [
        (name, value)
        for name, value in (
            ("error", error),
            ("repo_error", repo_error),
            ("repo_warning", repo_warning),
            ("notice", notice),
            ("add_name", add_name),
            ("add_kind", add_kind.value if add_kind else None),
            ("add_default", "1" if add_default else None),
        )
        if value
    ]
    query = urlencode(pairs)
    target = f"/settings?{query}" if query else "/settings"
    return RedirectResponse(target, status_code=303)


def _persist(request: Request) -> str | None:
    """Write the document back and re-read it into the service.

    The same path a hand edit takes: tomlkit writes the document it parsed, so
    comments and unknown keys survive.

    A write that failed drops the edited document and re-reads the file, so the
    running app can never serve a setting the file does not hold.
    """
    config = _config(request)
    try:
        config.save()
    except (ConfigError, OSError) as exc:
        _discard_edit(request, config)
        return str(exc)
    _service(request).reload_config(config)
    return None


def _discard_edit(request: Request, edited: Config) -> None:
    if edited.path is None:
        return
    try:
        _service(request).reload_config(Config.load(edited.path))
    except ConfigError:
        logger.exception("could not re-read the configuration after a failed write")


async def set_theme(request: Request) -> Response:
    form = await request.form()
    try:
        _config(request).set_theme(str(form.get("theme", "")))
    except ValueError:
        return _settings_redirect("unknown theme")
    return _settings_redirect(_persist(request))


async def set_log_settings(request: Request) -> Response:
    """Set how close two of my actions must be to read as one Log entry."""
    form = await request.form()
    try:
        _config(request).set_log_cluster_window(
            int(str(form.get("cluster_window_minutes", "")).strip() or 0)
        )
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def set_insights_settings(request: Request) -> Response:
    """Set the remaining rate-limit points an insights press stops at."""
    form = await request.form()
    try:
        _config(request).set_insights_rate_limit_floor(
            int(str(form.get("rate_limit_floor", "")).strip() or 0)
        )
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def add_excluded_author(request: Request) -> Response:
    """Exclude one more author's pull requests from Insights."""
    form = await request.form()
    config = _config(request)
    login = str(form.get("login", "")).strip().lstrip("@")
    if not login:
        return _settings_redirect("an excluded author needs a login")
    current = _excluded_authors(config)
    if login.lower() in {entry.lower() for entry in current}:
        return _settings_redirect(f"{login} is already excluded")
    try:
        config.set_insights_excluded_authors([*current, login])
    except ConfigError as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def remove_excluded_author(request: Request) -> Response:
    """Stop excluding one author's pull requests from Insights."""
    form = await request.form()
    config = _config(request)
    login = str(form.get("login", "")).strip().lower()
    current = _excluded_authors(config)
    kept = [entry for entry in current if entry.lower() != login]
    if len(kept) == len(current):
        return _settings_redirect("no such excluded author")
    try:
        config.set_insights_excluded_authors(kept)
    except ConfigError as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


def _split_full_name(raw: str) -> tuple[str, str] | None:
    owner, _, name = raw.strip().partition("/")
    if not owner or not name or "/" in name:
        return None
    return owner, name


async def _check_repository(request: Request, owner: str, name: str):
    """Ask the injected checker whether the repository is there.

    Returns `(owner, name, warning)` to add with, or None to reject the add.
    Nothing wired up — tests, an offline build — behaves like an unreachable
    check that accepts, without the warning noise.
    """
    check_repo_fn = request.app.state.check_repo_fn
    if check_repo_fn is None:
        return owner, name, None
    try:
        result = await check_repo_fn(owner, name)
    except Exception as exc:  # noqa: BLE001 - a checker that fell over says nothing
        logger.exception("the repository check failed")
        return owner, name, _unverified(owner, name, f"{type(exc).__name__}: {exc}")
    if result.not_found:
        return None
    if result.unreachable:
        # GitHub not answering is no evidence the repository is missing.
        return owner, name, _unverified(owner, name, result.error)
    spelled = _split_full_name(result.name_with_owner or "")
    return (*(spelled or (owner, name)), None)


def _unverified(owner: str, name: str, detail: str | None) -> str:
    return f"could not verify {owner}/{name}: {detail or 'unknown error'} — added unverified"


async def add_repository(request: Request) -> Response:
    """Add one repository, and hand the kind back to the form that chose it.

    The picker rides on the redirect rather than in the browser: adding a run
    of exclusive repos should not mean re-picking the kind every time.

    The existence check runs first, so a repository GitHub has never heard of
    never reaches the file. It is one targeted query and the only thing this
    route contacts.
    """
    form = await request.form()
    kind = _add_kind(str(form.get("kind", "")))
    typed = str(form.get("full_name", ""))
    make_default = bool(form.get("make_default"))

    def reject(message: str) -> Response:
        return _settings_redirect(
            add_kind=kind,
            repo_error=message,
            add_name=typed.strip(),
            add_default=make_default,
        )

    parts = _split_full_name(typed)
    if parts is None:
        return reject("a repository is owner/name")

    checked = await _check_repository(request, *parts)
    if checked is None:
        return reject(f"{parts[0]}/{parts[1]} not found on GitHub")
    owner, name, warning = checked

    try:
        _config(request).add_repository(owner, name, kind, make_default=make_default)
    except (ConfigError, ValueError) as exc:
        return reject(str(exc))
    return _settings_redirect(_persist(request), kind, repo_warning=warning)


async def _repository_route(request: Request, apply) -> Response:
    """The shape the per-row repository forms share: read owner/name, apply, redirect.

    `add_kind` rides the round trip because the page this redirects to includes
    the add form; dropping it would silently reset a picker I had set.
    """
    form = await request.form()
    add_kind = _add_kind(str(form.get("add_kind", "")))
    parts = _split_full_name(str(form.get("full_name", "")))
    if parts is None:
        return _settings_redirect("a repository is owner/name", add_kind)
    try:
        apply(_config(request), form, *parts)
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc), add_kind)
    return _settings_redirect(_persist(request), add_kind)


async def remove_repository(request: Request) -> Response:
    return await _repository_route(
        request,
        lambda config, form, owner, name: config.remove_repository(owner, name),
    )


async def set_repository_kind(request: Request) -> Response:
    return await _repository_route(
        request,
        lambda config, form, owner, name: config.set_repository_kind(
            owner, name, str(form.get("kind", ""))
        ),
    )


async def set_default_repository(request: Request) -> Response:
    return await _repository_route(
        request,
        lambda config, form, owner, name: config.set_default_repository(owner, name),
    )


def _preset_from_form(form: FormData, index: int) -> SnoozePreset | None:
    label = str(form.get(f"p{index}_label", "")).strip()
    if not label or form.get(f"p{index}_remove"):
        return None
    kind = str(form.get(f"p{index}_kind", "offset"))
    if kind == "offset":
        return OffsetPreset(
            label=label,
            amount=int(str(form.get(f"p{index}_amount", "1")) or 1),
            unit=OffsetUnit(str(form.get(f"p{index}_unit", "days"))),
        )
    raw_time = str(form.get(f"p{index}_time", "")).strip()
    return NamedDayPreset(
        label=label,
        weekday=Weekday.parse(str(form.get(f"p{index}_weekday", "monday"))),
        at_time=parse_time_of_day(raw_time) if raw_time else None,
    )


async def save_snooze_settings(request: Request) -> Response:
    """Rewrite the preset list from the editor: add, remove, rename, reorder."""
    form = await request.form()
    config = _config(request)
    try:
        count = int(str(form.get("count", "0")))
        rows: list[tuple[int, int, SnoozePreset]] = []
        for index in range(count):
            preset = _preset_from_form(form, index)
            if preset is None:
                continue
            order = int(str(form.get(f"p{index}_order", index + 1)) or index + 1)
            rows.append((order, index, preset))
        rows.sort(key=lambda row: (row[0], row[1]))
        config.set_snooze_presets([row[2] for row in rows])
        wake_time = str(form.get("default_wake_time", "")).strip()
        if wake_time:
            config.set_default_wake_time(wake_time)
    except (ValueError, KeyError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


# --- priority levels ----------------------------------------------------------


def _colour(raw: object, fallback: str) -> str:
    """The colour a form field carried, or the one already stored.

    A value that is not a colour is refused and the stored value stands:
    this ends up in a `style` attribute, and a value carrying `;` or `url(`
    would be writing CSS rather than naming a colour.
    """
    text = str(raw or "").strip()
    if not text:
        return fallback
    return text if is_colour(text) else fallback


async def save_priority_levels(request: Request) -> Response:
    """Rewrite the level table: rename, recolour, and set the default and bot levels.

    Identifiers are carried in hidden fields and never rewritten: every event
    naming the level keeps naming it, which is what makes a rename instant
    everywhere. Order and membership belong to the up/down, add, and remove
    controls, not here.
    """
    form = await request.form()
    config = _config(request)
    try:
        levels = _priorities(config).levels
        rewritten: list[PriorityLevel] = []
        for level in levels:
            name = str(form.get(f"name_{level.id}", "")).strip()
            rewritten.append(
                PriorityLevel(
                    id=level.id,
                    name=name or level.name,
                    color=_colour(form.get(f"color_{level.id}"), level.color),
                )
            )
        config.set_priority_levels(rewritten)

        default = str(form.get("default", "")).strip()
        if default:
            config.set_default_priority(default)
        config.set_bot_priority(str(form.get("bot", "")).strip() or None)
        config.set_bot_logins(
            part.strip()
            for part in str(form.get("bot_logins", "")).replace("\n", ",").split(",")
        )
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def add_priority_level(request: Request) -> Response:
    """Append a level. Its identifier is derived from the name, once."""
    form = await request.form()
    name = str(form.get("name", "")).strip()
    if not name:
        return _settings_redirect("a priority level needs a name")
    try:
        _config(request).add_priority_level(
            name,
            _colour(form.get("color"), DEFAULT_PRIORITY_SCHEME.levels[0].color),
        )
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def move_priority_level(request: Request) -> Response:
    """Shift one level one place up or down. The order is the sort order."""
    form = await request.form()
    level_id = str(form.get("id", "")).strip()
    offset = -1 if str(form.get("direction", "")).strip() == "up" else 1
    try:
        _config(request).move_priority_level(level_id, offset)
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def confirm_remove_priority_level(request: Request) -> Response:
    """The are-you-sure, naming the level, what points at it, and what follows.

    Counted from the log, not guessed: removing a level is safe (items read
    as the default), but how many there are is worth knowing before pressing.

    Everything named here is the configuration *after* the removal — naming
    the level being deleted as where items will land, or saying nothing about
    the default/bot flags, would tell the opposite of what happens.
    """
    service = _service(request)
    level_id = request.query_params.get("id", "").strip()
    scheme = _priorities(service.config)
    level = next((lvl for lvl in scheme.levels if lvl.id == level_id), None)
    if level is None:
        return Response(status_code=404)
    affected = sum(
        1 for projection in service.projections() if projection.priority == level_id
    )
    remaining = [lvl for lvl in scheme.levels if lvl.id != level_id]
    removing_default = scheme.default.id == level_id
    next_default = remaining[0] if removing_default and remaining else scheme.default
    return _templates(request).TemplateResponse(
        request,
        "partials/priority_remove_modal.html",
        {
            "level": level,
            "affected": affected,
            # Where the items actually land, which is never the level going away.
            "default_level": next_default if remaining else None,
            "removing_default": removing_default,
            "removing_bot": scheme.bot is not None and scheme.bot.id == level_id,
            "is_last": not remaining,
        },
        headers=NO_STORE_HEADERS,
    )


async def remove_priority_level(request: Request) -> Response:
    form = await request.form()
    try:
        _config(request).remove_priority_level(str(form.get("id", "")).strip())
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


# --- wait clock tiers ---------------------------------------------------------
# Two lists, one per page, edited the same way. A tier is a threshold and a
# colour, and nothing else reads it: removing one removes a colour and a chip.


def _tier_page(raw: object) -> str:
    """Which list a form is editing. Anything unknown edits the dashboard's."""
    return "insights" if str(raw or "").strip() == "insights" else "dashboard"


def _tiers_for(config: Config, page: str) -> tuple[WaitTier, ...]:
    try:
        return (
            config.insights_wait_tiers if page == "insights" else config.wait_tiers
        )
    except ConfigError:
        return (
            DEFAULT_INSIGHTS_TIERS if page == "insights" else DEFAULT_DASHBOARD_TIERS
        )


def _write_tiers(config: Config, page: str, tiers: Sequence[WaitTier]) -> None:
    if page == "insights":
        config.set_insights_wait_tiers(tiers)
    else:
        config.set_wait_tiers(tiers)


async def save_wait_tiers(request: Request) -> Response:
    """Rewrite one page's tiers: retime and recolour every row at once."""
    form = await request.form()
    config = _config(request)
    page = _tier_page(form.get("page"))
    try:
        rewritten = [
            WaitTier(
                threshold=parse_length(raw)
                if (raw := str(form.get(f"threshold_{index}", "")).strip())
                else tier.threshold,
                color=_colour(form.get(f"color_{index}"), tier.color),
            )
            for index, tier in enumerate(_tiers_for(config, page))
        ]
        _write_tiers(config, page, rewritten)
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def add_wait_tier(request: Request) -> Response:
    form = await request.form()
    config = _config(request)
    page = _tier_page(form.get("page"))
    try:
        tier = WaitTier(
            threshold=parse_length(str(form.get("threshold", ""))),
            color=_colour(form.get("color"), DEFAULT_DASHBOARD_TIERS[0].color),
        )
        _write_tiers(config, page, [*_tiers_for(config, page), tier])
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def remove_wait_tier(request: Request) -> Response:
    """Drop one tier. A clock that reached it takes the tier below instead."""
    form = await request.form()
    config = _config(request)
    page = _tier_page(form.get("page"))
    tiers = list(_tiers_for(config, page))
    raw = str(form.get("index", "")).strip()
    if not raw.isdigit() or int(raw) >= len(tiers):
        return _settings_redirect("no such wait clock tier")
    del tiers[int(raw)]
    try:
        _write_tiers(config, page, tiers)
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


# --- data management ----------------------------------------------------------
# The two erasures, and the only deletion the tool does. These two handlers are
# the only callers of the erase module: nothing else may reach it, and nothing
# automatic ever does. Neither contacts GitHub.


#: What has to be typed before each erase runs. This is the gate — the field's
#: own `pattern` only saves the round trip. The phrases name what goes, so the
#: page can print exactly what to type.
ERASE_PHRASES: dict[str, str] = {
    "insights": "insights data",
    "dashboard": "dashboard data",
}


def _confirmed(form: FormData, phrase: str) -> bool:
    """Whether the field carried the phrase. Surrounding space is forgiven; a
    different phrase, a differently spelled one, and an empty field are not."""
    return str(form.get("confirm", "")).strip() == phrase


def _publish_stale(request: Request) -> None:
    """Tell every connected page to start over.

    No per-row message can carry a page from what it is showing to a store with
    nothing in it, so this is the one signal that fits: the same one a
    connection that has dropped a message already gets.
    """
    bus = _service(request).bus
    if bus is not None:
        bus.publish(Message(topic=TOPIC_STALE))


def _task_is_running(request: Request, name: str) -> bool:
    task = getattr(request.app.state, name, None)
    return task is not None and not task.done()


async def settings_erase_insights(request: Request) -> Response:
    """Empty the insights store, once I have typed what it erases.

    A rebuildable cache of GitHub, so the cost is the backfill that restores
    it: the page then shows a repository with no data and the next Refresh
    repository press is a first backfill.
    """
    form = await request.form()
    phrase = ERASE_PHRASES["insights"]
    if not _confirmed(form, phrase):
        return _settings_redirect(f"nothing erased: the confirmation must say {phrase}")
    if _task_is_running(request, "insights_task"):
        return _settings_redirect("nothing erased: wait for the insights refresh")
    erase_insights_data(_service(request).store)
    # Held in this process, keyed by a version the erase has just moved on.
    # Cleared as well, because a cache that outlived its rows is the one thing
    # that could still draw them.
    _derivations(request).clear()
    _publish_stale(request)
    return _settings_redirect(
        notice="The insights data is erased. The next repository refresh is a"
        " first backfill."
    )


async def settings_erase_dashboard(request: Request) -> Response:
    """Empty the event log, the run records and the fetch cache, once I have
    typed what it erases.

    The record of my actions, and it cannot be rebuilt: the dones, the snoozes,
    the reminders and the history go with it. The settings file survives, so
    the repositories, the levels and the presets stand.
    """
    form = await request.form()
    phrase = ERASE_PHRASES["dashboard"]
    if not _confirmed(form, phrase):
        return _settings_redirect(f"nothing erased: the confirmation must say {phrase}")
    if _task_is_running(request, "refresh_task"):
        return _settings_redirect("nothing erased: wait for the dashboard refresh")
    erase_dashboard_data(_service(request).store)
    _publish_stale(request)
    return _settings_redirect(
        notice="The dashboard data is erased. The next refresh is a first refresh."
    )


# --- settings sections --------------------------------------------------------
# The page is a run of sections, and a settings write redraws one of them rather
# than the page. The browser names the section it is editing; the same context
# builds it either way, so a redrawn section and a fresh page load agree.

#: Section name to the partial that draws it. The name is also the DOM handle.
SETTINGS_SECTIONS: dict[str, str] = {
    "theme": "partials/settings_theme.html",
    "log": "partials/settings_log.html",
    "insights": "partials/settings_insights.html",
    "repositories": "partials/settings_repositories.html",
    "priorities": "partials/settings_priorities.html",
    "presets": "partials/settings_presets.html",
    "tiers-dashboard": "partials/settings_tiers.html",
    "tiers-insights": "partials/settings_tiers.html",
    "data": "partials/settings_data.html",
}

#: The header the browser names the section in. It rides outside the body
#: because the handlers read the body strictly and an extra field would reach
#: them; the redirect path must stay byte-identical to what a form posts.
SETTINGS_SECTION_HEADER = "x-settings-section"


def _render_settings_section(request: Request, section: str, params) -> str:
    context = _settings_context(request, params)
    if section.startswith("tiers-"):
        page = section.removeprefix("tiers-")
        insights = page == "insights"
        context["page"] = page
        context["tiers"] = context["insights_tiers" if insights else "dashboard_tiers"]
        context["clock"] = display.format_days if insights else display.format_waiting
    context["request"] = request
    return _templates(request).get_template(SETTINGS_SECTIONS[section]).render(context)


async def settings_section(request: Request) -> Response:
    """One section on its own, for the page to redraw it without reloading."""
    name = request.query_params.get("name", "")
    if name not in SETTINGS_SECTIONS:
        return Response(status_code=404)
    return HTMLResponse(
        _render_settings_section(request, name, request.query_params),
        headers=NO_STORE_HEADERS,
    )


def _settings_json(handler):
    """Answer a settings write with the redrawn section when the page asks for it.

    The handler is untouched: it still answers a form post with the redirect,
    which is what a browser without scripting follows. This reads the messages
    back out of that redirect, so the two answers cannot say different things.
    """

    async def wrapped(request: Request) -> Response:
        response = await handler(request)
        section = request.headers.get(SETTINGS_SECTION_HEADER, "")
        location = response.headers.get("location", "")
        if section not in SETTINGS_SECTIONS or not location.startswith("/settings"):
            return response
        params = dict(parse_qsl(urlsplit(location).query))
        error = params.get("error")
        return JSONResponse(
            {
                "ok": error is None,
                "error": error,
                "notice": params.get("notice"),
                "theme": _theme_attr(_config(request)),
                "section": section,
                "html": _render_settings_section(request, section, params),
            },
            headers=NO_STORE_HEADERS,
        )

    wrapped.__name__ = handler.__name__
    wrapped.__doc__ = handler.__doc__
    return wrapped


# --- table --------------------------------------------------------------------


def build_routes() -> list:
    return [
        Route("/", index),
        Route("/view", dash_view),
        Route("/list", list_fragment),
        Route("/log", log_page),
        Route("/log/feed", log_feed),
        Route("/insights", insights_page),
        Route("/insights/list", insights_view),
        Route("/insights/refresh", start_insights_refresh, methods=["POST"]),
        Route("/insights/bound", set_insights_bound, methods=["POST"]),
        Route("/insights/history", insights_history),
        Route("/insights/export", insights_export),
        Route("/insights/import", insights_import, methods=["POST"]),
        Route("/settings", settings_page),
        Route("/settings/section", settings_section),
        Route("/events", events_endpoint),
        Route("/api/resolve", api_resolve),
        Route("/add", add_item, methods=["POST"]),
        Route("/items/history", item_history),
        Route("/items/modal", item_modal),
        Route("/items/done", item_done, methods=["POST"]),
        Route("/items/reactivate", item_reactivate, methods=["POST"]),
        Route("/items/read", item_read, methods=["POST"]),
        Route("/items/unread", item_keep_unread, methods=["POST"]),
        Route("/items/priority", item_priority, methods=["POST"]),
        Route("/items/snooze", item_snooze, methods=["POST"]),
        Route("/items/remind", item_remind, methods=["POST"]),
        Route("/items/remind/cancel", item_cancel_reminder, methods=["POST"]),
        Route("/refresh", start_refresh, methods=["POST"]),
        Route("/settings/theme", _settings_json(set_theme), methods=["POST"]),
        Route("/settings/repositories/add", _settings_json(add_repository), methods=["POST"]),
        Route("/settings/repositories/remove", _settings_json(remove_repository), methods=["POST"]),
        Route("/settings/repositories/kind", _settings_json(set_repository_kind), methods=["POST"]),
        Route(
            "/settings/repositories/default", _settings_json(set_default_repository), methods=["POST"]
        ),
        Route("/settings/snooze", _settings_json(save_snooze_settings), methods=["POST"]),
        Route("/settings/log", _settings_json(set_log_settings), methods=["POST"]),
        Route("/settings/insights", _settings_json(set_insights_settings), methods=["POST"]),
        Route(
            "/settings/insights/excluded/add",
            _settings_json(add_excluded_author),
            methods=["POST"],
        ),
        Route(
            "/settings/insights/excluded/remove",
            _settings_json(remove_excluded_author),
            methods=["POST"],
        ),
        Route("/settings/priorities", _settings_json(save_priority_levels), methods=["POST"]),
        Route("/settings/priorities/add", _settings_json(add_priority_level), methods=["POST"]),
        Route("/settings/priorities/move", _settings_json(move_priority_level), methods=["POST"]),
        Route("/settings/priorities/confirm-remove", confirm_remove_priority_level),
        Route("/settings/priorities/remove", _settings_json(remove_priority_level), methods=["POST"]),
        Route("/settings/tiers", _settings_json(save_wait_tiers), methods=["POST"]),
        Route("/settings/tiers/add", _settings_json(add_wait_tier), methods=["POST"]),
        Route("/settings/tiers/remove", _settings_json(remove_wait_tier), methods=["POST"]),
        Route("/settings/erase/insights", _settings_json(settings_erase_insights), methods=["POST"]),
        Route("/settings/erase/dashboard", _settings_json(settings_erase_dashboard), methods=["POST"]),
        Mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]
