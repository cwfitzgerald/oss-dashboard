from __future__ import annotations

from datetime import datetime

from conftest import at, ev, issue, kind_change, pr

from oss_dashboard.config import Config, PriorityLevel
from oss_dashboard.evaluate import Projection, evaluate
from oss_dashboard.events import (
    AttentionReason,
    Event,
    EventKind,
    ItemIdentity,
    ItemState,
    ItemType,
    RepoKind,
    ReviewDecision,
)


def project(
    identity: ItemIdentity,
    events: list[Event],
    config: Config,
    now: datetime | None = None,
) -> Projection:
    return evaluate(identity, events, config, now or at(days=30))


# --- reasons -----------------------------------------------------------------


def test_review_request_makes_an_item_active(config: Config) -> None:
    item = pr(1)
    result = project(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice", title="Fix it"),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ],
        config,
    )
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.REVIEW_REQUESTED,)
    assert result.waiting_since == at(hours=1)
    assert result.title == "Fix it"


def test_my_action_answers_every_reason_at_once(config: Config) -> None:
    item = pr(2)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=2), actor="bob"),
        ev(item, EventKind.ASSIGNED, at(hours=3), actor="alice"),
    ]
    assert len(project(item, events, config).reasons) == 3

    events.append(ev(item, EventKind.COMMENT, at(hours=4), by_me=True, actor="me"))
    answered = project(item, events, config)
    assert answered.reasons == ()
    # Answering settles the pills and the clock, and leaves the item where it is.
    assert answered.state is ItemState.ACTIVE
    # Answering is not a dismissal: nothing wrote a watermark.
    assert answered.dismissal_watermark is None
    assert answered.waiting_since is None


def test_a_reason_rearms_after_i_act(config: Config) -> None:
    item = pr(3)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.REVIEW, at(hours=2), by_me=True, actor="me"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=3), actor="alice"),
    ]
    result = project(item, events, config)
    assert result.reasons == (AttentionReason.REVIEW_REQUESTED,)
    assert result.waiting_since == at(hours=3)


def test_multiple_unanswered_triggers_accumulate(config: Config) -> None:
    item = pr(4)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=5), actor="bob"),
        ev(item, EventKind.COMMENT, at(hours=6), actor="carol"),
    ]
    result = project(item, events, config)
    # Watched activity, not a thread reply: I never participated in this thread.
    assert result.reasons == (
        AttentionReason.REVIEW_REQUESTED,
        AttentionReason.MENTIONED,
        AttentionReason.WATCHED_ACTIVITY,
    )
    # The clock runs from the oldest still-unanswered trigger.
    assert result.waiting_since == at(hours=1)


def test_thread_reply_needs_my_participation(config: Config) -> None:
    item = pr(5)
    base = [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice")]
    # A thread I never took part in still moves, but not under this reason.
    stranger = base + [ev(item, EventKind.COMMENT, at(hours=1), actor="bob")]
    assert project(item, stranger, config).reasons == (
        AttentionReason.WATCHED_ACTIVITY,
    )

    joined = base + [
        ev(item, EventKind.COMMENT, at(hours=1), by_me=True, actor="me"),
        ev(item, EventKind.COMMENT, at(hours=2), actor="bob"),
    ]
    assert project(item, joined, config).reasons == (AttentionReason.THREAD_REPLY,)


def test_authoring_counts_as_participation(config: Config) -> None:
    item = pr(6)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me"),
        ev(item, EventKind.COMMENT, at(hours=1), actor="bob"),
    ]
    assert project(item, events, config).reasons == (
        AttentionReason.THREAD_REPLY,
        AttentionReason.AUTHORED,
    )


def test_assignment_rearms_when_the_author_pushes(config: Config) -> None:
    item = pr(7)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.ASSIGNED, at(hours=1), actor="alice"),
        ev(item, EventKind.REVIEW, at(hours=2), by_me=True, actor="me"),
    ]
    assert project(item, events, config).reasons == ()

    events.append(ev(item, EventKind.PUSHED, at(hours=3), actor="alice"))
    result = project(item, events, config)
    assert result.reasons == (AttentionReason.ASSIGNED,)
    assert result.waiting_since == at(hours=3)


# --- membership --------------------------------------------------------------


def test_answering_leaves_an_active_item_on_the_list(config: Config) -> None:
    item = pr(8)
    base = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
    ]
    for answer in (EventKind.REVIEW, EventKind.COMMENT, EventKind.PUSHED):
        result = project(item, base + [ev(item, answer, at(hours=2), by_me=True)], config)
        assert result.state is ItemState.ACTIVE, answer
        assert result.reasons == (), answer
        assert result.waiting_since is None, answer
        assert result.waiting_for(at(days=30)) is None, answer


def test_only_my_dismissal_or_the_item_ending_takes_it_off_the_list(
    config: Config,
) -> None:
    item = pr(9)
    base = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
    ]
    for kind in (EventKind.MARKED_DONE, EventKind.CLOSED, EventKind.MERGED):
        result = project(item, base + [ev(item, kind, at(hours=2))], config)
        assert result.state is ItemState.DONE, kind
        assert result.dismissal_watermark == at(hours=2), kind

    asleep = project(
        item,
        base + [ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(days=90).isoformat())],
        config,
    )
    assert asleep.state is ItemState.DONE


def test_one_withdrawn_review_request_leaves_the_others_standing(
    config: Config,
) -> None:
    """Two reviewers asked; one withdrew. The other is still waiting."""
    item = pr(14)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(
            item,
            EventKind.REVIEW_REQUESTED,
            at(hours=1),
            actor="alice",
            reviewer="cwfitzgerald",
        ),
        ev(
            item,
            EventKind.REVIEW_REQUESTED,
            at(hours=2),
            actor="alice",
            reviewer="team:gfx-rs/wgpu-core",
        ),
    ]

    team_withdrew = project(
        item,
        events
        + [
            ev(
                item,
                EventKind.REVIEW_REQUEST_REMOVED,
                at(hours=3),
                actor="alice",
                reviewer="team:gfx-rs/wgpu-core",
            )
        ],
        config,
    )
    assert team_withdrew.reasons == (AttentionReason.REVIEW_REQUESTED,)
    assert team_withdrew.waiting_since == at(hours=1)

    i_was_dropped = project(
        item,
        events
        + [
            ev(
                item,
                EventKind.REVIEW_REQUEST_REMOVED,
                at(hours=3),
                actor="alice",
                reviewer="cwfitzgerald",
            )
        ],
        config,
    )
    assert i_was_dropped.reasons == (AttentionReason.REVIEW_REQUESTED,)
    assert i_was_dropped.waiting_since == at(hours=2)

    # A removal that names nobody predates the field and retires the lot.
    unnamed = project(
        item,
        events + [ev(item, EventKind.REVIEW_REQUEST_REMOVED, at(hours=3), actor="alice")],
        config,
    )
    assert unnamed.reasons == ()


def test_a_withdrawn_request_retires_the_pill_not_the_item(config: Config) -> None:
    item = pr(12)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.REVIEW_REQUEST_REMOVED, at(hours=2), actor="alice"),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == ()
    assert result.waiting_since is None


def test_a_trigger_on_an_answered_item_re_arms_the_pill_and_the_clock(
    config: Config,
) -> None:
    item = pr(13)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.REVIEW, at(hours=2), by_me=True, actor="me"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=3), priority="high"),
        ev(item, EventKind.MENTIONED, at(hours=4), actor="bob"),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.MENTIONED,)
    assert result.waiting_since == at(hours=4)
    # It never left the list, so nothing reset the priority.
    assert result.priority == "high"


# --- watermark ---------------------------------------------------------------


def test_marking_done_stops_the_item_reappearing(config: Config) -> None:
    item = pr(10)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=2), actor="bob"),
        ev(item, EventKind.MARKED_DONE, at(hours=3)),
    ]
    done = project(item, events, config)
    assert done.state is ItemState.DONE
    assert done.dismissal_watermark == at(hours=3)
    assert done.reasons == ()

    # The very same events, re-observed by a later refresh, change nothing.
    assert project(item, list(events), config).reasons == ()

    events.append(ev(item, EventKind.MENTIONED, at(hours=4), actor="bob"))
    assert project(item, events, config).state is ItemState.ACTIVE


def test_events_at_the_watermark_do_not_count(config: Config) -> None:
    item = pr(11)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=3)),
        ev(item, EventKind.MENTIONED, at(hours=3), actor="bob"),
    ]
    assert project(item, events, config).reasons == ()


# --- exclusive sweep ---------------------------------------------------------


def test_exclusive_sweep_needs_nobody_to_involve_me(config: Config) -> None:
    item = issue(1)  # connorf/solo is exclusive
    events = [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice")]
    result = project(item, events, config)
    assert result.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert result.waiting_since == at(hours=0)


def test_exclusive_sweep_is_not_answered_by_my_activity(config: Config) -> None:
    item = issue(2)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="alice"),
        ev(item, EventKind.COMMENT, at(hours=2), by_me=True, actor="me"),
    ]
    result = project(item, events, config)
    assert result.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert result.state is ItemState.ACTIVE
    # My comment answered the mention but not the sweep, and the clock still
    # runs from the item's creation.
    assert result.waiting_since == at(hours=0)


def test_exclusive_sweep_is_answered_by_closing(config: Config) -> None:
    item = issue(3)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.CLOSED, at(hours=5), by_me=True, actor="me"),
    ]
    result = project(item, events, config)
    assert result.reasons == ()
    assert result.state is ItemState.DONE
    assert result.dismissal_watermark == at(hours=5)


def test_exclusive_sweep_is_answered_by_marking_done(config: Config) -> None:
    item = issue(4)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=5)),
    ]
    assert project(item, events, config).reasons == ()


def test_exclusive_sweep_does_not_apply_to_my_own_items(config: Config) -> None:
    item = issue(5)
    events = [ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me")]
    result = project(item, events, config)
    assert result.reasons == ()
    assert result.state is ItemState.DONE


def test_exclusive_sweep_does_not_apply_to_shared_repos(config: Config) -> None:
    item = pr(20)  # gfx-rs/wgpu is shared
    events = [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice")]
    assert project(item, events, config).reasons == ()


def test_a_reopen_moves_the_sweep_clock_to_the_reopen(config: Config) -> None:
    item = issue(6)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.CLOSED, at(days=1), actor="alice"),
        ev(item, EventKind.REOPENED, at(days=3), actor="alice"),
    ]
    result = project(item, events, config)
    assert result.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert result.waiting_since == at(days=3)


def test_a_reopen_moves_the_sweep_clock_past_a_rescinded_close(config: Config) -> None:
    """The reactivation takes the close back, so its sweep never left. The reopen
    still owns the clock: it is the most recent one."""
    item = issue(7)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.CLOSED, at(days=1), actor="alice"),
        ev(item, EventKind.MADE_ACTIVE, at(days=2)),
        ev(item, EventKind.REOPENED, at(days=3), actor="alice"),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert result.waiting_since == at(days=3)


def test_a_reopen_in_a_shared_repo_arms_nothing(config: Config) -> None:
    """`rearm` must not leave an item on the list with no reason to be there."""
    item = pr(21)  # gfx-rs/wgpu is shared
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.CLOSED, at(days=1), actor="alice"),
        ev(item, EventKind.REOPENED, at(days=3), actor="alice"),
    ]
    result = project(item, events, config)
    assert result.reasons == ()
    assert result.state is ItemState.DONE


# --- authored ----------------------------------------------------------------


def test_my_open_pr_is_active_because_i_authored_it(config: Config) -> None:
    item = pr(25)  # gfx-rs/wgpu is shared
    events = [ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me")]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.AUTHORED,)
    assert result.waiting_since == at(hours=0)


def test_authored_is_not_answered_by_my_own_pushes(config: Config) -> None:
    item = pr(26)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me"),
        ev(item, EventKind.PUSHED, at(hours=2), by_me=True, actor="me"),
    ]
    result = project(item, events, config)
    assert result.reasons == (AttentionReason.AUTHORED,)
    assert result.waiting_since == at(hours=0)


def test_authored_does_not_apply_to_issues(config: Config) -> None:
    item = ItemIdentity.for_github("gfx-rs", "wgpu", 27, ItemType.ISSUE)
    events = [ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me")]
    result = project(item, events, config)
    assert result.reasons == ()
    assert result.state is ItemState.DONE


def test_marking_an_authored_pr_done_sticks(config: Config) -> None:
    item = pr(27)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me"),
        ev(item, EventKind.MARKED_DONE, at(hours=5)),
        ev(item, EventKind.PUSHED, at(hours=6), by_me=True, actor="me"),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.DONE
    assert result.reasons == ()


def test_authored_is_answered_by_merging(config: Config) -> None:
    item = pr(28)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me"),
        ev(item, EventKind.MERGED, at(days=1), by_me=True, actor="me"),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.DONE
    assert result.reasons == ()


def test_a_reopen_rearms_authored_and_moves_its_clock(config: Config) -> None:
    item = pr(29)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me"),
        ev(item, EventKind.CLOSED, at(days=1), by_me=True, actor="me"),
        ev(item, EventKind.REOPENED, at(days=3), by_me=True, actor="me"),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.AUTHORED,)
    assert result.waiting_since == at(days=3)


def test_my_own_pr_in_an_exclusive_repo_is_authored_not_swept(config: Config) -> None:
    item = pr(30, "connorf", "solo")
    events = [ev(item, EventKind.ITEM_CREATED, at(hours=0), by_me=True, actor="me")]
    assert project(item, events, config).reasons == (AttentionReason.AUTHORED,)


# --- waiting clock -----------------------------------------------------------


def test_in_tool_actions_never_touch_the_waiting_clock(config: Config) -> None:
    item = pr(30)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(hours=3).isoformat()),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=4), priority="high"),
    ]
    result = project(item, events, config, now=at(hours=10))
    assert result.state is ItemState.ACTIVE
    assert result.waiting_since == at(hours=1)


def test_later_activity_does_not_reset_the_clock(config: Config) -> None:
    item = pr(31)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=9), actor="bob"),
    ]
    assert project(item, events, config).waiting_since == at(hours=1)


# --- snooze ------------------------------------------------------------------


def test_snooze_suppresses_then_restores_reasons_and_priority(config: Config) -> None:
    item = pr(40)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="high"),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=3),
            wake_at=at(hours=20).isoformat(),
            priority="high",
        ),
    ]
    asleep = project(item, events, config, now=at(hours=10))
    assert asleep.state is ItemState.DONE
    assert asleep.snooze is not None
    assert asleep.snooze.wake_at == at(hours=20)
    # Snoozing does not advance the watermark.
    assert asleep.dismissal_watermark is None

    awake = project(item, events, config, now=at(hours=21))
    assert awake.state is ItemState.ACTIVE
    assert awake.snooze is None
    assert awake.reasons == (AttentionReason.REVIEW_REQUESTED,)
    assert awake.priority == "high"  # not reset to Triage
    assert awake.waiting_since == at(hours=1)


def test_snooze_returns_reasons_even_when_nothing_happened(config: Config) -> None:
    item = pr(41)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(days=7).isoformat()),
    ]
    awake = project(item, events, config, now=at(days=8))
    assert awake.reasons == (AttentionReason.MENTIONED,)


def test_a_snooze_wakes_quietly_when_i_acted_while_it_slept(config: Config) -> None:
    item = pr(43)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(hours=20).isoformat()),
        ev(item, EventKind.REVIEW, at(hours=10), by_me=True, actor="me"),
    ]
    awake = project(item, events, config, now=at(hours=21))
    assert awake.state is ItemState.DONE
    assert awake.reasons == ()
    assert awake.snooze is None


def test_reactivating_a_snoozed_item_wakes_it_now(config: Config) -> None:
    item = pr(44)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(days=7).isoformat()),
        ev(item, EventKind.MADE_ACTIVE, at(hours=3)),
    ]
    awake = project(item, events, config, now=at(hours=4))
    assert awake.state is ItemState.ACTIVE
    assert awake.snooze is None

    # And it stays awake once the cancelled wake time goes by.
    assert project(item, events, config, now=at(days=8)).state is ItemState.ACTIVE


def test_a_re_snooze_replaces_the_wake_it_supersedes(config: Config) -> None:
    item = pr(45)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(days=10).isoformat()),
        ev(item, EventKind.SNOOZED, at(hours=3), wake_at=at(days=20).isoformat()),
    ]
    between = project(item, events, config, now=at(days=15))
    assert between.state is ItemState.DONE
    assert between.snooze is not None
    assert between.snooze.wake_at == at(days=20)

    assert project(item, events, config, now=at(days=21)).state is ItemState.ACTIVE


def test_a_snooze_after_a_dismissal_keeps_its_own_wake(config: Config) -> None:
    item = pr(46)
    events = [
        ev(item, EventKind.ITEM_ADDED, at(hours=1), reference="gfx-rs/wgpu#46"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(hours=5).isoformat()),
        ev(item, EventKind.MARKED_DONE, at(hours=3)),
        ev(item, EventKind.SNOOZED, at(hours=4), wake_at=at(days=20).isoformat()),
    ]
    asleep = project(item, events, config, now=at(hours=10))
    assert asleep.state is ItemState.DONE
    assert asleep.snooze is not None
    assert asleep.snooze.wake_at == at(days=20)


def test_recorded_snooze_wake_matches_the_virtual_one(config: Config) -> None:
    item = pr(42)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(hours=5).isoformat()),
    ]
    virtual = project(item, events, config, now=at(hours=6))
    events.append(ev(item, EventKind.SNOOZE_WOKE, at(hours=5)))
    recorded = project(item, events, config, now=at(hours=6))
    assert virtual.state == recorded.state
    assert virtual.reasons == recorded.reasons
    assert virtual.priority == recorded.priority


def test_a_wake_time_with_no_offset_is_read_as_utc(config: Config) -> None:
    """A naive instant reaching the clock comparisons would fail every
    projection of the item, not just this field."""
    item = pr(43)
    naive = at(hours=5).replace(tzinfo=None).isoformat()
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=naive),
    ]
    asleep = project(item, events, config, now=at(hours=3))
    assert asleep.state is ItemState.DONE
    assert asleep.snooze is not None
    assert asleep.snooze.wake_at == at(hours=5)
    assert project(item, events, config, now=at(hours=6)).state is ItemState.ACTIVE


# --- configured priority levels ----------------------------------------------


def _with_levels(
    config: Config,
    levels: list[PriorityLevel],
    *,
    default: str,
    bot: str | None = None,
    bot_logins: tuple[str, ...] = (),
) -> Config:
    config.set_priority_levels(levels)
    config.set_default_priority(default)
    config.set_bot_priority(bot)
    config.set_bot_logins(bot_logins)
    return config


CUSTOM_LEVELS = [
    PriorityLevel("now", "Right now", "#cf222e"),
    PriorityLevel("soon", "Soon", "#9a6700"),
    PriorityLevel("robots", "Robots", "#59636e"),
]


def test_a_new_item_enters_at_the_configured_default_not_a_hardcoded_one(
    config: Config,
) -> None:
    _with_levels(config, CUSTOM_LEVELS, default="soon")
    item = pr(1)
    result = project(
        item,
        [ev(item, EventKind.ITEM_ADDED, at(hours=1), text="by hand")],
        config,
    )
    assert result.priority == "soon"


def test_a_reset_lands_on_the_configured_default(config: Config) -> None:
    """Done, then something brings it back: the reset is to whatever level is
    marked default now, not to the level it happened to be on before."""
    _with_levels(config, CUSTOM_LEVELS, default="soon")
    item = pr(2)
    result = project(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
            ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="now"),
            ev(item, EventKind.MARKED_DONE, at(hours=3), by_me=True),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=4), actor="bob"),
        ],
        config,
    )
    assert result.state is ItemState.ACTIVE
    assert result.priority == "soon"


def test_a_level_no_longer_configured_is_kept_in_the_projection(
    config: Config,
) -> None:
    """The fold never resolves an identifier — it stores what the log stored, so
    nothing is rewritten and re-adding the level brings the items back to it."""
    _with_levels(config, CUSTOM_LEVELS, default="soon")
    item = pr(3)
    result = project(
        item,
        [
            ev(item, EventKind.ITEM_ADDED, at(hours=1), text="by hand"),
            ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="gone-level"),
        ],
        config,
    )
    assert result.priority == "gone-level"
    # Resolution is the display's job, and it lands on the default.
    assert config.priority_scheme.level(result.priority).id == "soon"


# --- bots ---------------------------------------------------------------------


def test_a_bot_authored_pr_enters_at_the_bot_level(config: Config) -> None:
    _with_levels(config, CUSTOM_LEVELS, default="soon", bot="robots")
    item = pr(10)
    result = project(
        item,
        [
            ev(
                item,
                EventKind.ITEM_CREATED,
                at(hours=0),
                actor="dependabot[bot]",
                author_is_bot=True,
            ),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ],
        config,
    )
    assert result.state is ItemState.ACTIVE
    assert result.priority == "robots"


def test_a_configured_bot_login_counts_even_as_a_plain_user_account(
    config: Config,
) -> None:
    """GitHub marks some bots as app accounts and not others; the configured
    list is what covers the ones that run as ordinary users."""
    _with_levels(
        config,
        CUSTOM_LEVELS,
        default="soon",
        bot="robots",
        bot_logins=("RenovateBot",),
    )
    item = pr(11)
    result = project(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="renovatebot"),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ],
        config,
    )
    assert result.priority == "robots"


def test_a_human_authored_pr_lands_at_the_default(config: Config) -> None:
    _with_levels(
        config, CUSTOM_LEVELS, default="soon", bot="robots", bot_logins=("renovate",)
    )
    item = pr(12)
    result = project(
        item,
        [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ],
        config,
    )
    assert result.priority == "soon"


def test_a_bot_authored_issue_reaches_the_bot_level(config: Config) -> None:
    """The level is about who wrote the item, not what shape it is."""
    _with_levels(config, CUSTOM_LEVELS, default="soon", bot="robots")
    item = issue(13)
    result = project(
        item,
        [
            ev(
                item,
                EventKind.ITEM_CREATED,
                at(hours=0),
                actor="somebot[bot]",
                author_is_bot=True,
            ),
        ],
        config,
    )
    assert result.priority == "robots"


def test_no_bot_level_means_a_bot_pr_lands_at_the_default(config: Config) -> None:
    _with_levels(config, CUSTOM_LEVELS, default="soon", bot=None)
    item = pr(14)
    result = project(
        item,
        [
            ev(
                item,
                EventKind.ITEM_CREATED,
                at(hours=0),
                actor="dependabot[bot]",
                author_is_bot=True,
            ),
        ],
        config,
    )
    assert result.priority == "soon"


def test_a_priority_i_set_overrides_the_bot_level(config: Config) -> None:
    """"First tracked with no priority history" — once I have moved it, the bot
    level has had its say, and later resets land on the default like anything else."""
    _with_levels(config, CUSTOM_LEVELS, default="soon", bot="robots")
    item = pr(15)
    events = [
        ev(
            item,
            EventKind.ITEM_CREATED,
            at(hours=0),
            actor="dependabot[bot]",
            author_is_bot=True,
        ),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="now"),
    ]
    assert project(item, events, config).priority == "now"

    returned = [
        *events,
        ev(item, EventKind.MARKED_DONE, at(hours=3), by_me=True),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=4), actor="bob"),
    ]
    assert project(item, returned, config).priority == "soon"


def test_the_bot_level_is_for_the_first_tracking_and_every_reset_is_the_default(
    config: Config,
) -> None:
    """The document gives the bot level to a pull request "first tracked", and
    sends *every* reset to the default. So the first entry is the bot's; a done
    and a return after it land where anything else would."""
    _with_levels(config, CUSTOM_LEVELS, default="soon", bot="robots")
    item = pr(17)
    first = [
        ev(
            item,
            EventKind.ITEM_CREATED,
            at(hours=0),
            actor="dependabot[bot]",
            author_is_bot=True,
        ),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
    ]
    assert project(item, first, config).priority == "robots"

    returned = [
        *first,
        ev(item, EventKind.MARKED_DONE, at(hours=2), by_me=True),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=3), actor="bob"),
    ]
    result = project(item, returned, config)
    assert result.state is ItemState.ACTIVE
    assert result.priority == "soon"


def test_a_snooze_return_still_restores_what_a_bot_pr_was_snoozed_at(
    config: Config,
) -> None:
    """A wake is not a reset: the item comes back with the priority it had."""
    _with_levels(config, CUSTOM_LEVELS, default="soon", bot="robots")
    item = pr(18)
    result = project(
        item,
        [
            ev(
                item,
                EventKind.ITEM_CREATED,
                at(hours=0),
                actor="dependabot[bot]",
                author_is_bot=True,
            ),
            ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
            ev(
                item,
                EventKind.SNOOZED,
                at(hours=2),
                by_me=True,
                wake_at=at(hours=3).isoformat(),
                priority="robots",
            ),
        ],
        config,
        now=at(hours=4),
    )
    assert result.state is ItemState.ACTIVE
    assert result.priority == "robots"


def test_a_creation_event_written_before_bots_were_recorded_is_not_a_bot(
    config: Config,
) -> None:
    """Old events carry no claim either way, so they are simply not bots."""
    _with_levels(config, CUSTOM_LEVELS, default="soon", bot="robots")
    item = pr(16)
    result = project(
        item,
        [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="dependabot[bot]")],
        config,
    )
    assert result.priority == "soon"


# --- priority ----------------------------------------------------------------


def test_priority_sticks_while_active(config: Config) -> None:
    item = pr(50)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="low"),
        ev(item, EventKind.MENTIONED, at(hours=3), actor="bob"),
    ]
    assert project(item, events, config).priority == "low"


def test_priority_resets_to_triage_on_a_plain_reactivation(config: Config) -> None:
    item = pr(51)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="high"),
        ev(item, EventKind.MARKED_DONE, at(hours=3)),
        ev(item, EventKind.MENTIONED, at(hours=4), actor="bob"),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.priority == "triage"


def test_reactivating_a_snoozed_item_keeps_the_priority(config: Config) -> None:
    """Reactivating by hand is the entry that does not reset, snooze or no
    snooze."""
    item = pr(53)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="high"),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=3),
            wake_at=at(days=7).isoformat(),
            priority="high",
        ),
        ev(item, EventKind.MADE_ACTIVE, at(hours=4)),
    ]
    result = project(item, events, config, now=at(hours=5))
    assert result.state is ItemState.ACTIVE
    assert result.priority == "high"


def test_a_snooze_between_the_done_and_the_reactivation_keeps_the_priority(
    config: Config,
) -> None:
    """Same log as the plain rescind with a snooze in the middle, so it must
    land on the same priority."""
    item = pr(57)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="high"),
        ev(item, EventKind.MARKED_DONE, at(hours=3)),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=4),
            wake_at=at(days=7).isoformat(),
            priority="high",
        ),
        ev(item, EventKind.MADE_ACTIVE, at(hours=5)),
    ]
    result = project(item, events, config, now=at(hours=6))
    assert result.state is ItemState.ACTIVE
    assert result.priority == "high"
    assert result.reasons == (AttentionReason.REVIEW_REQUESTED,)


def test_a_snooze_wake_keeps_the_priority_it_slept_with(config: Config) -> None:
    """The one transition that does not reset."""
    item = pr(54)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="medium"),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=3),
            wake_at=at(hours=8).isoformat(),
            priority="medium",
        ),
    ]
    result = project(item, events, config, now=at(hours=9))
    assert result.state is ItemState.ACTIVE
    assert result.priority == "medium"


def test_made_active_rescinds_the_done_and_keeps_the_priority(config: Config) -> None:
    """The done is taken back, so nothing about it applies — the reset included."""
    item = pr(52)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="medium"),
        ev(item, EventKind.MARKED_DONE, at(hours=3)),
        ev(item, EventKind.MADE_ACTIVE, at(hours=4)),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.MENTIONED,)
    assert result.priority == "medium"
    assert result.waiting_since == at(hours=1)
    assert result.dismissal_watermark is None


def test_a_reactivation_with_nothing_left_standing_is_its_own_reason(
    config: Config,
) -> None:
    """I answered the mention myself, so the rescind uncovers nothing: the
    reactivation is the reason, and the clock runs from it."""
    item = pr(55)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.COMMENT, at(hours=2), by_me=True),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=3), priority="medium"),
        ev(item, EventKind.MARKED_DONE, at(hours=4)),
        ev(item, EventKind.MADE_ACTIVE, at(hours=5)),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.MANUALLY_ADDED,)
    assert result.waiting_since == at(hours=5)
    # The done is taken back, so the item never left: no entry, no reset.
    assert result.priority == "medium"


def test_a_reactivation_rescinds_only_the_done_before_it(config: Config) -> None:
    """The earlier watermark stands, so the mention it settled stays settled."""
    item = pr(56)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=3), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=4)),
        ev(item, EventKind.MADE_ACTIVE, at(hours=5)),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.REVIEW_REQUESTED,)
    assert result.waiting_since == at(hours=3)
    assert result.dismissal_watermark == at(hours=2)


# --- merged / closed ---------------------------------------------------------


def test_merge_marks_done_at_the_merge_time_and_is_revivable(config: Config) -> None:
    item = pr(60)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.MERGED, at(hours=6), actor="alice"),
    ]
    merged = project(item, events, config)
    assert merged.state is ItemState.DONE
    assert merged.dismissal_watermark == at(hours=6)
    assert merged.is_open is False
    assert merged.archive_sort_at == at(hours=6)

    events.append(ev(item, EventKind.MENTIONED, at(hours=7), actor="bob"))
    revived = project(item, events, config)
    assert revived.state is ItemState.ACTIVE
    assert revived.reasons == (AttentionReason.MENTIONED,)


def test_a_merge_is_distinguished_from_a_plain_close(config: Config) -> None:
    merged = pr(61)
    assert project(
        merged,
        [
            ev(merged, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
            ev(merged, EventKind.MERGED, at(hours=2), actor="alice"),
        ],
        config,
    ).is_merged

    # GitHub reports a merge as a close too; the merge is still what it was.
    both = pr(62)
    assert project(
        both,
        [
            ev(both, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
            ev(both, EventKind.MERGED, at(hours=2), actor="alice"),
            ev(both, EventKind.CLOSED, at(hours=2), actor="alice"),
        ],
        config,
    ).is_merged

    shut = pr(63)
    assert not project(
        shut,
        [
            ev(shut, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
            ev(shut, EventKind.CLOSED, at(hours=2), actor="alice"),
        ],
        config,
    ).is_merged


def test_reopening_clears_the_merged_flag(config: Config) -> None:
    item = pr(64)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MERGED, at(hours=2), actor="alice"),
        ev(item, EventKind.REOPENED, at(hours=3), actor="alice"),
    ]
    reopened = project(item, events, config)
    assert reopened.is_open is True
    assert reopened.is_merged is False

    events.append(ev(item, EventKind.CLOSED, at(hours=4), actor="alice"))
    assert project(item, events, config).is_merged is False


def test_close_suppression_is_one_shot_not_permanent(config: Config) -> None:
    item = issue(70)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.CLOSED, at(hours=2), actor="alice"),
        ev(item, EventKind.REOPENED, at(hours=3), actor="alice"),
    ]
    result = project(item, events, config)
    assert result.is_open is True
    assert result.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    assert result.waiting_since == at(hours=3)


# --- manual items ------------------------------------------------------------


def test_a_manually_added_item_stays_until_marked_done(config: Config) -> None:
    item = ItemIdentity.for_todo("fixed")
    events = [ev(item, EventKind.ITEM_ADDED, at(hours=1), text="write the docs")]
    added = project(item, events, config)
    assert added.state is ItemState.ACTIVE
    assert added.reasons == (AttentionReason.MANUALLY_ADDED,)
    assert added.text == "write the docs"

    events.append(ev(item, EventKind.MARKED_DONE, at(hours=2)))
    assert project(item, events, config).state is ItemState.DONE


def test_my_activity_does_not_answer_a_manual_add(config: Config) -> None:
    item = pr(80)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.ITEM_ADDED, at(hours=1), reference="gfx-rs/wgpu#80"),
        ev(item, EventKind.COMMENT, at(hours=2), by_me=True, actor="me"),
    ]
    assert project(item, events, config).reasons == (AttentionReason.MANUALLY_ADDED,)


def test_a_hand_added_item_carries_its_type_in_the_log(config: Config) -> None:
    """The identity row is a lookup index, so the type has to be derivable from
    the log on its own."""
    item = ItemIdentity(
        item_id="gh:gfx-rs/wgpu#81", owner="gfx-rs", repo="wgpu", number=81
    )
    events = [
        ev(
            item,
            EventKind.ITEM_ADDED,
            at(hours=1),
            reference="gfx-rs/wgpu#81",
            item_type="issue",
        )
    ]
    assert project(item, events, config).item_type is ItemType.ISSUE


def test_what_github_says_outranks_the_hand_added_guess(config: Config) -> None:
    """`/issues/N` is the URL GitHub redirects a pull request to, so the add's
    claim gives way however the two are ordered."""
    item = ItemIdentity(
        item_id="gh:gfx-rs/wgpu#82", owner="gfx-rs", repo="wgpu", number=82
    )
    events = [
        ev(
            item,
            EventKind.ITEM_ADDED,
            at(hours=1),
            reference="gfx-rs/wgpu#82",
            item_type="issue",
        ),
        ev(
            item,
            EventKind.ITEM_CREATED,
            at(hours=0),
            actor="alice",
            item_type="pr",
        ),
    ]
    assert project(item, events, config).item_type is ItemType.PR


# --- review decision ---------------------------------------------------------


def test_the_latest_review_decision_observation_wins(config: Config) -> None:
    """Each metadata observation carries the decision as it stood then, so the
    projection reads the last one and not the first."""
    item = pr(90)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.ITEM_METADATA, at(hours=1), review_decision="approved"),
        ev(
            item,
            EventKind.ITEM_METADATA,
            at(hours=2),
            review_decision="changes-requested",
        ),
    ]
    assert (
        project(item, events, config).review_decision
        is ReviewDecision.CHANGES_REQUESTED
    )


def test_a_decision_that_went_away_takes_the_badge_with_it(config: Config) -> None:
    """A reopened or re-requested pull request has no decision again, and the
    observation that says so is believed like any other."""
    item = pr(91)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.ITEM_METADATA, at(hours=1), review_decision="approved"),
        ev(item, EventKind.ITEM_METADATA, at(hours=2), review_decision=None),
    ]
    assert project(item, events, config).review_decision is None


def test_a_decision_the_log_does_not_know_is_no_decision(config: Config) -> None:
    """`REVIEW_REQUIRED` says a review is still owed, which is not a decision.
    Anything else GitHub may add later reads the same way rather than raising."""
    item = pr(92)
    for value in ("REVIEW_REQUIRED", "review-required", "", 7):
        events = [
            ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
            ev(item, EventKind.ITEM_METADATA, at(hours=1), review_decision=value),
        ]
        assert project(item, events, config).review_decision is None, value


def test_a_metadata_event_that_says_nothing_leaves_the_decision_alone(
    config: Config,
) -> None:
    """A payload without the key makes no claim about the review, so a standing
    decision holds across an observation that only carried a new title."""
    item = pr(93)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.ITEM_METADATA, at(hours=1), review_decision="approved"),
        ev(item, EventKind.ITEM_METADATA, at(hours=2), title="renamed"),
    ]
    result = project(item, events, config)
    assert result.review_decision is ReviewDecision.APPROVED
    assert result.title == "renamed"


def test_an_issue_and_a_todo_have_no_review_decision(config: Config) -> None:
    """Neither can be reviewed. The issue's own observations say so, and a TODO
    has no observation at all."""
    an_issue = issue(94)
    issue_events = [
        ev(an_issue, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(an_issue, EventKind.ITEM_METADATA, at(hours=1), review_decision=None),
    ]
    assert project(an_issue, issue_events, config).review_decision is None

    a_todo = ItemIdentity.for_todo("no-decision")
    todo_events = [ev(a_todo, EventKind.ITEM_ADDED, at(hours=0), text="write it up")]
    assert project(a_todo, todo_events, config).review_decision is None


# --- draft -------------------------------------------------------------------


def test_the_latest_draft_observation_wins(config: Config) -> None:
    """A draft marked ready says so on a later observation, and that is the one
    the projection reads."""
    item = pr(95)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.ITEM_METADATA, at(hours=1), is_draft=True),
    ]
    assert project(item, events, config).is_draft is True

    events.append(ev(item, EventKind.ITEM_METADATA, at(hours=2), is_draft=False))
    assert project(item, events, config).is_draft is False


def test_a_metadata_event_that_says_nothing_leaves_the_draft_alone(
    config: Config,
) -> None:
    """A payload without the key makes no claim, so a standing draft holds across
    an observation that only carried a new title."""
    item = pr(96)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.ITEM_METADATA, at(hours=1), is_draft=True),
        ev(item, EventKind.ITEM_METADATA, at(hours=2), title="renamed"),
    ]
    result = project(item, events, config)
    assert result.is_draft is True
    assert result.title == "renamed"


def test_an_issue_and_a_todo_are_never_drafts(config: Config) -> None:
    """Neither can be one. The issue's own observations say so, and a TODO has
    no observation at all."""
    an_issue = issue(97)
    issue_events = [
        ev(an_issue, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(an_issue, EventKind.ITEM_METADATA, at(hours=1), is_draft=False),
    ]
    assert project(an_issue, issue_events, config).is_draft is False

    a_todo = ItemIdentity.for_todo("no-draft")
    todo_events = [ev(a_todo, EventKind.ITEM_ADDED, at(hours=0), text="write it up")]
    assert project(a_todo, todo_events, config).is_draft is False


# --- archive sort ------------------------------------------------------------


def test_archive_sort_prefers_the_most_recent_in_tool_action(config: Config) -> None:
    item = pr(90)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=4), priority="low"),
    ]
    assert project(item, events, config).archive_sort_at == at(hours=4)


def test_archive_sort_ignores_the_add_that_put_it_on_the_list(config: Config) -> None:
    """Adding an item is not one of the actions the archive sorts by."""
    item = pr(92)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.ITEM_ADDED, at(hours=1), reference="gfx-rs/wgpu#92"),
        ev(item, EventKind.CLOSED, at(hours=6), actor="alice"),
    ]
    assert project(item, events, config).archive_sort_at == at(hours=6)


def test_archive_sort_falls_back_to_the_event_that_made_it_done(config: Config) -> None:
    item = pr(91)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.CLOSED, at(hours=3), actor="alice"),
    ]
    assert project(item, events, config).archive_sort_at == at(hours=3)


def test_archive_sort_counts_a_reactivation(config: Config) -> None:
    item = pr(93)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
        ev(item, EventKind.MADE_ACTIVE, at(hours=3)),
        ev(item, EventKind.CLOSED, at(hours=10), actor="alice"),
    ]
    assert project(item, events, config).archive_sort_at == at(hours=3)


def test_archive_sort_counts_a_reminder(config: Config) -> None:
    item = pr(94)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
        ev(
            item,
            EventKind.REMINDER_SET,
            at(hours=3),
            wake_at=at(days=30).isoformat(),
        ),
    ]
    assert project(item, events, config).archive_sort_at == at(hours=3)


def test_a_rescinded_done_does_not_place_the_item_in_the_archive(
    config: Config,
) -> None:
    """The reactivation takes the done back, so the archive reads the log as if
    it had never been pressed: the position is the reactivation, not the done."""
    item = pr(96)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=1), priority="high"),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
        ev(item, EventKind.MADE_ACTIVE, at(hours=3)),
        ev(item, EventKind.CLOSED, at(hours=10), actor="alice"),
    ]
    result = project(item, events, config)
    assert result.archive_sort_at == at(hours=3)
    assert result.archive_sort_at != at(hours=2)


# --- ordering ----------------------------------------------------------------


def test_events_may_arrive_out_of_order(config: Config) -> None:
    item = pr(95)
    ordered = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
    ]
    shuffled = [ordered[2], ordered[0], ordered[1]]
    assert project(item, shuffled, config).state is ItemState.DONE


# --- reminders ---------------------------------------------------------------


def test_a_reminder_brings_a_done_item_back_at_triage(config: Config) -> None:
    item = pr(400)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="high"),
        ev(item, EventKind.MARKED_DONE, at(hours=3)),
        ev(item, EventKind.REMINDER_SET, at(hours=4), wake_at=at(days=2).isoformat()),
    ]
    assert project(item, events, config, at(days=1)).state is ItemState.DONE

    back = project(item, events, config, at(days=3))
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.REMINDER,)
    assert back.priority == "triage"
    assert back.waiting_since == at(days=2)
    assert back.reminder is None


def test_a_reminder_on_an_active_item_keeps_its_priority(config: Config) -> None:
    """An item already active when the reminder fires gains the reason and keeps
    the priority: only a return from done resets."""
    item = pr(401)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="high"),
        ev(item, EventKind.REMINDER_SET, at(hours=3), wake_at=at(days=2).isoformat()),
    ]
    before = project(item, events, config, at(days=1))
    assert before.reasons == (AttentionReason.MENTIONED,)

    after = project(item, events, config, at(days=3))
    assert after.state is ItemState.ACTIVE
    assert after.reasons == (AttentionReason.MENTIONED, AttentionReason.REMINDER)
    assert after.priority == "high"
    # The older unanswered trigger still owns the clock.
    assert after.waiting_since == at(hours=1)


def test_marking_done_does_not_call_off_a_reminder(config: Config) -> None:
    item = pr(402)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REMINDER_SET, at(hours=1), wake_at=at(days=2).isoformat()),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
    ]
    assert project(item, events, config, at(days=1)).reminder is not None
    assert project(item, events, config, at(days=3)).reasons == (
        AttentionReason.REMINDER,
    )


def test_a_later_reminder_supersedes_the_one_it_replaces(config: Config) -> None:
    item = pr(403)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=1)),
        ev(item, EventKind.REMINDER_SET, at(hours=2), wake_at=at(days=2).isoformat()),
        ev(item, EventKind.REMINDER_SET, at(hours=3), wake_at=at(days=5).isoformat()),
    ]
    between = project(item, events, config, at(days=3))
    assert between.state is ItemState.DONE
    assert between.reminder is not None
    assert between.reminder.wake_at == at(days=5)
    assert project(item, events, config, at(days=6)).reasons == (
        AttentionReason.REMINDER,
    )


def test_a_cancelled_reminder_never_fires(config: Config) -> None:
    item = pr(404)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=1)),
        ev(item, EventKind.REMINDER_SET, at(hours=2), wake_at=at(days=2).isoformat()),
        ev(item, EventKind.REMINDER_CANCELLED, at(hours=3)),
    ]
    result = project(item, events, config, at(days=6))
    assert result.state is ItemState.DONE
    assert result.reminder is None


def test_a_recorded_reminder_fire_matches_the_virtual_one(config: Config) -> None:
    item = pr(405)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=1)),
        ev(item, EventKind.REMINDER_SET, at(hours=2), wake_at=at(days=2).isoformat()),
    ]
    virtual = project(item, events, config, at(days=3))

    events.append(ev(item, EventKind.REMINDER_FIRED, at(days=2)))
    recorded = project(item, events, config, at(days=3))
    assert recorded.state is virtual.state
    assert recorded.reasons == virtual.reasons
    assert recorded.waiting_since == virtual.waiting_since
    assert recorded.priority == virtual.priority


def test_a_reminder_that_also_snoozes_is_quiet_then_returns(config: Config) -> None:
    item = pr(406)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=1)),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(days=2).isoformat()),
        ev(
            item,
            EventKind.REMINDER_SET,
            at(hours=2),
            wake_at=at(days=2).isoformat(),
            also_snooze=True,
        ),
    ]
    asleep = project(item, events, config, at(days=1))
    assert asleep.state is ItemState.DONE
    assert asleep.snooze is not None
    assert asleep.reminder is not None
    assert asleep.reminder.also_snooze is True

    back = project(item, events, config, at(days=3))
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.REMINDER,)
    assert back.snooze is None


def test_activity_does_not_answer_a_reminder(config: Config) -> None:
    item = pr(407)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=1)),
        ev(item, EventKind.REMINDER_SET, at(hours=2), wake_at=at(days=2).isoformat()),
        ev(item, EventKind.COMMENT, at(days=3), by_me=True, actor="me"),
    ]
    assert project(item, events, config, at(days=4)).reasons == (
        AttentionReason.REMINDER,
    )


def test_a_reminder_fires_through_a_snooze_on_a_done_item(config: Config) -> None:
    """Snoozed while done, with an earlier reminder: the item comes back at the
    reminder, not six days later when the snooze would have woken it."""
    item = pr(408)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=1), priority="high"),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=3),
            wake_at=at(days=8).isoformat(),
            priority="high",
        ),
        ev(item, EventKind.REMINDER_SET, at(hours=4), wake_at=at(days=2).isoformat()),
    ]
    assert project(item, events, config, at(days=1)).state is ItemState.DONE

    back = project(item, events, config, at(days=3))
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.REMINDER,)
    # Returning from done is an entry, so the reminder's Triage reset applies.
    assert back.priority == "triage"
    assert back.snooze is None
    assert back.waiting_since == at(days=2)

    # The snooze's own wake, when its time comes, does nothing extra.
    later = project(item, events, config, at(days=9))
    assert later.state is ItemState.ACTIVE
    assert later.reasons == (AttentionReason.REMINDER,)
    assert later.priority == "triage"
    assert later.waiting_since == at(days=2)


def test_a_reminder_resurfaces_an_item_a_snooze_was_suppressing(
    config: Config,
) -> None:
    """Snoozed while active, with an earlier reminder. The item was not visibly
    active, so the reminder is not the no-op it is on one I can see: it comes
    back carrying its still-unanswered reasons and the reminder alongside."""
    item = pr(409)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="high"),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=3),
            wake_at=at(days=8).isoformat(),
            priority="high",
        ),
        ev(item, EventKind.REMINDER_SET, at(hours=4), wake_at=at(days=2).isoformat()),
    ]
    assert project(item, events, config, at(days=1)).state is ItemState.DONE

    back = project(item, events, config, at(days=3))
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (
        AttentionReason.REVIEW_REQUESTED,
        AttentionReason.REMINDER,
    )
    # A suppressed item resurfacing returns on the snooze's terms, keeping the
    # priority it preserved; the Triage reset belongs to a return from done.
    assert back.priority == "high"
    assert back.snooze is None
    assert back.waiting_since == at(hours=1)

    later = project(item, events, config, at(days=9))
    assert later.reasons == back.reasons
    assert later.priority == "high"
    assert later.waiting_since == at(hours=1)


def test_a_recorded_fire_through_a_snooze_matches_the_virtual_one(
    config: Config,
) -> None:
    item = pr(410)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW_REQUESTED, at(hours=1), actor="alice"),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=3),
            wake_at=at(days=8).isoformat(),
        ),
        ev(item, EventKind.REMINDER_SET, at(hours=4), wake_at=at(days=2).isoformat()),
    ]
    virtual = project(item, events, config, at(days=9))

    # The fire on its own — what a timer pass between the two instants writes.
    fired = [*events, ev(item, EventKind.REMINDER_FIRED, at(days=2))]
    # And with the snooze's own wake recorded behind it, from a later pass.
    both = [*fired, ev(item, EventKind.SNOOZE_WOKE, at(days=8))]
    for recorded in (fired, both):
        result = project(item, recorded, config, at(days=9))
        assert result.state is virtual.state
        assert result.reasons == virtual.reasons
        assert result.priority == virtual.priority
        assert result.waiting_since == virtual.waiting_since
        assert result.snooze is None


def test_a_combined_snooze_and_reminder_on_an_active_item(config: Config) -> None:
    """Fire and snooze wake at the same instant. The reminder reason arms all the
    same, and the item underneath was active, so its priority survives."""
    item = pr(411)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MENTIONED, at(hours=1), actor="bob"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=2), priority="high"),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=3),
            wake_at=at(days=2).isoformat(),
            priority="high",
        ),
        ev(
            item,
            EventKind.REMINDER_SET,
            at(hours=3),
            wake_at=at(days=2).isoformat(),
            also_snooze=True,
        ),
    ]
    assert project(item, events, config, at(days=1)).state is ItemState.DONE

    back = project(item, events, config, at(days=3))
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.MENTIONED, AttentionReason.REMINDER)
    assert back.priority == "high"
    assert back.waiting_since == at(hours=1)
    assert back.snooze is None


def test_a_combined_snooze_and_reminder_on_a_done_item_returns_at_triage(
    config: Config,
) -> None:
    """Same instant, but nothing was left unanswered underneath the snooze, so
    the fire is a return from done and resets."""
    item = pr(412)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=1), priority="high"),
        ev(item, EventKind.MARKED_DONE, at(hours=2)),
        ev(
            item,
            EventKind.SNOOZED,
            at(hours=3),
            wake_at=at(days=2).isoformat(),
            priority="high",
        ),
        ev(
            item,
            EventKind.REMINDER_SET,
            at(hours=3),
            wake_at=at(days=2).isoformat(),
            also_snooze=True,
        ),
    ]
    back = project(item, events, config, at(days=3))
    assert back.state is ItemState.ACTIVE
    assert back.reasons == (AttentionReason.REMINDER,)
    assert back.priority == "triage"
    assert back.waiting_since == at(days=2)
    assert back.snooze is None


# --- repository kind changes -------------------------------------------------


def test_a_repo_going_exclusive_arms_the_sweep_past_a_synthetic_watermark(
    config: Config,
) -> None:
    """The PR-155 shape: settled while the repo was shared, swept once it is not."""
    item = issue(155)  # connorf/solo
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.SYNTHETIC_DONE, at(hours=1)),
        kind_change(item, at(days=4), RepoKind.EXCLUSIVE),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.EXCLUSIVE_SWEEP,)
    # The clock still runs from the item's creation, not from the kind change.
    assert result.waiting_since == at(hours=0)


def test_a_repo_going_shared_retires_the_sweep_pill(config: Config) -> None:
    item = issue(156)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        kind_change(item, at(days=4), RepoKind.SHARED),
    ]
    result = project(item, events, config)
    # An observed change: the pill and its clock go, the item stays on the list.
    assert result.state is ItemState.ACTIVE
    assert result.reasons == ()
    assert result.waiting_since is None


def test_a_kind_change_does_not_sweep_my_own_or_closed_items(config: Config) -> None:
    mine = issue(157)
    closed = issue(158)
    when = at(days=4)
    assert (
        project(
            mine,
            [
                ev(mine, EventKind.ITEM_CREATED, at(hours=0), actor="me", by_me=True),
                ev(mine, EventKind.SYNTHETIC_DONE, at(hours=1)),
                kind_change(mine, when, RepoKind.EXCLUSIVE),
            ],
            config,
        ).reasons
        == ()
    )
    assert (
        project(
            closed,
            [
                ev(closed, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
                ev(closed, EventKind.CLOSED, at(hours=1), actor="alice"),
                kind_change(closed, when, RepoKind.EXCLUSIVE),
            ],
            config,
        ).reasons
        == ()
    )


# --- the synthetic watermark settles by log order ----------------------------


def _recorded(event: Event, seq: int) -> Event:
    """The same event as the store would hand it back, at a log position."""
    return event.with_seq(seq, event.occurred_at)


def test_a_synthetic_watermark_settles_only_what_was_already_recorded(
    config: Config,
) -> None:
    item = pr(500)
    events = [
        _recorded(ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"), 1),
        _recorded(ev(item, EventKind.SYNTHETIC_DONE, at(hours=6)), 2),
        # Discovered by a later refresh: it happened before the watermark, but
        # the tool had not recorded it when it wrote one.
        _recorded(ev(item, EventKind.ASSIGNED, at(hours=3), actor="alice"), 9),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.ASSIGNED,)
    assert result.waiting_since == at(hours=3)


def test_a_watermark_i_wrote_myself_still_settles_by_time(config: Config) -> None:
    item = pr(501)
    events = [
        _recorded(ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"), 1),
        _recorded(ev(item, EventKind.MARKED_DONE, at(hours=6)), 2),
        _recorded(ev(item, EventKind.ASSIGNED, at(hours=3), actor="alice"), 9),
    ]
    assert project(item, events, config).state is ItemState.DONE


# --- watched activity --------------------------------------------------------


def test_watched_activity_returns_an_item_i_never_joined(config: Config) -> None:
    """The #596 shape: filed done from a watched repo, then somebody speaks."""
    item = pr(596)
    events = [
        _recorded(ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"), 1),
        _recorded(ev(item, EventKind.SYNTHETIC_DONE, at(hours=1)), 2),
        _recorded(ev(item, EventKind.COMMENT, at(days=4), actor="bob"), 9),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.ACTIVE
    assert result.reasons == (AttentionReason.WATCHED_ACTIVITY,)
    assert result.waiting_since == at(days=4)


def test_a_review_by_someone_else_is_watched_activity(config: Config) -> None:
    item = pr(597)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW, at(hours=2), actor="bob"),
    ]
    assert project(item, events, config).reasons == (AttentionReason.WATCHED_ACTIVITY,)


def test_a_bot_comment_is_watched_activity_too(config: Config) -> None:
    item = pr(598)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.COMMENT, at(hours=2), actor="dependabot[bot]"),
    ]
    assert project(item, events, config).reasons == (AttentionReason.WATCHED_ACTIVITY,)


def test_backfilled_comments_behind_the_watermark_stay_settled(
    config: Config,
) -> None:
    """Nothing mass-activates: the log the watermark covered stays covered."""
    item = pr(599)
    events = [
        _recorded(ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"), 1),
        _recorded(ev(item, EventKind.COMMENT, at(hours=2), actor="bob"), 2),
        _recorded(ev(item, EventKind.COMMENT, at(hours=3), actor="carol"), 3),
        _recorded(ev(item, EventKind.SYNTHETIC_DONE, at(hours=4)), 4),
    ]
    result = project(item, events, config)
    assert result.state is ItemState.DONE
    assert result.reasons == ()


def test_a_thread_i_joined_replies_rather_than_watches(config: Config) -> None:
    item = pr(600)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.REVIEW, at(hours=1), by_me=True, actor="me"),
        ev(item, EventKind.COMMENT, at(hours=2), actor="bob"),
    ]
    # One event, one reason: participation decides which, never both.
    assert project(item, events, config).reasons == (AttentionReason.THREAD_REPLY,)


def test_my_comment_answers_watched_activity_and_joins_the_thread(
    config: Config,
) -> None:
    item = pr(601)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.COMMENT, at(hours=1), actor="bob"),
    ]
    assert project(item, events, config).reasons == (AttentionReason.WATCHED_ACTIVITY,)

    events.append(ev(item, EventKind.COMMENT, at(hours=2), by_me=True, actor="me"))
    answered = project(item, events, config)
    assert answered.reasons == ()
    assert answered.waiting_since is None

    # I have participated now, so what comes next is a reply to me.
    events.append(ev(item, EventKind.COMMENT, at(hours=3), actor="carol"))
    assert project(item, events, config).reasons == (AttentionReason.THREAD_REPLY,)


def test_watched_activity_rearms_after_i_act(config: Config) -> None:
    item = pr(602)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.COMMENT, at(hours=1), actor="bob"),
        # A push is an action of mine but not participation in the thread.
        ev(item, EventKind.PUSHED, at(hours=2), by_me=True, actor="me"),
    ]
    assert project(item, events, config).reasons == ()

    events.append(ev(item, EventKind.COMMENT, at(hours=3), actor="carol"))
    rearmed = project(item, events, config)
    assert rearmed.reasons == (AttentionReason.WATCHED_ACTIVITY,)
    assert rearmed.waiting_since == at(hours=3)


def test_watched_activity_survives_a_snooze(config: Config) -> None:
    item = pr(603)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.COMMENT, at(hours=1), actor="bob"),
        ev(item, EventKind.SNOOZED, at(hours=2), wake_at=at(days=7).isoformat()),
        ev(item, EventKind.COMMENT, at(days=3), actor="carol"),
    ]
    asleep = project(item, events, config, now=at(days=4))
    assert asleep.state is ItemState.DONE

    awake = project(item, events, config, now=at(days=8))
    assert awake.state is ItemState.ACTIVE
    assert awake.reasons == (AttentionReason.WATCHED_ACTIVITY,)
    # The clock runs from the oldest unanswered trigger, snooze or no snooze.
    assert awake.waiting_since == at(hours=1)


def test_watched_activity_is_answered_by_my_activity(config: Config) -> None:
    """Not a `SELF_ANSWERED_ONLY` reason: it settles like a thread reply."""
    item = pr(604)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.COMMENT, at(hours=1), actor="bob"),
        ev(item, EventKind.PUSHED, at(hours=2), by_me=True, actor="me"),
    ]
    settled = project(item, events, config)
    assert settled.reasons == ()
    # Answering never takes the item off the list.
    assert settled.state is ItemState.ACTIVE


# --- unread ------------------------------------------------------------------


def test_a_new_item_is_unread_until_its_first_read(config: Config) -> None:
    item = pr(700)
    events = [ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice")]
    assert project(item, events, config).unread is True

    events.append(ev(item, EventKind.MARKED_READ, at(hours=1)))
    assert project(item, events, config).unread is False


def test_someone_elses_activity_stands_a_read_item_unread_again(
    config: Config,
) -> None:
    item = pr(701)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_READ, at(hours=1)),
        ev(item, EventKind.COMMENT, at(hours=2), actor="bob"),
    ]
    assert project(item, events, config).unread is True


def test_my_own_activity_stands_nothing_unread(config: Config) -> None:
    item = pr(702)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_READ, at(hours=1)),
        ev(item, EventKind.COMMENT, at(hours=2), by_me=True, actor="me"),
        ev(item, EventKind.PUSHED, at(hours=3), by_me=True, actor="me"),
    ]
    assert project(item, events, config).unread is False


def test_a_metadata_move_says_nothing_about_unread(config: Config) -> None:
    """A metadata event carries no actor: a decision or a draft flag changing
    is observed state, not someone acting on the item."""
    item = pr(703)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_READ, at(hours=1)),
        ev(item, EventKind.ITEM_METADATA, at(hours=2), review_decision="approved"),
    ]
    assert project(item, events, config).unread is False


def test_marking_done_reads_the_item_and_a_rescind_keeps_the_read(
    config: Config,
) -> None:
    item = pr(704)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_DONE, at(hours=1)),
    ]
    assert project(item, events, config).unread is False

    # Reactivating restores the item, not the fact I looked at it.
    events.append(ev(item, EventKind.MADE_ACTIVE, at(hours=2)))
    returned = project(item, events, config)
    assert returned.state is ItemState.ACTIVE
    assert returned.unread is False


def test_keeping_unread_takes_back_the_read(config: Config) -> None:
    item = pr(705)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.MARKED_READ, at(hours=1)),
        ev(item, EventKind.KEPT_UNREAD, at(hours=2)),
    ]
    assert project(item, events, config).unread is True

    # A later read stands as usual; keeping unread is not a permanent state.
    events.append(ev(item, EventKind.MARKED_READ, at(hours=3)))
    assert project(item, events, config).unread is False


def test_a_priority_change_reads_nothing(config: Config) -> None:
    item = pr(706)
    events = [
        ev(item, EventKind.ITEM_CREATED, at(hours=0), actor="alice"),
        ev(item, EventKind.PRIORITY_CHANGED, at(hours=1), priority="high"),
    ]
    assert project(item, events, config).unread is True
