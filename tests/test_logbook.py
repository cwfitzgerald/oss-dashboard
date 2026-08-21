"""Run records and the Log page's derivations.

The run row holds its own outcome and the exact events of the log it wrote, and
nothing about any item. Everything shown about items is re-derived here, so
these tests do the work through `Service.record_observed` with the run's own
collector, rather than asserting against a stored claim.
"""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta

import pytest

from oss_dashboard import store as store_module

from oss_dashboard.config import Config
from oss_dashboard.events import Event, EventKind, ItemIdentity, ItemType, tool_event
from oss_dashboard.logbook import ChangeOutcome, ClusterClass, build_feed, clusters, run_changes
from oss_dashboard.runs import (
    RunCollector,
    RunKind,
    RunOutcome,
    RunRecord,
    begin_run,
    finish_run,
)
from oss_dashboard.service import Service
from oss_dashboard.store import Store

from conftest import at, ev, pr

WINDOW = timedelta(minutes=10)


# --- helpers ------------------------------------------------------------------


def observe(
    service: Service,
    identity: ItemIdentity,
    events: list[Event],
    when: datetime,
    collector: RunCollector | None = None,
) -> None:
    service.record_observed(identity, events, when, collector=collector)


def run(
    store: Store,
    work,
    *,
    kind: RunKind = RunKind.REFRESH,
    outcome: RunOutcome | None = None,
    started: datetime | None = None,
    finished: datetime | None = None,
) -> RunRecord:
    """Register a run, do its work with its own collector, and record it.

    `work` is handed the collector, which is how a fetch learns which run it is
    part of. Anything done without it is not the run's, which is exactly the
    distinction these tests are about.
    """
    start = begin_run(store, kind)
    work(start.collector)
    return finish_run(
        store,
        start,
        viewer="me",
        outcome=outcome or RunOutcome(),
        started_at=started or at(hours=1),
        finished_at=finished or at(hours=1, seconds=20),
    )


def buckets(
    store: Store, config: Config, record: RunRecord
) -> dict[ChangeOutcome, list]:
    return {group.outcome: list(group.changes) for group in run_changes(store, config, record)}


def created(identity: ItemIdentity, when: datetime, **payload: object) -> Event:
    return ev(
        identity,
        EventKind.ITEM_CREATED,
        when,
        actor="alice",
        title=payload.pop("title", "A title"),
        **payload,
    )


# --- recording ----------------------------------------------------------------


def test_a_successful_run_records_the_span_it_wrote(
    store: Store, service: Service
) -> None:
    item = pr(1)
    store.ensure_item(item)
    before = store.max_event_seq()

    record = run(
        store,
        lambda c: observe(service, item, [created(item, at())], at(hours=1), c),
        outcome=RunOutcome(items_seen=3, items_recorded=3),
    )

    assert record.kind is RunKind.REFRESH
    assert record.seq_from == before
    assert record.seq_to == store.max_event_seq()
    assert record.wrote_events
    assert record.ok
    assert record.outcome.items_recorded == 3
    assert store.get_run(record.run_id) == record


def test_a_failed_run_is_still_a_row(store: Store) -> None:
    record = run(store, lambda _collector: None, outcome=RunOutcome(error="bad credentials"))

    assert not record.ok
    assert record.outcome.error == "bad credentials"
    assert store.runs() == [record]


def test_a_single_item_fetch_is_recorded_as_a_run(
    store: Store, service: Service
) -> None:
    item = pr(7)
    store.ensure_item(item)
    record = run(
        store,
        lambda c: observe(service, item, [created(item, at())], at(hours=1), c),
        kind=RunKind.ITEM_FETCH,
        outcome=RunOutcome(items_seen=1, items_recorded=1, item_id=item.item_id),
    )

    assert record.kind is RunKind.ITEM_FETCH
    assert record.outcome.item_id == item.item_id


def test_a_stored_count_reads_back_as_a_number() -> None:
    """A payload may hold a count as text; the instant stays the text it was
    written as."""
    outcome = RunOutcome.from_payload(
        {
            "rate_limit": {
                "remaining": "4990",
                "limit": 5000,
                "reset_at": "2026-08-20T12:00:00+00:00",
            }
        }
    )

    assert outcome.rate_limit == {
        "remaining": 4990,
        "limit": 5000,
        "reset_at": "2026-08-20T12:00:00+00:00",
    }


def test_a_run_that_wrote_nothing_is_still_a_row(store: Store) -> None:
    """A gap in the Log would be indistinguishable from a refresh nobody pressed."""
    record = run(store, lambda _collector: None, outcome=RunOutcome(items_recorded=44))

    assert store.run_count() == 1
    assert not record.wrote_events
    assert record.seq_from == record.seq_to


def test_a_repeated_run_that_changed_nothing_derives_no_changes(
    store: Store, service: Service, config: Config
) -> None:
    """Repeating a refresh changes nothing beyond what changed on GitHub."""
    item = pr(1)
    store.ensure_item(item)
    events = [created(item, at())]
    observe(service, item, events, at(hours=1))

    record = run(store, lambda c: observe(service, item, events, at(hours=2), c))

    assert not record.wrote_events
    assert run_changes(store, config, record) == ()


def test_a_run_row_is_only_ever_inserted() -> None:
    """Append-only by construction: no statement in the store touches one again.

    Enforced by reading the module, because there is nothing in SQLite that
    stops the next edit adding one.
    """
    text = inspect.getsource(store_module).lower()
    assert "delete from" not in text
    assert "update refresh_runs" not in text
    assert "insert into refresh_runs" in text


def test_runs_come_back_newest_first(store: Store) -> None:
    older = run(store, lambda _collector: None, started=at(hours=1), finished=at(hours=1, seconds=1))
    newer = run(store, lambda _collector: None, started=at(hours=5), finished=at(hours=5, seconds=1))

    assert [record.run_id for record in store.runs()] == [newer.run_id, older.run_id]


# --- the span, and what belongs to the run ------------------------------------


def test_an_action_taken_during_a_run_is_not_one_of_its_changes(
    store: Store, service: Service, config: Config
) -> None:
    """A click that lands inside the span is mine, not the refresh's."""
    fetched, clicked = pr(1), pr(2)
    store.ensure_item(fetched)
    store.ensure_item(clicked)
    observe(service, clicked, [created(clicked, at())], at(minutes=1))

    def work(collector: RunCollector) -> None:
        observe(service, fetched, [created(fetched, at())], at(hours=1), collector)
        # Mine, not the run's: it goes through no collector, so nothing about it
        # can reach the run record.
        service.mark_done(clicked.item_id, at(hours=1, seconds=5))

    record = run(store, work)

    changed = {
        change.item.item_id
        for group in run_changes(store, config, record)
        for change in group.changes
    }
    assert changed == {fetched.item_id}


def touched(store: Store, config: Config, record: RunRecord) -> set[str]:
    return {
        change.item.item_id
        for group in run_changes(store, config, record)
        for change in group.changes
    }


def test_a_done_i_pressed_mid_run_is_not_the_run_filing_the_item(
    store: Store, service: Service, config: Config
) -> None:
    """The click lands on the very item the run was reading, and is still mine.

    The run's fold sees only the events the run wrote, so `tool.marked_done` is
    not in it and the item does not read as "filed done" by the refresh.
    """
    item = pr(3)
    store.ensure_item(item)
    observe(
        service,
        item,
        [
            created(item, at()),
            ev(item, EventKind.REVIEW_REQUESTED, at(minutes=5), actor="alice"),
        ],
        at(minutes=10),
    )

    def work(collector: RunCollector) -> None:
        observe(
            service,
            item,
            [ev(item, EventKind.COMMENT, at(hours=1), actor="bob")],
            at(hours=1, seconds=2),
            collector,
        )
        service.mark_done(item.item_id, at(hours=1, seconds=5))

    record = run(store, work)

    found = buckets(store, config, record)
    assert list(found) == [ChangeOutcome.OBSERVED]
    assert dict(found[ChangeOutcome.OBSERVED][0].activity) == {EventKind.COMMENT: 1}
    # It is mine, so it reads as mine: one line in my cluster.
    lines = [
        line
        for entry in clusters(store.all_events(), WINDOW)
        if entry.cluster is ClusterClass.ACTIONS
        for line in entry.lines
    ]
    assert [line.event.kind for line in lines] == [EventKind.MARKED_DONE]


def test_a_wake_that_came_due_inside_the_run_is_not_the_runs_doing(
    store: Store, service: Service, config: Config
) -> None:
    """Evaluation moves with the clock as well as the log.

    A snooze whose instant falls between the run's start and its finish would
    otherwise show up as the run bringing the item back, because the two folds
    were taken at two different moments. They are taken at one.
    """
    item = pr(4)
    store.ensure_item(item)
    observe(
        service,
        item,
        [
            created(item, at()),
            ev(item, EventKind.REVIEW_REQUESTED, at(minutes=5), actor="alice"),
        ],
        at(minutes=10),
    )
    service.snooze(item.item_id, at(hours=1, seconds=10), now=at(minutes=20))

    def work(collector: RunCollector) -> None:
        observe(
            service,
            item,
            [ev(item, EventKind.COMMENT, at(hours=1), actor="bob")],
            at(hours=1, seconds=2),
            collector,
        )
        # The local timer, firing under the run. Nothing to do with it.
        service.process_due_wakes(at(hours=1, seconds=15))

    record = run(store, work)

    found = buckets(store, config, record)
    assert list(found) == [ChangeOutcome.OBSERVED]


def test_two_runs_in_flight_at_once_attribute_their_own_items(
    store: Store, service: Service, config: Config
) -> None:
    """A refresh and the fetch behind an add, overlapping on the same loop.

    Their spans interleave, so a span cannot separate them. Their collectors
    can, and neither run has to wait for the other.
    """
    swept, added = pr(5), pr(6)
    store.ensure_item(swept)
    store.ensure_item(added)

    refresh = begin_run(store, RunKind.REFRESH)
    fetch = begin_run(store, RunKind.ITEM_FETCH)
    observe(service, swept, [created(swept, at())], at(hours=1), refresh.collector)
    observe(service, added, [created(added, at())], at(hours=1), fetch.collector)
    observe(
        service,
        swept,
        [ev(swept, EventKind.REVIEW_REQUESTED, at(minutes=30), actor="alice")],
        at(hours=1),
        refresh.collector,
    )

    fetch_record = finish_run(
        store,
        fetch,
        outcome=RunOutcome(items_recorded=1, item_id=added.item_id),
        started_at=at(hours=1),
        finished_at=at(hours=1, seconds=4),
    )
    refresh_record = finish_run(
        store,
        refresh,
        outcome=RunOutcome(items_recorded=1),
        started_at=at(hours=1),
        finished_at=at(hours=1, seconds=9),
    )

    assert touched(store, config, refresh_record) == {swept.item_id}
    assert touched(store, config, fetch_record) == {added.item_id}


def test_a_run_recorded_before_events_were_named_falls_back_to_its_span(
    store: Store, service: Service, config: Config
) -> None:
    """An old row cannot say which events were its own; the span is all it has."""
    item = pr(8)
    store.ensure_item(item)
    before = store.max_event_seq()
    observe(service, item, [created(item, at())], at(hours=1))

    record = store.record_run(
        RunRecord(
            run_id="legacy",
            kind=RunKind.REFRESH,
            started_at=at(hours=1),
            finished_at=at(hours=1, seconds=20),
            seq_from=before,
            seq_to=store.max_event_seq(),
            event_seqs=None,
        )
    )

    assert store.get_run("legacy").event_seqs is None
    assert touched(store, config, store.get_run("legacy")) == {item.item_id}
    assert record.wrote_events


def test_the_clicked_item_shows_up_as_a_cluster_instead(
    store: Store, service: Service
) -> None:
    item = pr(2)
    store.ensure_item(item)
    service.mark_done(item.item_id, at(hours=1, seconds=5))

    entries = clusters(store.all_events(), WINDOW)

    assert [entry.cluster for entry in entries] == [ClusterClass.ACTIONS]
    assert entries[0].lines[0].event.kind is EventKind.MARKED_DONE


# --- the bucketer -------------------------------------------------------------


def test_an_item_the_run_met_for_the_first_time_reads_as_newly_tracked(
    store: Store, service: Service, config: Config
) -> None:
    item = pr(1)
    store.ensure_item(item)
    record = run(store, lambda c: observe(service, item, [created(item, at())], at(hours=1), c))

    found = buckets(store, config, record)
    assert list(found) == [ChangeOutcome.NEWLY_TRACKED]
    assert found[ChangeOutcome.NEWLY_TRACKED][0].item.item_id == item.item_id


def test_an_item_that_came_back_reads_as_became_active(
    store: Store, service: Service, config: Config
) -> None:
    item = pr(1)
    store.ensure_item(item)
    observe(service, item, [created(item, at())], at(hours=1))

    def work(collector: RunCollector) -> None:
        observe(
            service,
            item,
            [ev(item, EventKind.REVIEW_REQUESTED, at(hours=2), actor="alice")],
            at(hours=3),
            collector,
        )

    record = run(store, work, started=at(hours=3), finished=at(hours=3, seconds=9))

    found = buckets(store, config, record)
    assert list(found) == [ChangeOutcome.BECAME_ACTIVE]
    change = found[ChangeOutcome.BECAME_ACTIVE][0]
    assert [reason.value for reason in change.reasons] == ["review_requested"]


def test_an_item_the_run_settled_reads_as_filed_done(
    store: Store, service: Service, config: Config
) -> None:
    """A trigger the same batch answers: the run wrote the synthetic watermark."""
    item = pr(1)
    store.ensure_item(item)
    observe(service, item, [created(item, at())], at(hours=1))

    def work(collector: RunCollector) -> None:
        observe(
            service,
            item,
            [
                ev(item, EventKind.MENTIONED, at(hours=2), actor="alice"),
                ev(item, EventKind.COMMENT, at(hours=2, minutes=5), by_me=True),
            ],
            at(hours=3),
            collector,
        )

    record = run(store, work, started=at(hours=3), finished=at(hours=3, seconds=9))

    found = buckets(store, config, record)
    assert list(found) == [ChangeOutcome.FILED_DONE]
    assert found[ChangeOutcome.FILED_DONE][0].filed_synthetically


def test_an_item_that_merged_reads_as_closed_or_merged(
    store: Store, service: Service, config: Config
) -> None:
    item = pr(1)
    store.ensure_item(item)
    observe(
        service,
        item,
        [
            created(item, at()),
            ev(item, EventKind.REVIEW_REQUESTED, at(minutes=5), actor="alice"),
        ],
        at(hours=1),
    )

    def work(collector: RunCollector) -> None:
        observe(
            service,
            item,
            [ev(item, EventKind.MERGED, at(hours=2), actor="cwfitzgerald")],
            at(hours=3),
            collector,
        )

    record = run(store, work, started=at(hours=3), finished=at(hours=3, seconds=9))

    found = buckets(store, config, record)
    assert list(found) == [ChangeOutcome.CLOSED_OR_MERGED]
    change = found[ChangeOutcome.CLOSED_OR_MERGED][0]
    assert change.is_merged
    assert change.closed_by == "cwfitzgerald"


def test_activity_that_moved_nothing_reads_as_observed(
    store: Store, service: Service, config: Config
) -> None:
    item = pr(1)
    store.ensure_item(item)
    # Already on the list, so the run's activity adds reasons but no transition.
    observe(
        service,
        item,
        [
            created(item, at()),
            ev(item, EventKind.REVIEW_REQUESTED, at(minutes=30), actor="alice"),
        ],
        at(hours=1),
    )

    def work(collector: RunCollector) -> None:
        observe(
            service,
            item,
            [
                ev(item, EventKind.COMMENT, at(hours=2), actor="alice"),
                ev(item, EventKind.COMMENT, at(hours=2, minutes=1), actor="bob"),
                ev(item, EventKind.PUSHED, at(hours=2, minutes=2), actor="alice"),
            ],
            at(hours=3),
            collector,
        )

    record = run(store, work, started=at(hours=3), finished=at(hours=3, seconds=9))

    found = buckets(store, config, record)
    assert list(found) == [ChangeOutcome.OBSERVED]
    change = found[ChangeOutcome.OBSERVED][0]
    assert dict(change.activity) == {EventKind.COMMENT: 2, EventKind.PUSHED: 1}


# --- clusters -----------------------------------------------------------------


def actions(store: Store, item: ItemIdentity, *pairs: tuple[EventKind, datetime]) -> None:
    for kind, when in pairs:
        store.append(tool_event(item, kind, when))


def test_actions_within_the_window_are_one_entry(store: Store) -> None:
    item = pr(1)
    store.ensure_item(item)
    actions(
        store,
        item,
        (EventKind.MARKED_DONE, at(minutes=0)),
        (EventKind.PRIORITY_CHANGED, at(minutes=4)),
        (EventKind.SNOOZED, at(minutes=9)),
    )

    entries = clusters(store.all_events(), WINDOW)

    assert len(entries) == 1
    assert entries[0].started_at == at(minutes=0)
    assert entries[0].finished_at == at(minutes=9)
    assert len(entries[0].lines) == 3


def test_a_gap_wider_than_the_window_starts_a_new_entry(store: Store) -> None:
    item = pr(1)
    store.ensure_item(item)
    actions(
        store,
        item,
        (EventKind.MARKED_DONE, at(minutes=0)),
        (EventKind.MARKED_DONE, at(minutes=11)),
    )

    entries = clusters(store.all_events(), WINDOW)

    assert len(entries) == 2
    assert [len(entry.lines) for entry in entries] == [1, 1]


def test_a_steady_stream_stays_one_entry_however_long_it_runs(store: Store) -> None:
    """The window is between neighbours, not across the whole burst."""
    item = pr(1)
    store.ensure_item(item)
    actions(
        store,
        item,
        *((EventKind.MARKED_DONE, at(minutes=step * 9)) for step in range(5)),
    )

    entries = clusters(store.all_events(), WINDOW)

    assert len(entries) == 1
    assert entries[0].finished_at - entries[0].started_at == timedelta(minutes=36)


def test_my_actions_and_the_timers_wakes_never_share_an_entry(store: Store) -> None:
    item = pr(1)
    store.ensure_item(item)
    actions(
        store,
        item,
        (EventKind.MARKED_DONE, at(minutes=0)),
        (EventKind.SNOOZE_WOKE, at(minutes=1)),
        (EventKind.REMINDER_FIRED, at(minutes=2)),
        (EventKind.PRIORITY_CHANGED, at(minutes=3)),
    )

    entries = clusters(store.all_events(), WINDOW)

    assert [entry.cluster for entry in entries] == [
        ClusterClass.ACTIONS,
        ClusterClass.WAKES,
        ClusterClass.ACTIONS,
    ]
    assert [len(entry.lines) for entry in entries] == [1, 2, 1]


def test_a_cluster_counts_its_kinds_and_lists_a_line_per_item(
    store: Store, service: Service
) -> None:
    first, second = pr(1), pr(2)
    store.ensure_item(first)
    store.ensure_item(second)
    service.mark_done(first.item_id, at(minutes=0))
    service.mark_done(second.item_id, at(minutes=1))
    # Reprioritizing a done item reactivates it, so this is two acts.
    service.set_priority(first.item_id, "high", at(minutes=2))

    projections = {p.item_id: p for p in service.projections()}
    entry = clusters(store.all_events(), WINDOW, projections)[0]

    assert dict(entry.counts) == {
        EventKind.MARKED_DONE: 2,
        EventKind.MADE_ACTIVE: 1,
        EventKind.PRIORITY_CHANGED: 1,
    }
    assert [line.item_id for line in entry.lines] == [
        first.item_id,
        second.item_id,
        first.item_id,
        first.item_id,
    ]
    assert all(line.item is not None for line in entry.lines)


def test_clusters_reach_back_before_any_run_was_recorded(store: Store) -> None:
    """They derive from the log, so they cover history runs cannot."""
    item = pr(1)
    store.ensure_item(item)
    actions(store, item, (EventKind.MARKED_DONE, at(days=-400)))

    assert store.run_count() == 0
    assert len(clusters(store.all_events(), WINDOW)) == 1


def test_a_zero_window_gives_every_action_its_own_entry(store: Store) -> None:
    item = pr(1)
    store.ensure_item(item)
    actions(
        store,
        item,
        (EventKind.MARKED_DONE, at(minutes=0)),
        (EventKind.MARKED_DONE, at(minutes=0, seconds=1)),
    )

    assert len(clusters(store.all_events(), timedelta(0))) == 2


# --- the feed -----------------------------------------------------------------


def test_the_feed_merges_runs_and_clusters_newest_first(
    store: Store, service: Service, config: Config
) -> None:
    item = pr(1)
    store.ensure_item(item)
    run(store, lambda _collector: None, started=at(hours=1), finished=at(hours=1, seconds=2))
    service.mark_done(item.item_id, at(hours=2))
    run(store, lambda _collector: None, started=at(hours=3), finished=at(hours=3, seconds=2))

    page = build_feed(store, config, window=WINDOW)

    assert [entry.is_run for entry in page.entries] == [True, False, True]
    assert page.older_offset is None
    assert page.total == 3


def test_the_feed_pages_with_an_older_offset(store: Store, config: Config) -> None:
    for hour in range(5):
        run(
            store,
            lambda _collector: None,
            started=at(hours=hour),
            finished=at(hours=hour, seconds=1),
        )

    first = build_feed(store, config, window=WINDOW, limit=2)
    assert len(first.entries) == 2
    assert first.older_offset == 2

    last = build_feed(store, config, window=WINDOW, limit=2, offset=4)
    assert len(last.entries) == 1
    assert last.older_offset is None


@pytest.mark.parametrize("item_type", [ItemType.PR, ItemType.ISSUE])
def test_a_run_entry_counts_what_it_changed_against_what_it_saw(
    store: Store, service: Service, config: Config, item_type: ItemType
) -> None:
    item = ItemIdentity.for_github("gfx-rs", "wgpu", 42, item_type)
    store.ensure_item(item)
    run(
        store,
        lambda c: observe(service, item, [created(item, at())], at(hours=1), c),
        outcome=RunOutcome(items_seen=40, items_recorded=40),
    )

    page = build_feed(store, config, window=WINDOW)
    entry = page.entries[0].run
    assert entry is not None
    assert entry.changed == 1
    assert entry.seen == 40
    assert entry.unchanged == 39
