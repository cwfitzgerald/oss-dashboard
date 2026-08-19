"""The refresh: the fan-out across every source.

It runs when someone presses the button and at no other time — not on a timer,
not on startup, not in the background. Calling `run_refresh` is the entire
contract; importing this module fetches nothing.

The per-item half — resolving a number to a node id, fetching state and
timeline, recording what came back — is public here, because `fetch_item` does
the same thing for the single item someone just added by hand.

Shape of a run:

1. Acquire a token and check its scopes. Both are hard failures — the design
   document says a missing token or one without `notifications` fails the whole
   refresh loudly rather than skipping a source quietly.
2. Ask who the viewer is, once. Every `by_me` in the run is decided against it.
3. Fan the six sources out in parallel, each producing triggers — items to look
   at — and the watermark it earned.
4. Fetch state and timeline for every triggered item, in batches, and record
   each item's events as its batch lands. Items update incrementally; nothing
   waits for the whole refresh to finish.
5. Commit the sources' watermarks, but only if nothing fatal happened.

Everything observed goes into the log through `Service.record_observed`, which
is what writes the synthetic-done watermark for an item that turned out to need
nothing. Nothing here writes to the log directly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from ..bus import Message
from ..events import Event, EventKind, ItemType, utcnow
from ..runs import RunCollector, RunOutcome, RunReport, SourceReport
from ..service import TOPIC_REFRESH, Service
from .auth import TokenError, fetch_token_scopes, resolve_token, scope_failure_message
from .client import MAX_CONCURRENCY, GitHubClient, describe_error, open_client
from .fetch_state import (
    WATERMARK_MARGIN,
    FetchState,
    confirmed_item_type,
    item_node_id_key,
    item_timeline_since_key,
    item_type_key,
)
from .queries import (
    RESOLVE_ITEM,
    TIMELINE_ISSUES,
    TIMELINE_PAGE_SIZE,
    TIMELINE_PULL_REQUESTS,
)
from .sources import (
    SOURCE_ASSIGNED,
    SOURCE_EXCLUSIVE_ISSUES,
    SOURCE_EXCLUSIVE_PULLS,
    SOURCE_ITEMS,
    SOURCE_NOTIFICATIONS,
    SOURCE_REVIEW_REQUESTED,
    SOURCE_TRACKED,
    SourceResult,
    Trigger,
    assigned_source,
    exclusive_issues_source,
    exclusive_pulls_source,
    merge_triggers,
    notifications_source,
    review_requested_source,
    tracked_source,
)
from .translate import (
    ItemSnapshot,
    dedupe,
    events_from_snapshot,
    events_from_timeline,
    newest_timeline_moment,
    parse_item_node,
    team_mention_event,
    team_reviewer_slug,
    unattributed_team_request,
)

__all__ = [
    "NODES_BATCH_SIZE",
    "TIMELINE_BATCH_BUDGET",
    "FetchedBatch",
    "FetchedItem",
    "RefreshResult",
    "SourceOutcome",
    "fetch_batch",
    "open_session",
    "record_item",
    "resolve_trigger",
    "run_refresh",
]

#: How many timeline entries one query may ask GitHub for, across every node in
#: it. Measured against the live API, not documented by it: a `nodes(ids:)`
#: query whose nodes hold more than roughly 1080 timeline entries between them
#: comes back with some of those entries simply absent. Not truncated at the
#: end — dropped from the middle, so what is left interleaves with what is gone,
#: and `pageInfo.hasNextPage` is false, `totalCount` is unchanged and no error
#: is raised. Nothing in the response says it happened, so nothing downstream
#: can notice; the watermark then moves past entries this tool never saw and
#: buries them for good. Staying under the budget is the only defence there is.
#:
#: Measured on the same node, varying only the rest of the batch: 1061 entries
#: in one query came back whole, 1083 came back five entries short.
TIMELINE_BATCH_BUDGET = 1000

#: `nodes(ids:)` accepts up to 100 ids. This is far fewer, because one query's
#: worth of timeline pages has to fit inside `TIMELINE_BATCH_BUDGET` whatever
#: the items in it turn out to hold.
NODES_BATCH_SIZE = TIMELINE_BATCH_BUDGET // TIMELINE_PAGE_SIZE

#: How far one item's timeline is followed past its batched first page, in one
#: refresh. A budget per run, not a limit on the item: the timeline pages
#: forwards in time, so a walk that spends this has read a contiguous stretch
#: from its window's start, and the watermark moves to the end of what it read.
#: The next refresh carries on from there. Reaching this is reported either way.
_TIMELINE_MAX_PAGES = 500


@dataclass(frozen=True, slots=True)
class SourceOutcome:
    name: str
    ok: bool
    count: int
    detail: str = ""
    error: str | None = None
    #: The source ran but abandoned a page walk. What it did find is in the log;
    #: the range it never read is still ahead of the next refresh.
    incomplete: bool = False


@dataclass(frozen=True, slots=True)
class RefreshResult:
    """What one refresh did. Returned to whoever pressed the button."""

    started_at: datetime
    finished_at: datetime
    viewer: str | None
    sources: tuple[SourceOutcome, ...] = ()
    items_seen: int = 0
    items_recorded: int = 0
    events_recorded: int = 0
    warnings: tuple[str, ...] = ()
    item_errors: tuple[str, ...] = ()
    rate_limit: Mapping[str, int] | None = None
    #: Set when the refresh could not run at all. Per-source and per-item
    #: failures are reported in `sources` and `item_errors` instead.
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def duration(self) -> float:
        return (self.finished_at - self.started_at).total_seconds()

    def run_report(self) -> RunReport:
        """This refresh, in the shape the durable run record stores.

        Only what the refresh itself did. Which items moved and how is not in
        here and never will be: the Log page derives that from the event log.
        """
        return RunReport(
            outcome=RunOutcome(
                sources=tuple(
                    SourceReport(
                        name=source.name,
                        ok=source.ok,
                        count=source.count,
                        detail=source.detail,
                        error=source.error,
                        incomplete=source.incomplete,
                    )
                    for source in self.sources
                ),
                items_seen=self.items_seen,
                items_recorded=self.items_recorded,
                events_recorded=self.events_recorded,
                warnings=self.warnings,
                item_errors=self.item_errors,
                rate_limit=dict(self.rate_limit) if self.rate_limit else None,
                error=self.error,
            ),
            viewer=self.viewer,
            started_at=self.started_at,
            finished_at=self.finished_at,
        )


async def run_refresh(
    service: Service,
    github: GitHubClient | None = None,
    *,
    concurrency: int = MAX_CONCURRENCY,
    collector: RunCollector | None = None,
) -> RefreshResult:
    """Fetch everything the six sources name and record what changed.

    Pass `github` to reuse a client (and to test without a network); leave it
    out and one is built from a freshly resolved token and closed on the way
    out. The token is never cached between refreshes.

    `collector` belongs to the run record this refresh is being written under.
    It is handed down to every recording call, so what this refresh wrote is
    known exactly rather than guessed from a span another run may share.
    """
    started_at = utcnow()
    reporter = _Reporter(service)
    reporter.publish("refresh_started", detail="refresh started")

    fetch_state = FetchState(service.store)
    events_before = service.store.event_count()

    try:
        client, owns_client, viewer = await open_session(github, concurrency)
    except Exception as exc:  # noqa: BLE001 - returned as a result, never raised
        finished_at = utcnow()
        message = describe_error(exc)
        reporter.publish("refresh_error", detail=message)
        return RefreshResult(
            started_at=started_at,
            finished_at=finished_at,
            viewer=None,
            error=message,
        )

    outcomes: list[SourceOutcome] = []
    warnings: list[str] = []
    item_errors: list[str] = []
    pending_watermarks: dict[str, str] = {}
    items_seen = 0
    items_recorded = 0
    incomplete = False
    fatal: str | None = None

    try:
        results = await asyncio.gather(
            reporter.run_source(
                SOURCE_NOTIFICATIONS,
                lambda: notifications_source(client, fetch_state),
                client,
            ),
            reporter.run_source(
                SOURCE_EXCLUSIVE_PULLS,
                lambda: exclusive_pulls_source(client, service.config, fetch_state),
                client,
            ),
            reporter.run_source(
                SOURCE_EXCLUSIVE_ISSUES,
                lambda: exclusive_issues_source(client, service.config, fetch_state),
                client,
            ),
            reporter.run_source(
                SOURCE_ASSIGNED, lambda: assigned_source(client), client
            ),
            reporter.run_source(
                SOURCE_REVIEW_REQUESTED,
                lambda: review_requested_source(client),
                client,
            ),
            reporter.run_source(
                SOURCE_TRACKED, lambda: _tracked(service), client
            ),
        )

        for result in results:
            outcomes.append(
                SourceOutcome(
                    name=result.name,
                    ok=result.ok,
                    count=result.count,
                    detail=result.detail,
                    error=result.error,
                    incomplete=result.incomplete,
                )
            )
            warnings.extend(result.warnings)
            # `error` and `incomplete` are answered differently on purpose. A
            # source that raised produced no watermarks at all. One that
            # abandoned a walk withheld the watermark for exactly the stream it
            # gave up on and kept the rest, so taking what it offers is right:
            # dropping the lot would make every repo pay for one repo's bad page.
            if result.error is None:
                pending_watermarks.update(result.watermarks)

        triggers = merge_triggers(results)
        # The distinct items, not the sum of what each source named: overlapping
        # sources is the normal case, and one item can be in four of them.
        items_seen = len(triggers)
        reporter.publish(
            "source_started",
            source=SOURCE_ITEMS,
            detail=f"{len(triggers)} items to look at, as {viewer}",
            count=len(triggers),
            rate_limit=client.rate_limit_payload(),
        )

        phase = await _process_triggers(
            service=service,
            client=client,
            fetch_state=fetch_state,
            viewer=viewer,
            triggers=list(triggers.values()),
            reporter=reporter,
            errors=item_errors,
            collector=collector,
        )
        items_recorded = phase.recorded
        incomplete = phase.incomplete

        reporter.publish(
            "source_done",
            source=SOURCE_ITEMS,
            detail=f"{items_recorded} items recorded",
            count=items_recorded,
            rate_limit=client.rate_limit_payload(),
        )
    except Exception as exc:  # noqa: BLE001 - reported, then re-surfaced as a result
        fatal = f"{type(exc).__name__}: {describe_error(exc)}"
    finally:
        if owns_client:
            await client.aclose()

    if fatal is None and not incomplete:
        # Only now: a refresh that fell over, or one whose batched fetch left
        # items unread, must not claim it read further than it did. An item
        # that simply does not exist is not that — it is that item's problem,
        # and blocking every watermark on it would make every later refresh a
        # full re-walk.
        for key, value in pending_watermarks.items():
            fetch_state.set(key, value)

    finished_at = utcnow()
    events_recorded = service.store.event_count() - events_before
    rate_limit = client.rate_limit_payload()

    if fatal is not None:
        reporter.publish("refresh_error", detail=fatal, rate_limit=rate_limit)
    else:
        reporter.publish(
            "refresh_done",
            detail=f"{items_recorded} items, {events_recorded} new events",
            count=items_recorded,
            rate_limit=rate_limit,
        )

    return RefreshResult(
        started_at=started_at,
        finished_at=finished_at,
        viewer=viewer,
        sources=tuple(outcomes),
        items_seen=items_seen,
        items_recorded=items_recorded,
        events_recorded=events_recorded,
        warnings=tuple(warnings),
        item_errors=tuple(item_errors),
        rate_limit=rate_limit,
        error=fatal,
    )


async def open_session(
    github: GitHubClient | None, concurrency: int
) -> tuple[GitHubClient, bool, str]:
    """Get an authenticated client and the viewer login.

    Returns the client, whether this call is the one that owns it, and the
    viewer. A client built here is closed before any failure propagates, so a
    bad token or an unreachable API cannot leave a session open behind it.
    """
    owns_client = github is None
    if github is not None:
        client = github
    else:
        client = open_client(resolve_token(), concurrency=concurrency)
    try:
        scopes = await fetch_token_scopes(client)
        if not scopes.sufficient:
            raise TokenError(scope_failure_message(scopes))
        return client, owns_client, await client.viewer_login()
    except BaseException:
        if owns_client:
            await client.aclose()
        raise


# --- progress ----------------------------------------------------------------


class _Reporter:
    """Refresh progress, published on the bus the frontend already listens to."""

    def __init__(self, service: Service) -> None:
        self._service = service

    def publish(
        self,
        type_: str,
        *,
        source: str | None = None,
        detail: str = "",
        count: int | None = None,
        rate_limit: Mapping[str, int] | None = None,
    ) -> None:
        bus = self._service.bus
        if bus is None:
            return
        bus.publish(
            Message(
                topic=TOPIC_REFRESH,
                payload={
                    "type": type_,
                    "source": source,
                    "detail": detail,
                    "count": count,
                    "rate_limit": dict(rate_limit) if rate_limit else None,
                    "at": utcnow().astimezone(timezone.utc).isoformat(),
                },
            )
        )

    async def run_source(
        self,
        name: str,
        factory: Callable[[], Awaitable[SourceResult]],
        client: GitHubClient,
    ) -> SourceResult:
        """Run one source, reporting its start, end and failure.

        A source that fails does not fail the refresh: it reports itself and
        contributes no watermark, so the next refresh reads the same window
        again.
        """
        self.publish("source_started", source=name, detail=f"{name} started")
        try:
            result = await factory()
        except Exception as exc:  # noqa: BLE001 - one source failing is survivable
            message = f"{type(exc).__name__}: {describe_error(exc)}"
            self.publish(
                "source_error",
                source=name,
                detail=message,
                rate_limit=client.rate_limit_payload(),
            )
            return SourceResult(name=name, error=message, detail=message)

        for warning in result.warnings:
            self.publish(
                "source_error",
                source=name,
                detail=warning,
                rate_limit=client.rate_limit_payload(),
            )
        self.publish(
            "source_done",
            source=name,
            detail=result.detail or f"{result.count} items",
            count=result.count,
            rate_limit=client.rate_limit_payload(),
        )
        return result


async def _tracked(service: Service) -> SourceResult:
    return tracked_source(service)


# --- per-item state and timeline ---------------------------------------------


@dataclass(slots=True)
class FetchedItem:
    trigger: Trigger
    snapshot: ItemSnapshot
    timeline: list[Mapping[str, object]] = field(default_factory=list)
    #: Why the timeline walk gave up, or None when it read to the end. What was
    #: read is still recorded, and the watermark moves to the end of it.
    abandoned: str | None = None
    #: True when the timeline came back filtered by a `since`, which is what
    #: decides how a commit's date is read. See `translate._pushed_at`.
    windowed: bool = False


@dataclass(slots=True)
class FetchedBatch:
    """What one `nodes(ids:)` query answered for, and what it left out."""

    items: list[FetchedItem] = field(default_factory=list)
    #: Items whose node id GitHub did not answer for. A transfer changes an
    #: item's node id and a deletion retires it, so the id this tool holds can
    #: stop resolving; going quiet about it leaves the item stuck being asked for
    #: and never read.
    missing: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _ItemPhase:
    recorded: int = 0
    #: True when an item a source named went unread for a reason that could
    #: come right later — a failed batch, a failed lookup. Blocks the source
    #: watermarks, so the next refresh sees the same window again.
    incomplete: bool = False


async def _process_triggers(
    *,
    service: Service,
    client: GitHubClient,
    fetch_state: FetchState,
    viewer: str,
    triggers: Sequence[Trigger],
    reporter: _Reporter,
    errors: list[str],
    collector: RunCollector | None = None,
) -> _ItemPhase:
    """Resolve, fetch and record every triggered item."""
    phase = _ItemPhase()
    prepared = await _resolve_node_ids(
        client=client,
        fetch_state=fetch_state,
        triggers=triggers,
        reporter=reporter,
        errors=errors,
        phase=phase,
    )

    batches = _batch(prepared, fetch_state)
    for coro in asyncio.as_completed(
        [
            fetch_batch(client, batch, item_type, fetch_state)
            for item_type, batch in batches
        ]
    ):
        try:
            fetched = await coro
        except Exception as exc:  # noqa: BLE001 - one batch failing is survivable
            message = f"batch failed: {type(exc).__name__}: {describe_error(exc)}"
            errors.append(message)
            phase.incomplete = True
            reporter.publish("source_error", source=SOURCE_ITEMS, detail=message)
            continue
        for item_id in fetched.missing:
            # Like a number that does not exist: a node id GitHub has retired
            # will not start resolving on the next refresh, so this holds no
            # watermark back. It is still said out loud.
            message = f"{item_id}: GitHub did not return the item"
            errors.append(message)
            reporter.publish("source_error", source=SOURCE_ITEMS, detail=message)
        for entry in fetched.items:
            if entry.abandoned is not None:
                # The watermark moves to the end of what this walk did read, so
                # the next refresh asks for the tail rather than these pages
                # again — as long as something names the item again. An open one
                # always is: the tracked source sweeps every open item. A closed
                # one is named by nothing once the sources have stepped over it,
                # so its unread tail holds their watermarks back rather than
                # being lost with them.
                message = f"{entry.snapshot.identity.item_id}: {entry.abandoned}"
                errors.append(message)
                if not entry.snapshot.is_open:
                    phase.incomplete = True
                reporter.publish("source_error", source=SOURCE_ITEMS, detail=message)
            record_item(service, fetch_state, entry, viewer, collector=collector)
            phase.recorded += 1
        reporter.publish(
            "source_done",
            source=SOURCE_ITEMS,
            detail=f"{len(fetched.items)} items updated",
            count=len(fetched.items),
            rate_limit=client.rate_limit_payload(),
        )
    return phase


async def _resolve_node_ids(
    *,
    client: GitHubClient,
    fetch_state: FetchState,
    triggers: Sequence[Trigger],
    reporter: _Reporter,
    errors: list[str],
    phase: _ItemPhase,
) -> list[Trigger]:
    """Fill in the node ids the sources did not supply.

    An item added by hand as `#123` has no node id until something looks it up.
    A number that does not exist is that item's problem, not the refresh's.

    A cached node id is only used alongside a type GitHub confirmed, which is the
    same gate the single-item fetch applies: an `/issues/12` URL is what GitHub
    redirects a pull request from, so a stored type that came from a reference is
    a claim, and batching on it asks for the wrong shape entirely.
    """
    ready: list[Trigger] = []
    unknown: list[Trigger] = []
    for trigger in triggers:
        if trigger.node_id:
            ready.append(trigger)
            continue
        cached = fetch_state.get(item_node_id_key(trigger.item_id))
        confirmed = confirmed_item_type(fetch_state, trigger.item_id)
        if cached and confirmed is not None:
            trigger.node_id = cached
            trigger.item_type = confirmed
            trigger.identity = replace(trigger.identity, item_type=confirmed)
            ready.append(trigger)
            continue
        unknown.append(trigger)

    if not unknown:
        return ready

    resolved = await asyncio.gather(
        *(resolve_trigger(client, trigger) for trigger in unknown),
        return_exceptions=True,
    )
    for trigger, outcome in zip(unknown, resolved, strict=True):
        if isinstance(outcome, BaseException):
            message = (
                f"{trigger.item_id}: {type(outcome).__name__}: "
                f"{describe_error(outcome)}"
            )
            errors.append(message)
            phase.incomplete = True
            reporter.publish("source_error", source=SOURCE_ITEMS, detail=message)
            continue
        if outcome is None:
            # A number that does not exist will not start existing on the next
            # refresh, so this one item's failure holds nothing else up.
            message = f"{trigger.item_id}: no such issue or pull request"
            errors.append(message)
            reporter.publish("source_error", source=SOURCE_ITEMS, detail=message)
            continue
        trigger.node_id = outcome.node_id
        trigger.item_type = outcome.item_type
        trigger.identity = outcome.identity
        ready.append(trigger)
    return ready


async def resolve_trigger(
    client: GitHubClient, trigger: Trigger
) -> ItemSnapshot | None:
    identity = trigger.identity
    if identity.owner is None or identity.repo is None or identity.number is None:
        return None
    data = await client.graphql(
        RESOLVE_ITEM,
        {
            "owner": identity.owner,
            "name": identity.repo,
            "number": identity.number,
        },
    )
    repository = data.get("repository")
    if not isinstance(repository, Mapping):
        return None
    return parse_item_node(repository.get("issueOrPullRequest"))


def _batch(
    triggers: Sequence[Trigger], fetch_state: FetchState
) -> list[tuple[ItemType, list[Trigger]]]:
    """Group items into `nodes(ids:)` batches.

    Pull requests and issues take different timeline enums, so they never share
    a batch. Within a type, items are ordered by their timeline watermark before
    chunking, because one query carries one `since` and the batch has to take
    the oldest of them: neighbouring watermarks keep the resulting over-fetch
    small, and the items with no watermark at all — the ones that need their
    whole history — end up together. Over-fetching is safe either way, since a
    re-seen event has the same natural key and is dropped.
    """
    by_type: dict[ItemType, list[Trigger]] = {ItemType.PR: [], ItemType.ISSUE: []}
    for trigger in triggers:
        if trigger.item_type in by_type and trigger.node_id:
            by_type[trigger.item_type].append(trigger)

    epoch = datetime.min.replace(tzinfo=timezone.utc)

    def watermark(trigger: Trigger) -> tuple[datetime, str]:
        stored = fetch_state.get_time(item_timeline_since_key(trigger.item_id))
        return (stored or epoch, trigger.item_id)

    batches: list[tuple[ItemType, list[Trigger]]] = []
    for item_type, group in by_type.items():
        group.sort(key=watermark)
        for start in range(0, len(group), NODES_BATCH_SIZE):
            batches.append((item_type, group[start : start + NODES_BATCH_SIZE]))
    return batches


async def fetch_batch(
    client: GitHubClient,
    batch: Sequence[Trigger],
    item_type: ItemType,
    fetch_state: FetchState,
) -> FetchedBatch:
    query = TIMELINE_PULL_REQUESTS if item_type is ItemType.PR else TIMELINE_ISSUES
    by_node_id = {trigger.node_id: trigger for trigger in batch if trigger.node_id}
    since = _batch_since(batch, fetch_state)

    data = await client.graphql(
        query,
        {"ids": list(by_node_id), "since": since.isoformat() if since else None},
    )
    fetched = FetchedBatch()
    answered: set[str] = set()
    for node in data.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        snapshot = parse_item_node(node)
        if snapshot is None:
            continue
        trigger = by_node_id.get(snapshot.node_id)
        if trigger is None:
            continue
        answered.add(snapshot.node_id)
        timeline, page_info = _timeline_page(node)
        entry = FetchedItem(
            trigger=trigger,
            snapshot=snapshot,
            timeline=list(timeline),
            windowed=since is not None,
        )
        await _follow_timeline(client, query, snapshot, since, page_info, entry)
        fetched.items.append(entry)
    fetched.missing = [
        trigger.item_id
        for node_id, trigger in by_node_id.items()
        if node_id not in answered
    ]
    return fetched


def _batch_since(
    batch: Sequence[Trigger], fetch_state: FetchState
) -> datetime | None:
    """The oldest watermark in the batch, or None when any item has never been
    fetched — which is the full-history backfill, deliberately uncapped."""
    oldest: datetime | None = None
    for trigger in batch:
        stored = fetch_state.get_time(item_timeline_since_key(trigger.item_id))
        if stored is None:
            return None
        if oldest is None or stored < oldest:
            oldest = stored
    return oldest


def _timeline_page(
    node: Mapping[str, object],
) -> tuple[list[Mapping[str, object]], Mapping[str, object]]:
    raw = node.get("timelineItems")
    if not isinstance(raw, Mapping):
        return [], {}
    nodes = [entry for entry in (raw.get("nodes") or []) if isinstance(entry, Mapping)]
    page_info = raw.get("pageInfo")
    return nodes, page_info if isinstance(page_info, Mapping) else {}


async def _follow_timeline(
    client: GitHubClient,
    query: str,
    snapshot: ItemSnapshot,
    since: datetime | None,
    page_info: Mapping[str, object],
    entry: FetchedItem,
) -> None:
    """Page one item's timeline when a batched first page did not cover it.

    A batch shares one cursor, so anything past the first page is fetched for
    that single node. `totalCount` ignores the item-type filter, so `pageInfo`
    is the only thing worth believing.

    Every way of stopping short of the last page is recorded on `entry`,
    including a page that failed outright: the events read so far are still
    good, and losing them to an exception on page two would be a worse answer
    than an unread tail. The item has unread history either way, and letting its
    watermark move past that would bury it.
    """
    pages = 0
    while page_info.get("hasNextPage"):
        pages += 1
        cursor = page_info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            entry.abandoned = "timeline promised a next page but named no cursor"
            return
        if pages > _TIMELINE_MAX_PAGES:
            entry.abandoned = (
                f"timeline stopped after {_TIMELINE_MAX_PAGES} pages "
                "with more to read"
            )
            return
        try:
            data = await client.graphql(
                query,
                {
                    "ids": [snapshot.node_id],
                    "since": since.isoformat() if since else None,
                    "cursor": cursor,
                },
            )
        except Exception as exc:  # noqa: BLE001 - an unread tail, not a lost page
            entry.abandoned = (
                f"timeline page {pages} failed: "
                f"{type(exc).__name__}: {describe_error(exc)}"
            )
            return
        nodes = data.get("nodes") or []
        node = nodes[0] if nodes and isinstance(nodes[0], Mapping) else None
        if node is None:
            entry.abandoned = "timeline page did not come back with the item"
            return
        page, page_info = _timeline_page(node)
        entry.timeline.extend(page)


def record_item(
    service: Service,
    fetch_state: FetchState,
    entry: FetchedItem,
    viewer: str,
    collector: RunCollector | None = None,
) -> None:
    """Hand one item's observations to the service and note how far we read.

    The timeline events come first so a close or merge that knows who did it
    survives deduplication against the state-derived fallback for the same
    instant.

    The watermark is what says which window the next fetch asks for, so it stops
    short of anything this window saw but could not decide. A team-routed review
    request with nothing to attribute it is exactly that: stepping over it would
    hide it from the refresh that *could* attribute it, and the request would
    never be seen at all.

    A walk that gave up part way still moves the watermark, to the end of the
    stretch it did read. The timeline pages forwards in time, so that stretch is
    contiguous from the window's start and resuming at its end is what makes the
    next refresh read the tail rather than these pages over again. It never moves
    backwards: a batch shares one `since`, which can be older than this item's
    own watermark.
    """
    snapshot = entry.snapshot
    identity = snapshot.identity
    events: list[Event] = list(
        events_from_timeline(
            snapshot,
            entry.timeline,
            viewer,
            review_request_attributed=entry.trigger.review_requested_to_me,
            team_requests_seen=_team_requests_seen(service, identity.item_id),
            windowed=entry.windowed,
        )
    )
    events.extend(events_from_snapshot(snapshot, viewer))
    events.extend(
        team_mention_event(identity, mention)
        for mention in entry.trigger.team_mentions
    )

    service.record_observed(
        identity, dedupe(events), service.now(), collector=collector
    )

    since_key = item_timeline_since_key(identity.item_id)
    fetch_state.set(item_node_id_key(identity.item_id), snapshot.node_id)
    fetch_state.set(item_type_key(identity.item_id), snapshot.item_type.value)

    read_to = (
        snapshot.updated_at
        if entry.abandoned is None
        else newest_timeline_moment(entry.timeline)
    )
    if read_to is None:
        return
    undecided = unattributed_team_request(
        entry.timeline, events, has_team_request=bool(snapshot.requested_teams)
    )
    if undecided is not None:
        read_to = min(read_to, undecided)
    read_to -= WATERMARK_MARGIN
    previous = fetch_state.get_time(since_key)
    if previous is not None and read_to <= previous:
        return
    fetch_state.set_time(since_key, read_to)


def _team_requests_seen(service: Service, item_id: str) -> set[str]:
    """Teams this tool has already recorded a review request from, on one item.

    A team-routed *removal* is only believable against one of these, and the
    request it withdraws may be several refreshes old, so the log is asked
    rather than the window in hand.
    """
    seen: set[str] = set()
    for event in service.store.events_for(item_id):
        if event.kind is not EventKind.REVIEW_REQUESTED:
            continue
        slug = _team_slug(event.payload)
        if slug:
            seen.add(slug.lower())
    return seen


def _team_slug(payload: Mapping[str, object]) -> str | None:
    reviewer = payload.get("reviewer")
    slug = team_reviewer_slug(reviewer)
    if slug is not None:
        return slug
    # Rows written before `reviewer` carried the `team:` prefix.
    if payload.get("reviewer_type") == "Team" and isinstance(reviewer, str):
        return reviewer or None
    return None
