"""Shared insights types. Timestamps are timezone-aware UTC."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


class PrState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    MERGED = "merged"


class EventKind(StrEnum):
    REVIEW = "review"
    COMMENT = "comment"
    THREAD_COMMENT = "thread_comment"
    PUSH = "push"
    DRAFT = "draft"
    READY = "ready"
    CLOSED = "closed"
    MERGED = "merged"
    REOPENED = "reopened"
    ASSIGNED = "assigned"
    UNASSIGNED = "unassigned"


#: What a force push's stored key starts with. A force push and a commit are
#: both a `push` to the waiting engine, but a repair replaces one and must leave
#: the other alone, and their GitHub node ids do not say which is which. The
#: prefix does.
FORCE_PUSH_KEY_PREFIX = "force:"

#: The event kinds a repair replaces: the ones GitHub drops from a many-pull-
#: request document that also asks for force pushes. The document that predates
#: the split asked for the assignment kinds too, so they were droppable and are
#: replaced here as well. Force pushes are `PUSH` too, told apart by
#: `FORCE_PUSH_KEY_PREFIX`.
REPAIRED_STATE_KINDS = (
    EventKind.READY,
    EventKind.DRAFT,
    EventKind.CLOSED,
    EventKind.MERGED,
    EventKind.REOPENED,
    EventKind.ASSIGNED,
    EventKind.UNASSIGNED,
)


class Rule(StrEnum):
    """Response-rule frames: assignees, write access, reviews only.

    The stored values outlive the labels, so they are not renamed with them.
    """

    ASSIGNEE = "assignee"
    WRITE = "write"
    REVIEWS = "reviews"


def _months_back(moment: datetime, months: int) -> datetime:
    """The same day of the month, `months` earlier, held inside a real month."""
    total = moment.year * 12 + moment.month - 1 - months
    year, month = divmod(total, 12)
    month += 1
    return moment.replace(
        year=year, month=month, day=min(moment.day, monthrange(year, month)[1])
    )


class FetchBound(StrEnum):
    """How far back a walk reads. All time is the absence of a bound, not a member.

    The stored values outlive the labels, so they are not renamed with them.
    """

    THREE_MONTHS = "3m"
    ONE_YEAR = "1y"
    FIVE_YEARS = "5y"

    def cutoff(self, now: datetime) -> datetime:
        """The instant a walk under this bound stops at."""
        return _months_back(now, _BOUND_MONTHS[self])


_BOUND_MONTHS: dict[FetchBound, int] = {
    FetchBound.THREE_MONTHS: 3,
    FetchBound.ONE_YEAR: 12,
    FetchBound.FIVE_YEARS: 60,
}


@dataclass(frozen=True, slots=True)
class PrSnapshot:
    number: int
    node_id: str
    title: str
    author: str
    author_association: str
    state: PrState
    is_draft: bool
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None
    merged_at: datetime | None
    assignees: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TimelineEvent:
    key: str
    number: int
    kind: EventKind
    actor: str
    actor_association: str
    review_state: str | None
    subject: str | None
    occurred_at: datetime


@dataclass(frozen=True, slots=True)
class RepoFetchState:
    """Per-repository fetch bookkeeping.

    `watermark` is the newest fully-processed GitHub updatedAt. `resume_cursor`
    is the GraphQL cursor an unfinished walk stopped on, backfill and delta
    alike, and `pending_watermark` is the mark that walk's first press took,
    which becomes the watermark once the walk finishes. `has_push_access` is
    None when never determined.

    `bound` is the remembered caret choice, None for all time. `backfill_cutoff`
    is how deep the last completed backfill reached: the cutoff instant that
    stopped it, or None where it ran out of history instead. None beside
    `backfill_done` therefore means the walk reached the true beginning.
    """

    last_refreshed_at: datetime | None = None
    watermark: datetime | None = None
    resume_cursor: str | None = None
    pending_watermark: datetime | None = None
    backfill_done: bool = False
    has_push_access: bool | None = None
    bound: FetchBound | None = None
    backfill_cutoff: datetime | None = None
