"""Waiting sides, clocks, and weekly percentiles.

Pure functions of a snapshot, its timeline, the response rule, and the
permission cache. Nothing here is stored, so changing the response rule is a
recompute, not a migration.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum

from .models import EventKind, PrSnapshot, PrState, Rule, TimelineEvent

__all__ = [
    "PERCENTILES",
    "ApprovalChange",
    "AssigneeSpan",
    "AuthorWait",
    "Close",
    "Note",
    "PrTrace",
    "PrWaiting",
    "ReviewerWait",
    "Side",
    "PhaseKind",
    "SnapshotEntry",
    "Span",
    "TraceInterval",
    "WeekSample",
    "WeekThroughput",
    "WindowWait",
    "derive_repository",
    "derive_traces",
    "derive_waiting",
    "has_write",
    "percentile",
    "reviewer_waits",
    "snapshot_of",
    "wait_in_window",
    "waiting_now",
    "week_start",
    "weekly_samples",
    "weekly_throughput",
]


class Side(StrEnum):
    """Which side owes the next move."""

    REVIEWER = "reviewer"
    AUTHOR = "author"


class PhaseKind(StrEnum):
    """What one phase of a pull request's life is: a side, a draft, or a close.

    `Side` cannot carry this: draft and closed are not sides, and the wait
    history draws every phase, not only the two that run a clock.
    """

    REVIEWER = "reviewer"
    AUTHOR = "author"
    DRAFT = "draft"
    CLOSED = "closed"


class Note(StrEnum):
    """The whole set of reasons the list's second line may give."""

    NO_REVIEW = "no review yet"
    AWAITING_REVIEW = "awaiting review"
    AUTHOR_REPLIED = "author replied"
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes requested"
    REVIEW_LEFT = "review left"
    COMMENT_LEFT = "comment left"
    DRAFT = "draft"


#: The percentiles the graph and the stat block offer.
PERCENTILES: tuple[int, ...] = (25, 50, 90, 95, 99, 100)

_WEEK = timedelta(days=7)
_NO_TIME = timedelta()

_COMMENT_KINDS = (EventKind.COMMENT, EventKind.THREAD_COMMENT)
_END_KINDS = (EventKind.CLOSED, EventKind.MERGED)
_STATE_KINDS = (
    EventKind.DRAFT,
    EventKind.READY,
    EventKind.CLOSED,
    EventKind.MERGED,
    EventKind.REOPENED,
)

#: Precedence for events that share one instant. GitHub timestamps are whole
#: seconds, so same-second events need a fixed order to derive consistently.
#: The design gives the whole order: unassignment, assignment, draft, ready,
#: reopen, review, comment, push, then close or merge. The pair is the same
#: order in two parts, so the second number is what separates the kinds the
#: first leaves level. Why the design orders them so: assignment context lands
#: before anything reads it, an unassignment before an assignment so a
#: reassignment at one instant leaves the new assignee, and a draft transition
#: before a reopen so a reopen never restarts a clock the same instant
#: suspends.
_KIND_ORDER = {
    EventKind.UNASSIGNED: (0, 0),
    EventKind.ASSIGNED: (0, 1),
    EventKind.DRAFT: (0, 2),
    EventKind.READY: (0, 3),
    EventKind.REOPENED: (0, 4),
    EventKind.REVIEW: (1, 0),
    EventKind.COMMENT: (2, 0),
    EventKind.THREAD_COMMENT: (2, 0),
    EventKind.PUSH: (3, 0),
    EventKind.CLOSED: (4, 0),
    EventKind.MERGED: (4, 0),
}

#: Order for reviews left at one instant by the same side, strictest last.
_REVIEW_ORDER = {"APPROVED": 0, "CHANGES_REQUESTED": 2}

#: The gap a synthetic transition is placed after a real one by, and the tick a
#: window's last read moment sits before its end instant.
_INSTANT = timedelta(microseconds=1)

_WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
_NO_WRITE_PERMISSIONS = frozenset({"triage", "read"})
_WRITE_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_NO_WRITE_ASSOCIATIONS = frozenset(
    {"CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", "NONE"}
)


@dataclass(frozen=True, slots=True)
class Span:
    """A half-open stretch of time. `end` is None while it still runs."""

    start: datetime
    end: datetime | None

    def elapsed(self, now: datetime) -> timedelta:
        return (self.end or now) - self.start


class ReviewerWait(Span):
    """One stretch of time a PR spent waiting for a reviewer."""

    __slots__ = ()


class AuthorWait(Span):
    """One stretch of time a PR spent waiting for its author."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class TraceInterval:
    """One stretch of a pull request's life and the events that fell in it.

    The intervals of a trace tile its whole life end to end, so every event the
    wait history draws belongs to exactly one. `events` holds the act that
    opened the interval first; the interval the filing opened has no such act.
    Assignment events move no side and are left out.
    """

    kind: PhaseKind
    start: datetime
    end: datetime | None
    events: tuple[TimelineEvent, ...]

    def elapsed(self, now: datetime) -> timedelta:
        return (self.end or now) - self.start

    @property
    def opener(self) -> TimelineEvent | None:
        """The act that put the pull request in this phase, if an act did."""
        first = self.events[0] if self.events else None
        return first if first is not None and first.occurred_at == self.start else None


@dataclass(frozen=True, slots=True)
class AssigneeSpan:
    """One stretch of time a login was assigned, in the casing events carry.

    `end` is None while the assignment still stands.
    """

    login: str
    start: datetime
    end: datetime | None


@dataclass(frozen=True, slots=True)
class ApprovalChange:
    """The instant the approved badge went on or off."""

    when: datetime
    approved: bool


@dataclass(frozen=True, slots=True)
class PrWaiting:
    """What one PR is waiting for, and its whole wait history, both sides."""

    number: int
    waiting_for: Side | None
    waiting_since: datetime | None
    waited: timedelta | None
    approved: bool
    note: Note | None
    reviewer_waits: tuple[ReviewerWait, ...]
    author_waits: tuple[AuthorWait, ...] = ()

    @property
    def total_waited(self) -> timedelta:
        """The whole time this PR spent waiting for a reviewer over its life.

        Counts only finished waits; a running wait is not included.
        """
        return sum(
            (
                wait.end - wait.start
                for wait in self.reviewer_waits
                if wait.end is not None
            ),
            timedelta(),
        )


@dataclass(frozen=True, slots=True)
class Close:
    """The instant a PR left the open state, and whether a merge took it there."""

    when: datetime
    merged: bool


@dataclass(frozen=True, slots=True)
class WindowWait:
    """The longest wait one side ran inside a window.

    `waited` is what the graph counts for that week: the wait's whole length
    when it ended inside the window, its length at the window's sample instant
    when it was still running there. `end` is None in that second case, so a
    reader can say which of the two it has.
    """

    side: Side
    start: datetime
    end: datetime | None
    waited: timedelta


@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    """One PR that was open at some point inside a window.

    `reviewer` and `author` are the longest wait each side ran inside the
    window, or None where that side ran none. Everything else — the state, the
    badge, the assignees — is read at the window's end.
    """

    number: int
    as_of: datetime
    reviewer: WindowWait | None
    author: WindowWait | None
    state: PrState
    draft: bool
    approved: bool
    assignees: tuple[str, ...]

    def shown(self, sides: Collection[Side] = ()) -> WindowWait | None:
        """The wait a row shows: the longest, or the longest on `sides`.

        No side asked for means both. A tie goes to the reviewer, because a
        reviewer wait is what the page is about.
        """
        held = [
            wait
            for wait in (self.reviewer, self.author)
            if wait is not None and (not sides or wait.side in sides)
        ]
        return max(held, key=lambda wait: wait.waited, default=None)


@dataclass(frozen=True, slots=True)
class WeekSample:
    """One week's distribution of reviewer waits.

    `count` is how many PRs waited in the week. `percentiles` is empty when
    nothing was waiting, so a gap reads as a gap.
    """

    week_start: datetime
    sampled_at: datetime
    count: int
    percentiles: Mapping[int, timedelta]


@dataclass(frozen=True, slots=True)
class WeekThroughput:
    """One week's throughput: what arrived, what left, and the peak backlog.

    `opened` counts pull requests filed in the week, draft or not. `closed`
    counts pull requests that closed or merged in the week, one each however
    often they closed. `max_open` is the highest number of open non-draft pull
    requests the week held at any instant.
    """

    week_start: datetime
    sampled_at: datetime
    opened: int
    closed: int
    max_open: int


# -- write access -------------------------------------------------------------


def _login(value: str | None) -> str:
    return (value or "").strip().lower()


def _permission_of(login: str, permissions: Mapping[str, str]) -> str | None:
    direct = permissions.get(login)
    if direct is not None:
        return _login(direct)
    wanted = _login(login)
    for candidate, value in permissions.items():
        if _login(candidate) == wanted:
            return _login(value)
    return None


def has_write(
    login: str, association: str | None, permissions: Mapping[str, str]
) -> bool | None:
    """Whether a user can push, or None when neither source can say.

    The collaborator-permission cache takes precedence over `authorAssociation`.
    """
    permission = _permission_of(login, permissions)
    if permission in _WRITE_PERMISSIONS:
        return True
    if permission in _NO_WRITE_PERMISSIONS:
        return False
    kind = (association or "").strip().upper()
    if kind in _WRITE_ASSOCIATIONS:
        return True
    if kind in _NO_WRITE_ASSOCIATIONS:
        return False
    return None


def _normalized_permissions(permissions: Mapping[str, str]) -> dict[str, str]:
    return {_login(login): _login(value) for login, value in permissions.items()}


# -- the machine --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PrTrace:
    """What one PR's timeline says, with no clock in it.

    Depends only on the stored rows, the response rule, and the permissions,
    so it holds until those change. `PrWaiting` is this against a `now`.
    """

    number: int
    side: Side | None
    since: datetime | None
    approved: bool
    note: Note | None
    waits: tuple[ReviewerWait, ...]
    author_waits: tuple[AuthorWait, ...]
    draft_spans: tuple[Span, ...]
    open_spans: tuple[Span, ...]
    closes: tuple[Close, ...]
    approvals: tuple[ApprovalChange, ...]
    assignee_spans: tuple[AssigneeSpan, ...]
    #: The whole life, cut into intervals, in time order. Consecutive intervals
    #: of one kind are one phase, which is what the wait history draws.
    intervals: tuple[TraceInterval, ...] = ()


def _synthetic(number: int, kind: EventKind, when: datetime) -> TimelineEvent:
    return TimelineEvent(
        key=f"~synthetic:{kind.value}",
        number=number,
        kind=kind,
        actor="",
        actor_association="",
        review_state=None,
        subject=None,
        occurred_at=when,
    )


def _review_state(event: TimelineEvent) -> str:
    return (event.review_state or "").strip().upper()


def _review_rank(event: TimelineEvent) -> int:
    return (
        _REVIEW_ORDER.get(_review_state(event), 1)
        if event.kind is EventKind.REVIEW
        else 0
    )


#: The kinds the author orders last within, which the design names as reviews
#: and comments. Not every kind: a close and a merge share one rank, and which
#: of them closed the pull request is settled by the fold, not by whose hand it
#: was.
_AUTHOR_LAST_KINDS = frozenset(
    {EventKind.REVIEW, EventKind.COMMENT, EventKind.THREAD_COMMENT}
)


def _ordered(events: Iterable[TimelineEvent], author: str) -> list[TimelineEvent]:
    """Every event in the order the fold reads it. No identifier orders it.

    One instant orders by kind, then, within reviews and comments, by side: the
    author's events take effect last, so a reply and the reviewer action it
    answers at one second leave the PR with the reviewer. Reviews left by one
    side at one instant order strictest last. What remains level is level in
    effect too: the same timeline derives the same thing whatever order it was
    stored in.
    """
    return sorted(
        events,
        key=lambda event: (
            event.occurred_at,
            _KIND_ORDER[event.kind],
            event.kind in _AUTHOR_LAST_KINDS and _login(event.actor) == author,
            _review_rank(event),
        ),
    )


def _created_draft(pr: PrSnapshot, ordered: Sequence[TimelineEvent]) -> bool:
    """Whether the PR was filed as a draft.

    A PR filed as a draft can only leave draft first, so the first draft
    transition decides it. No transition at all falls back to the snapshot.
    """
    for event in ordered:
        if event.kind is EventKind.READY:
            return True
        if event.kind is EventKind.DRAFT:
            return False
    return pr.is_draft


def _ends_closed(ordered: Sequence[TimelineEvent]) -> bool:
    """The open-or-closed state the timeline leaves the PR in."""
    closed = False
    for event in ordered:
        if event.kind in _END_KINDS:
            closed = True
        elif event.kind is EventKind.REOPENED:
            closed = False
    return closed


def _ends_draft(pr: PrSnapshot, ordered: Sequence[TimelineEvent]) -> bool:
    """The draft state the timeline leaves the PR in."""
    for event in reversed(ordered):
        if event.kind is EventKind.DRAFT:
            return True
        if event.kind is EventKind.READY:
            return False
    return pr.is_draft


def _after_last_transition(ordered: Sequence[TimelineEvent]) -> datetime | None:
    for event in reversed(ordered):
        if event.kind in _STATE_KINDS:
            return event.occurred_at + _INSTANT
    return None


def _with_snapshot_state(
    pr: PrSnapshot, ordered: Sequence[TimelineEvent]
) -> list[TimelineEvent]:
    """Add the transitions the snapshot claims but the timeline never showed.

    Compares against the state the timeline ends in, not which kinds appear
    anywhere in it: a PR closed, reopened, and closed again holds both kinds,
    and only the ending state says whether a close is still missing.

    Snapshot timestamps can predate the timeline's last transition, so a
    synthetic instant is held to just after it.
    """
    closed = _ends_closed(ordered)
    draft = _ends_draft(pr, ordered)
    floor = _after_last_transition(ordered)

    def instant(when: datetime) -> datetime:
        return when if floor is None else max(when, floor)

    extra: list[TimelineEvent] = []
    if pr.state is PrState.MERGED and not closed:
        extra.append(
            _synthetic(
                pr.number,
                EventKind.MERGED,
                instant(pr.merged_at or pr.closed_at or pr.updated_at),
            )
        )
    elif pr.state is PrState.CLOSED and not closed:
        extra.append(
            _synthetic(
                pr.number, EventKind.CLOSED, instant(pr.closed_at or pr.updated_at)
            )
        )
    elif pr.state is PrState.OPEN and closed:
        extra.append(
            _synthetic(pr.number, EventKind.REOPENED, instant(pr.updated_at))
        )
    if pr.is_draft and not draft:
        extra.append(_synthetic(pr.number, EventKind.DRAFT, instant(pr.updated_at)))
    elif not pr.is_draft and draft:
        extra.append(_synthetic(pr.number, EventKind.READY, instant(pr.updated_at)))
    if not extra:
        return list(ordered)
    return _ordered([*ordered, *extra], _login(pr.author))


def _assignee_of(event: TimelineEvent) -> str:
    return _login(event.subject or event.actor)


def _assignee_name(event: TimelineEvent) -> str:
    """The assignee's login as the event spells it."""
    return (event.subject or event.actor or "").strip()


def _is_reviewer_action(
    event: TimelineEvent,
    pr: PrSnapshot,
    rule: Rule,
    permissions: Mapping[str, str],
    assignees: frozenset[str] | set[str],
) -> bool:
    """Whether this event hands the PR back to its author, by the active rule.

    Two of the three rules gate on merge rights, reviews included, so under
    them a review by someone who could not merge it changes nothing at all.
    The assignee rule counts every non-author review, and the comments of
    whoever was an assignee at the time of the comment.
    """
    actor = _login(event.actor)
    if not actor or actor == _login(pr.author):
        return False
    review = event.kind is EventKind.REVIEW
    if not review and event.kind not in _COMMENT_KINDS:
        return False
    if rule is Rule.ASSIGNEE:
        return review or actor in assignees
    if rule is Rule.REVIEWS and not review:
        return False
    return has_write(actor, event.actor_association, permissions) is True


def _is_approval(event: TimelineEvent) -> bool:
    return event.kind is EventKind.REVIEW and _review_state(event) == "APPROVED"


def _revokes_approval(event: TimelineEvent, permissions: Mapping[str, str]) -> bool:
    """Whether this reviewer action takes the approved badge away.

    The badge follows GitHub's own state, so an approval stands until it is
    superseded: only a request for changes by someone who could merge it —
    the same gate the badge is earned by — supersedes one. Comments and
    ordinary reviews move the side and the clock and leave the badge.
    """
    return (
        event.kind is EventKind.REVIEW
        and _review_state(event) == "CHANGES_REQUESTED"
        and has_write(event.actor, event.actor_association, permissions) is True
    )


def _is_author_response(event: TimelineEvent, pr: PrSnapshot) -> bool:
    if event.kind is EventKind.PUSH:
        return True
    return event.kind in _COMMENT_KINDS and _login(event.actor) == _login(pr.author)


def _author_wait_note(event: TimelineEvent) -> Note:
    if event.kind is not EventKind.REVIEW:
        return Note.COMMENT_LEFT
    if _review_state(event) == "CHANGES_REQUESTED":
        return Note.CHANGES_REQUESTED
    return Note.REVIEW_LEFT


def _run(
    pr: PrSnapshot,
    events: Iterable[TimelineEvent],
    rule: Rule,
    permissions: Mapping[str, str],
) -> PrTrace:
    ordered = _ordered(events, _login(pr.author))
    draft = _created_draft(pr, ordered)
    ordered = _with_snapshot_state(pr, ordered)

    closed = False
    side: Side | None = None
    since: datetime | None = None
    note: Note | None = Note.DRAFT if draft else None
    approved = False
    wait_start: datetime | None = None
    author_start: datetime | None = None
    draft_start: datetime | None = pr.created_at if draft else None
    open_start: datetime | None = pr.created_at
    waits: list[ReviewerWait] = []
    author_waits: list[AuthorWait] = []
    draft_spans: list[Span] = []
    open_spans: list[Span] = []
    closes: list[Close] = []
    approvals: list[ApprovalChange] = []
    assignees: set[str] = set()
    assigned: dict[str, tuple[str, datetime]] = {}
    assignee_spans: list[AssigneeSpan] = []
    seen_reviewer_action = False
    intervals: list[TraceInterval] = []
    interval_kind = PhaseKind.DRAFT if draft else PhaseKind.REVIEWER
    interval_start = pr.created_at
    interval_events: list[TimelineEvent] = []

    if not draft:
        side = Side.REVIEWER
        since = wait_start = pr.created_at
        note = Note.NO_REVIEW

    def end_waits(when: datetime) -> None:
        """Close whichever side's clock is running."""
        nonlocal wait_start, author_start
        if wait_start is not None:
            waits.append(ReviewerWait(wait_start, max(wait_start, when)))
            wait_start = None
        if author_start is not None:
            author_waits.append(AuthorWait(author_start, max(author_start, when)))
            author_start = None

    def open_interval(kind: PhaseKind, when: datetime) -> None:
        """Close the interval in force and start the next one at `when`.

        The event that caused the change is appended after this, so it is the
        first event of the interval it opened and not the last of the one it
        closed.
        """
        nonlocal interval_kind, interval_start, interval_events
        ended = max(interval_start, when)
        intervals.append(
            TraceInterval(interval_kind, interval_start, ended, tuple(interval_events))
        )
        interval_kind, interval_start, interval_events = kind, ended, []

    def set_approved(value: bool, when: datetime) -> None:
        nonlocal approved
        if approved is not value:
            approved = value
            approvals.append(ApprovalChange(when, value))

    for event in ordered:
        when = event.occurred_at
        kind = event.kind

        if kind is EventKind.ASSIGNED:
            who = _assignee_of(event)
            assignees.add(who)
            if who and who not in assigned:
                assigned[who] = (_assignee_name(event), when)
            continue
        if kind is EventKind.UNASSIGNED:
            who = _assignee_of(event)
            assignees.discard(who)
            held = assigned.pop(who, None)
            if held is not None:
                assignee_spans.append(
                    AssigneeSpan(held[0], held[1], max(held[1], when))
                )
            continue

        if kind is EventKind.DRAFT:
            end_waits(when)
            if draft_start is None:
                draft_start = when
            if not closed:
                open_interval(PhaseKind.DRAFT, when)
            interval_events.append(event)
            draft, side, since, note = True, None, None, Note.DRAFT
            continue
        if kind is EventKind.READY:
            draft = False
            if draft_start is not None:
                draft_spans.append(Span(draft_start, max(draft_start, when)))
                draft_start = None
            if not closed:
                end_waits(when)
                open_interval(PhaseKind.REVIEWER, when)
                side = Side.REVIEWER
                since = wait_start = when
                note = (
                    Note.AWAITING_REVIEW if seen_reviewer_action else Note.NO_REVIEW
                )
            interval_events.append(event)
            continue
        if kind in _END_KINDS:
            end_waits(when)
            if not closed:
                open_interval(PhaseKind.CLOSED, when)
            interval_events.append(event)
            if open_start is not None:
                ended = max(open_start, when)
                open_spans.append(Span(open_start, ended))
                closes.append(Close(ended, kind is EventKind.MERGED))
                open_start = None
            elif kind is EventKind.MERGED and closes and closes[-1].when == when:
                # GitHub closes and merges a pull request at one instant and
                # leaves the two events level, so either can land first: a merge
                # at the instant of the close is what closed it.
                closes[-1] = Close(when, True)
            closed, side, since, note = True, None, None, None
            continue
        if kind is EventKind.REOPENED:
            # A reopen on an already-open PR must not restart a running clock.
            if not closed:
                interval_events.append(event)
                continue
            closed = False
            open_start = when
            open_interval(
                PhaseKind.DRAFT if draft else PhaseKind.REVIEWER, when
            )
            interval_events.append(event)
            if draft:
                note = Note.DRAFT
            else:
                side = Side.REVIEWER
                since = wait_start = when
                note = (
                    Note.AWAITING_REVIEW if seen_reviewer_action else Note.NO_REVIEW
                )
            continue

        reviewer_action = _is_reviewer_action(event, pr, rule, permissions, assignees)
        if reviewer_action:
            seen_reviewer_action = True
        # Draft or closed PRs run no clock.
        if draft or closed:
            interval_events.append(event)
            continue

        if reviewer_action:
            end_waits(when)
            if _is_approval(event) and (
                has_write(event.actor, event.actor_association, permissions) is True
            ):
                # Only an approval from someone who can merge switches the
                # wait to the author.
                open_interval(PhaseKind.REVIEWER, when)
                side = Side.REVIEWER
                since = wait_start = when
                set_approved(True, when)
                note = Note.APPROVED
            else:
                open_interval(PhaseKind.AUTHOR, when)
                side, since, author_start = Side.AUTHOR, when, when
                if _revokes_approval(event, permissions):
                    set_approved(False, when)
                note = _author_wait_note(event)
        elif side is Side.AUTHOR and _is_author_response(event, pr):
            # Only the first response after the reviewer action moves the clock.
            end_waits(when)
            open_interval(PhaseKind.REVIEWER, when)
            side = Side.REVIEWER
            since = wait_start = when
            note = Note.AUTHOR_REPLIED
        interval_events.append(event)

    if wait_start is not None:
        waits.append(ReviewerWait(wait_start, None))
    if author_start is not None:
        author_waits.append(AuthorWait(author_start, None))
    if draft_start is not None:
        draft_spans.append(Span(draft_start, None))
    if open_start is not None:
        open_spans.append(Span(open_start, None))
    for login, start in assigned.values():
        assignee_spans.append(AssigneeSpan(login, start, None))
    assignee_spans.sort(key=lambda span: (span.start, span.login))
    intervals.append(
        TraceInterval(interval_kind, interval_start, None, tuple(interval_events))
    )
    return PrTrace(
        pr.number,
        side,
        since,
        approved,
        note,
        tuple(waits),
        tuple(author_waits),
        tuple(draft_spans),
        tuple(open_spans),
        tuple(closes),
        tuple(approvals),
        tuple(assignee_spans),
        tuple(intervals),
    )


# -- public derivation --------------------------------------------------------


def _group(events: Iterable[TimelineEvent]) -> dict[int, list[TimelineEvent]]:
    grouped: dict[int, list[TimelineEvent]] = {}
    for event in events:
        grouped.setdefault(event.number, []).append(event)
    return grouped


def _waiting(trace: PrTrace, now: datetime) -> PrWaiting:
    return PrWaiting(
        number=trace.number,
        waiting_for=trace.side,
        waiting_since=trace.since,
        waited=None if trace.since is None else now - trace.since,
        approved=trace.approved,
        note=trace.note,
        reviewer_waits=trace.waits,
        author_waits=trace.author_waits,
    )


def derive_waiting(
    pr: PrSnapshot,
    events: Iterable[TimelineEvent],
    rule: Rule,
    permissions: Mapping[str, str],
    now: datetime,
) -> PrWaiting:
    """Which side one PR waits for, since when, and every wait it has served."""
    return _waiting(_run(pr, events, rule, _normalized_permissions(permissions)), now)


def derive_traces(
    prs: Sequence[PrSnapshot],
    events: Iterable[TimelineEvent],
    rule: Rule,
    permissions: Mapping[str, str],
) -> tuple[PrTrace, ...]:
    """Every PR's trace, in the order given, from one pass.

    No clock in the answer, so a caller may hold the result as long as the
    rows it came from stand.
    """
    grouped = _group(events)
    normalized = _normalized_permissions(permissions)
    return tuple(
        _run(pr, grouped.get(pr.number, ()), rule, normalized) for pr in prs
    )


def waiting_now(traces: Sequence[PrTrace], now: datetime) -> tuple[PrWaiting, ...]:
    """Every trace read against one clock, in the order given."""
    return tuple(_waiting(trace, now) for trace in traces)


def derive_repository(
    prs: Sequence[PrSnapshot],
    events: Iterable[TimelineEvent],
    rule: Rule,
    permissions: Mapping[str, str],
    now: datetime,
) -> tuple[PrWaiting, ...]:
    """Every PR's waiting state, in the order given, from one pass.

    The list, the weekly graph, and a past-week snapshot all read this same
    result.
    """
    return waiting_now(derive_traces(prs, events, rule, permissions), now)


def reviewer_waits(
    pr: PrSnapshot,
    events: Iterable[TimelineEvent],
    rule: Rule,
    permissions: Mapping[str, str],
) -> tuple[ReviewerWait, ...]:
    """Every stretch this PR spent waiting for a reviewer, oldest first."""
    return _run(pr, events, rule, _normalized_permissions(permissions)).waits


def wait_in_window(
    wait: Span, window_start: datetime, sample_at: datetime
) -> timedelta | None:
    """How long `wait` had run inside a window, or None if it never ran there.

    The one measure of one wait against one window, for the graph and for a
    snapshot both. The window is `[window_start, sample_at)`, where `sample_at`
    is the instant the length is read at: a wait beginning there belongs to the
    next window alone, one ending there still counts here, and a wait still
    running there is measured to there. A zero-length wait is no wait.
    """
    if wait.end is not None and wait.end <= wait.start:
        return None
    if wait.start >= sample_at:
        return None
    if wait.end is not None and wait.end <= window_start:
        return None
    ended = sample_at if wait.end is None else min(sample_at, wait.end)
    return ended - wait.start


def _longest_in_window(
    waits: Sequence[Span], side: Side, window_start: datetime, sample_at: datetime
) -> WindowWait | None:
    """The longest of one side's waits inside the window. Earliest wins a tie."""
    best: WindowWait | None = None
    for wait in waits:
        held = wait_in_window(wait, window_start, sample_at)
        if held is None or (best is not None and held <= best.waited):
            continue
        running = wait.end is None or wait.end > sample_at
        best = WindowWait(side, wait.start, None if running else wait.end, held)
    return best


def _was_open(spans: Sequence[Span], window_start: datetime, cap: datetime) -> bool:
    """Whether any stretch of being open reaches into `[window_start, cap)`.

    Both the stretch and the window are half-open, so a PR filed on `cap`, or
    closed on `window_start`, was never open inside the window.
    """
    return any(
        span.start < cap and (span.end is None or span.end > window_start)
        for span in spans
    )


def _holds(start: datetime, end: datetime | None, moment: datetime) -> bool:
    """Whether a stretch was in force at the read moment `moment`.

    A stretch that ended exactly on the moment was still in force through it;
    one that begins after it has not begun.
    """
    return start <= moment and (end is None or end >= moment)


def _in_force(spans: Sequence[Span], moment: datetime) -> Span | None:
    """The last of `spans` in force at `moment`."""
    for span in reversed(spans):
        if _holds(span.start, span.end, moment):
            return span
    return None


def _assigned_at(spans: Sequence[AssigneeSpan], moment: datetime) -> tuple[str, ...]:
    return tuple(span.login for span in spans if _holds(span.start, span.end, moment))


def _approved_at(changes: Sequence[ApprovalChange], moment: datetime) -> bool:
    approved = False
    for change in changes:
        if change.when > moment:
            break
        approved = change.approved
    return approved


def _merged_at(closes: Sequence[Close], moment: datetime) -> bool:
    merged = False
    for close in closes:
        if close.when > moment:
            break
        merged = close.merged
    return merged


def _state_at(trace: PrTrace, moment: datetime) -> tuple[PrState, bool]:
    """The open-or-closed state, and the draft flag, in force at `moment`.

    A closed PR is not a draft here for the same reason it is not one in the
    live list: the state filter's `ready` and `draft` are both open states.
    """
    if _in_force(trace.open_spans, moment) is not None:
        return PrState.OPEN, _in_force(trace.draft_spans, moment) is not None
    if _merged_at(trace.closes, moment):
        return PrState.MERGED, False
    return PrState.CLOSED, False


def snapshot_of(
    traces: Sequence[PrTrace],
    window_start: datetime,
    window_end: datetime,
    now: datetime,
) -> tuple[SnapshotEntry, ...]:
    """Every PR open at any point in the window, longest wait first.

    The window is half-open, `[window_start, cap)`, where `cap` is its end or
    `now` when it runs past it — the same instant `weekly_samples` samples that
    week at. Whatever lands exactly on `cap` — a filing, a handover, a draft
    transition, an assignment — belongs to the next window alone.

    Each entry carries the longest wait each side ran inside the window,
    measured by `wait_in_window`, which is the graph's own measure: a week's
    reviewer entries and that week's graph point are two readings of one set of
    numbers, boundaries included.

    The state, the badge and the assignees are read at the window's end
    instead — the tick before `cap`, so nothing at `cap` is in it. A PR that
    closed inside the window is therefore closed or merged here, and a wait it
    ran earlier in the window is still the wait it shows.
    """
    cap = min(window_end, now)
    moment = cap - _INSTANT
    out: list[tuple[timedelta, int, SnapshotEntry]] = []
    for trace in traces:
        if not _was_open(trace.open_spans, window_start, cap):
            continue
        state, draft = _state_at(trace, moment)
        entry = SnapshotEntry(
            number=trace.number,
            as_of=cap,
            reviewer=_longest_in_window(
                trace.waits, Side.REVIEWER, window_start, cap
            ),
            author=_longest_in_window(
                trace.author_waits, Side.AUTHOR, window_start, cap
            ),
            state=state,
            draft=draft,
            approved=_approved_at(trace.approvals, moment),
            assignees=_assigned_at(trace.assignee_spans, moment),
        )
        shown = entry.shown()
        out.append(
            (timedelta() if shown is None else shown.waited, entry.number, entry)
        )
    out.sort(key=lambda row: (-row[0], row[1]))
    return tuple(entry for _, _, entry in out)


# -- percentiles and weeks ----------------------------------------------------


def percentile(values: Sequence[float], q: float) -> float | None:
    """The `q`th percentile by linear interpolation, or None for no values."""
    ordered = sorted(values)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q / 100
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _percentiles(seconds: Sequence[float]) -> dict[int, timedelta]:
    if not seconds:
        return {}
    out: dict[int, timedelta] = {}
    for q in PERCENTILES:
        value = percentile(seconds, q)
        if value is not None:
            out[q] = timedelta(seconds=value)
    return out


def week_start(moment: datetime) -> datetime:
    """The Monday 00:00 UTC of the week holding `moment`."""
    utc = moment.astimezone(timezone.utc)
    midnight = utc.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=midnight.weekday())


def _weeks(
    prs: Sequence[PrSnapshot], now: datetime
) -> tuple[list[datetime], list[datetime]]:
    """The week starts and their sample instants, oldest first."""
    running = week_start(min(pr.created_at for pr in prs))
    final = week_start(now)
    starts: list[datetime] = []
    instants: list[datetime] = []
    while running <= final:
        starts.append(running)
        instants.append(now if running == final else running + _WEEK)
        running += _WEEK
    return starts, instants


def weekly_samples(
    prs: Sequence[PrSnapshot],
    waiting: Sequence[PrWaiting],
    now: datetime,
) -> list[WeekSample]:
    """The reviewer-wait distribution, one sample a week, oldest first.

    A week is half-open, from its own start up to its sample instant — the next
    week's start, or `now` for the current one. It counts every PR that was
    waiting for a reviewer at any point in it, each contributing the longest
    wait `wait_in_window` measures there. A PR that served several waits in one
    week contributes once, the longest.

    `snapshot_of` measures a window's waits with that same function, so a
    week's graph point and that week's snapshot rows are two readings of one
    set of numbers: under the reviewer filter, every row's clock is the wait
    this week counted for that PR, and the rows are exactly this week's
    `count`.

    Week starts and sample instants both rise, so the weeks a wait touches are
    the run from the first instant after its start to the last week beginning
    before its end.
    """
    if not prs:
        return []
    starts, instants = _weeks(prs, now)
    count = len(instants)
    buckets: list[list[float]] = [[] for _ in instants]
    for pr in waiting:
        reached: dict[int, timedelta] = {}
        for wait in pr.reviewer_waits:
            first = bisect_right(instants, wait.start)
            last = count if wait.end is None else bisect_left(starts, wait.end)
            for index in range(first, last):
                held = wait_in_window(wait, starts[index], instants[index])
                if held is not None and held > reached.get(index, _NO_TIME):
                    reached[index] = held
        for index, held in reached.items():
            buckets[index].append(held.total_seconds())
    return [
        WeekSample(
            week_start=start,
            sampled_at=instant,
            count=len(seconds),
            percentiles=_percentiles(seconds),
        )
        for start, instant, seconds in zip(starts, instants, buckets, strict=True)
    ]


def _ready_spans(trace: PrTrace) -> list[Span]:
    """Every stretch this PR was open and not a draft, oldest first.

    The open stretches with the draft stretches cut out of them. A draft
    stretch outlives a close, so a PR filed as a draft and closed as one holds
    no ready stretch at all. `end` is None while the stretch still runs.
    """
    out: list[Span] = []
    for span in trace.open_spans:
        cursor: datetime | None = span.start
        for hole in trace.draft_spans:
            if cursor is None:
                break
            if hole.end is not None and hole.end <= cursor:
                continue
            if span.end is not None and hole.start >= span.end:
                break
            if hole.start > cursor:
                out.append(Span(cursor, hole.start))
            if hole.end is None:
                cursor = None
            else:
                cursor = max(cursor, hole.end)
                if span.end is not None and cursor >= span.end:
                    cursor = None
        if cursor is not None and (span.end is None or cursor < span.end):
            out.append(Span(cursor, span.end))
    return out


def _open_peaks(
    traces: Sequence[PrTrace], starts: Sequence[datetime], instants: Sequence[datetime]
) -> list[int]:
    """The highest open non-draft count each week reached, oldest first.

    The count only changes where a ready stretch begins or ends, so the peak of
    a half-open week is the count at its start and the count after each change
    inside it. Changes at one instant are applied together: a PR opening as
    another closes is not a peak of two.
    """
    steps: list[tuple[datetime, int]] = []
    for trace in traces:
        for span in _ready_spans(trace):
            steps.append((span.start, 1))
            if span.end is not None:
                steps.append((span.end, -1))
    steps.sort()
    at = 0
    running = 0
    peaks: list[int] = []
    for start, instant in zip(starts, instants, strict=True):
        while at < len(steps) and steps[at][0] <= start:
            running += steps[at][1]
            at += 1
        peak = running
        while at < len(steps) and steps[at][0] < instant:
            when = steps[at][0]
            while at < len(steps) and steps[at][0] == when:
                running += steps[at][1]
                at += 1
            peak = max(peak, running)
        peaks.append(peak)
    return peaks


def weekly_throughput(
    prs: Sequence[PrSnapshot],
    traces: Sequence[PrTrace],
    now: datetime,
) -> list[WeekThroughput]:
    """What each week opened and closed, and its peak open count, oldest first.

    The weeks are the ones `weekly_samples` reads, from the earliest stored PR
    to now, each half-open from its own start up to the next week's start or
    `now`. A filing counts in the week that holds it; a close or a merge counts
    in the week that holds it, once for a PR however often it closed there.
    """
    if not prs:
        return []
    starts, instants = _weeks(prs, now)
    index = {start: at for at, start in enumerate(starts)}
    opened = [0] * len(starts)
    closed = [0] * len(starts)
    for pr in prs:
        at = index.get(week_start(pr.created_at))
        if at is not None:
            opened[at] += 1
    for trace in traces:
        weeks = {week_start(close.when) for close in trace.closes}
        for week in weeks:
            at = index.get(week)
            if at is not None:
                closed[at] += 1
    peaks = _open_peaks(traces, starts, instants)
    return [
        WeekThroughput(
            week_start=start,
            sampled_at=instant,
            opened=out,
            closed=gone,
            max_open=peak,
        )
        for start, instant, out, gone, peak in zip(
            starts, instants, opened, closed, peaks, strict=True
        )
    ]
