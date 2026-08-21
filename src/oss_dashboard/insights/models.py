"""Shared insights types. Timestamps are timezone-aware UTC."""

from __future__ import annotations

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
    """

    last_refreshed_at: datetime | None = None
    watermark: datetime | None = None
    resume_cursor: str | None = None
    pending_watermark: datetime | None = None
    backfill_done: bool = False
    has_push_access: bool | None = None
