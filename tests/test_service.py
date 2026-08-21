from __future__ import annotations

import asyncio
import sqlite3
from datetime import timedelta

import pytest
from conftest import at, ev, issue, pr

from oss_dashboard.bus import Bus
from oss_dashboard.config import Config, PriorityLevel
from oss_dashboard.events import (
    AttentionReason,
    Event,
    EventKind,
    ItemState,
    ItemType,
    RepoKind,
    ReviewDecision,
)
from oss_dashboard.routing import GitHubRef
from oss_dashboard.service import (
    Filters,
    GroupKey,
    Service,
    SnoozeFilter,
    SortKey,
    WakeKind,
)
from oss_dashboard.snooze import OffsetPreset, OffsetUnit
from oss_dashboard.store import Store

# --- in-tool actions ---------------------------------------------------------


def test_add_and_complete_a_manual_todo(service: Service) -> None:
    added = service.add_manual_item("write the changelog", now=at(hours=1))
    assert added.state is ItemState.ACTIVE
    assert added.reasons == (AttentionReason.MANUALLY_ADDED,)
    assert added.text == "write the changelog"
    assert added.item_type is ItemType.TODO
    assert added.repo_kind is RepoKind.TODO

    done = service.mark_done(added.item_id, now=at(hours=2))
    assert done.state is ItemState.DONE
    assert done.archive_sort_at == at(hours=2)


def test_add_a_github_item_by_reference(service: Service) -> None:
    result = service.add_github_item(GitHubRef("gfx-rs", "wgpu", 2345), now=at(hours=1))
    assert result.item_id == "gh:gfx-rs/wgpu#2345"
    assert result.state is ItemState.ACTIVE
    assert result.repo_kind is RepoKind.SHARED
    assert result.item_type is None  # not fetched yet


def test_priority_change_and_reactivation(service: Service) -> None:
    """Reactivating takes the done back, so the priority it was filed at stands."""
    item = service.add_manual_item("do the thing", now=at(hours=1))
    service.set_priority(item.item_id, "high", now=at(hours=2))
    assert service.projection(item.item_id).priority == "high"

    service.mark_done(item.item_id, now=at(hours=3))
    revived = service.make_active(item.item_id, now=at(hours=4))
    assert revived.state is ItemState.ACTIVE
    assert revived.priority == "high"
    # The manual add was never answered, so it is what the item comes back on.
    assert revived.reasons == (AttentionReason.MANUALLY_ADDED,)
    assert revived.waiting_since == at(hours=1)
    assert revived.dismissal_watermark is None

    # The events are still in the log; only the fold reads past the done.
    assert [e.kind for e in service.history(item.item_id)] == [
        EventKind.ITEM_ADDED,
        EventKind.PRIORITY_CHANGED,
        EventKind.MARKED_DONE,
        EventKind.MADE_ACTIVE,
    ]


def test_a_priority_change_on_a_done_item_makes_it_active_at_that_level(
    service: Service,
) -> None:
    """A priority change is a triage act, and triage belongs on the list, so it
    rescinds the done first — the same rescind Reactivate writes."""
    item = service.add_manual_item("do the thing", now=at(hours=1))
    service.mark_done(item.item_id, now=at(hours=2))

    moved = service.set_priority(item.item_id, "high", now=at(hours=3))
    assert moved.state is ItemState.ACTIVE
    assert moved.priority == "high"
    assert moved.dismissal_watermark is None
    assert [e.kind for e in service.history(item.item_id)] == [
        EventKind.ITEM_ADDED,
        EventKind.MARKED_DONE,
        EventKind.MADE_ACTIVE,
        EventKind.PRIORITY_CHANGED,
    ]


def test_a_priority_change_on_an_active_item_writes_only_itself(
    service: Service,
) -> None:
    item = service.add_manual_item("do the thing", now=at(hours=1))
    service.set_priority(item.item_id, "high", now=at(hours=2))
    assert [e.kind for e in service.history(item.item_id)] == [
        EventKind.ITEM_ADDED,
        EventKind.PRIORITY_CHANGED,
    ]


def test_history_is_the_event_log(service: Service) -> None:
    item = service.add_manual_item("x", now=at(hours=1))
    service.set_priority(item.item_id, "low", now=at(hours=2))
    service.mark_done(item.item_id, now=at(hours=3))
    kinds = [event.kind for event in service.history(item.item_id)]
    assert kinds == [
        EventKind.ITEM_ADDED,
        EventKind.PRIORITY_CHANGED,
        EventKind.MARKED_DONE,
    ]


# --- observed activity -------------------------------------------------------


def test_recording_the_same_observations_twice_changes_nothing(
    service: Service,
) -> None:
    item = pr(100)
    observations = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="n1"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice", key="n2"),
    ]
    first = service.record_observed(item, observations, now=at(hours=2))
    before = service.store.event_count()

    second = service.record_observed(item, list(observations), now=at(hours=3))
    assert service.store.event_count() == before
    assert first.reasons == second.reasons
    assert first.waiting_since == second.waiting_since


def test_an_item_needing_nothing_gets_a_synthetic_watermark(service: Service) -> None:
    item = pr(101)
    result = service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="c1")],
        now=at(hours=2),
    )
    assert result.state is ItemState.DONE
    assert result.dismissal_watermark == at(hours=2)
    assert any(
        e.kind is EventKind.SYNTHETIC_DONE for e in service.history(item.item_id)
    )

    # A second refresh writes no second synthetic watermark.
    count = service.store.event_count()
    service.record_observed(item, [], now=at(hours=5))
    assert service.store.event_count() == count


def test_an_active_item_gets_no_synthetic_watermark(service: Service) -> None:
    item = pr(102)
    result = service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="d1"),
            ev(item, EventKind.MENTIONED, at(hours=1), actor="alice", key="d2"),
        ],
        now=at(hours=2),
    )
    assert result.state is ItemState.ACTIVE
    assert result.dismissal_watermark is None


def test_observed_activity_leaves_an_active_item_on_the_list(service: Service) -> None:
    item = pr(103)
    active = service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="g1"),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice", key="g2"),
        ],
        now=at(hours=2),
    )
    assert active.state is ItemState.ACTIVE

    answered = service.record_observed(
        item,
        [ev(item, EventKind.REVIEW, at(hours=3), by_me=True, actor="me", key="g3")],
        now=at(hours=4),
    )
    assert answered.state is ItemState.ACTIVE
    assert answered.reasons == ()
    assert answered.waiting_since is None
    assert answered.dismissal_watermark is None
    assert not any(
        e.kind is EventKind.SYNTHETIC_DONE for e in service.history(item.item_id)
    )


def test_a_done_item_returns_only_for_an_unanswered_trigger(service: Service) -> None:
    item = pr(104)
    service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="h1")],
        now=at(hours=1),
    )

    # A mention I had already replied to by the time the refresh saw either.
    answered = service.record_observed(
        item,
        [
            ev(item, EventKind.MENTIONED, at(hours=2), actor="bob", key="h2"),
            ev(item, EventKind.COMMENT, at(hours=3), by_me=True, actor="me", key="h3"),
        ],
        now=at(hours=4),
    )
    assert answered.state is ItemState.DONE
    assert answered.dismissal_watermark == at(hours=4)

    returned = service.record_observed(
        item,
        [ev(item, EventKind.MENTIONED, at(hours=5), actor="bob", key="h4")],
        now=at(hours=6),
    )
    assert returned.state is ItemState.ACTIVE
    assert returned.reasons == (AttentionReason.MENTIONED,)


def test_a_batch_and_its_watermark_land_together(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half of this write is worse than none: the events alone leave the item on
    the list with nothing outstanding, and the next refresh reads it as one that
    was already active and never files it."""
    item = pr(105)
    service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="t1")],
        now=at(hours=1),
    )
    assert service.projection(item.item_id, at(hours=1)).state is ItemState.DONE

    real_append = Store.append

    def fail_on_watermark(self: Store, event: Event) -> Event | None:
        if event.kind is EventKind.SYNTHETIC_DONE:
            raise sqlite3.OperationalError("disk full")
        return real_append(self, event)

    monkeypatch.setattr(Store, "append", fail_on_watermark)
    batch = [
        ev(item, EventKind.MENTIONED, at(hours=2), actor="bob", key="t2"),
        ev(item, EventKind.COMMENT, at(hours=3), by_me=True, actor="me", key="t3"),
    ]
    with pytest.raises(sqlite3.OperationalError):
        service.record_observed(item, batch, now=at(hours=4))

    monkeypatch.setattr(Store, "append", real_append)
    # Nothing of the batch survived, so the item is still what the first refresh
    # left it, and the refresh that replays the batch can still file it.
    assert [e.kind for e in service.history(item.item_id)] == [
        EventKind.ITEM_CREATED,
        EventKind.SYNTHETIC_DONE,
    ]
    replayed = service.record_observed(item, batch, now=at(hours=5))
    assert replayed.state is ItemState.DONE
    assert replayed.dismissal_watermark == at(hours=5)


def test_exclusive_backfill_splits_active_from_done(service: Service) -> None:
    theirs = issue(200)
    mine = issue(201)
    active = service.record_observed(
        theirs,
        [ev(theirs, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="e1")],
        now=at(hours=1),
    )
    quiet = service.record_observed(
        mine,
        [
            ev(
                mine,
                EventKind.ITEM_CREATED,
                at(hours=0),
                actor="me",
                by_me=True,
                key="e2",
            )
        ],
        now=at(hours=1),
    )
    assert active.state is ItemState.ACTIVE
    assert active.priority == "triage"
    assert active.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert quiet.state is ItemState.DONE


# --- snooze ------------------------------------------------------------------


def test_snooze_then_wake(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.set_priority(item.item_id, "medium", now=at(hours=2))
    asleep = service.snooze(item.item_id, at(hours=10), now=at(hours=3))
    assert asleep.state is ItemState.DONE
    assert asleep.snooze is not None
    assert asleep.dismissal_watermark is None

    assert service.due_snoozes(now=at(hours=9)) == []
    assert service.next_wake_at(now=at(hours=9)) == at(hours=10)

    woken = service.process_due_wakes(now=at(hours=11))
    assert [w.item_id for w in woken] == [item.item_id]
    assert woken[0].projection.state is ItemState.ACTIVE
    assert woken[0].projection.priority == "medium"
    assert woken[0].projection.reasons == (AttentionReason.MANUALLY_ADDED,)

    # Repeating it is a no-op.
    assert service.process_due_wakes(now=at(hours=12)) == []


def test_a_snooze_wakes_quietly_when_i_acted_while_it_slept(service: Service) -> None:
    item = pr(105)
    service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="i1"),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice", key="i2"),
        ],
        now=at(hours=2),
    )
    service.snooze(item.item_id, at(hours=10), now=at(hours=3))
    asleep = service.record_observed(
        item,
        [ev(item, EventKind.REVIEW, at(hours=5), by_me=True, actor="me", key="i3")],
        now=at(hours=6),
    )
    assert asleep.state is ItemState.DONE
    assert asleep.snooze is not None

    woken = service.process_due_wakes(now=at(hours=11))
    assert [w.item_id for w in woken] == [item.item_id]
    assert woken[0].projection.state is ItemState.DONE
    assert woken[0].projection.reasons == ()


def test_reactivating_a_snoozed_item_cancels_its_wake(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.snooze(item.item_id, at(days=7), now=at(hours=2))

    revived = service.make_active(item.item_id, now=at(hours=3))
    assert revived.state is ItemState.ACTIVE
    assert revived.snooze is None

    # Nothing is pending, so the timer has nothing left to fire.
    assert service.next_wake_at(now=at(hours=4)) is None
    assert service.due_snoozes(now=at(days=8)) == []
    assert service.process_due_wakes(now=at(days=8)) == []
    assert service.projection(item.item_id, at(days=8)).state is ItemState.ACTIVE


def test_a_re_snooze_moves_the_timer_and_the_projection_together(
    service: Service,
) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.snooze(item.item_id, at(days=10), now=at(hours=2))
    service.snooze(item.item_id, at(days=20), now=at(hours=3))

    between = service.projection(item.item_id, at(days=15))
    assert between.state is ItemState.DONE
    assert between.snooze is not None
    assert between.snooze.wake_at == at(days=20)
    assert service.due_snoozes(now=at(days=15)) == []
    assert service.next_wake_at(now=at(days=15)) == at(days=20)


def test_a_wake_time_that_has_already_passed_is_refused(service: Service) -> None:
    """Such a snooze is due the moment it is written and never stops being due."""
    item = service.add_manual_item("later", now=at(hours=1))
    with pytest.raises(ValueError, match="future"):
        service.snooze(item.item_id, at(hours=1), now=at(hours=2))

    assert service.projection(item.item_id, at(hours=3)).snooze is None
    assert [e.kind for e in service.history(item.item_id)] == [EventKind.ITEM_ADDED]

    # Another item's snooze runs the timer repeatedly; nothing accumulates here.
    other = service.add_manual_item("much later", now=at(hours=3))
    service.snooze(other.item_id, at(days=5), now=at(hours=4))
    service.process_due_wakes(now=at(days=6))
    service.process_due_wakes(now=at(days=7))
    assert [e.kind for e in service.history(item.item_id)] == [EventKind.ITEM_ADDED]


def test_a_wake_time_with_no_offset_is_refused(service: Service) -> None:
    """Nothing knows what it means, so it cannot even be compared."""
    item = service.add_manual_item("later", now=at(hours=1))
    naive = at(days=5).replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone-aware"):
        service.snooze(item.item_id, naive, now=at(hours=2))
    with pytest.raises(ValueError, match="timezone-aware"):
        service.set_reminder(item.item_id, naive, now=at(hours=2))
    assert [e.kind for e in service.history(item.item_id)] == [EventKind.ITEM_ADDED]


def test_run_timers_fires_what_is_due_and_says_when_to_return(
    service: Service,
) -> None:
    soon = service.add_manual_item("soon", now=at(hours=1))
    later = service.add_manual_item("later", now=at(hours=1))
    service.snooze(soon.item_id, at(days=2), now=at(hours=2))
    service.snooze(later.item_id, at(days=9), now=at(hours=2))

    woken, next_at = service.run_timers(now=at(days=3))
    assert [wake.item_id for wake in woken] == [soon.item_id]
    assert next_at == at(days=9)

    # Nothing left due, and the one still asleep is still what is next.
    woken, next_at = service.run_timers(now=at(days=4))
    assert woken == []
    assert next_at == at(days=9)


def test_run_timers_reports_the_next_wake_after_a_reminder_ended_a_snooze(
    service: Service,
) -> None:
    """The fire ends the suppression the snooze had left, so the snooze's own
    wake is no longer what to come back for."""
    item = service.add_manual_item("both", now=at(hours=1))
    other = service.add_manual_item("later", now=at(hours=1))
    service.snooze(item.item_id, at(days=8), now=at(hours=2))
    service.set_reminder(item.item_id, at(days=2), now=at(hours=2))
    service.snooze(other.item_id, at(days=20), now=at(hours=2))

    woken, next_at = service.run_timers(now=at(days=3))
    assert [wake.kind for wake in woken] == [WakeKind.REMINDER]
    assert next_at == at(days=20)


def test_snooze_with_a_preset(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    preset = OffsetPreset("4 hours from now", 4, OffsetUnit.HOURS)
    result = service.snooze_with_preset(item.item_id, preset, now=at(hours=1))
    assert result.snooze is not None
    assert result.snooze.wake_at == at(hours=5)


def test_a_stored_wake_instant_is_never_re_resolved(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.snooze_with_preset(
        item.item_id,
        OffsetPreset("1 week from now", 1, OffsetUnit.WEEKS),
        now=at(hours=1),
    )
    stored = service.projection(item.item_id, at(hours=2))
    assert stored is not None and stored.snooze is not None
    wake_at = stored.snooze.wake_at

    service.config.set_snooze_presets([])
    again = service.projection(item.item_id, at(hours=2))
    assert again is not None and again.snooze is not None
    assert again.snooze.wake_at == wake_at


# --- bus ---------------------------------------------------------------------


def test_actions_publish_the_updated_item(store: Store, config: Config) -> None:
    async def scenario() -> None:
        bus = Bus()
        service = Service(store, config, bus=bus, clock=lambda: at(hours=1))
        subscription = bus.subscribe(["item"])
        item = service.add_manual_item("ping")
        message = await anext(aiter(subscription))
        assert message.topic == "item"
        assert message.payload.item_id == item.item_id

    asyncio.run(scenario())


# --- filters, sorting, grouping ----------------------------------------------


def _populate(service: Service) -> dict[str, str]:
    ids: dict[str, str] = {}

    review = pr(300)
    service.record_observed(
        review,
        [
            ev(review, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="f1"),
            ev(review, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice", key="f2"),
        ],
        now=at(hours=2),
    )
    ids["review"] = review.item_id

    sweep = issue(301)
    service.record_observed(
        sweep,
        [ev(sweep, EventKind.ITEM_CREATED, at(days=-5), actor="bob", key="f3")],
        now=at(hours=2),
    )
    ids["sweep"] = sweep.item_id

    external = pr(302, owner="some-org", repo="thing")
    service.record_observed(
        external,
        [
            ev(external, EventKind.ITEM_CREATED, at(hours=0), actor="carol", key="f4"),
            ev(external, EventKind.MENTIONED, at(hours=1), actor="carol", key="f5"),
        ],
        now=at(hours=2),
    )
    ids["external"] = external.item_id

    todo = service.add_manual_item("a plain todo", now=at(hours=1))
    ids["todo"] = todo.item_id

    archived = service.add_manual_item("finished", now=at(hours=1))
    service.mark_done(archived.item_id, now=at(hours=2))
    ids["archived"] = archived.item_id

    asleep = service.add_manual_item("asleep", now=at(hours=1))
    service.snooze(asleep.item_id, at(days=90), now=at(hours=2))
    ids["asleep"] = asleep.item_id

    return ids


def test_default_filter_shows_only_active_items(service: Service) -> None:
    ids = _populate(service)
    now = at(days=3)
    shown = {
        p.item_id for p in service.filter_items(service.projections(now), Filters(), now)
    }
    assert shown == {ids["review"], ids["sweep"], ids["external"], ids["todo"]}


def test_snooze_axis_overrides_state(service: Service) -> None:
    ids = _populate(service)
    now = at(days=3)
    projections = service.projections(now)

    pending = service.filter_items(
        projections,
        Filters(states=frozenset({ItemState.ACTIVE}), snooze=frozenset({SnoozeFilter.PENDING})),
        now,
    )
    assert [p.item_id for p in pending] == [ids["asleep"]]

    plain = service.filter_items(
        projections, Filters(snooze=frozenset({SnoozeFilter.PLAIN_DONE})), now
    )
    assert ids["archived"] in {p.item_id for p in plain}
    assert ids["asleep"] not in {p.item_id for p in plain}


def test_snooze_values_within_the_axis_combine_with_or(service: Service) -> None:
    ids = _populate(service)
    now = at(days=3)
    projections = service.projections(now)

    either = service.filter_items(
        projections,
        Filters(
            snooze=frozenset({SnoozeFilter.PLAIN_DONE}), waking_before=at(days=200)
        ),
        now,
    )
    assert {p.item_id for p in either} == {ids["archived"], ids["asleep"]}

    # The sleeper wakes long after the cut-off, so only "has a pending wake"
    # selects it — and that is enough.
    pending = service.filter_items(
        projections,
        Filters(snooze=frozenset({SnoozeFilter.PENDING}), waking_before=at(days=10)),
        now,
    )
    assert [p.item_id for p in pending] == [ids["asleep"]]


def test_waking_before_a_given_time(service: Service) -> None:
    ids = _populate(service)
    now = at(days=3)
    projections = service.projections(now)
    assert service.filter_items(projections, Filters(waking_before=at(days=10)), now) == []
    soon = service.filter_items(projections, Filters(waking_before=at(days=200)), now)
    assert [p.item_id for p in soon] == [ids["asleep"]]


def test_repository_and_kind_axes(service: Service) -> None:
    ids = _populate(service)
    now = at(days=3)
    projections = service.projections(now)

    configured = service.filter_items(
        projections, Filters(repositories=frozenset({"gfx-rs/wgpu"})), now
    )
    assert [p.item_id for p in configured] == [ids["review"]]

    # The external bucket is repositories nothing configured, not "no repository":
    # a plain TODO is in neither, and has a bucket of its own.
    external = service.filter_items(
        projections, Filters(repositories=frozenset({"external"})), now
    )
    assert [p.item_id for p in external] == [ids["external"]]

    todos = service.filter_items(
        projections, Filters(repositories=frozenset({"todo"})), now
    )
    assert [p.item_id for p in todos] == [ids["todo"]]

    exclusive = service.filter_items(
        projections, Filters(repo_kinds=frozenset({RepoKind.EXCLUSIVE})), now
    )
    assert [p.item_id for p in exclusive] == [ids["sweep"]]

    plain_todos = service.filter_items(
        projections, Filters(repo_kinds=frozenset({RepoKind.TODO})), now
    )
    assert [p.item_id for p in plain_todos] == [ids["todo"]]


def test_item_type_reason_and_search_axes(service: Service) -> None:
    ids = _populate(service)
    now = at(days=3)
    projections = service.projections(now)

    prs = service.filter_items(
        projections, Filters(item_types=frozenset({ItemType.PR})), now
    )
    assert {p.item_id for p in prs} == {ids["review"], ids["external"]}

    sweeps = service.filter_items(
        projections,
        Filters(reasons=frozenset({AttentionReason.EXCLUSIVE_SWEEP})),
        now,
    )
    assert [p.item_id for p in sweeps] == [ids["sweep"]]

    matched = service.filter_items(projections, Filters(title_contains="PLAIN"), now)
    assert [p.item_id for p in matched] == [ids["todo"]]


def test_the_search_reads_more_than_the_title(service: Service) -> None:
    """A repository, a number and an author are how I remember an item as often
    as its words, so each of them answers the box."""
    ids = _populate(service)
    now = at(days=3)
    projections = service.projections(now)

    def found(needle: str) -> list[str]:
        return [
            p.item_id
            for p in service.filter_items(
                projections, Filters(title_contains=needle), now
            )
        ]

    assert found("WGPU") == [ids["review"]]
    assert found("some-org/thing") == [ids["external"]]
    assert found("301") == [ids["sweep"]]
    assert found("#301") == [ids["sweep"]]
    assert found("carol") == [ids["external"]]
    # A TODO has no title, no repository and no number; its text is what it has.
    assert found("plain todo") == [ids["todo"]]
    assert found("no item says this") == []


def test_no_search_match_crosses_two_fields(service: Service) -> None:
    """The fields are joined for one substring pass, so a needle spanning the
    join must not match: an author is not a continuation of a repository."""
    _populate(service)
    now = at(days=3)
    projections = service.projections(now)
    for needle in ("solobob", "bob301", "solo bob"):
        assert (
            service.filter_items(projections, Filters(title_contains=needle), now) == []
        )


def test_waiting_longer_than(service: Service) -> None:
    ids = _populate(service)
    now = at(days=3)
    projections = service.projections(now)
    long_waiters = service.filter_items(
        projections, Filters(waiting_longer_than=timedelta(days=7)), now
    )
    assert [p.item_id for p in long_waiters] == [ids["sweep"]]


def test_a_bot_pull_request_reaches_the_bot_level_through_the_github_layer(
    service: Service,
) -> None:
    """The seam: what `translate` writes on the creation event is what the fold
    reads. Tested end to end because the two halves are in different modules and
    a renamed payload key would break silently."""
    import fake_github as fake
    from oss_dashboard.github.translate import events_from_snapshot, parse_item_node

    service.config.set_bot_priority("low")

    bot = parse_item_node(
        fake.pull_request(number=7, author="dependabot", author_type="Bot")
    )
    human = parse_item_node(fake.pull_request(number=8, author="alice"))
    assert bot is not None and human is not None

    from_bot = service.record_observed(
        bot.identity, events_from_snapshot(bot, "me"), now=at(days=3)
    )
    from_human = service.record_observed(
        human.identity, events_from_snapshot(human, "me"), now=at(days=3)
    )

    assert from_bot.priority == "low"
    assert from_human.priority == "triage"


def test_a_review_decision_survives_the_round_trip_through_the_log(
    service: Service,
) -> None:
    """The same seam as the bot level: `translate` writes the decision onto the
    metadata observation and the fold reads it back off the stored row, where a
    payload is JSON and the enum has become a plain string again."""
    import fake_github as fake
    from oss_dashboard.github.translate import events_from_snapshot, parse_item_node

    approved = parse_item_node(
        fake.pull_request(number=11, review_decision="APPROVED")
    )
    owed = parse_item_node(
        fake.pull_request(number=12, review_decision="REVIEW_REQUIRED")
    )
    assert approved is not None and owed is not None

    for state in (approved, owed):
        service.record_observed(
            state.identity, events_from_snapshot(state, "me"), now=at(days=3)
        )

    assert (
        service.projection(approved.identity.item_id).review_decision
        is ReviewDecision.APPROVED
    )
    assert service.projection(owed.identity.item_id).review_decision is None

    # A second recording of the same observations is a no-op, decision included.
    before = service.store.event_count()
    service.record_observed(
        approved.identity, events_from_snapshot(approved, "me"), now=at(days=3)
    )
    assert service.store.event_count() == before
    assert (
        service.projection(approved.identity.item_id).review_decision
        is ReviewDecision.APPROVED
    )


def test_the_configured_order_is_the_sort_and_group_order(service: Service) -> None:
    """Not alphabetical and not the order the levels were added: the list in the
    file is the order, so moving a level in settings moves the whole list."""
    service.config.set_priority_levels(
        [
            PriorityLevel("zulu", "Zulu", "#0969da"),
            PriorityLevel("alpha", "Alpha", "#cf222e"),
            PriorityLevel("mike", "Mike", "#6e7781"),
        ]
    )
    service.config.set_default_priority("zulu")
    now = at(days=3)
    for text, level in (("a", "mike"), ("b", "zulu"), ("c", "alpha")):
        item = service.add_manual_item(text, now=now)
        service.set_priority(item.item_id, level, now=now)

    active = service.filter_items(service.projections(now), Filters(), now)
    ordered = service.sort_items(active, SortKey.PRIORITY)
    assert [p.priority for p in ordered] == ["zulu", "alpha", "mike"]
    assert [g.key for g in service.group_items(ordered, GroupKey.PRIORITY)] == [
        "zulu",
        "alpha",
        "mike",
    ]

    # Reordering the configuration reorders the list, with nothing rewritten.
    service.config.move_priority_level("mike", -2)
    ordered = service.sort_items(active, SortKey.PRIORITY)
    assert [p.priority for p in ordered] == ["mike", "zulu", "alpha"]


def test_an_item_on_a_removed_level_groups_sorts_and_filters_as_the_default(
    service: Service,
) -> None:
    now = at(days=3)
    item = service.add_manual_item("orphan", now=now)
    service.set_priority(item.item_id, "low", now=now)
    service.config.remove_priority_level("low")

    projection = service.projection(item.item_id, now)
    # The log is untouched; only the reading of it moves.
    assert projection.priority == "low"

    groups = service.group_items([projection], GroupKey.PRIORITY)
    assert [(g.key, g.label) for g in groups] == [("triage", "Triage")]
    assert service.matches(projection, Filters(priorities=frozenset({"triage"})), now)
    assert not service.matches(projection, Filters(priorities=frozenset({"low"})), now)

    # Adding the level back returns the item to it: nothing was ever rewritten.
    service.config.add_priority_level("Low", "#6e7781", level_id="low")
    assert service.group_items([projection], GroupKey.PRIORITY)[0].key == "low"


def test_sorting_and_grouping(service: Service) -> None:
    ids = _populate(service)
    now = at(days=3)
    active = service.filter_items(service.projections(now), Filters(), now)

    by_waiting = service.sort_items(active, SortKey.WAITING)
    assert by_waiting[0].item_id == ids["sweep"]  # waiting since five days before T0

    service.set_priority(ids["todo"], "low", now=now)
    active = service.filter_items(service.projections(now), Filters(), now)
    by_priority = service.sort_items(active, SortKey.PRIORITY)
    assert by_priority[0].priority == "triage"
    assert by_priority[-1].item_id == ids["todo"]

    groups = service.group_items(active, GroupKey.PRIORITY)
    assert [g.key for g in groups] == ["triage", "low"]

    # An external one-off has a repository and groups under it; only a plain
    # TODO has none, and it has a bucket of its own.
    repo_groups = service.group_items(active, GroupKey.REPOSITORY)
    assert [g.key for g in repo_groups] == [
        "connorf/solo",
        "gfx-rs/wgpu",
        "some-org/thing",
        "todo",
    ]
    assert [g.label for g in repo_groups][-1] == "TODO"


def test_an_item_with_no_clock_sorts_as_the_least_waiting(service: Service) -> None:
    waiting = pr(400)
    service.record_observed(
        waiting,
        [
            ev(waiting, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="j1"),
            ev(waiting, EventKind.MENTIONED, at(hours=1), actor="alice", key="j2"),
        ],
        now=at(hours=2),
    )
    answered = pr(401)
    service.record_observed(
        answered,
        [
            ev(answered, EventKind.ITEM_CREATED, at(hours=0), actor="bob", key="j3"),
            ev(answered, EventKind.MENTIONED, at(hours=1), actor="bob", key="j4"),
        ],
        now=at(hours=2),
    )
    service.record_observed(
        answered,
        [ev(answered, EventKind.COMMENT, at(hours=3), by_me=True, actor="me", key="j5")],
        now=at(hours=4),
    )

    now = at(days=1)
    active = service.filter_items(service.projections(now), Filters(), now)
    ordered = service.sort_items(active, SortKey.WAITING)
    assert [p.item_id for p in ordered] == [waiting.item_id, answered.item_id]
    assert ordered[-1].waiting_since is None


def test_archive_sorts_most_recently_acted_on_first(service: Service) -> None:
    first = service.add_manual_item("one", now=at(hours=1))
    second = service.add_manual_item("two", now=at(hours=1))
    service.mark_done(first.item_id, now=at(hours=5))
    service.mark_done(second.item_id, now=at(hours=3))

    now = at(days=1)
    done = service.filter_items(
        service.projections(now), Filters(states=frozenset({ItemState.DONE})), now
    )
    ordered = service.sort_items(done, SortKey.ARCHIVED)
    assert [p.item_id for p in ordered] == [first.item_id, second.item_id]


# --- reminders ---------------------------------------------------------------


def test_a_reminder_brings_a_done_item_back_at_triage(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.set_priority(item.item_id, "high", now=at(hours=2))
    service.mark_done(item.item_id, now=at(hours=3))
    scheduled = service.set_reminder(item.item_id, at(days=2), now=at(hours=4))
    assert scheduled.state is ItemState.DONE
    assert scheduled.reminder is not None
    assert scheduled.reminder.wake_at == at(days=2)

    assert service.due_reminders(now=at(days=1)) == []
    assert service.next_wake_at(now=at(days=1)) == at(days=2)

    woken = service.process_due_wakes(now=at(days=3))
    assert [(w.item_id, w.kind) for w in woken] == [(item.item_id, WakeKind.REMINDER)]
    assert woken[0].projection.state is ItemState.ACTIVE
    assert woken[0].projection.reasons == (AttentionReason.REMINDER,)
    assert woken[0].projection.priority == "triage"
    assert woken[0].projection.waiting_since == at(days=2)

    # Repeating it is a no-op.
    assert service.process_due_wakes(now=at(days=4)) == []


def test_a_reminder_on_an_active_item_keeps_its_priority(service: Service) -> None:
    """Remind me is available on any item. Firing on one I can already see adds
    the reason without touching the priority."""
    item = service.add_manual_item("keep", now=at(hours=1))
    service.set_priority(item.item_id, "high", now=at(hours=2))
    service.set_reminder(item.item_id, at(days=2), now=at(hours=3))

    wakes = service.process_due_wakes(now=at(days=3))
    assert [w.kind for w in wakes] == [WakeKind.REMINDER]
    after = service.projection(item.item_id, at(days=3))
    assert after.state is ItemState.ACTIVE
    assert after.reasons == (AttentionReason.MANUALLY_ADDED, AttentionReason.REMINDER)
    assert after.priority == "high"
    assert after.waiting_since == at(hours=1)


def test_a_later_reminder_supersedes_the_one_it_replaces(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.mark_done(item.item_id, now=at(hours=2))
    service.set_reminder(item.item_id, at(days=2), now=at(hours=3))
    service.set_reminder(item.item_id, at(days=5), now=at(hours=4))

    assert service.next_wake_at(now=at(days=1)) == at(days=5)
    assert service.process_due_wakes(now=at(days=3)) == []
    assert service.projection(item.item_id, at(days=3)).state is ItemState.DONE
    assert service.projection(item.item_id, at(days=6)).reasons == (
        AttentionReason.REMINDER,
    )


def test_cancelling_a_reminder_stops_it(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.mark_done(item.item_id, now=at(hours=2))
    service.set_reminder(item.item_id, at(days=2), now=at(hours=3))
    cancelled = service.cancel_reminder(item.item_id, now=at(hours=4))
    assert cancelled.reminder is None

    assert service.next_wake_at(now=at(days=1)) is None
    assert service.process_due_wakes(now=at(days=6)) == []
    assert service.projection(item.item_id, at(days=6)).state is ItemState.DONE

    # With nothing pending, cancelling again writes nothing.
    before = len(service.history(item.item_id))
    service.cancel_reminder(item.item_id, now=at(hours=5))
    assert len(service.history(item.item_id)) == before


def test_marking_done_leaves_a_reminder_to_fire(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.set_reminder(item.item_id, at(days=2), now=at(hours=2))
    service.mark_done(item.item_id, now=at(hours=3))

    woken = service.process_due_wakes(now=at(days=3))
    assert [w.kind for w in woken] == [WakeKind.REMINDER]
    assert woken[0].projection.reasons == (AttentionReason.REMINDER,)


def test_a_reminder_that_also_snoozes_is_quiet_then_returns(service: Service) -> None:
    item = pr(320)
    settled = service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="rs1")],
        now=at(hours=1),
    )
    assert settled.state is ItemState.DONE

    asleep = service.set_reminder(
        item.item_id, at(days=2), also_snooze=True, now=at(hours=2)
    )
    assert asleep.snooze is not None
    assert asleep.reminder is not None
    assert asleep.reminder.also_snooze is True

    wakes = service.process_due_wakes(now=at(days=3))
    assert [w.kind for w in wakes] == [WakeKind.SNOOZE, WakeKind.REMINDER]
    back = service.projection(item.item_id, at(days=3))
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.REMINDER,)
    assert back.snooze is None
    assert back.reminder is None


def test_a_reminder_fires_through_a_standing_snooze(service: Service) -> None:
    """An unrelated snooze does not swallow a reminder set for earlier. The item
    resurfaces with its reasons at the reminder, and the snooze is over."""
    item = service.add_manual_item("later", now=at(hours=1))
    service.set_priority(item.item_id, "high", now=at(hours=2))
    service.snooze(item.item_id, at(days=8), now=at(hours=3))
    service.set_reminder(item.item_id, at(days=2), now=at(hours=4))
    assert service.projection(item.item_id, at(days=1)).state is ItemState.DONE

    wakes = service.process_due_wakes(now=at(days=3))
    assert [w.kind for w in wakes] == [WakeKind.REMINDER]
    back = wakes[0].projection
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.MANUALLY_ADDED, AttentionReason.REMINDER)
    assert back.priority == "high"
    assert back.snooze is None

    # The snooze's remaining suppression ended with the fire, so its own wake is
    # no longer scheduled and nothing further fires.
    assert service.next_wake_at(now=at(days=3)) is None
    assert service.process_due_wakes(now=at(days=9)) == []
    assert service.projection(item.item_id, at(days=9)).reasons == back.reasons


def test_a_reminder_through_a_snooze_returns_a_done_item_at_triage(
    service: Service,
) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.set_priority(item.item_id, "high", now=at(hours=2))
    service.mark_done(item.item_id, now=at(hours=3))
    service.snooze(item.item_id, at(days=8), now=at(hours=4))
    service.set_reminder(item.item_id, at(days=2), now=at(hours=5))

    wakes = service.process_due_wakes(now=at(days=3))
    assert [w.kind for w in wakes] == [WakeKind.REMINDER]
    back = wakes[0].projection
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.REMINDER,)
    assert back.priority == "triage"
    assert back.snooze is None


def test_cancelling_a_reminder_leaves_its_also_snooze_asleep(
    service: Service,
) -> None:
    """Cancelled is not fired: the suppression I asked for separately stands."""
    item = service.add_manual_item("later", now=at(hours=1))
    asleep = service.set_reminder(
        item.item_id, at(days=2), also_snooze=True, now=at(hours=2)
    )
    assert asleep.snooze is not None

    cancelled = service.cancel_reminder(item.item_id, now=at(hours=3))
    assert cancelled.reminder is None
    assert cancelled.snooze is not None
    assert cancelled.state is ItemState.DONE

    assert service.next_wake_at(now=at(days=1)) == at(days=2)
    wakes = service.process_due_wakes(now=at(days=3))
    assert [w.kind for w in wakes] == [WakeKind.SNOOZE]
    assert service.projection(item.item_id, at(days=3)).reasons == (
        AttentionReason.MANUALLY_ADDED,
    )


def test_a_reminder_time_that_has_already_passed_is_refused(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    with pytest.raises(ValueError, match="future"):
        service.set_reminder(item.item_id, at(hours=1), now=at(hours=2))
    assert [e.kind for e in service.history(item.item_id)] == [EventKind.ITEM_ADDED]


def test_a_reminder_with_a_preset(service: Service) -> None:
    item = service.add_manual_item("later", now=at(hours=1))
    service.mark_done(item.item_id, now=at(hours=2))
    preset = OffsetPreset("4 hours from now", 4, OffsetUnit.HOURS)
    result = service.set_reminder_with_preset(item.item_id, preset, now=at(hours=2))
    assert result.reminder is not None
    assert result.reminder.wake_at == at(hours=6)


# --- snooze on a done item ---------------------------------------------------


def test_a_snooze_suppresses_re_entry_and_re_evaluates_at_the_wake(
    service: Service,
) -> None:
    noisy = pr(330)
    service.record_observed(
        noisy,
        [ev(noisy, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="sn1")],
        now=at(hours=1),
    )
    service.snooze(noisy.item_id, at(days=2), now=at(hours=2))
    during = service.record_observed(
        noisy,
        [ev(noisy, EventKind.MENTIONED, at(hours=5), actor="bob", key="sn2")],
        now=at(hours=6),
    )
    assert during.state is ItemState.DONE
    assert during.snooze is not None

    back = service.projection(noisy.item_id, at(days=3))
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.MENTIONED,)

    quiet = pr(331)
    service.record_observed(
        quiet,
        [ev(quiet, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="sn3")],
        now=at(hours=1),
    )
    service.snooze(quiet.item_id, at(days=2), now=at(hours=2))
    assert service.projection(quiet.item_id, at(days=3)).state is ItemState.DONE


# --- repository kind changes -------------------------------------------------


def _kinds_recorded(service: Service, item_id: str) -> list[str]:
    return [
        str(e.payload["kind"])
        for e in service.history(item_id)
        if e.kind is EventKind.REPO_KIND_CHANGED
    ]


def _solo(kind: RepoKind) -> Config:
    cfg = Config.defaults()
    cfg.add_repository("connorf", "solo", kind, make_default=True)
    return cfg


def test_a_repo_becoming_exclusive_recovers_the_items_it_settled(
    store: Store,
) -> None:
    service = Service(store, _solo(RepoKind.SHARED), clock=lambda: at(days=30))
    item = issue(155)
    settled = service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="rk1")],
        now=at(hours=1),
    )
    assert settled.state is ItemState.DONE
    assert settled.dismissal_watermark == at(hours=1)

    service.reconcile_repo_kinds(now=at(hours=2))  # baseline: still shared
    assert not [
        e for e in service.history(item.item_id) if e.kind is EventKind.REPO_KIND_CHANGED
    ]

    service.reload_config(_solo(RepoKind.EXCLUSIVE))
    swept = service.projection(item.item_id, at(days=30))
    assert swept.state is ItemState.ACTIVE
    assert swept.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert swept.priority == "triage"
    # The clock runs from the item's creation, not from the kind change.
    assert swept.waiting_since == at(hours=0)


def test_a_repo_becoming_shared_retires_the_pill_and_keeps_the_item(
    store: Store,
) -> None:
    service = Service(store, _solo(RepoKind.EXCLUSIVE), clock=lambda: at(days=30))
    item = issue(156)
    swept = service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="rk2")],
        now=at(hours=1),
    )
    assert swept.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)

    service.reconcile_repo_kinds(now=at(hours=2))
    service.reload_config(_solo(RepoKind.SHARED))
    after = service.projection(item.item_id, at(days=30))
    assert after.state is ItemState.ACTIVE
    assert after.reasons == ()
    assert _kinds_recorded(service, item.item_id) == ["exclusive", "shared"]


def test_the_first_reconciliation_repairs_an_already_exclusive_repo(
    store: Store,
) -> None:
    """The one-time repair: kinds were never recorded, so the log has to catch up."""
    was_shared = Service(store, _solo(RepoKind.SHARED), clock=lambda: at(days=30))
    item = issue(157)
    was_shared.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="rk3")],
        now=at(hours=1),
    )

    first_boot = Service(store, _solo(RepoKind.EXCLUSIVE), clock=lambda: at(days=30))
    repaired = first_boot.reconcile_repo_kinds(now=at(days=1))
    assert [p.item_id for p in repaired] == [item.item_id]
    assert first_boot.projection(item.item_id, at(days=30)).reasons == (
        AttentionReason.EXCLUSIVE_SWEEP,
    )

    second_boot = Service(store, _solo(RepoKind.EXCLUSIVE), clock=lambda: at(days=30))
    assert second_boot.reconcile_repo_kinds(now=at(days=2)) == []
    assert _kinds_recorded(second_boot, item.item_id) == ["exclusive"]


def test_dropping_an_exclusive_repo_keeps_the_sweeps_it_already_covers(
    store: Store,
) -> None:
    """Removing a repository removes a setting and nothing else. The sweep is a
    standing reason, so it holds until a new dismissal watermark is written."""
    service = Service(store, _solo(RepoKind.EXCLUSIVE), clock=lambda: at(days=30))
    item = issue(158)
    swept = service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="rk4")],
        now=at(hours=1),
    )
    assert swept.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    service.reconcile_repo_kinds(now=at(hours=2))

    service.reload_config(Config.defaults())
    after = service.projection(item.item_id, at(days=30))
    assert after.state is ItemState.ACTIVE
    assert after.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert after.waiting_since == at(hours=0)
    # The repository reads external from here on, and the removal wrote nothing.
    assert after.repo_kind is RepoKind.EXTERNAL
    assert _kinds_recorded(service, item.item_id) == ["exclusive"]


def test_marking_done_sticks_after_the_repo_was_removed(store: Store) -> None:
    """The watermark is what ends a standing reason, and nothing re-arms the
    sweep in a repository that is no longer exclusive."""
    service = Service(store, _solo(RepoKind.EXCLUSIVE), clock=lambda: at(days=30))
    item = issue(159)
    service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="rk5")],
        now=at(hours=1),
    )
    service.reload_config(Config.defaults())

    done = service.mark_done(item.item_id, now=at(hours=3))
    assert done.state is ItemState.DONE
    assert done.reasons == ()

    # Later activity brings the item back on its own reason, never on the sweep.
    back = service.record_observed(
        item,
        [ev(item, EventKind.COMMENT, at(hours=5), actor="bob", key="rk6")],
        now=at(hours=6),
    )
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.WATCHED_ACTIVITY,)
    assert back.waiting_since == at(hours=5)


def test_a_reopen_after_the_repo_was_removed_arms_no_sweep(store: Store) -> None:
    """A reopen arms the sweep afresh, and arming reads the configuration as it
    stands: the repository is external now, so the reopen raises nothing."""
    service = Service(store, _solo(RepoKind.EXCLUSIVE), clock=lambda: at(days=30))
    item = issue(160)
    service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="rk7"),
            ev(item, EventKind.CLOSED, at(hours=2), actor="alice", key="rk8"),
        ],
        now=at(hours=3),
    )
    assert service.projection(item.item_id, at(hours=3)).state is ItemState.DONE
    service.reload_config(Config.defaults())

    reopened = service.record_observed(
        item,
        [ev(item, EventKind.REOPENED, at(days=1), actor="alice", key="rk9")],
        now=at(days=1, hours=1),
    )
    assert reopened.is_open is True
    assert reopened.reasons == ()
    assert reopened.state is ItemState.DONE


def test_a_reopen_while_the_repo_is_still_exclusive_re_arms_the_sweep(
    store: Store,
) -> None:
    """The converse of the test above, so the two cannot drift."""
    service = Service(store, _solo(RepoKind.EXCLUSIVE), clock=lambda: at(days=30))
    item = issue(161)
    service.record_observed(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="rl1"),
            ev(item, EventKind.CLOSED, at(hours=2), actor="alice", key="rl2"),
        ],
        now=at(hours=3),
    )
    reopened = service.record_observed(
        item,
        [ev(item, EventKind.REOPENED, at(days=1), actor="alice", key="rl3")],
        now=at(days=1, hours=1),
    )
    assert reopened.state is ItemState.ACTIVE
    assert reopened.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert reopened.waiting_since == at(days=1)


# --- late-discovered activity ------------------------------------------------


def test_activity_discovered_after_a_synthetic_watermark_still_counts(
    service: Service,
) -> None:
    item = pr(500)
    settled = service.record_observed(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", key="ld1")],
        now=at(hours=6),
    )
    assert settled.state is ItemState.DONE
    assert settled.dismissal_watermark == at(hours=6)

    # A later refresh reaches further back and finds an assignment that happened
    # before the watermark was written but was not recorded when it was.
    late = service.record_observed(
        item,
        [ev(item, EventKind.ASSIGNED, at(hours=3), actor="alice", key="ld2")],
        now=at(hours=8),
    )
    assert late.state is ItemState.ACTIVE
    assert late.reasons == (AttentionReason.ASSIGNED,)
    assert late.waiting_since == at(hours=3)

    # Seeing the same activity again changes nothing.
    again = service.record_observed(
        item,
        [ev(item, EventKind.ASSIGNED, at(hours=3), actor="alice", key="ld2")],
        now=at(hours=9),
    )
    assert again.state is ItemState.ACTIVE
    assert again.reasons == (AttentionReason.ASSIGNED,)


# --- unread ------------------------------------------------------------------


def test_reading_and_keeping_unread_round_trip(service: Service) -> None:
    item = service.add_manual_item("read me", now=at(hours=0))
    assert item.unread is True

    read = service.mark_read(item.item_id, now=at(hours=1))
    assert read.unread is False
    # A read is an event like any other; it answers nothing.
    assert read.state is ItemState.ACTIVE
    assert read.dismissal_watermark is None

    kept = service.keep_unread(item.item_id, now=at(hours=2))
    assert kept.unread is True

    kinds = [e.kind for e in service.store.events_for(item.item_id)]
    assert kinds == [
        EventKind.ITEM_ADDED,
        EventKind.MARKED_READ,
        EventKind.KEPT_UNREAD,
    ]


def test_marking_done_reads_but_a_snooze_does_not(service: Service) -> None:
    done_item = service.add_manual_item("done reads", now=at(hours=0))
    service.mark_done(done_item.item_id, now=at(hours=1))
    assert service.projection(done_item.item_id).unread is False

    slept = service.add_manual_item("asleep, still unread", now=at(hours=0))
    service.snooze(slept.item_id, wake_at=at(days=2), now=at(hours=1))
    assert service.projection(slept.item_id).unread is True


def test_the_unread_filter_keeps_only_the_unread(service: Service) -> None:
    unread = service.add_manual_item("not yet seen", now=at(hours=0))
    seen = service.add_manual_item("already seen", now=at(hours=0))
    service.mark_read(seen.item_id, now=at(hours=1))

    projections = service.projections(now=at(hours=2))
    matched = service.filter_items(
        projections, Filters(unread=True), now=at(hours=2)
    )
    assert [p.item_id for p in matched] == [unread.item_id]
    # Off by default: the bare filter keeps both.
    both = service.filter_items(projections, Filters(), now=at(hours=2))
    assert {p.item_id for p in both} == {unread.item_id, seen.item_id}
