"""What the Log page shows, derived from the event log.

Nothing here fetches, and nothing here writes. Two derivations:

**A run's changes.** The run record stores its own outcome and which events of
the log it wrote, and nothing about any item. So the changes are worked out by
folding each touched item twice — once without the run's events, once with them
— and comparing. The two folds are taken at the same instant and differ in
nothing but those events, so what comes out is what the run did and only that:
a done I clicked while the refresh ran, a snooze the local timer woke under it,
and a single-item fetch running beside it are all somebody else's.

A run row written before runs named their events cannot say which were its own.
Those fall back to the span, which is the best that row has.

**Clusters.** My in-tool actions and the local timer's wakes, walked straight
off the log and grouped when consecutive events of the same class fall within
the configured window. These need no run record, so they reach back over the
whole history — including everything from before runs were recorded at all.

The feed merges the two, newest first.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from .config import Config
from .evaluate import Projection, evaluate
from .events import (
    IN_TOOL_ACTION_KINDS,
    AttentionReason,
    Event,
    EventKind,
    ItemState,
)
from .runs import RunRecord
from .store import Store

__all__ = [
    "ACTIVITY_KINDS",
    "CHANGE_ORDER",
    "CLUSTER_ACTION_ORDER",
    "TIMER_KINDS",
    "ChangeGroup",
    "ChangeOutcome",
    "ClusterClass",
    "ClusterEntry",
    "ClusterLine",
    "FeedEntry",
    "FeedPage",
    "ItemChange",
    "RunEntry",
    "build_feed",
    "clusters",
    "run_changes",
]


class ChangeOutcome(StrEnum):
    """The buckets a run's changes are grouped into."""

    BECAME_ACTIVE = "became_active"
    FILED_DONE = "filed_done"
    CLOSED_OR_MERGED = "closed_or_merged"
    NEWLY_TRACKED = "newly_tracked"
    OBSERVED = "observed"


#: Group order on the page, which is the order the design document lists.
CHANGE_ORDER: tuple[ChangeOutcome, ...] = (
    ChangeOutcome.BECAME_ACTIVE,
    ChangeOutcome.FILED_DONE,
    ChangeOutcome.CLOSED_OR_MERGED,
    ChangeOutcome.NEWLY_TRACKED,
    ChangeOutcome.OBSERVED,
)

#: Observed activity worth counting on an item that did not change state, in
#: the order the count is spelled out. `github.item_metadata` is deliberately
#: absent: a title that changed is not activity.
ACTIVITY_KINDS: tuple[EventKind, ...] = (
    EventKind.COMMENT,
    EventKind.REVIEW,
    EventKind.PUSHED,
    EventKind.REVIEW_REQUESTED,
    EventKind.REVIEW_REQUEST_REMOVED,
    EventKind.ASSIGNED,
    EventKind.UNASSIGNED,
    EventKind.MENTIONED,
    EventKind.REOPENED,
    EventKind.CLOSED,
    EventKind.MERGED,
    EventKind.ITEM_CREATED,
)


@dataclass(frozen=True, slots=True)
class ItemChange:
    """One item, as the run left it against how it stood before."""

    outcome: ChangeOutcome
    item: Projection
    before: Projection | None
    #: The reasons the item carries now. What the "became active" line reads.
    reasons: tuple[AttentionReason, ...]
    #: Observed activity in the span, in `ACTIVITY_KINDS` order.
    activity: tuple[tuple[EventKind, int], ...]
    #: Who closed or merged it, when the run saw that happen.
    closed_by: str | None = None
    is_merged: bool = False
    #: The run wrote a synthetic watermark: nothing was waiting.
    filed_synthetically: bool = False


@dataclass(frozen=True, slots=True)
class ChangeGroup:
    outcome: ChangeOutcome
    changes: tuple[ItemChange, ...]

    @property
    def count(self) -> int:
        return len(self.changes)


@dataclass(frozen=True, slots=True)
class RunEntry:
    """One recorded run, with what its span did to the list."""

    run: RunRecord
    groups: tuple[ChangeGroup, ...]

    @property
    def changed(self) -> int:
        return sum(group.count for group in self.groups)

    @property
    def seen(self) -> int:
        return self.run.outcome.items_recorded

    @property
    def unchanged(self) -> int:
        return max(0, self.seen - self.changed)


class ClusterClass(StrEnum):
    """The two kinds of entry that are not a fetch."""

    ACTIONS = "actions"
    WAKES = "wakes"


#: The local timer's events. Everything else clustered is an action of mine.
TIMER_KINDS: frozenset[EventKind] = frozenset(
    {EventKind.SNOOZE_WOKE, EventKind.REMINDER_FIRED}
)

#: Order the header spells my actions out in.
CLUSTER_ACTION_ORDER: tuple[EventKind, ...] = (
    EventKind.MARKED_DONE,
    EventKind.PRIORITY_CHANGED,
    EventKind.SNOOZED,
    EventKind.REMINDER_SET,
    EventKind.REMINDER_CANCELLED,
    EventKind.MADE_ACTIVE,
    EventKind.ITEM_ADDED,
)

_CLUSTER_ORDER: dict[ClusterClass, tuple[EventKind, ...]] = {
    ClusterClass.ACTIONS: CLUSTER_ACTION_ORDER,
    ClusterClass.WAKES: (EventKind.SNOOZE_WOKE, EventKind.REMINDER_FIRED),
}


@dataclass(frozen=True, slots=True)
class ClusterLine:
    """One event in a cluster, with the item it happened to."""

    event: Event
    item: Projection | None

    @property
    def item_id(self) -> str:
        return self.event.item_id


@dataclass(frozen=True, slots=True)
class ClusterEntry:
    """A burst of my actions, or of the timer's wakes."""

    cluster: ClusterClass
    started_at: datetime
    finished_at: datetime
    lines: tuple[ClusterLine, ...]
    #: How many of each kind, in the class's display order.
    counts: tuple[tuple[EventKind, int], ...]

    @property
    def spans_time(self) -> bool:
        return self.finished_at > self.started_at


@dataclass(frozen=True, slots=True)
class FeedEntry:
    """One row of the merged feed. Exactly one of `run` and `cluster` is set."""

    at: datetime
    order: int
    run: RunEntry | None = None
    cluster: ClusterEntry | None = None

    @property
    def is_run(self) -> bool:
        return self.run is not None


@dataclass(frozen=True, slots=True)
class FeedPage:
    entries: tuple[FeedEntry, ...]
    #: Offset for the "Older" link, or None when this page reaches the end.
    older_offset: int | None
    total: int


# --- a run's changes ----------------------------------------------------------


def run_changes(
    store: Store, config: Config, record: RunRecord
) -> tuple[ChangeGroup, ...]:
    """What one run did to the list, folded fresh from the log.

    A run that wrote nothing has no changes, which is the whole of the "nothing
    changed" case: there is no stored claim to disagree with.

    Both folds are taken at `finished_at`. Evaluation is a function of the clock
    as well as the log — a snooze wakes and a reminder fires the moment their
    instant passes — so folding the two boundaries at two different instants
    would credit the run with a timer that came due while it happened to be
    running. One instant, two event sets, and the difference is the run's.
    """
    own_by_item = _run_events_by_item(store, record)
    legacy = record.event_seqs is None
    buckets: dict[ChangeOutcome, list[ItemChange]] = {
        outcome: [] for outcome in CHANGE_ORDER
    }
    for item_id, own_events in own_by_item.items():
        identity = store.get_item(item_id)
        if identity is None:  # pragma: no cover - a run cannot write an unknown item
            continue
        events = store.events_for(item_id)
        before_events = [
            e for e in events if e.seq is not None and e.seq <= record.seq_from
        ]
        if legacy:
            after_events = [
                e for e in events if e.seq is not None and e.seq <= record.seq_to
            ]
        else:
            after_events = [*before_events, *own_events]
        before = (
            evaluate(identity, before_events, config, record.finished_at)
            if before_events
            else None
        )
        after = evaluate(identity, after_events, config, record.finished_at)
        change = _classify(before, after, own_events)
        buckets[change.outcome].append(change)
    return tuple(
        ChangeGroup(outcome, tuple(buckets[outcome]))
        for outcome in CHANGE_ORDER
        if buckets[outcome]
    )


def _run_events_by_item(store: Store, record: RunRecord) -> dict[str, list[Event]]:
    """The run's own writes, grouped by item and in log order.

    Only what the fetch itself wrote: observed GitHub activity, and the
    synthetic watermark the tool writes for an item that turned out to need
    nothing. The record names them, so nothing else that landed while the run
    was in flight can be mistaken for them.

    A record that names none of its events is one written before runs did, and
    the span is all it has. The kind filter is what stands in for the naming
    there — it is the reason my own clicks did not read as the run's before.
    """
    if record.event_seqs is None:
        source = store.events_in_span(record.seq_from, record.seq_to)
    else:
        source = store.events_with_seqs(record.event_seqs)
    grouped: dict[str, list[Event]] = {}
    for event in source:
        if not (event.kind.is_github or event.kind is EventKind.SYNTHETIC_DONE):
            continue
        grouped.setdefault(event.item_id, []).append(event)
    return grouped


def _classify(
    before: Projection | None, after: Projection, span: Sequence[Event]
) -> ItemChange:
    """Put one item in a bucket, and gather what its line says.

    The order is what settles the overlaps: closing an item also files it done,
    and an item this run met for the first time was not "filed" by it.
    """
    synthetic = any(event.kind is EventKind.SYNTHETIC_DONE for event in span)
    closer = next(
        (
            event
            for event in reversed(span)
            if event.kind in (EventKind.CLOSED, EventKind.MERGED)
        ),
        None,
    )

    if after.state is ItemState.ACTIVE and (
        before is None or before.state is ItemState.DONE
    ):
        outcome = ChangeOutcome.BECAME_ACTIVE
    elif before is not None and before.is_open and not after.is_open:
        outcome = ChangeOutcome.CLOSED_OR_MERGED
    elif before is None:
        outcome = ChangeOutcome.NEWLY_TRACKED
    elif after.state is ItemState.DONE and (
        before.state is ItemState.ACTIVE or synthetic
    ):
        outcome = ChangeOutcome.FILED_DONE
    else:
        outcome = ChangeOutcome.OBSERVED

    return ItemChange(
        outcome=outcome,
        item=after,
        before=before,
        reasons=after.reasons,
        activity=_activity(span),
        closed_by=closer.actor if closer is not None else None,
        is_merged=after.is_merged,
        filed_synthetically=synthetic,
    )


def _activity(span: Iterable[Event]) -> tuple[tuple[EventKind, int], ...]:
    counts: dict[EventKind, int] = {}
    for event in span:
        if event.kind in ACTIVITY_KINDS:
            counts[event.kind] = counts.get(event.kind, 0) + 1
    return tuple((kind, counts[kind]) for kind in ACTIVITY_KINDS if kind in counts)


# --- clusters -----------------------------------------------------------------


def _cluster_class(kind: EventKind) -> ClusterClass | None:
    if kind in TIMER_KINDS:
        return ClusterClass.WAKES
    if kind in IN_TOOL_ACTION_KINDS:
        return ClusterClass.ACTIONS
    return None


def clusters(
    events: Sequence[Event],
    window: timedelta,
    projections: Mapping[str, Projection] | None = None,
) -> list[ClusterEntry]:
    """Group my actions and the timer's wakes into bursts.

    `events` must be in log order. A run of consecutive events of the same
    class joins one entry for as long as each is within `window` of the one
    before it, so a steady stream of clicks stays one entry however long it
    lasts, and a gap starts a new one.
    """
    out: list[ClusterEntry] = []
    pending: tuple[ClusterClass, list[Event]] | None = None

    for event in events:
        found = _cluster_class(event.kind)
        if found is None:
            continue
        if pending is not None:
            cluster, batch = pending
            if (
                found is cluster
                and event.occurred_at - batch[-1].occurred_at <= window
            ):
                batch.append(event)
                continue
            out.append(_cluster(cluster, batch, projections))
        pending = (found, [event])
    if pending is not None:
        out.append(_cluster(pending[0], pending[1], projections))
    return out


def _cluster(
    cluster: ClusterClass,
    events: Sequence[Event],
    projections: Mapping[str, Projection] | None,
) -> ClusterEntry:
    lookup = projections or {}
    counts: dict[EventKind, int] = {}
    for event in events:
        counts[event.kind] = counts.get(event.kind, 0) + 1
    order = _CLUSTER_ORDER[cluster]
    return ClusterEntry(
        cluster=cluster,
        started_at=events[0].occurred_at,
        finished_at=events[-1].occurred_at,
        lines=tuple(
            ClusterLine(event=event, item=lookup.get(event.item_id))
            for event in events
        ),
        counts=tuple((kind, counts[kind]) for kind in order if kind in counts),
    )


# --- the merged feed ----------------------------------------------------------


def build_feed(
    store: Store,
    config: Config,
    *,
    window: timedelta,
    projections: Mapping[str, Projection] | None = None,
    offset: int = 0,
    limit: int = 50,
) -> FeedPage:
    """Runs and clusters in one list, newest first, one page at a time.

    Both halves are derived, so the whole feed is ordered before it is sliced —
    the honest way to page a merged list whose two halves are ordered
    independently. Only the ordering needs every entry, though: a run row carries
    its own instant, so the folding that works out what a run did to the list
    happens after the slice, for the handful of runs the page actually shows.
    """
    keyed: list[tuple[datetime, int, RunRecord | None, ClusterEntry | None]] = [
        (record.started_at, record.seq_to, record, None) for record in store.runs()
    ]
    keyed.extend(
        (cluster.started_at, cluster.lines[-1].event.seq or 0, None, cluster)
        for cluster in clusters(store.all_events(), window, projections)
    )
    keyed.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)

    start = max(0, offset)
    page = keyed[start : start + limit]
    older = start + limit if start + limit < len(keyed) else None
    entries = tuple(
        FeedEntry(
            at=at,
            order=order,
            run=RunEntry(run=record, groups=run_changes(store, config, record)),
        )
        if record is not None
        else FeedEntry(at=at, order=order, cluster=cluster)
        for at, order, record, cluster in page
    )
    return FeedPage(entries=entries, older_offset=older, total=len(keyed))
