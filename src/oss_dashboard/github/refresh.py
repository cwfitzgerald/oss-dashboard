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
3. Fan the seven sources out in parallel, each producing triggers — items to look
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
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any

from ..bus import Message
from ..events import UNREAD_RAISING_KINDS, Event, EventKind, ItemType, utcnow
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
    FORCE_PUSHES,
    RESOLVE_ITEM,
    TIMELINE_ISSUES,
    TIMELINE_PULL_REQUESTS,
)
from .sources import (
    SOURCE_ASSIGNED,
    SOURCE_AUTHORED,
    SOURCE_EXCLUSIVE_ISSUES,
    SOURCE_EXCLUSIVE_PULLS,
    SOURCE_ITEMS,
    SOURCE_NOTIFICATIONS,
    SOURCE_REVIEW_REQUESTED,
    SOURCE_TRACKED,
    SourceResult,
    Trigger,
    assigned_source,
    authored_source,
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
    timeline_moment,
    unattributed_team_request,
)

__all__ = [
    "NODES_BATCH_SIZE",
    "FetchedBatch",
    "FetchedItem",
    "RefreshResult",
    "SourceOutcome",
    "fetch_batch",
    "open_session",
    "record_item",
    "remember_rate_limit",
    "resolve_trigger",
    "run_refresh",
]

#: Items one `nodes(ids:)` document asks for. Measured against the live API,
#: which documents none of this.
#:
#: Asking a many-node document for `HEAD_REF_FORCE_PUSHED_EVENT` alongside other
#: types makes GitHub silently drop state-event types from every node in it —
#: merges, closes and reopens among them, all or nothing per node and type.
#: Nothing in the answer admits to it: no error, `hasNextPage` false on a
#: truncated connection, and `totalCount` the unfiltered timeline total. There
#: is no tripwire to build, and a watermark that moves past entries never seen
#: buries them for good.
#:
#: The defence is the split, not the omission. `TIMELINE_PULL_REQUESTS` asks for
#: everything but force pushes and `FORCE_PUSHES` asks for those alone, both
#: over the same ids and the same window, and the two halves are folded together
#: before anything reads them — so the log records what one whole document used
#: to, and nothing about it depends on how the items were chunked.
#:
#: There are two regimes, and every size below names the one that governs it.
#:
#: A document that selects force pushes truncates, and where it starts depends
#: on the document, so no single count bounds them all: the old wide shape —
#: force pushes beside everything else — came back whole at 1061 asked entries
#: and short from 1083, and the narrow force-push-only shape came back whole at
#: 334 and short from 373. A document that selects no force pushes has never
#: been measured lossy: that shape was whole at 10 nodes, whole at 20, and whole
#: over 2000 asked entries.
#:
#: This batch size feeds both halves of the pair, so both bounds apply to it,
#: and the counts are of entries asked for rather than of nodes:
#:
#: * the main document selects no force pushes, so the clean regime bounds it —
#:   `NODES_BATCH_SIZE` × `TIMELINE_PAGE_SIZE` = 1000, inside the 2000 measured
#:   whole;
#: * the companion selects force pushes alone, so the narrow bracket bounds it —
#:   `NODES_BATCH_SIZE` × `FORCE_PUSH_PAGE_SIZE` = 250, inside the 334.
#:
#: Both products are asserted in the tests, because raising either page size
#: reintroduces mid-timeline truncation that nothing in the answer admits to.
NODES_BATCH_SIZE = 10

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
    #: What the next press does about that range, where it is not another read
    #: of the same one.
    next_press: str = ""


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
    rate_limit: Mapping[str, Any] | None = None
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
                        next_press=source.next_press,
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
    """Fetch everything the seven sources name and record what changed.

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
    run_collector = collector or RunCollector()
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
                SOURCE_ASSIGNED,
                lambda: assigned_source(client, fetch_state),
                client,
            ),
            reporter.run_source(
                SOURCE_REVIEW_REQUESTED,
                lambda: review_requested_source(client, fetch_state),
                client,
            ),
            reporter.run_source(
                SOURCE_AUTHORED,
                lambda: authored_source(client, fetch_state),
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
                    next_press=result.next_press,
                )
            )
            warnings.extend(result.warnings)
            # `error` and `incomplete` are answered differently on purpose. A
            # source that raised produced no watermarks at all. One that
            # abandoned a walk decided per stream what it had earned — a repo
            # sweep withholds the watermark for the stream it gave up on and
            # keeps the rest; a capped search writes the boundary it reached, so
            # the next press continues into older matches instead of rereading
            # what it just read. Taking what each offers is right either way:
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
            collector=run_collector,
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
    unread_recorded = len(
        {
            event.item_id
            for event in service.store.events_with_seqs(run_collector.seqs)
            if event.kind in UNREAD_RAISING_KINDS and not event.by_me
        }
    )
    rate_limit = client.rate_limit_payload()
    remember_rate_limit(service, client)

    if fatal is not None:
        reporter.publish("refresh_error", detail=fatal, rate_limit=rate_limit)
    else:
        reporter.publish(
            "refresh_done",
            detail=f"{items_recorded} items, {events_recorded} new events",
            count=events_recorded,
            unread=unread_recorded,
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


def remember_rate_limit(service: Service, client: GitHubClient) -> None:
    """Store the last reading this fetch saw, so the top bar has one to show.

    A fetch that observed nothing leaves the stored reading alone: it is the
    newest one anything knows, and no request is sent to improve on it.
    """
    observed = client.rate_limit
    if observed is not None:
        service.store.record_rate_limit(
            observed.remaining, observed.limit, observed.reset_at
        )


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
        unread: int | None = None,
        rate_limit: Mapping[str, Any] | None = None,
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
                    "unread": unread,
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
    #: True when this item has been read before, so its own watermark is where
    #: its unrecorded history starts. Decided per item, from that item's own
    #: watermark, never from the batch: a batch carries one `since`, and letting
    #: a batch-mate's full read speak for this item would make the bytes written
    #: to the log depend on how the items were chunked. What it decides is how a
    #: commit's date is read. See `translate._pushed_at`.
    windowed: bool = False
    #: True when the force-push half of a pull request's read never arrived. Half
    #: a window is not a window: the force pushes belong among the entries that
    #: came with them, so nothing here may move the watermark and the whole
    #: window is asked for again. `abandoned` carries the reason.
    unpaired: bool = False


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
    """Read state and timeline for one batch of items of one type.

    A pull request's timeline arrives in two halves — see `NODES_BATCH_SIZE` —
    and both are read here, for the same ids and the same window, so that
    everything downstream sees one timeline and cannot tell there were two
    documents. One id or ten makes no difference to any of it.

    The batch's `since` shapes the query and nothing else. What each item
    records against is its own watermark, read here per item, because the batch
    an item happened to be read in may not change what lands in the log.
    """
    query = TIMELINE_PULL_REQUESTS if item_type is ItemType.PR else TIMELINE_ISSUES
    by_node_id = {trigger.node_id: trigger for trigger in batch if trigger.node_id}
    watermarks = {
        trigger.item_id: fetch_state.get_time(item_timeline_since_key(trigger.item_id))
        for trigger in batch
    }
    since = _query_since(watermarks.values())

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
            windowed=watermarks.get(trigger.item_id) is not None,
        )
        await _follow_timeline(client, query, snapshot, since, page_info, entry)
        fetched.items.append(entry)
    fetched.missing = [
        trigger.item_id
        for node_id, trigger in by_node_id.items()
        if node_id not in answered
    ]
    if item_type is ItemType.PR:
        await _pair_force_pushes(client, fetched.items, since)
    return fetched


async def _pair_force_pushes(
    client: GitHubClient, items: Sequence[FetchedItem], since: datetime | None
) -> None:
    """Read the force pushes of every pull request the main half answered for.

    The other half of the same read: same ids, same window, folded into the same
    timeline. An item whose half did not arrive is held back whole rather than
    recorded without it — a force push is the only evidence there is that a push
    was mine when the commit behind it carries an address my account does not
    know, and a delete-only force push leaves no commit at all.
    """
    by_node_id = {entry.snapshot.node_id: entry for entry in items}
    if not by_node_id:
        return
    try:
        data = await client.graphql(
            FORCE_PUSHES,
            {"ids": list(by_node_id), "since": since.isoformat() if since else None},
        )
    except Exception as exc:  # noqa: BLE001 - a held item, not a lost batch
        for entry in items:
            _defer(
                entry,
                f"force pushes failed: {type(exc).__name__}: {describe_error(exc)}",
            )
        return

    answered: set[str] = set()
    for node in data.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        node_id = node.get("id")
        entry = by_node_id.get(node_id) if isinstance(node_id, str) else None
        if entry is None:
            continue
        answered.add(node_id)
        page, page_info = _timeline_page(node)
        found = list(page)
        error = await _follow_force_pushes(client, node_id, since, page_info, found)
        entry.timeline = _folded(entry.timeline, _inside_the_read(found, entry))
        if error is not None:
            _defer(entry, error)
    for node_id, entry in by_node_id.items():
        if node_id not in answered:
            _defer(entry, "GitHub did not return this item's force pushes")


async def _follow_force_pushes(
    client: GitHubClient,
    node_id: str,
    since: datetime | None,
    page_info: Mapping[str, object],
    found: list[Mapping[str, object]],
) -> str | None:
    """Page one item's force pushes past the batched first page.

    Rare: a window holding more than `FORCE_PUSH_PAGE_SIZE` of them is a busy
    rebase. The same document does the paging, so the cursor is spent under the
    filter it was minted under. Returns why it stopped short, or None.
    """
    pages = 0
    while page_info.get("hasNextPage"):
        pages += 1
        cursor = page_info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            return "force pushes promised a next page but named no cursor"
        if pages > _TIMELINE_MAX_PAGES:
            return (
                f"force pushes stopped after {_TIMELINE_MAX_PAGES} pages "
                "with more to read"
            )
        try:
            data = await client.graphql(
                FORCE_PUSHES,
                {
                    "ids": [node_id],
                    "since": since.isoformat() if since else None,
                    "cursor": cursor,
                },
            )
        except Exception as exc:  # noqa: BLE001 - a held item, not a lost page
            return (
                f"force push page {pages} failed: "
                f"{type(exc).__name__}: {describe_error(exc)}"
            )
        nodes = data.get("nodes") or []
        node = nodes[0] if nodes and isinstance(nodes[0], Mapping) else None
        if node is None:
            return "force push page did not come back with the item"
        page, page_info = _timeline_page(node)
        found.extend(page)
    return None


def _inside_the_read(
    found: Sequence[Mapping[str, object]], entry: FetchedItem
) -> list[Mapping[str, object]]:
    """The force pushes that fall inside the stretch the main half really read.

    The two halves page independently, so a main half that gave up part way
    covers less of the window than its companion does. Keeping a force push past
    that point would move the watermark beyond entries of other types this read
    never saw. It is left for the next refresh instead, which is what happens to
    everything else past the resume point.
    """
    if entry.abandoned is None:
        return list(found)
    limit = newest_timeline_moment(entry.timeline)
    if limit is None:
        return []
    return [
        node
        for node in found
        if (at := timeline_moment(node)) is not None and at <= limit
    ]


def _defer(entry: FetchedItem, reason: str) -> None:
    """Hold one item back for the next refresh, whole window and all.

    Rides the machinery an abandoned walk already has: `abandoned` is what says
    the shortfall out loud and what holds a closed item's source watermarks back
    so something names it again. `unpaired` is the part an abandoned walk does
    not need — its window is contiguous from the start, and this one is not.

    Both reasons are kept when the walk had already given up: the pair came
    apart as well, and reporting only the first hides half of why this item is
    being read again.
    """
    entry.unpaired = True
    entry.abandoned = (
        reason if entry.abandoned is None else f"{entry.abandoned}; {reason}"
    )


def _folded(
    entries: Sequence[Mapping[str, object]], extra: Sequence[Mapping[str, object]]
) -> list[Mapping[str, object]]:
    """Two reads of one window as the one connection would have returned them.

    A stable merge on each entry's own moment, so entries that were already
    there keep their relative order: the timeline is read in order, and one
    thing in it — whether a team-routed review request has been seen before its
    removal — depends on what came earlier.

    Sorted whether or not the companion found anything, so the order the reader
    sees never depends on whether this pull request happened to be force pushed.
    """
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    combined = [*entries, *extra]
    return sorted(combined, key=lambda node: timeline_moment(node) or epoch)


def _query_since(watermarks: Iterable[datetime | None]) -> datetime | None:
    """The `since` one batched document is sent, or None for a full read.

    The oldest watermark in the batch, and None as soon as one item has never
    been fetched — that item needs its whole history, which is the full-history
    backfill and is deliberately uncapped.

    This shapes the query alone. Reading further back than an item needs costs
    queries and records nothing new, because a re-seen event has the same natural
    key; deciding what an item *writes* from this value would instead make the
    log depend on the batch. See `FetchedItem.windowed`.
    """
    oldest: datetime | None = None
    for stored in watermarks:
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
    that single node — with the document the cursor came from, because a cursor
    names a position in one filtered connection and means nothing in another.
    `totalCount` ignores the item-type filter, so `pageInfo` is the only thing
    worth believing.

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
    instant. That ordering only settles one read; across reads the log decides,
    and the first row under a key keeps it — so a read that stopped short of the
    close moment withholds the fallback entirely. See `_close_is_settled`.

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
    events.extend(
        events_from_snapshot(
            snapshot, viewer, close_from_state=_close_is_settled(entry)
        )
    )
    # The natural key is `team_mention:<thread>`, so the event log drops a
    # repeat on its own. This filter is for the rows written before that: their
    # key carried the notification's timestamp too, so the new key does not
    # match them and the reason would arm a second time on one thread. It can
    # go once no such row can still be in a log.
    known_team_threads = {
        str(event.payload.get("thread_id"))
        for event in service.store.events_for(identity.item_id)
        if event.kind is EventKind.MENTIONED and event.payload.get("via") == "team"
    }
    events.extend(
        team_mention_event(identity, mention)
        for mention in entry.trigger.team_mentions
        if mention.thread_id not in known_team_threads
    )

    service.record_observed(
        identity, dedupe(events), service.now(), collector=collector
    )

    since_key = item_timeline_since_key(identity.item_id)
    fetch_state.set(item_node_id_key(identity.item_id), snapshot.node_id)
    fetch_state.set(item_type_key(identity.item_id), snapshot.item_type.value)

    if entry.unpaired:
        # Half the window came back, so no instant in it is a resume point: the
        # force pushes that belong among these entries were never read, and
        # anything the watermark stepped over would be buried. The window is
        # asked for again whole, and what was read stands.
        return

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


def _close_is_settled(entry: FetchedItem) -> bool:
    """Whether this read may fall back on the item's own close or merge field.

    The fallback names no actor, and it shares the natural key of the timeline
    event that does. Writing it first takes the key for good, and `by_me` then
    stays false on a close that was mine — which is the one thing that would have
    settled every answerable reason on the item.

    A read that reached the end of its window may fall back. Either the timeline
    carried the close, in which case the attributed row is already ahead of the
    fallback and wins, or it did not: the close is older than the window and
    already recorded, or the item's timeline never carried one at all. That last
    case is the only thing recording it.

    A read that gave up short of the close moment may not. The attributed event
    is in the stretch this read never got to, and it is still coming: the item
    stays derived open, so the tracked source names it on the next press, and
    that press reads the tail. A closed item's abandoned walk also holds the
    source watermarks back, so nothing steps over it either.
    """
    if entry.abandoned is None:
        return True
    moment = entry.snapshot.merged_at or entry.snapshot.closed_at
    if moment is None:
        return True
    read_to = newest_timeline_moment(entry.timeline)
    return read_to is not None and read_to >= moment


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
