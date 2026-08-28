from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta

import pytest
from conftest import T0, at

from oss_dashboard.insights.engine import (
    PERCENTILES,
    AssigneeSpan,
    AuthorWait,
    Close,
    Note,
    PrTrace,
    PrWaiting,
    ReviewerWait,
    Side,
    PhaseKind,
    SnapshotEntry,
    Span,
    TraceInterval,
    WeekSample,
    WeekThroughput,
    WindowWait,
    derive_repository,
    derive_traces,
    derive_waiting,
    has_write,
    percentile,
    reviewer_waits,
    snapshot_of,
    week_start,
    weekly_samples,
    weekly_throughput,
)
from oss_dashboard.insights.models import (
    EventKind,
    PrSnapshot,
    PrState,
    Rule,
    TimelineEvent,
)

AUTHOR = "dev"
_7D = timedelta(days=7)


def snap(number: int = 1, **overrides: object) -> PrSnapshot:
    fields: dict[str, object] = {
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"pull request {number}",
        "author": AUTHOR,
        "author_association": "CONTRIBUTOR",
        "state": PrState.OPEN,
        "is_draft": False,
        "created_at": at(),
        "updated_at": at(days=30),
        "closed_at": None,
        "merged_at": None,
        "assignees": (),
    }
    fields.update(overrides)
    return PrSnapshot(**fields)  # type: ignore[arg-type]


_keys = 0


def tev(
    kind: EventKind,
    when: datetime,
    *,
    number: int = 1,
    actor: str = "rev",
    association: str = "MEMBER",
    review_state: str | None = None,
    subject: str | None = None,
    key: str | None = None,
) -> TimelineEvent:
    global _keys
    _keys += 1
    return TimelineEvent(
        key=key if key is not None else f"e{_keys:04d}",
        number=number,
        kind=kind,
        actor=actor,
        actor_association=association,
        review_state=review_state,
        subject=subject,
        occurred_at=when,
    )


def waiting(
    pr: PrSnapshot,
    events: Sequence[TimelineEvent],
    *,
    rule: Rule = Rule.ASSIGNEE,
    permissions: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> PrWaiting:
    return derive_waiting(
        pr, events, rule, permissions or {}, now if now is not None else at(days=30)
    )


def weeks(
    prs: Sequence[PrSnapshot],
    events: Sequence[TimelineEvent],
    now: datetime,
    *,
    rule: Rule = Rule.ASSIGNEE,
) -> list[WeekSample]:
    """The samples of one derivation, the way the page reads them."""
    return weekly_samples(prs, derive_repository(prs, events, rule, {}, now), now)


def trace(
    pr: PrSnapshot,
    events: Sequence[TimelineEvent],
    *,
    rule: Rule = Rule.ASSIGNEE,
) -> PrTrace:
    """One PR's trace, which carries no clock."""
    return derive_traces([pr], events, rule, {})[0]


def snapshot(
    prs: Sequence[PrSnapshot],
    events: Sequence[TimelineEvent],
    start: datetime,
    end: datetime,
    now: datetime,
    *,
    rule: Rule = Rule.ASSIGNEE,
) -> tuple[SnapshotEntry, ...]:
    """The window's snapshot, from one derivation."""
    return snapshot_of(derive_traces(prs, events, rule, {}), start, end, now)


def drawn(
    entry: SnapshotEntry, *sides: Side
) -> tuple[Side, datetime, datetime | None, timedelta] | None:
    """The wait a row draws, flattened: its side, start, end, and the clock.

    `sides` is the waiting-for filter, which picks the side the row reads.
    """
    wait = entry.shown(sides)
    return None if wait is None else (wait.side, wait.start, wait.end, wait.waited)


# -- clock starts -------------------------------------------------------------


def test_a_non_draft_pr_waits_for_a_reviewer_from_creation() -> None:
    result = waiting(snap(), [])

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at()
    assert result.waited == timedelta(days=30)
    assert result.note is Note.NO_REVIEW
    assert result.approved is False
    assert result.reviewer_waits == (ReviewerWait(at(), None),)


def test_a_pr_filed_as_a_draft_waits_for_no_one() -> None:
    result = waiting(snap(is_draft=True), [])

    assert result.waiting_for is None
    assert result.waiting_since is None
    assert result.waited is None
    assert result.note is Note.DRAFT
    assert result.reviewer_waits == ()


def test_leaving_draft_starts_the_clock_at_that_moment() -> None:
    events = [tev(EventKind.READY, at(days=3), actor=AUTHOR)]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=3)
    assert result.reviewer_waits == (ReviewerWait(at(days=3), None),)


def test_going_back_to_draft_suspends_everything() -> None:
    events = [tev(EventKind.DRAFT, at(days=2), actor=AUTHOR)]
    result = waiting(snap(is_draft=True), events)

    assert result.waiting_for is None
    assert result.waiting_since is None
    assert result.note is Note.DRAFT
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=2)),)


def test_a_snapshot_that_says_draft_ends_the_wait_even_with_no_event() -> None:
    result = waiting(snap(is_draft=True, updated_at=at(days=4)), [])

    assert result.waiting_for is None
    assert result.reviewer_waits == ()


def test_a_review_during_draft_runs_no_clock() -> None:
    events = [
        tev(EventKind.DRAFT, at(days=1), actor=AUTHOR),
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
    ]
    result = waiting(snap(is_draft=True), events)

    assert result.waiting_for is None
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=1)),)


def test_reopening_restarts_a_reviewer_wait() -> None:
    events = [
        tev(EventKind.CLOSED, at(days=2), actor=AUTHOR),
        tev(EventKind.REOPENED, at(days=5), actor=AUTHOR),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=5)
    assert result.note is Note.NO_REVIEW
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=2)),
        ReviewerWait(at(days=5), None),
    )


def test_reopening_a_reviewed_pr_says_it_awaits_review() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=1), review_state="COMMENTED"),
        tev(EventKind.CLOSED, at(days=2), actor=AUTHOR),
        tev(EventKind.REOPENED, at(days=5), actor=AUTHOR),
    ]
    result = waiting(snap(), events)

    assert result.note is Note.AWAITING_REVIEW


def test_a_pr_reopened_while_draft_stays_suspended() -> None:
    events = [
        tev(EventKind.DRAFT, at(days=1), actor=AUTHOR),
        tev(EventKind.CLOSED, at(days=2), actor=AUTHOR),
        tev(EventKind.REOPENED, at(days=3), actor=AUTHOR),
    ]
    result = waiting(snap(is_draft=True), events)

    assert result.waiting_for is None
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=1)),)


# -- the response rule --------------------------------------------------------


def test_a_review_by_someone_who_could_merge_hands_over_under_every_rule() -> None:
    """The reviewer is a MEMBER, so all three rules count the review."""
    events = [tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED")]
    for rule in Rule:
        result = waiting(snap(), events, rule=rule)
        assert result.waiting_for is Side.AUTHOR, rule
        assert result.waiting_since == at(days=2), rule
        assert result.note is Note.CHANGES_REQUESTED, rule


@pytest.mark.parametrize("rule", [Rule.WRITE, Rule.REVIEWS])
def test_a_review_without_merge_rights_changes_nothing_under_those_rules(
    rule: Rule,
) -> None:
    """Two rules gate on merge rights: a review by someone who could not merge
    it does not end the wait, does not start the author's, and is not even a
    review the notes have seen."""
    events = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="drifter",
            association="CONTRIBUTOR",
            review_state="CHANGES_REQUESTED",
        )
    ]
    result = waiting(snap(), events, rule=rule)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at()
    assert result.waited == timedelta(days=30)
    assert result.note is Note.NO_REVIEW
    assert result.reviewer_waits == (ReviewerWait(at(), None),)
    assert result.author_waits == ()


def test_the_assignee_rule_still_counts_a_review_without_merge_rights() -> None:
    """The rules part company here: what is nothing to the other two is an
    ordinary reviewer action to this one."""
    events = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="drifter",
            association="CONTRIBUTOR",
            review_state="CHANGES_REQUESTED",
        )
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=4)
    assert result.note is Note.CHANGES_REQUESTED
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=4)),)


@pytest.mark.parametrize("rule", [Rule.WRITE, Rule.REVIEWS])
def test_access_that_is_unknown_is_not_write_access(rule: Rule) -> None:
    """Neither source can say, so the review is not counted. The cache is what
    settles it: with a permission on file the same review hands over."""
    events = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="drifter",
            association="",
            review_state="CHANGES_REQUESTED",
        )
    ]
    assert waiting(snap(), events, rule=rule).waiting_for is Side.REVIEWER
    settled = waiting(
        snap(), events, rule=rule, permissions={"drifter": "maintain"}
    )
    assert settled.waiting_for is Side.AUTHOR
    assert settled.waiting_since == at(days=4)


@pytest.mark.parametrize("rule", [Rule.WRITE, Rule.REVIEWS])
def test_a_request_for_changes_without_merge_rights_moves_nothing(
    rule: Rule,
) -> None:
    """Nothing at all includes the badge and the side: the approval stands, and
    the clock the approval started keeps running.

    The assignee rule reads the same review as an ordinary reviewer action —
    see `test_a_request_for_changes_without_write_access_keeps_the_badge`.
    """
    events = [
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(
            EventKind.REVIEW,
            at(days=6),
            actor="drifter",
            association="CONTRIBUTOR",
            review_state="CHANGES_REQUESTED",
        ),
    ]
    result = waiting(snap(), events, rule=rule)

    assert result.approved is True
    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=4)
    assert result.note is Note.APPROVED


def test_the_authors_own_review_is_not_a_reviewer_action() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), actor=AUTHOR, review_state="APPROVED")
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at()
    assert result.approved is False


def test_the_reviews_only_rule_ignores_every_comment() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(hours=1), subject="alice"),
        tev(EventKind.COMMENT, at(days=2), actor="alice"),
        tev(EventKind.THREAD_COMMENT, at(days=3), actor="alice"),
    ]
    result = waiting(
        snap(), events, rule=Rule.REVIEWS, permissions={"alice": "admin"}
    )

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at()


def test_the_assignee_rule_counts_a_comment_by_an_assignee() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(hours=1), actor="boss", subject="alice"),
        tev(EventKind.COMMENT, at(days=2), actor="alice"),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=2)
    assert result.note is Note.COMMENT_LEFT


def test_the_assignee_rule_ignores_a_comment_by_someone_else() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(hours=1), subject="alice"),
        tev(EventKind.COMMENT, at(days=2), actor="bob"),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at()


def test_the_assignee_set_is_the_one_at_the_time_of_the_comment() -> None:
    events = [
        # Before the assignment: not a reviewer action.
        tev(EventKind.COMMENT, at(days=1), actor="alice"),
        tev(EventKind.ASSIGNED, at(days=2), subject="alice"),
        # Now it is.
        tev(EventKind.COMMENT, at(days=3), actor="alice"),
        tev(EventKind.PUSH, at(days=4), actor=AUTHOR),
        tev(EventKind.UNASSIGNED, at(days=5), subject="alice"),
        # No longer.
        tev(EventKind.COMMENT, at(days=6), actor="alice"),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=4)
    assert result.note is Note.AUTHOR_REPLIED
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=3)),
        ReviewerWait(at(days=4), None),
    )


def test_a_self_assignment_names_the_assignee_in_the_actor() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(days=1), actor="alice", subject=None),
        tev(EventKind.COMMENT, at(days=2), actor="alice"),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=2)


def test_the_assignee_rule_ignores_the_authors_own_assignment() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(days=1), actor=AUTHOR, subject=AUTHOR),
        tev(EventKind.COMMENT, at(days=2), actor=AUTHOR),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at()


def test_the_write_rule_reads_the_association_when_the_cache_is_silent() -> None:
    member = [tev(EventKind.COMMENT, at(days=2), actor="alice", association="MEMBER")]
    assert waiting(snap(), member, rule=Rule.WRITE).waiting_for is Side.AUTHOR

    outsider = [
        tev(EventKind.COMMENT, at(days=2), actor="alice", association="CONTRIBUTOR")
    ]
    assert waiting(snap(), outsider, rule=Rule.WRITE).waiting_for is Side.REVIEWER

    unknown = [tev(EventKind.COMMENT, at(days=2), actor="alice", association="NONE")]
    assert waiting(snap(), unknown, rule=Rule.WRITE).waiting_for is Side.REVIEWER


def test_the_write_rule_lets_the_permission_cache_win() -> None:
    events = [
        tev(EventKind.COMMENT, at(days=2), actor="alice", association="CONTRIBUTOR")
    ]
    result = waiting(
        snap(), events, rule=Rule.WRITE, permissions={"alice": "maintain"}
    )
    assert result.waiting_for is Side.AUTHOR

    denied = [tev(EventKind.COMMENT, at(days=2), actor="alice", association="MEMBER")]
    result = waiting(
        snap(), denied, rule=Rule.WRITE, permissions={"alice": "triage"}
    )
    assert result.waiting_for is Side.REVIEWER


@pytest.mark.parametrize(
    ("permission", "expected"),
    [
        ("admin", True),
        ("maintain", True),
        ("write", True),
        ("triage", False),
        ("read", False),
    ],
)
def test_has_write_prefers_the_permission_cache(
    permission: str, expected: bool
) -> None:
    assert has_write("Alice", "NONE", {"alice": permission}) is expected
    # The cache also overrules an association that disagrees.
    assert has_write("alice", "OWNER", {"alice": permission}) is expected


@pytest.mark.parametrize(
    ("association", "expected"),
    [
        ("OWNER", True),
        ("MEMBER", True),
        ("COLLABORATOR", True),
        ("CONTRIBUTOR", False),
        ("FIRST_TIME_CONTRIBUTOR", False),
        ("FIRST_TIMER", False),
        ("MANNEQUIN", False),
        ("NONE", False),
        ("", None),
    ],
)
def test_has_write_falls_back_to_the_association(
    association: str, expected: bool | None
) -> None:
    assert has_write("alice", association, {}) is expected


def test_has_write_says_unknown_when_neither_source_can_answer() -> None:
    assert has_write("alice", None, {}) is None
    assert has_write("alice", "SOMETHING_NEW", {"bob": "admin"}) is None


# -- the approval exception ---------------------------------------------------


def test_an_approval_leaves_the_pr_waiting_for_the_reviewer() -> None:
    events = [tev(EventKind.REVIEW, at(days=4), review_state="APPROVED")]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=4)
    assert result.approved is True
    assert result.note is Note.APPROVED
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=4)),
        ReviewerWait(at(days=4), None),
    )


def test_a_push_after_an_approval_keeps_the_clock_intact() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(EventKind.PUSH, at(days=6), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=8), actor="rev"),
        tev(EventKind.COMMENT, at(days=9), actor=AUTHOR),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=4)
    assert result.approved is True


def test_a_write_access_request_for_changes_takes_the_approval_away() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(EventKind.PUSH, at(days=6), actor=AUTHOR),
        tev(EventKind.REVIEW, at(days=8), review_state="CHANGES_REQUESTED"),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=8)
    assert result.approved is False
    assert result.note is Note.CHANGES_REQUESTED
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=4)),
        ReviewerWait(at(days=4), at(days=8)),
    )


def test_an_assignee_comment_leaves_the_approved_badge_standing() -> None:
    """The nit moves the side and the clock; the approval still stands."""
    events = [
        tev(EventKind.ASSIGNED, at(hours=1), subject="alice"),
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(EventKind.COMMENT, at(days=6), actor="alice"),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=6)
    assert result.note is Note.COMMENT_LEFT
    assert result.approved is True


def test_a_comment_review_leaves_the_approved_badge_standing() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(EventKind.REVIEW, at(days=6), actor="other", review_state="COMMENTED"),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.AUTHOR
    assert result.note is Note.REVIEW_LEFT
    assert result.approved is True


@pytest.mark.parametrize("association", ["CONTRIBUTOR", "NONE"])
def test_a_request_for_changes_without_write_access_keeps_the_badge(
    association: str,
) -> None:
    """Only someone who could merge the PR can supersede an approval."""
    events = [
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(
            EventKind.REVIEW,
            at(days=6),
            actor="drifter",
            association=association,
            review_state="CHANGES_REQUESTED",
        ),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.AUTHOR
    assert result.note is Note.CHANGES_REQUESTED
    assert result.approved is True


def test_a_badge_a_nit_did_not_take_away_still_shows_in_a_later_week() -> None:
    """What the approved-but-unmerged count reads, week by week."""
    events = [
        tev(EventKind.ASSIGNED, at(hours=1), subject="alice"),
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(EventKind.COMMENT, at(days=6), actor="alice"),
        tev(EventKind.REVIEW, at(days=20), review_state="CHANGES_REQUESTED"),
    ]
    pr = snap()
    now = at(days=30)

    def badges(start: datetime, end: datetime) -> list[tuple[bool, Side | None]]:
        entries = snapshot([pr], events, start, end, now, rule=Rule.ASSIGNEE)
        return [
            (entry.approved, wait.side if (wait := entry.shown()) else None)
            for entry in entries
        ]

    assert badges(at(days=1), at(days=3)) == [(False, Side.REVIEWER)]
    # The window holds a 2d reviewer wait and a 3d author one, so the row reads
    # the author's, which is the longer.
    assert badges(at(days=5), at(days=9)) == [(True, Side.AUTHOR)]
    assert badges(at(days=15), at(days=18)) == [(True, Side.AUTHOR)]
    assert badges(at(days=21), at(days=25)) == [(False, Side.AUTHOR)]


def test_a_second_approval_re_arms_the_clock() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(EventKind.REVIEW, at(days=6), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=7), actor=AUTHOR),
        tev(EventKind.REVIEW, at(days=9), review_state="APPROVED"),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=9)
    assert result.approved is True
    assert result.note is Note.APPROVED


@pytest.mark.parametrize("state", ["CHANGES_REQUESTED", "COMMENTED", "DISMISSED", ""])
def test_any_non_approval_review_state_hands_the_pr_to_the_author(state: str) -> None:
    events = [tev(EventKind.REVIEW, at(days=2), review_state=state or None)]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=2)
    expected = Note.CHANGES_REQUESTED if state == "CHANGES_REQUESTED" else Note.REVIEW_LEFT
    assert result.note is expected


# -- the exception is gated on write access -----------------------------------


def test_an_approval_without_write_access_hands_the_pr_to_the_author() -> None:
    events = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="drifter",
            association="CONTRIBUTOR",
            review_state="APPROVED",
        )
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=4)
    assert result.approved is False
    assert result.note is Note.REVIEW_LEFT
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=4)),)


def test_an_approval_by_an_unknown_user_confers_no_badge_either() -> None:
    """Unknown is not write access: an approximate answer never earns the
    exception."""
    events = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="ghost",
            association="",
            review_state="APPROVED",
        )
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.AUTHOR
    assert result.approved is False


def test_the_permission_cache_decides_the_gate_over_the_association() -> None:
    outsider = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="alice",
            association="CONTRIBUTOR",
            review_state="APPROVED",
        )
    ]
    result = waiting(snap(), outsider, permissions={"alice": "maintain"})
    assert result.waiting_for is Side.REVIEWER
    assert result.approved is True

    member = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="alice",
            association="MEMBER",
            review_state="APPROVED",
        )
    ]
    result = waiting(snap(), member, permissions={"alice": "read"})
    assert result.waiting_for is Side.AUTHOR
    assert result.approved is False


@pytest.mark.parametrize("rule", list(Rule))
def test_an_approval_without_merge_rights_confers_no_badge_under_any_rule(
    rule: Rule,
) -> None:
    """The badge turns on write access under every rule. What else the review
    does is the rule's business: the assignee rule counts it as an ordinary
    reviewer action, and the two rules that gate on merge rights count it as
    nothing at all — the reviewer's clock runs straight through it.
    """
    events = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="drifter",
            association="CONTRIBUTOR",
            review_state="APPROVED",
        )
    ]
    result = waiting(snap(), events, rule=rule)

    assert result.approved is False, rule
    if rule is Rule.ASSIGNEE:
        assert result.waiting_for is Side.AUTHOR, rule
        assert result.waiting_since == at(days=4), rule
    else:
        assert result.waiting_for is Side.REVIEWER, rule
        assert result.waiting_since == at(), rule
        assert result.reviewer_waits == (ReviewerWait(at(), None),), rule


def test_an_approval_without_write_access_leaves_an_earned_badge_alone() -> None:
    """It is an ordinary reviewer action: it moves the side, not the badge."""
    events = [
        tev(EventKind.REVIEW, at(days=4), review_state="APPROVED"),
        tev(
            EventKind.REVIEW,
            at(days=6),
            actor="drifter",
            association="CONTRIBUTOR",
            review_state="APPROVED",
        ),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=6)
    assert result.approved is True
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=4)),
        ReviewerWait(at(days=4), at(days=6)),
    )


# -- the author's response ----------------------------------------------------


def test_only_the_first_author_response_moves_the_clock() -> None:
    # The document's own example: reviewed four weeks ago, pushed three weeks
    # ago, pushed again one week ago; waiting three weeks.
    now = at(days=28)
    events = [
        tev(EventKind.REVIEW, at(days=0, hours=1), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=7), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=21), actor=AUTHOR),
        tev(EventKind.COMMENT, at(days=24), actor=AUTHOR),
    ]
    result = waiting(snap(), events, now=now)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=7)
    assert result.waited == timedelta(days=21)
    assert result.note is Note.AUTHOR_REPLIED


def test_a_push_by_anyone_is_an_author_response() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=3), actor="maintainer"),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=3)


def test_a_comment_by_a_third_party_is_not_an_author_response() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.COMMENT, at(days=3), actor="bystander", association="NONE"),
    ]
    result = waiting(snap(), events, rule=Rule.REVIEWS)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == at(days=2)


def test_author_activity_while_waiting_for_a_reviewer_changes_nothing() -> None:
    events = [
        tev(EventKind.COMMENT, at(days=1), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=2), actor=AUTHOR),
        tev(EventKind.THREAD_COMMENT, at(days=3), actor=AUTHOR),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at()
    assert result.note is Note.NO_REVIEW
    assert result.reviewer_waits == (ReviewerWait(at(), None),)


# -- the author's own waits ---------------------------------------------------


def test_a_reviewer_action_starts_an_author_wait() -> None:
    events = [tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED")]
    result = waiting(snap(), events)

    assert result.author_waits == (AuthorWait(at(days=2), None),)
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=2)),)


def test_the_two_sides_hand_off_without_a_gap() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=4), actor=AUTHOR),
        tev(EventKind.REVIEW, at(days=6), review_state="COMMENTED"),
        tev(EventKind.COMMENT, at(days=9), actor=AUTHOR),
    ]
    result = waiting(snap(), events)

    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=2)),
        ReviewerWait(at(days=4), at(days=6)),
        ReviewerWait(at(days=9), None),
    )
    assert result.author_waits == (
        AuthorWait(at(days=2), at(days=4)),
        AuthorWait(at(days=6), at(days=9)),
    )


def test_a_second_reviewer_action_gives_the_author_a_fresh_interval() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.REVIEW, at(days=5), review_state="COMMENTED"),
    ]
    result = waiting(snap(), events)

    assert result.author_waits == (
        AuthorWait(at(days=2), at(days=5)),
        AuthorWait(at(days=5), None),
    )


def test_later_author_activity_never_reopens_an_author_wait() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=4), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=7), actor=AUTHOR),
    ]
    result = waiting(snap(), events)

    assert result.author_waits == (AuthorWait(at(days=2), at(days=4)),)


def test_going_to_draft_ends_the_author_wait() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.DRAFT, at(days=4), actor=AUTHOR),
        tev(EventKind.READY, at(days=6), actor=AUTHOR),
    ]
    result = waiting(snap(), events)

    assert result.author_waits == (AuthorWait(at(days=2), at(days=4)),)
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=2)),
        ReviewerWait(at(days=6), None),
    )


def test_a_close_ends_a_running_author_wait() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.CLOSED, at(days=5), actor=AUTHOR),
    ]
    result = waiting(snap(state=PrState.CLOSED, closed_at=at(days=5)), events)

    assert result.author_waits == (AuthorWait(at(days=2), at(days=5)),)


def test_a_merge_ends_a_running_author_wait() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.MERGED, at(days=5), actor="rev"),
    ]
    result = waiting(
        snap(state=PrState.MERGED, merged_at=at(days=5), closed_at=at(days=5)), events
    )

    assert result.author_waits == (AuthorWait(at(days=2), at(days=5)),)


def test_an_approval_with_write_access_owes_the_author_nothing() -> None:
    events = [tev(EventKind.REVIEW, at(days=4), review_state="APPROVED")]
    result = waiting(snap(), events)

    assert result.author_waits == ()


def test_an_approval_without_write_access_starts_an_author_wait() -> None:
    events = [
        tev(
            EventKind.REVIEW,
            at(days=4),
            actor="drifter",
            association="CONTRIBUTOR",
            review_state="APPROVED",
        )
    ]
    result = waiting(snap(), events)

    assert result.author_waits == (AuthorWait(at(days=4), None),)


def test_a_draft_pr_owes_neither_side() -> None:
    result = waiting(snap(is_draft=True), [])

    assert result.author_waits == ()
    assert result.reviewer_waits == ()


# -- who was assigned, and when -----------------------------------------------


def test_an_assignment_spans_from_the_event_to_the_removal() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(days=1), subject="alice"),
        tev(EventKind.UNASSIGNED, at(days=4), subject="alice"),
    ]

    assert trace(snap(), events).assignee_spans == (
        AssigneeSpan("alice", at(days=1), at(days=4)),
    )


def test_an_assignment_still_standing_runs_on() -> None:
    events = [tev(EventKind.ASSIGNED, at(days=1), subject="alice")]

    assert trace(snap(), events).assignee_spans == (
        AssigneeSpan("alice", at(days=1), None),
    )


def test_an_assignee_span_keeps_the_casing_the_event_gave_it() -> None:
    events = [tev(EventKind.ASSIGNED, at(days=1), subject="MixedCase")]

    assert trace(snap(), events).assignee_spans == (
        AssigneeSpan("MixedCase", at(days=1), None),
    )


def test_a_self_assignment_spans_from_the_actor() -> None:
    events = [tev(EventKind.ASSIGNED, at(days=1), actor="alice", subject=None)]

    assert trace(snap(), events).assignee_spans == (
        AssigneeSpan("alice", at(days=1), None),
    )


def test_a_reassignment_records_two_spans() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(days=1), subject="alice"),
        tev(EventKind.UNASSIGNED, at(days=3), subject="alice"),
        tev(EventKind.ASSIGNED, at(days=5), subject="alice"),
    ]

    assert trace(snap(), events).assignee_spans == (
        AssigneeSpan("alice", at(days=1), at(days=3)),
        AssigneeSpan("alice", at(days=5), None),
    )


def test_the_spans_run_oldest_first_whatever_order_they_ended_in() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(days=1), subject="alice"),
        tev(EventKind.ASSIGNED, at(days=2), subject="bob"),
        tev(EventKind.UNASSIGNED, at(days=3), subject="bob"),
    ]

    assert trace(snap(), events).assignee_spans == (
        AssigneeSpan("alice", at(days=1), None),
        AssigneeSpan("bob", at(days=2), at(days=3)),
    )


def test_a_repeated_assignment_does_not_restart_the_span() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(days=1), subject="alice"),
        tev(EventKind.ASSIGNED, at(days=2), subject="Alice"),
    ]

    assert trace(snap(), events).assignee_spans == (
        AssigneeSpan("alice", at(days=1), None),
    )


def test_an_unassignment_of_nobody_records_nothing() -> None:
    events = [tev(EventKind.UNASSIGNED, at(days=1), subject="alice")]

    assert trace(snap(), events).assignee_spans == ()


# -- one instant, many events -------------------------------------------------


def test_a_review_and_a_push_at_one_instant_resolve_review_then_push() -> None:
    instant = at(days=4)
    events = [
        tev(EventKind.REVIEW, instant, review_state="CHANGES_REQUESTED", key="z"),
        tev(EventKind.PUSH, instant, actor=AUTHOR, key="a"),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == instant
    assert result.note is Note.AUTHOR_REPLIED
    assert result.reviewer_waits == (
        ReviewerWait(at(), instant),
        ReviewerWait(instant, None),
    )


@pytest.mark.parametrize(("mine", "theirs"), [("a", "z"), ("z", "a")])
def test_the_authors_comment_at_one_instant_lands_last(mine: str, theirs: str) -> None:
    """Same kind, same instant, two sides: the author's side takes effect last."""
    instant = at(days=4)
    events = [
        tev(EventKind.ASSIGNED, at(hours=1), subject="alice"),
        tev(EventKind.COMMENT, instant, actor=AUTHOR, key=mine),
        tev(EventKind.COMMENT, instant, actor="alice", key=theirs),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == instant
    assert result.note is Note.AUTHOR_REPLIED


def test_two_reviews_at_one_instant_do_not_read_the_node_ids() -> None:
    """Same kind, same instant, same side: the ids cannot decide the answer."""
    instant = at(days=4)

    def derive(approval: str, refusal: str) -> PrWaiting:
        return waiting(
            snap(),
            [
                tev(
                    EventKind.REVIEW,
                    instant,
                    actor="rev",
                    review_state="APPROVED",
                    key=approval,
                ),
                tev(
                    EventKind.REVIEW,
                    instant,
                    actor="other",
                    review_state="CHANGES_REQUESTED",
                    key=refusal,
                ),
            ],
        )

    assert derive("a", "z") == derive("z", "a")


def test_the_strictest_review_at_one_instant_wins() -> None:
    """The design does not order two reviewers who disagree in one second.

    An approval yields to a request for changes, so a same-second pair never
    shows a badge the other reviewer contradicted.
    """
    instant = at(days=4)
    events = [
        tev(EventKind.REVIEW, instant, actor="rev", review_state="APPROVED", key="z"),
        tev(
            EventKind.REVIEW,
            instant,
            actor="other",
            review_state="CHANGES_REQUESTED",
            key="a",
        ),
    ]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.AUTHOR
    assert result.approved is False
    assert result.note is Note.CHANGES_REQUESTED


def test_a_comment_and_a_push_at_one_instant_resolve_comment_then_push() -> None:
    instant = at(days=4)
    events = [
        tev(EventKind.ASSIGNED, at(hours=1), subject="alice"),
        tev(EventKind.COMMENT, instant, actor="alice", key="z"),
        tev(EventKind.PUSH, instant, actor=AUTHOR, key="a"),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == instant
    assert result.note is Note.AUTHOR_REPLIED


def test_an_assignment_and_a_comment_at_one_instant_assign_first() -> None:
    instant = at(days=2)
    events = [
        tev(EventKind.COMMENT, instant, actor="alice", key="a"),
        tev(EventKind.ASSIGNED, instant, subject="alice", key="z"),
    ]
    result = waiting(snap(), events, rule=Rule.ASSIGNEE)

    assert result.waiting_for is Side.AUTHOR
    assert result.waiting_since == instant
    assert result.note is Note.COMMENT_LEFT


def test_a_close_at_one_instant_lands_after_the_approval() -> None:
    instant = at(days=3)
    events = [
        tev(EventKind.CLOSED, instant, actor=AUTHOR, key="a"),
        tev(EventKind.REVIEW, instant, review_state="APPROVED", key="z"),
    ]
    result = waiting(snap(state=PrState.CLOSED, closed_at=instant), events)

    assert result.approved is True
    assert result.waiting_for is None


def test_two_synthetic_transitions_land_draft_before_reopen() -> None:
    events = [
        tev(EventKind.DRAFT, at(days=10), actor=AUTHOR),
        tev(EventKind.READY, at(days=20), actor=AUTHOR),
        tev(EventKind.CLOSED, at(days=30), actor=AUTHOR),
    ]
    pr = snap(state=PrState.OPEN, is_draft=True, updated_at=at(days=40))
    result = waiting(pr, events, now=at(days=50))

    assert result.waiting_for is None
    assert result.note is Note.DRAFT
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=10)),
        ReviewerWait(at(days=20), at(days=30)),
    )


# -- ending -------------------------------------------------------------------


def test_a_merge_ends_the_interval_and_keeps_it() -> None:
    events = [tev(EventKind.MERGED, at(days=9), actor="maintainer")]
    result = waiting(
        snap(state=PrState.MERGED, merged_at=at(days=9), closed_at=at(days=9)), events
    )

    assert result.waiting_for is None
    assert result.waiting_since is None
    assert result.note is None
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=9)),)


def test_a_close_while_waiting_for_the_author_keeps_no_open_interval() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.CLOSED, at(days=5), actor=AUTHOR),
    ]
    result = waiting(snap(state=PrState.CLOSED, closed_at=at(days=5)), events)

    assert result.waiting_for is None
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=2)),)


def test_a_closed_snapshot_ends_the_interval_without_an_event() -> None:
    result = waiting(snap(state=PrState.CLOSED, closed_at=at(days=6)), [])

    assert result.waiting_for is None
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=6)),)


def test_a_merged_snapshot_ends_the_interval_at_the_merge() -> None:
    result = waiting(
        snap(state=PrState.MERGED, merged_at=at(days=6), closed_at=at(days=6)), []
    )

    assert result.reviewer_waits == (ReviewerWait(at(), at(days=6)),)


def test_a_reopen_before_a_synthesized_close_still_ends_closed() -> None:
    # `closed_at` predates the reopen the timeline holds, so the synthetic close
    # is held to just after it: a closed PR carries no running wait.
    events = [tev(EventKind.REOPENED, at(days=5), actor=AUTHOR)]
    result = waiting(snap(state=PrState.CLOSED, closed_at=at(days=2)), events)

    assert result.waiting_for is None
    assert result.waiting_since is None
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=5) + timedelta(microseconds=1)),
    )


def test_a_stale_merge_time_lands_after_the_last_transition() -> None:
    events = [
        tev(EventKind.CLOSED, at(days=10), actor=AUTHOR),
        tev(EventKind.REOPENED, at(days=20), actor=AUTHOR),
    ]
    pr = snap(
        state=PrState.MERGED,
        merged_at=at(days=8),
        closed_at=at(days=8),
        updated_at=at(days=8),
    )
    result = waiting(pr, events, now=at(days=60))

    assert result.waiting_for is None
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=10)),
        ReviewerWait(at(days=20), at(days=20) + timedelta(microseconds=1)),
    )


def test_a_reopen_of_an_open_pr_leaves_the_clock_alone() -> None:
    events = [tev(EventKind.REOPENED, at(days=5), actor=AUTHOR)]
    result = waiting(snap(), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at()
    assert result.reviewer_waits == (ReviewerWait(at(), None),)


def test_a_draft_snapshot_redrafts_a_timeline_that_ends_ready() -> None:
    events = [
        tev(EventKind.DRAFT, at(days=4), actor=AUTHOR),
        tev(EventKind.READY, at(days=6), actor=AUTHOR),
    ]
    result = waiting(snap(is_draft=True, updated_at=at(days=9)), events)

    assert result.waiting_for is None
    assert result.note is Note.DRAFT
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=4)),
        ReviewerWait(at(days=6), at(days=9)),
    )


def test_a_non_draft_snapshot_readies_a_timeline_that_ends_in_draft() -> None:
    events = [tev(EventKind.DRAFT, at(days=4), actor=AUTHOR)]
    result = waiting(snap(updated_at=at(days=9)), events)

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=9)
    assert result.note is Note.NO_REVIEW
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=4)),
        ReviewerWait(at(days=9), None),
    )


def test_a_closed_snapshot_with_no_close_time_ends_at_the_update() -> None:
    result = waiting(snap(state=PrState.CLOSED, updated_at=at(days=4)), [])

    assert result.waiting_for is None
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=4)),)


def test_a_merged_snapshot_with_no_times_ends_at_the_update() -> None:
    result = waiting(snap(state=PrState.MERGED, updated_at=at(days=4)), [])

    assert result.waiting_for is None
    assert result.reviewer_waits == (ReviewerWait(at(), at(days=4)),)


def test_a_merged_snapshot_with_no_merge_time_ends_at_the_close() -> None:
    result = waiting(
        snap(state=PrState.MERGED, closed_at=at(days=3), updated_at=at(days=4)), []
    )

    assert result.reviewer_waits == (ReviewerWait(at(), at(days=3)),)


def test_a_closed_snapshot_closes_a_timeline_that_ends_reopened() -> None:
    events = [
        tev(EventKind.CLOSED, at(days=30), actor=AUTHOR),
        tev(EventKind.REOPENED, at(days=40), actor=AUTHOR),
    ]
    pr = snap(state=PrState.CLOSED, closed_at=at(days=45), updated_at=at(days=45))
    result = waiting(pr, events, now=at(days=90))

    assert result.waiting_for is None
    assert result.waiting_since is None
    assert all(wait.end is not None for wait in result.reviewer_waits)
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=30)),
        ReviewerWait(at(days=40), at(days=45)),
    )
    assert result.total_waited == timedelta(days=35)


def test_a_timeline_that_ends_reopened_stops_feeding_the_samples() -> None:
    events = [
        tev(EventKind.CLOSED, at(days=30), actor=AUTHOR),
        tev(EventKind.REOPENED, at(days=40), actor=AUTHOR),
    ]
    pr = snap(state=PrState.CLOSED, closed_at=at(days=45), updated_at=at(days=45))
    samples = weeks([pr], events, at(days=90))

    fed = [s.count for s in samples if s.week_start < at(days=45)]
    after = [s.count for s in samples if s.week_start >= at(days=45)]

    assert set(fed) == {1}
    assert after and set(after) == {0}


def test_an_open_snapshot_reopens_a_timeline_that_ends_closed() -> None:
    events = [tev(EventKind.CLOSED, at(days=30), actor=AUTHOR)]
    pr = snap(state=PrState.OPEN, updated_at=at(days=40))
    result = waiting(pr, events, now=at(days=50))

    assert result.waiting_for is Side.REVIEWER
    assert result.waiting_since == at(days=40)
    assert result.note is Note.NO_REVIEW
    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=30)),
        ReviewerWait(at(days=40), None),
    )


def test_a_draft_snapshot_reopened_by_its_state_runs_no_clock() -> None:
    events = [tev(EventKind.CLOSED, at(days=30), actor=AUTHOR)]
    pr = snap(state=PrState.OPEN, is_draft=True, updated_at=at(days=40))
    result = waiting(pr, events, now=at(days=50))

    assert result.waiting_for is None
    assert result.note is Note.DRAFT
    assert all(wait.end is not None for wait in result.reviewer_waits)


def test_a_closed_pr_totals_every_wait_it_served() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=6), actor=AUTHOR),
        tev(EventKind.REVIEW, at(days=9), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=11), actor=AUTHOR),
        tev(EventKind.CLOSED, at(days=15), actor=AUTHOR),
    ]
    result = waiting(snap(state=PrState.CLOSED, closed_at=at(days=15)), events)

    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=2)),
        ReviewerWait(at(days=6), at(days=9)),
        ReviewerWait(at(days=11), at(days=15)),
    )
    assert result.total_waited == timedelta(days=9)
    # The current clock is still nothing: a closed PR owes nobody anything.
    assert result.waited is None


def test_a_merged_pr_totals_every_wait_it_served() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=3), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=5), actor=AUTHOR),
        tev(EventKind.MERGED, at(days=12), actor="rev"),
    ]
    result = waiting(
        snap(state=PrState.MERGED, merged_at=at(days=12), closed_at=at(days=12)),
        events,
    )

    assert result.total_waited == timedelta(days=10)


def test_the_total_leaves_a_running_wait_out() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=4), actor=AUTHOR),
    ]
    result = waiting(snap(), events)

    assert result.reviewer_waits == (
        ReviewerWait(at(), at(days=2)),
        ReviewerWait(at(days=4), None),
    )
    assert result.total_waited == timedelta(days=2)
    assert result.waited == timedelta(days=26)


def test_a_pr_that_never_waited_totals_nothing() -> None:
    result = waiting(
        snap(is_draft=True, state=PrState.CLOSED, closed_at=at(days=5)), []
    )

    assert result.reviewer_waits == ()
    assert result.total_waited == timedelta(0)


def test_reviewer_waits_returns_the_same_intervals() -> None:
    pr = snap()
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=3), actor=AUTHOR),
    ]
    assert reviewer_waits(pr, events, Rule.ASSIGNEE, {}) == waiting(
        pr, events
    ).reviewer_waits


# -- one pass for the whole page ----------------------------------------------


def test_derive_repository_gives_every_pr_what_derive_waiting_gives_it() -> None:
    prs = [snap(1), snap(2, created_at=at(days=1)), snap(3, is_draft=True)]
    events = [
        tev(EventKind.REVIEW, at(days=2), number=1, review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=3), number=1, actor=AUTHOR),
        tev(EventKind.COMMENT, at(days=4), number=2, actor="alice"),
    ]
    now = at(days=30)

    derived = derive_repository(prs, events, Rule.REVIEWS, {}, now)

    assert [item.number for item in derived] == [1, 2, 3]
    assert list(derived) == [
        derive_waiting(
            pr,
            [event for event in events if event.number == pr.number],
            Rule.REVIEWS,
            {},
            now,
        )
        for pr in prs
    ]


def test_derive_repository_keeps_each_prs_events_to_itself() -> None:
    prs = [snap(1), snap(2)]
    events = [tev(EventKind.REVIEW, at(days=2), number=2, review_state="COMMENTED")]

    first, second = derive_repository(prs, events, Rule.REVIEWS, {}, at(days=30))

    assert first.waiting_for is Side.REVIEWER
    assert first.waiting_since == at()
    assert second.waiting_for is Side.AUTHOR


def test_derive_repository_over_no_prs_is_empty() -> None:
    assert derive_repository([], [], Rule.REVIEWS, {}, at(days=30)) == ()


# -- the timeline cut into phases ---------------------------------------------


def _partitions(pr: PrSnapshot, intervals: Sequence[TraceInterval]) -> None:
    """Every interval property the wait history rests on."""
    assert intervals
    assert intervals[0].start == pr.created_at
    assert intervals[-1].end is None
    for held, following in zip(intervals, intervals[1:], strict=False):
        assert held.end == following.start
        assert held.start <= held.end
    for index, interval in enumerate(intervals):
        for event in interval.events:
            if interval.end is not None:
                assert event.occurred_at <= interval.end
            # A commit can predate the pull request it arrived in, so only a
            # interval the filing did not open holds its events at its start.
            if index:
                assert interval.start <= event.occurred_at
        if index:
            assert interval.opener is interval.events[0]
        else:
            assert interval.opener is None


def _total(
    intervals: Sequence[TraceInterval], kind: PhaseKind, now: datetime
) -> timedelta:
    """How long one kind of state ran, the running one included.

    Read against a clock, because a draft marked draft again splits an interval
    without ending the state, and the two readings must still agree.
    """
    return sum(
        (
            interval.elapsed(now)
            for interval in intervals
            if interval.kind is kind
        ),
        timedelta(),
    )


def _spanned(spans: Sequence[Span], now: datetime) -> timedelta:
    return sum((span.elapsed(now) for span in spans), timedelta())


def test_the_segments_tile_a_whole_life_and_name_what_opened_each() -> None:
    """The wait history draws one block per state, so a gap or an overlap in the
    intervals would be time the panel could not account for."""
    # Filed as a draft, and ready by the end: the first draft transition says so,
    # so the snapshot adds nothing.
    pr = snap()
    events = [
        tev(EventKind.READY, at(hours=2), actor=AUTHOR, association="CONTRIBUTOR"),
        tev(EventKind.REVIEW, at(days=1), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=3), actor=AUTHOR),
        tev(EventKind.DRAFT, at(days=4), actor=AUTHOR),
        tev(EventKind.READY, at(days=6), actor=AUTHOR),
    ]

    intervals = trace(pr, events).intervals

    _partitions(pr, intervals)
    assert [interval.kind for interval in intervals] == [
        PhaseKind.DRAFT,
        PhaseKind.REVIEWER,
        PhaseKind.AUTHOR,
        PhaseKind.REVIEWER,
        PhaseKind.DRAFT,
        PhaseKind.REVIEWER,
    ]
    assert [interval.start for interval in intervals] == [
        at(),
        at(hours=2),
        at(days=1),
        at(days=3),
        at(days=4),
        at(days=6),
    ]
    assert [
        None if interval.opener is None else interval.opener.kind
        for interval in intervals
    ] == [
        None,
        EventKind.READY,
        EventKind.REVIEW,
        EventKind.PUSH,
        EventKind.DRAFT,
        EventKind.READY,
    ]


def test_a_segment_holds_the_acts_that_fell_inside_it() -> None:
    """A row of the panel is a group of acts inside one state, so an act in the
    wrong state would be attributed to the wrong wait."""
    events = [
        tev(EventKind.PUSH, at(hours=1), actor=AUTHOR),
        tev(EventKind.REVIEW, at(days=1), review_state="CHANGES_REQUESTED"),
        tev(EventKind.COMMENT, at(days=2), actor="onlooker", association="NONE"),
        tev(EventKind.PUSH, at(days=3), actor=AUTHOR),
        tev(EventKind.PUSH, at(days=4), actor=AUTHOR),
    ]

    intervals = trace(snap(), events).intervals

    assert [[event.occurred_at for event in interval.events] for interval in intervals] == [
        [at(hours=1)],
        [at(days=1), at(days=2)],
        [at(days=3), at(days=4)],
    ]


def test_an_assignment_change_enters_no_segment() -> None:
    """The panel leaves assignment out: it moves no side and explains no wait."""
    events = [
        tev(EventKind.ASSIGNED, at(days=1), subject="rev"),
        tev(EventKind.UNASSIGNED, at(days=2), subject="rev"),
        tev(EventKind.PUSH, at(days=3), actor=AUTHOR),
    ]

    intervals = trace(snap(), events).intervals

    assert [event.kind for interval in intervals for event in interval.events] == [
        EventKind.PUSH
    ]


def test_a_close_opens_a_state_of_its_own_and_a_reopen_ends_it() -> None:
    """The close is the act that opened the closed stretch, so the panel can say
    who closed or merged a pull request."""
    pr = snap(state=PrState.MERGED, merged_at=at(days=8), closed_at=at(days=8))
    events = [
        tev(EventKind.CLOSED, at(days=2), actor="rev"),
        tev(EventKind.REOPENED, at(days=5), actor=AUTHOR),
        tev(EventKind.MERGED, at(days=8), actor="rev"),
    ]

    intervals = trace(pr, events).intervals

    _partitions(pr, intervals)
    assert [interval.kind for interval in intervals] == [
        PhaseKind.REVIEWER,
        PhaseKind.CLOSED,
        PhaseKind.REVIEWER,
        PhaseKind.CLOSED,
    ]
    assert [interval.start for interval in intervals] == [at(), at(days=2), at(days=5), at(days=8)]
    assert intervals[-1].events[0].kind is EventKind.MERGED


def test_an_approval_splits_a_reviewer_interval_without_leaving_the_side() -> None:
    """A state is a side, however many clocks ran inside it, so the panel merges
    these two into one block while the engine still counts two waits."""
    pr = snap()
    events = [tev(EventKind.REVIEW, at(days=2), review_state="APPROVED")]

    intervals = trace(pr, events).intervals

    assert [interval.kind for interval in intervals] == [
        PhaseKind.REVIEWER,
        PhaseKind.REVIEWER,
    ]
    _partitions(pr, intervals)


@pytest.mark.parametrize("seed", range(40))
def test_the_segments_add_up_to_the_waits_they_were_cut_from(seed: int) -> None:
    """Every length the panel shows is one the list would show, so a reviewer
    block's number is a reviewer wait and they sum to the panel's headline."""
    rng = random.Random(seed)
    kinds = (
        EventKind.REVIEW,
        EventKind.COMMENT,
        EventKind.THREAD_COMMENT,
        EventKind.PUSH,
        EventKind.DRAFT,
        EventKind.READY,
        EventKind.ASSIGNED,
    )
    pr = snap(is_draft=rng.random() < 0.3)
    events = [
        tev(
            rng.choice(kinds),
            at(hours=rng.randrange(1, 600)),
            actor=rng.choice((AUTHOR, "rev", "onlooker")),
            association=rng.choice(("MEMBER", "NONE")),
            review_state=rng.choice((None, "APPROVED", "CHANGES_REQUESTED")),
            subject="rev",
        )
        for _ in range(rng.randrange(1, 25))
    ]

    now = at(days=40)
    read = trace(pr, events)

    _partitions(pr, read.intervals)
    assert _total(read.intervals, PhaseKind.REVIEWER, now) == _spanned(read.waits, now)
    assert _total(read.intervals, PhaseKind.AUTHOR, now) == _spanned(
        read.author_waits, now
    )
    # A close ends the draft state and leaves `draft_spans` running, because a
    # closed pull request is closed and not in draft. The two agree everywhere
    # else.
    if not read.closes:
        assert _total(read.intervals, PhaseKind.DRAFT, now) == _spanned(
            read.draft_spans, now
        )


# -- percentiles --------------------------------------------------------------


def test_percentile_interpolates_linearly() -> None:
    values = [1.0, 2.0, 3.0, 4.0]
    assert percentile(values, 0) == 1.0
    assert percentile(values, 25) == 1.75
    assert percentile(values, 50) == 2.5
    assert percentile(values, 100) == 4.0
    assert percentile([7.0], 90) == 7.0
    assert percentile([], 50) is None


def test_percentile_does_not_care_about_input_order() -> None:
    assert percentile([4.0, 1.0, 3.0, 2.0], 50) == 2.5


def test_week_start_is_the_monday_at_midnight_utc() -> None:
    # T0 is a Sunday, so its week began six days and twelve hours earlier.
    assert week_start(T0) == at(days=-6, hours=-12)
    assert week_start(week_start(T0)) == week_start(T0)
    assert week_start(at(days=1)) == at(days=-6, hours=-12) + timedelta(days=7)


# -- weekly sampling ----------------------------------------------------------

#: T0 is a Sunday noon, so the first week ends twelve hours after it.
W0_END = at(hours=12)


def test_weekly_samples_walk_from_the_first_pr_to_now() -> None:
    pr = snap()
    samples = weeks([pr], [], at(days=21))

    assert [sample.sampled_at for sample in samples] == [
        W0_END,
        W0_END + timedelta(days=7),
        W0_END + timedelta(days=14),
        at(days=21),
    ]
    assert [sample.week_start for sample in samples] == [
        week_start(T0) + timedelta(days=7 * n) for n in range(4)
    ]
    assert [sample.count for sample in samples] == [1, 1, 1, 1]
    assert [sample.percentiles[50] for sample in samples] == [
        timedelta(hours=12),
        timedelta(days=7, hours=12),
        timedelta(days=14, hours=12),
        timedelta(days=21),
    ]


def test_the_current_week_samples_at_now() -> None:
    samples = weeks([snap()], [], at(days=2))

    assert len(samples) == 2
    assert samples[-1].week_start == week_start(at(days=2))
    assert samples[-1].sampled_at == at(days=2)
    assert samples[-1].percentiles[95] == timedelta(days=2)


def test_a_week_with_nothing_waiting_carries_no_percentiles() -> None:
    pr = snap(state=PrState.MERGED, merged_at=at(days=8), closed_at=at(days=8))
    events = [tev(EventKind.MERGED, at(days=8), actor="maintainer")]
    samples = weeks([pr], events, at(days=21))

    assert [sample.count for sample in samples] == [1, 1, 1, 0]
    assert samples[3].percentiles == {}
    assert samples[1].percentiles[50] == timedelta(days=7, hours=12)
    # The week it merged in counts the whole wait it ended on.
    assert samples[2].percentiles[50] == timedelta(days=8)


def test_a_closed_pr_still_feeds_the_history() -> None:
    open_pr = snap(1)
    closed_pr = snap(2, state=PrState.CLOSED, closed_at=at(days=8))
    events = [tev(EventKind.CLOSED, at(days=8), number=2, actor=AUTHOR)]
    samples = weeks([open_pr, closed_pr], events, at(days=21))

    assert [sample.count for sample in samples] == [2, 2, 2, 1]


def test_weekly_percentiles_are_the_waiting_distribution() -> None:
    prs = [snap(n, created_at=at(days=n - 1)) for n in (1, 2, 3, 4)]
    now = at(days=3, hours=12)
    samples = weeks(prs, [], now)

    current = samples[-1]
    assert current.sampled_at == now
    assert current.count == 4
    day = 86400.0
    assert current.percentiles[25] == timedelta(seconds=1.25 * day)
    assert current.percentiles[50] == timedelta(seconds=2.0 * day)
    assert current.percentiles[90] == timedelta(seconds=3.2 * day)
    assert current.percentiles[95] == timedelta(seconds=3.35 * day)
    assert current.percentiles[99] == timedelta(seconds=3.47 * day)
    assert set(current.percentiles) == set(PERCENTILES)
    ordered = [current.percentiles[q] for q in PERCENTILES]
    assert ordered == sorted(ordered)


def test_a_draft_pr_never_contributes_to_a_sample() -> None:
    samples = weeks([snap(is_draft=True)], [], at(days=8))

    assert [sample.count for sample in samples] == [0, 0, 0]


def test_the_weeks_a_pr_owes_its_author_count_nothing() -> None:
    events = [tev(EventKind.REVIEW, at(hours=1), review_state="CHANGES_REQUESTED")]
    samples = weeks([snap()], events, at(days=8))

    assert [sample.count for sample in samples] == [1, 0, 0]
    assert samples[0].percentiles[50] == timedelta(hours=1)


def test_a_wait_that_ended_inside_a_week_counts_its_whole_length() -> None:
    events = [tev(EventKind.REVIEW, at(hours=2), review_state="CHANGES_REQUESTED")]
    samples = weeks([snap()], events, at(days=14))

    assert [sample.count for sample in samples] == [1, 0, 0]
    assert samples[0].percentiles[50] == timedelta(hours=2)


def test_a_wait_still_running_counts_its_length_at_the_instant() -> None:
    events = [tev(EventKind.REVIEW, at(days=10), review_state="CHANGES_REQUESTED")]
    samples = weeks([snap()], events, at(days=14))

    assert [sample.count for sample in samples] == [1, 1, 1]
    assert [sample.percentiles[50] for sample in samples] == [
        timedelta(hours=12),
        timedelta(days=7, hours=12),
        # The week it ended in: the longest it ever reached.
        timedelta(days=10),
    ]


def test_a_wait_beginning_on_a_sample_instant_skips_that_week() -> None:
    """A week runs up to its sample instant, so a wait that starts there was
    never inside it."""
    monday = week_start(at(days=7))
    prs = [snap(1, created_at=monday - timedelta(days=3)), snap(2, created_at=monday)]
    samples = weeks(prs, [], monday + timedelta(days=2))

    assert [sample.sampled_at for sample in samples] == [
        monday,
        monday + timedelta(days=2),
    ]
    assert [sample.count for sample in samples] == [1, 2]
    assert samples[0].percentiles[100] == timedelta(days=3)
    assert samples[1].percentiles[100] == timedelta(days=5)


def test_a_wait_ending_on_a_sample_instant_still_counts_there() -> None:
    monday = week_start(at(days=7))
    pr = snap(
        1,
        created_at=monday - timedelta(days=2),
        state=PrState.CLOSED,
        closed_at=monday,
    )
    events = [tev(EventKind.CLOSED, monday, actor=AUTHOR)]
    samples = weeks([pr], events, monday + timedelta(days=2))

    assert [sample.count for sample in samples] == [1, 0]
    assert samples[0].percentiles[100] == timedelta(days=2)


def test_several_waits_in_one_week_count_the_longest_once() -> None:
    events = [
        tev(EventKind.REVIEW, at(hours=1), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(hours=2), actor=AUTHOR),
        tev(EventKind.REVIEW, at(hours=8), review_state="CHANGES_REQUESTED"),
    ]
    samples = weeks([snap()], events, at(days=7))

    assert [sample.count for sample in samples] == [1, 0]
    assert samples[0].percentiles[50] == timedelta(hours=6)


def test_the_count_is_prs_not_waits() -> None:
    events = [
        tev(
            EventKind.REVIEW,
            at(hours=1),
            number=1,
            review_state="CHANGES_REQUESTED",
        ),
        tev(EventKind.PUSH, at(hours=2), number=1, actor=AUTHOR),
        tev(
            EventKind.REVIEW,
            at(hours=3),
            number=1,
            review_state="CHANGES_REQUESTED",
        ),
    ]
    samples = weeks([snap(1), snap(2)], events, at(days=3))

    assert [sample.count for sample in samples] == [2, 1]


def test_p100_is_the_longest_wait_in_the_week() -> None:
    prs = [snap(n, created_at=at(days=n - 1)) for n in (1, 2, 3)]
    samples = weeks(prs, [], at(days=4))

    assert 100 in PERCENTILES
    assert samples[-1].percentiles[100] == timedelta(days=4)
    assert percentile([1.0, 5.0, 2.0], 100) == 5.0


def test_no_prs_means_no_samples() -> None:
    assert weeks([], [], at(days=8)) == []


def test_the_rule_changes_the_samples_and_nothing_else() -> None:
    pr = snap()
    events = [
        tev(EventKind.ASSIGNED, at(hours=1), subject="alice"),
        tev(EventKind.COMMENT, at(days=2), actor="alice"),
    ]
    by_assignee = weeks([pr], events, at(days=8))
    by_review = weeks([pr], events, at(days=8), rule=Rule.REVIEWS)

    assert [sample.count for sample in by_assignee] == [1, 1, 0]
    assert [sample.count for sample in by_review] == [1, 1, 1]
    assert by_assignee[1].percentiles[50] == timedelta(days=2)
    assert by_review[1].percentiles[50] == timedelta(days=7, hours=12)


# -- a window's snapshot ------------------------------------------------------


def test_a_pr_still_open_shows_the_wait_it_had_reached_by_the_windows_end() -> None:
    entries = snapshot([snap()], [], at(days=1), at(days=8), at(days=30))

    assert entries == (
        SnapshotEntry(
            number=1,
            as_of=at(days=8),
            reviewer=WindowWait(Side.REVIEWER, at(), None, timedelta(days=8)),
            author=None,
            state=PrState.OPEN,
            draft=False,
            approved=False,
            assignees=(),
        ),
    )


def test_a_window_running_past_now_reads_at_now() -> None:
    entries = snapshot([snap()], [], at(days=1), at(days=8), at(days=5))

    assert [(entry.as_of, drawn(entry)) for entry in entries] == [
        (at(days=5), (Side.REVIEWER, at(), None, timedelta(days=5)))
    ]


def test_a_pr_closed_inside_the_window_shows_the_wait_that_ended_with_it() -> None:
    """The clock is the wait, whole; the row is closed, because the week is."""
    pr = snap(state=PrState.CLOSED, closed_at=at(days=3))
    events = [tev(EventKind.CLOSED, at(days=3), actor=AUTHOR)]
    entries = snapshot([pr], events, at(days=1), at(days=8), at(days=30))

    assert [(entry.as_of, entry.state, drawn(entry)) for entry in entries] == [
        (
            at(days=8),
            PrState.CLOSED,
            (Side.REVIEWER, at(), at(days=3), timedelta(days=3)),
        )
    ]


def test_a_pr_merged_inside_the_window_reads_merged() -> None:
    pr = snap(state=PrState.MERGED, merged_at=at(days=3), closed_at=at(days=3))
    events = [tev(EventKind.MERGED, at(days=3), actor="rev")]
    entries = snapshot([pr], events, at(days=1), at(days=8), at(days=30))

    assert [(entry.state, entry.draft, drawn(entry)) for entry in entries] == [
        (PrState.MERGED, False, (Side.REVIEWER, at(), at(days=3), timedelta(days=3)))
    ]


def test_a_close_and_a_merge_at_one_instant_read_as_a_merge() -> None:
    """GitHub writes both for every merged PR and leaves them level, so the
    state cannot rest on which of the two the store hands over first."""
    instant = at(days=3)
    pair = [
        tev(EventKind.CLOSED, instant, actor="rev", key="CE_1"),
        tev(EventKind.MERGED, instant, actor="rev", key="ME_1"),
    ]
    pr = snap(state=PrState.MERGED, merged_at=instant, closed_at=instant)

    for events in (pair, list(reversed(pair))):
        entries = snapshot([pr], events, at(days=1), at(days=8), at(days=30))
        assert [entry.state for entry in entries] == [PrState.MERGED]


def test_a_merge_after_the_window_leaves_the_week_open() -> None:
    """The state is the week's, not now's: this PR was open when the week ended."""
    pr = snap(state=PrState.MERGED, merged_at=at(days=20), closed_at=at(days=20))
    events = [tev(EventKind.MERGED, at(days=20), actor="rev")]
    entries = snapshot([pr], events, at(days=1), at(days=8), at(days=30))

    assert [(entry.state, drawn(entry)) for entry in entries] == [
        (PrState.OPEN, (Side.REVIEWER, at(), None, timedelta(days=8)))
    ]


def test_the_longest_wait_overlapping_the_window_is_the_one_shown() -> None:
    """The gfx-rs/wgpu#9847 shape: three long waits behind, a sliver inside.

    The 16d and 10d waits ended in earlier windows and are gone; the 7d wait
    ended inside this one and is the longest thing in it; the 8s stretch from
    the approval to the merge loses the maximum and takes nothing with it.
    """
    approved = at(days=35)
    merged = approved + timedelta(seconds=8)
    events = [
        tev(EventKind.REVIEW, at(days=16), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=17), actor=AUTHOR),
        tev(EventKind.REVIEW, at(days=27), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=28), actor=AUTHOR),
        tev(EventKind.REVIEW, approved, review_state="APPROVED"),
        tev(EventKind.MERGED, merged, actor="rev"),
    ]
    pr = snap(state=PrState.MERGED, merged_at=merged, closed_at=merged)
    entries = snapshot([pr], events, at(days=34), at(days=36), at(days=60))

    assert [(entry.state, entry.approved, drawn(entry)) for entry in entries] == [
        (
            PrState.MERGED,
            True,
            (Side.REVIEWER, at(days=28), approved, timedelta(days=7)),
        )
    ]


def test_a_zero_length_wait_is_no_wait() -> None:
    """A PR that left draft and merged at one instant ran a wait of no length.

    `weekly_samples` drops it, so a snapshot must not show a row waiting for
    nothing at all.
    """
    instant = at(days=6)
    events = [
        tev(EventKind.READY, instant, actor=AUTHOR),
        tev(EventKind.MERGED, instant, actor="rev"),
    ]
    pr = snap(state=PrState.MERGED, merged_at=instant, closed_at=instant)
    entries = snapshot([pr], events, at(days=5), at(days=8), at(days=30))

    assert [(entry.state, entry.reviewer, entry.author) for entry in entries] == [
        (PrState.MERGED, None, None)
    ]
    assert drawn(entries[0]) is None
    # The graph says the same of that week: nothing was waiting in it.
    samples = weeks([pr], events, at(days=30))
    holding = next(s for s in samples if s.week_start <= instant < s.sampled_at)
    assert holding.count == 0


def test_a_pr_opened_and_closed_inside_the_window_is_still_shown() -> None:
    pr = snap(
        2,
        created_at=at(days=2),
        state=PrState.MERGED,
        merged_at=at(days=4),
        closed_at=at(days=4),
    )
    events = [tev(EventKind.MERGED, at(days=4), number=2, actor="rev")]
    entries = snapshot([pr], events, at(days=1), at(days=8), at(days=30))

    assert [(entry.number, entry.state, drawn(entry)) for entry in entries] == [
        (
            2,
            PrState.MERGED,
            (Side.REVIEWER, at(days=2), at(days=4), timedelta(days=2)),
        )
    ]


def test_the_window_leaves_out_what_was_never_open_in_it() -> None:
    # The close lands on the window's first instant, so neither PR is in it.
    before = snap(1, state=PrState.CLOSED, closed_at=at(days=2))
    after = snap(2, created_at=at(days=9))
    events = [tev(EventKind.CLOSED, at(days=2), number=1, actor=AUTHOR)]

    assert snapshot([before, after], events, at(days=2), at(days=8), at(days=30)) == ()


def test_a_pr_filed_on_the_windows_edge_belongs_to_the_next_one() -> None:
    """The window stops short of its own end instant, as a week does."""
    pr = snap(created_at=at(days=8))

    assert snapshot([pr], [], at(days=1), at(days=8), at(days=30)) == ()
    later = snapshot([pr], [], at(days=8), at(days=15), at(days=30))
    assert [(entry.as_of, drawn(entry)) for entry in later] == [
        (at(days=15), (Side.REVIEWER, at(days=8), None, timedelta(days=7)))
    ]


def test_a_badge_won_at_the_close_still_shows() -> None:
    instant = at(days=3)
    events = [
        tev(EventKind.CLOSED, instant, actor=AUTHOR, key="a"),
        tev(EventKind.REVIEW, instant, review_state="APPROVED", key="z"),
    ]
    pr = snap(state=PrState.CLOSED, closed_at=instant)
    entries = snapshot([pr], events, at(days=1), at(days=8), at(days=30))

    assert [(entry.state, entry.approved) for entry in entries] == [
        (PrState.CLOSED, True)
    ]


def test_a_reopened_pr_shows_the_longest_wait_of_either_stretch() -> None:
    """Both stretches are in the window, and the second ran the longer wait."""
    events = [
        tev(EventKind.CLOSED, at(days=2), actor=AUTHOR),
        tev(EventKind.REOPENED, at(days=4), actor=AUTHOR),
    ]
    entries = snapshot([snap()], events, at(days=1), at(days=8), at(days=30))

    assert [(entry.state, drawn(entry)) for entry in entries] == [
        (PrState.OPEN, (Side.REVIEWER, at(days=4), None, timedelta(days=4)))
    ]


def test_a_pr_drafted_all_window_owes_no_one() -> None:
    entries = snapshot([snap(is_draft=True)], [], at(days=1), at(days=8), at(days=30))

    assert entries == (
        SnapshotEntry(
            number=1,
            as_of=at(days=8),
            reviewer=None,
            author=None,
            state=PrState.OPEN,
            draft=True,
            approved=False,
            assignees=(),
        ),
    )


def test_a_pr_drafted_inside_the_window_keeps_the_wait_it_ran_first() -> None:
    """The draft is what left the week; the wait is what happened during it."""
    events = [tev(EventKind.DRAFT, at(days=2), actor=AUTHOR)]
    entries = snapshot(
        [snap(is_draft=True)], events, at(days=1), at(days=8), at(days=30)
    )

    assert [(entry.draft, drawn(entry)) for entry in entries] == [
        (True, (Side.REVIEWER, at(), at(days=2), timedelta(days=2)))
    ]


def test_a_pr_drafted_on_the_windows_edge_is_not_yet_a_draft() -> None:
    """The draft begins on the window's end, so it belongs to the next one.

    The window still shows the reviewer wait that ended on that same instant,
    at the length the graph counted for the week.
    """
    events = [tev(EventKind.DRAFT, at(days=8), actor=AUTHOR)]
    entries = snapshot(
        [snap(is_draft=True)], events, at(days=1), at(days=8), at(days=30)
    )

    assert [(entry.draft, drawn(entry)) for entry in entries] == [
        (False, (Side.REVIEWER, at(), at(days=8), timedelta(days=8)))
    ]
    later = snapshot(
        [snap(is_draft=True)], events, at(days=8), at(days=15), at(days=30)
    )
    assert [(entry.draft, drawn(entry)) for entry in later] == [(True, None)]


def test_a_pr_that_left_draft_in_the_window_is_no_longer_drafted() -> None:
    events = [tev(EventKind.READY, at(days=3), actor=AUTHOR)]
    entries = snapshot([snap()], events, at(days=1), at(days=8), at(days=30))

    assert [(entry.draft, drawn(entry)) for entry in entries] == [
        (False, (Side.REVIEWER, at(days=3), None, timedelta(days=5)))
    ]


def test_the_snapshot_reads_the_side_the_wait_ran_on() -> None:
    events = [tev(EventKind.REVIEW, at(days=3), review_state="CHANGES_REQUESTED")]
    entries = snapshot([snap()], events, at(days=4), at(days=8), at(days=30))

    assert [drawn(entry) for entry in entries] == [
        (Side.AUTHOR, at(days=3), None, timedelta(days=5))
    ]


def test_each_side_carries_its_own_longest_wait() -> None:
    """A waiting-for filter reads one side's longest; no filter reads the longer.

    The window holds a 4d reviewer wait and a 1d author one.
    """
    events = [
        tev(EventKind.REVIEW, at(days=5), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, at(days=6), actor=AUTHOR),
        tev(EventKind.REVIEW, at(days=10), review_state="CHANGES_REQUESTED"),
    ]
    entry = snapshot([snap()], events, at(days=5), at(days=10), at(days=30))[0]

    assert drawn(entry, Side.REVIEWER) == (
        Side.REVIEWER,
        at(days=6),
        at(days=10),
        timedelta(days=4),
    )
    assert drawn(entry, Side.AUTHOR) == (
        Side.AUTHOR,
        at(days=5),
        at(days=6),
        timedelta(days=1),
    )
    # The wait that begins on the window's end is the next window's business.
    assert entry.author is not None and entry.author.start == at(days=5)
    assert drawn(entry) == drawn(entry, Side.REVIEWER)
    assert drawn(entry, Side.REVIEWER, Side.AUTHOR) == drawn(entry)


def test_a_side_that_ran_no_wait_in_the_window_shows_nothing() -> None:
    """Which is how a waiting-for filter drops the row from a snapshot."""
    entry = snapshot([snap()], [], at(days=1), at(days=8), at(days=30))[0]

    assert drawn(entry, Side.AUTHOR) is None
    assert drawn(entry, Side.REVIEWER) == drawn(entry)


def test_the_badge_reads_at_the_windows_end() -> None:
    events = [
        tev(EventKind.REVIEW, at(days=3), review_state="APPROVED"),
        tev(EventKind.REVIEW, at(days=9), review_state="CHANGES_REQUESTED"),
    ]
    pr = snap()
    now = at(days=30)

    before = snapshot([pr], events, at(days=1), at(days=2), now)
    during = snapshot([pr], events, at(days=4), at(days=8), now)
    after = snapshot([pr], events, at(days=10), at(days=15), now)

    assert [entry.approved for entry in before] == [False]
    assert [(entry.approved, drawn(entry)) for entry in during] == [
        (True, (Side.REVIEWER, at(days=3), None, timedelta(days=5)))
    ]
    assert [(entry.approved, drawn(entry)) for entry in after] == [
        (False, (Side.AUTHOR, at(days=9), None, timedelta(days=6)))
    ]


def test_a_handover_on_the_windows_end_belongs_to_the_next_window() -> None:
    """The window keeps the wait that ended on its end instant, whole.

    The handover starts the author's wait on that instant, which is the next
    window's first, so it is the next window that reports the author.
    """
    instant = at(days=8)
    events = [tev(EventKind.REVIEW, instant, review_state="CHANGES_REQUESTED")]
    entries = snapshot([snap()], events, at(days=1), instant, at(days=30))

    assert [drawn(entry) for entry in entries] == [
        (Side.REVIEWER, at(), instant, timedelta(days=8))
    ]
    later = snapshot([snap()], events, instant, at(days=15), at(days=30))
    assert [drawn(entry) for entry in later] == [
        (Side.AUTHOR, instant, None, timedelta(days=7))
    ]


def test_a_wait_beginning_on_the_windows_end_is_not_in_the_window() -> None:
    """A window keeps the wait that ends on its end instant and refuses the one
    that begins there, so no row ever waits for no length of time."""
    instant = at(days=8)
    events = [
        tev(EventKind.REVIEW, at(days=2), review_state="CHANGES_REQUESTED"),
        tev(EventKind.PUSH, instant, actor=AUTHOR),
    ]
    entry = snapshot([snap()], events, at(days=3), instant, at(days=30))[0]

    assert entry.reviewer is None
    assert drawn(entry, Side.REVIEWER) is None
    assert drawn(entry) == (Side.AUTHOR, at(days=2), instant, timedelta(days=6))


def test_the_snapshot_names_the_assignees_of_that_moment() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(days=2), subject="Alice"),
        tev(EventKind.ASSIGNED, at(days=3), subject="Bob"),
        tev(EventKind.UNASSIGNED, at(days=6), subject="Alice"),
        tev(EventKind.UNASSIGNED, at(days=20), subject="Bob"),
    ]
    pr = snap()

    def names(start: datetime, end: datetime) -> tuple[str, ...]:
        return snapshot([pr], events, start, end, at(days=30))[0].assignees

    assert names(at(), at(days=1)) == ()
    assert names(at(days=1), at(days=4)) == ("Alice", "Bob")
    assert names(at(days=5), at(days=8)) == ("Bob",)
    # Nobody is assigned now, which does not rewrite any week above.
    assert names(at(days=25), at(days=28)) == ()


def test_a_removal_on_the_windows_end_counts_and_an_assignment_does_not() -> None:
    """Both land on the window's end: the removal ends there, the new one starts."""
    events = [
        tev(EventKind.ASSIGNED, at(days=2), subject="alice"),
        tev(EventKind.UNASSIGNED, at(days=6), subject="alice"),
        tev(EventKind.ASSIGNED, at(days=6), subject="bob"),
    ]
    pr = snap()
    now = at(days=30)

    assert snapshot([pr], events, at(days=1), at(days=2), now)[0].assignees == ()
    assert snapshot([pr], events, at(days=4), at(days=6), now)[0].assignees == (
        "alice",
    )
    assert snapshot([pr], events, at(days=6), at(days=8), now)[0].assignees == ("bob",)


def test_a_closed_pr_keeps_the_assignees_it_closed_with() -> None:
    events = [
        tev(EventKind.ASSIGNED, at(days=2), subject="alice"),
        tev(EventKind.CLOSED, at(days=5), actor=AUTHOR),
    ]
    pr = snap(state=PrState.CLOSED, closed_at=at(days=5))
    entries = snapshot([pr], events, at(days=1), at(days=8), at(days=30))

    assert [(entry.state, entry.assignees) for entry in entries] == [
        (PrState.CLOSED, ("alice",))
    ]


def test_the_snapshot_leads_with_the_longest_wait() -> None:
    prs = [snap(1, created_at=at(days=4)), snap(2, created_at=at(days=1))]
    entries = snapshot(prs, [], at(days=1), at(days=8), at(days=30))

    assert [entry.number for entry in entries] == [2, 1]


# -- weekly sampling, against the plain reading --------------------------------


def _reached(wait: ReviewerWait, start: datetime, instant: datetime) -> float | None:
    """The longest this wait ran inside the week, or None if it never did.

    The week is every moment from `start` up to, but not including, its sample
    instant; the length is still read at that instant.
    """
    if wait.end is not None and wait.end <= wait.start:
        return None
    if wait.start >= instant or (wait.end is not None and wait.end <= start):
        return None
    ended = instant if wait.end is None else min(instant, wait.end)
    return (ended - wait.start).total_seconds()


def _plainly(
    prs: Sequence[PrSnapshot],
    waiting: Sequence[PrWaiting],
    now: datetime,
) -> list[WeekSample]:
    """`weekly_samples` written the obvious way: every week over every wait."""
    if not prs:
        return []
    running = week_start(min(pr.created_at for pr in prs))
    final = week_start(now)
    out: list[WeekSample] = []
    while running <= final:
        instant = now if running == final else running + timedelta(days=7)
        seconds: list[float] = []
        for pr in waiting:
            held = [
                value
                for wait in pr.reviewer_waits
                if (value := _reached(wait, running, instant)) is not None
            ]
            if held:
                seconds.append(max(held))
        out.append(
            WeekSample(
                week_start=running,
                sampled_at=instant,
                count=len(seconds),
                percentiles={
                    q: timedelta(seconds=value)
                    for q in PERCENTILES
                    if (value := percentile(seconds, q)) is not None
                },
            )
        )
        running += timedelta(days=7)
    return out


def _moment(rng: random.Random, span: float, now: datetime) -> datetime:
    """A time in the history, often exactly on a sample instant.

    The boundaries are where an interval and a week can disagree, so they are
    where most of these have to land.
    """
    loose = now - timedelta(minutes=rng.uniform(-2000, span))
    if rng.random() < 0.5:
        return loose
    edge = week_start(loose)
    tick = timedelta(microseconds=1)
    return rng.choice(
        (
            edge,
            edge - tick,
            edge + tick,
            edge + timedelta(days=7),
            now,
            now - tick,
        )
    )


def _waits(rng: random.Random, span: float, now: datetime) -> tuple[ReviewerWait, ...]:
    """One PR's waits: some open, some closed, some outside every sample."""
    out: list[ReviewerWait] = []
    for _ in range(rng.randint(0, 4)):
        start = _moment(rng, span, now)
        if rng.random() < 0.25:
            out.append(ReviewerWait(start, None))
            continue
        out.append(ReviewerWait(start, max(start, _moment(rng, span, now))))
    return tuple(out)


@pytest.mark.parametrize("seed", range(40))
def test_weekly_samples_read_what_the_plain_reading_reads(seed: int) -> None:
    rng = random.Random(seed)
    now = at(days=rng.uniform(0, 900), minutes=rng.uniform(0, 1440))
    span = (now - T0).total_seconds() / 60
    prs = [
        snap(number, created_at=now - timedelta(minutes=rng.uniform(0, span)))
        for number in range(1, rng.randint(1, 12))
    ]
    waiting = [
        PrWaiting(
            number=pr.number,
            waiting_for=None,
            waiting_since=None,
            waited=None,
            approved=False,
            note=None,
            reviewer_waits=_waits(rng, span, now),
        )
        for pr in prs
    ]

    assert weekly_samples(prs, waiting, now) == _plainly(prs, waiting, now)


def test_kind_order_covers_every_event_kind() -> None:
    from oss_dashboard.insights.engine import _KIND_ORDER

    assert set(_KIND_ORDER) == set(EventKind)


def test_weekly_samples_read_a_week_boundary_the_same_way() -> None:
    now = week_start(at(days=40))
    prs = [snap(1, created_at=now - timedelta(days=21))]
    waiting = [
        PrWaiting(
            number=1,
            waiting_for=None,
            waiting_since=None,
            waited=None,
            approved=False,
            note=None,
            reviewer_waits=(
                ReviewerWait(now - timedelta(days=21), now - timedelta(days=7)),
                ReviewerWait(now - timedelta(days=7), None),
            ),
        )
    ]
    samples = weekly_samples(prs, waiting, now)

    assert samples == _plainly(prs, waiting, now)
    # The handover instant is one week's end and the next week's start: the
    # wait that ended on it counts there, the wait that began on it does not.
    ended = next(s for s in samples if s.sampled_at == now - timedelta(days=7))
    assert ended.percentiles[100] == timedelta(days=14)
    assert [s.count for s in samples] == [1, 1, 1, 1]


def test_a_wait_ending_on_a_week_boundary_reads_the_same_on_both_surfaces() -> None:
    """The graph and the week clicked on it are one reading of one week."""
    now = week_start(at(days=40))
    created = now - timedelta(days=21)
    boundary = now - timedelta(days=7)
    prs = [snap(1, created_at=created)]
    events = [tev(EventKind.REVIEW, boundary, review_state="CHANGES_REQUESTED")]

    samples = weeks(prs, events, now)
    ending = next(sample for sample in samples if sample.sampled_at == boundary)
    following = next(sample for sample in samples if sample.week_start == boundary)

    entry = snapshot(prs, events, ending.week_start, boundary, now)[0]
    assert ending.count == 1
    assert drawn(entry) == (
        Side.REVIEWER,
        created,
        boundary,
        ending.percentiles[100],
    )
    assert ending.percentiles[100] == timedelta(days=14)

    # The handover instant opens the next week, and that week is the author's:
    # the graph counts nothing waiting on a reviewer, the snapshot says author.
    later = snapshot(prs, events, boundary, now, now)[0]
    assert following.count == 0
    assert drawn(later, Side.REVIEWER) is None
    assert drawn(later) == (Side.AUTHOR, boundary, None, timedelta(days=7))


def _random_timeline(
    rng: random.Random, number: int, created: datetime, now: datetime
) -> list[TimelineEvent]:
    """One PR's timeline, weighted onto the week boundaries that can disagree."""
    kinds = (
        EventKind.REVIEW,
        EventKind.PUSH,
        EventKind.COMMENT,
        EventKind.DRAFT,
        EventKind.READY,
        EventKind.CLOSED,
        EventKind.MERGED,
        EventKind.REOPENED,
    )
    minutes = (now - created).total_seconds() / 60
    out: list[TimelineEvent] = []
    for _ in range(rng.randint(0, 7)):
        when = created + timedelta(minutes=rng.uniform(0, minutes))
        if rng.random() < 0.5:
            edge = week_start(when)
            tick = timedelta(microseconds=1)
            when = rng.choice((edge, edge - tick, edge + tick, edge + _7D))
        kind = rng.choice(kinds)
        out.append(
            tev(
                kind,
                max(created, min(when, now)),
                number=number,
                actor=AUTHOR if rng.random() < 0.4 else "rev",
                review_state=rng.choice(("APPROVED", "CHANGES_REQUESTED", "COMMENTED"))
                if kind is EventKind.REVIEW
                else None,
            )
        )
    return out


@pytest.mark.parametrize("seed", range(30))
def test_a_week_and_its_snapshot_are_one_reading_of_one_week(seed: int) -> None:
    """Every reviewer clock in a week's snapshot is that week's graph point.

    Not a shape the two surfaces happen to share: the row's clock is the very
    number the week counted for that PR, and the rows under the reviewer filter
    are exactly the week's count.
    """
    rng = random.Random(seed)
    now = at(days=rng.uniform(60, 400))
    span = (now - T0).total_seconds() / 60
    prs = []
    events: list[TimelineEvent] = []
    for number in range(1, rng.randint(2, 10)):
        created = now - timedelta(minutes=rng.uniform(0, span))
        prs.append(snap(number, created_at=created, updated_at=now))
        events.extend(_random_timeline(rng, number, created, now))

    waiting = derive_repository(prs, events, Rule.WRITE, {}, now)
    traces = derive_traces(prs, events, Rule.WRITE, {})
    samples = weekly_samples(prs, waiting, now)
    by_number = {pr.number: pr for pr in waiting}

    for sample in samples:
        entries = snapshot_of(
            traces, sample.week_start, sample.week_start + _7D, now
        )
        rows = [entry for entry in entries if entry.reviewer is not None]
        assert len(rows) == sample.count
        for entry in rows:
            held = [
                value
                for wait in by_number[entry.number].reviewer_waits
                if (value := _reached(wait, sample.week_start, sample.sampled_at))
                is not None
            ]
            assert entry.reviewer is not None
            assert entry.reviewer.waited.total_seconds() == max(held)
        if rows:
            assert sample.percentiles[100] == max(
                entry.reviewer.waited
                for entry in rows
                if entry.reviewer is not None
            )


# -- weekly throughput --------------------------------------------------------

#: The Monday the seeded history's first week starts on.
MON = week_start(at())


def flow(
    prs: Sequence[PrSnapshot],
    events: Sequence[TimelineEvent],
    now: datetime,
    *,
    rule: Rule = Rule.ASSIGNEE,
) -> list[WeekThroughput]:
    """The throughput of one derivation, the way the page reads it."""
    return weekly_throughput(prs, derive_traces(prs, events, rule, {}), now)


def opened_of(weeks: Sequence[WeekThroughput]) -> list[int]:
    return [week.opened for week in weeks]


def closed_of(weeks: Sequence[WeekThroughput]) -> list[int]:
    return [week.closed for week in weeks]


def peaks_of(weeks: Sequence[WeekThroughput]) -> list[int]:
    return [week.max_open for week in weeks]


def test_throughput_has_nothing_to_say_about_no_pull_requests() -> None:
    assert weekly_throughput((), (), at(days=30)) == []


def test_throughput_reads_the_weeks_the_wait_chart_reads() -> None:
    """One derivation, one set of weeks: the two charts stand on one x axis."""
    prs = [snap(1, created_at=MON), snap(2, created_at=MON + timedelta(days=20))]
    now = MON + timedelta(days=25)
    samples = weeks(prs, [], now)
    throughput = flow(prs, [], now)
    assert [week.week_start for week in throughput] == [
        sample.week_start for sample in samples
    ]
    assert [week.sampled_at for week in throughput] == [
        sample.sampled_at for sample in samples
    ]


def test_a_filing_counts_in_the_week_that_holds_it() -> None:
    """Draft or not, a pull request counts once, in the week it was filed."""
    prs = [
        snap(1, created_at=MON + timedelta(days=1)),
        snap(2, created_at=MON + timedelta(days=3), is_draft=True),
        snap(3, created_at=MON + timedelta(days=9)),
    ]
    assert opened_of(flow(prs, [], MON + timedelta(days=17))) == [2, 1, 0]


def test_a_filing_on_a_week_start_counts_in_the_week_it_starts() -> None:
    """The week is half-open, so the boundary belongs to the week it opens."""
    prs = [snap(1, created_at=MON), snap(2, created_at=MON + timedelta(days=7))]
    assert opened_of(flow(prs, [], MON + timedelta(days=10))) == [1, 1]


def test_a_reopen_is_no_second_filing() -> None:
    """`opened` counts pull requests filed, not stretches of being open."""
    pr = snap(1, created_at=MON)
    events = [
        tev(EventKind.CLOSED, MON + timedelta(days=1)),
        tev(EventKind.REOPENED, MON + timedelta(days=8)),
    ]
    assert opened_of(flow([pr], events, MON + timedelta(days=10))) == [1, 0]


def test_a_close_and_a_merge_count_in_the_week_that_holds_them() -> None:
    prs = [snap(1, created_at=MON), snap(2, created_at=MON)]
    events = [
        tev(EventKind.CLOSED, MON + timedelta(days=2), number=1),
        tev(EventKind.MERGED, MON + timedelta(days=9), number=2),
    ]
    assert closed_of(flow(prs, events, MON + timedelta(days=12))) == [1, 1]


def test_a_pull_request_that_closed_twice_in_a_week_counts_once() -> None:
    """`closed` counts pull requests, so one cannot leave a week twice."""
    pr = snap(1, created_at=MON)
    events = [
        tev(EventKind.CLOSED, MON + timedelta(days=1)),
        tev(EventKind.REOPENED, MON + timedelta(days=2)),
        tev(EventKind.CLOSED, MON + timedelta(days=3)),
        tev(EventKind.REOPENED, MON + timedelta(days=8)),
        tev(EventKind.MERGED, MON + timedelta(days=9)),
    ]
    assert closed_of(flow([pr], events, MON + timedelta(days=12))) == [1, 1]


def test_the_open_count_is_the_peak_the_week_reached_not_its_end() -> None:
    """Two open at once inside the week, one open at its end: the peak is two."""
    prs = [snap(1, created_at=MON), snap(2, created_at=MON + timedelta(days=3))]
    events = [tev(EventKind.MERGED, MON + timedelta(days=5), number=1)]
    assert peaks_of(flow(prs, events, MON + timedelta(days=10))) == [2, 1]


def test_a_draft_is_not_open_for_the_open_count() -> None:
    """The count is of ready pull requests, so draft time does not reach it."""
    pr = snap(1, created_at=MON, is_draft=True)
    ready = [tev(EventKind.READY, MON + timedelta(days=9))]
    assert peaks_of(flow([pr], ready, MON + timedelta(days=10))) == [0, 1]
    # Back to draft mid-week: that week still peaked at one, the next holds none.
    back = ready + [tev(EventKind.DRAFT, MON + timedelta(days=15))]
    assert peaks_of(flow([pr], back, MON + timedelta(days=24))) == [0, 1, 1, 0]


def test_a_pull_request_filed_and_closed_as_a_draft_never_counts_open() -> None:
    pr = snap(1, created_at=MON, is_draft=True)
    events = [tev(EventKind.CLOSED, MON + timedelta(days=2))]
    assert peaks_of(flow([pr], events, MON + timedelta(days=10))) == [0, 0]


def test_a_close_on_a_week_start_leaves_that_week_empty() -> None:
    """The open stretch ends where the week begins, so the week holds none of it."""
    pr = snap(1, created_at=MON)
    events = [tev(EventKind.MERGED, MON + timedelta(days=7))]
    assert peaks_of(flow([pr], events, MON + timedelta(days=10))) == [1, 0]


def test_the_open_count_holds_across_a_week_that_changed_nothing() -> None:
    """A PR open all month is one in every week of it, not one in its first."""
    pr = snap(1, created_at=MON + timedelta(days=1))
    assert peaks_of(flow([pr], [], MON + timedelta(days=20))) == [1, 1, 1]


def test_one_opening_as_another_closes_is_no_peak_of_two() -> None:
    """Changes at one instant are read together, not one after the other."""
    when = MON + timedelta(days=3)
    prs = [snap(1, created_at=MON), snap(2, created_at=when)]
    events = [tev(EventKind.MERGED, when, number=1)]
    assert peaks_of(flow(prs, events, MON + timedelta(days=6))) == [1]


def test_the_current_week_is_read_at_now() -> None:
    """A PR filed after the clock cannot be in the week, and none is."""
    prs = [snap(1, created_at=MON)]
    now = MON + timedelta(days=2)
    assert flow(prs, [], now)[-1].sampled_at == now
    assert peaks_of(flow(prs, [], now)) == [1]


def _ready_at(trace: PrTrace, moment: datetime) -> bool:
    """Whether this PR was open and not a draft at `moment`, read directly.

    A stretch is half-open, so one ending on the moment no longer holds it.
    """

    def held(spans: Sequence[Span]) -> bool:
        return any(
            span.start <= moment and (span.end is None or span.end > moment)
            for span in spans
        )

    return held(trace.open_spans) and not held(trace.draft_spans)


def _flow_plainly(
    prs: Sequence[PrSnapshot], traces: Sequence[PrTrace], now: datetime
) -> list[WeekThroughput]:
    """`weekly_throughput` written the obvious way: count at every candidate.

    The count can only rise where a PR opens or leaves draft, so the peak of a
    half-open week is reached at its start or at one of those instants inside
    it. Each candidate is counted by asking every trace directly.
    """
    if not prs:
        return []
    running = week_start(min(pr.created_at for pr in prs))
    final = week_start(now)
    rises = sorted(
        {span.start for trace in traces for span in trace.open_spans}
        | {
            span.end
            for trace in traces
            for span in trace.draft_spans
            if span.end is not None
        }
    )
    out: list[WeekThroughput] = []
    while running <= final:
        instant = now if running == final else running + timedelta(days=7)
        moments = [running] + [when for when in rises if running < when < instant]
        out.append(
            WeekThroughput(
                week_start=running,
                sampled_at=instant,
                opened=sum(
                    1 for pr in prs if week_start(pr.created_at) == running
                ),
                closed=sum(
                    1
                    for trace in traces
                    if any(
                        week_start(close.when) == running for close in trace.closes
                    )
                ),
                max_open=max(
                    sum(1 for trace in traces if _ready_at(trace, moment))
                    for moment in moments
                ),
            )
        )
        running += timedelta(days=7)
    return out


def _chain(rng: random.Random, span: float, now: datetime) -> tuple[Span, ...]:
    """A sorted run of non-overlapping stretches, the last sometimes running."""
    marks = sorted(_moment(rng, span, now) for _ in range(rng.randint(0, 3) * 2))
    out = [Span(marks[i], marks[i + 1]) for i in range(0, len(marks) - 1, 2)]
    if out and rng.random() < 0.3:
        out[-1] = Span(out[-1].start, None)
    return tuple(out)


def _bare_trace(number: int, rng: random.Random, span: float, now: datetime) -> PrTrace:
    """A trace carrying only what throughput reads: open, draft, and closes."""
    opens = _chain(rng, span, now)
    return PrTrace(
        number=number,
        side=None,
        since=None,
        approved=False,
        note=None,
        waits=(),
        author_waits=(),
        draft_spans=_chain(rng, span, now),
        open_spans=opens,
        closes=tuple(
            Close(each.end, rng.random() < 0.5)
            for each in opens
            if each.end is not None
        ),
        approvals=(),
        assignee_spans=(),
    )


@pytest.mark.parametrize("seed", range(40))
def test_weekly_throughput_reads_what_the_plain_reading_reads(seed: int) -> None:
    rng = random.Random(seed)
    now = at(days=rng.uniform(0, 900), minutes=rng.uniform(0, 1440))
    span = (now - T0).total_seconds() / 60
    prs = [
        snap(number, created_at=now - timedelta(minutes=rng.uniform(0, span)))
        for number in range(1, rng.randint(1, 12))
    ]
    traces = [_bare_trace(pr.number, rng, span, now) for pr in prs]

    assert weekly_throughput(prs, traces, now) == _flow_plainly(prs, traces, now)
