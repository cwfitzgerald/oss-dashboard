"""Event vocabulary and item identity.

The event log is the only source of truth. Everything else in the application is
a projection of the events defined here. Two families exist:

``github.*``
    Activity observed on GitHub during a refresh. Recorded exactly as observed;
    never inferred, never synthesised from other GitHub events.

``tool.*``
    Actions taken inside this tool, plus what the tool writes on its own behalf:
    ``tool.synthetic_done``, the wakes and fires its local timer produces, and
    ``tool.repo_kind_changed`` when the configured kind of a repository moves.

Every event carries a ``natural_key`` that is stable across refetches. Appending
an event whose natural key is already present is a silent no-op, which is what
makes a refresh repeatable when several sources report the same activity.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Self

__all__ = [
    "ARCHIVE_SORT_KINDS",
    "DISMISSAL_KINDS",
    "IN_TOOL_ACTION_KINDS",
    "REMINDER_ENDING_KINDS",
    "SNOOZE_ENDING_KINDS",
    "AttentionReason",
    "Event",
    "EventKind",
    "ItemIdentity",
    "ItemState",
    "ItemType",
    "PriorityId",
    "RepoKind",
    "ReviewDecision",
    "github_event",
    "github_natural_key",
    "repo_kind_change_natural_key",
    "tool_event",
    "tool_natural_key",
    "utcnow",
]


def utcnow() -> datetime:
    """Timezone-aware current time in UTC."""
    return datetime.now(timezone.utc)


class ItemType(StrEnum):
    PR = "pr"
    ISSUE = "issue"
    TODO = "todo"


class RepoKind(StrEnum):
    """`exclusive` and `shared` are configured; `external` and `todo` are derived.

    `TODO` is a plain TODO, which has no repository at all. No log ever carries
    it: only configured repositories and repositories dropped from the
    configuration are recorded, so renaming this value reaches nothing stored.
    """

    EXCLUSIVE = "exclusive"
    SHARED = "shared"
    EXTERNAL = "external"
    TODO = "todo"


#: A priority is the identifier of a configured level, carried as a plain string.
#: The log stores identifiers and nothing else, so renaming a level renames it
#: everywhere and an identifier no level claims any more is still readable. Names,
#: colours and sort order are resolved against the configuration at the point the
#: projection is consumed, never here.
PriorityId = str


class ItemState(StrEnum):
    ACTIVE = "active"
    DONE = "done"


class ReviewDecision(StrEnum):
    """Where GitHub says a pull request's review stands.

    Only the two decisions a row shows a badge for. `REVIEW_REQUIRED`, a null
    and a field GitHub was never asked for all mean no decision, and none of
    them has a value here: the absence is None.
    """

    APPROVED = "approved"
    CHANGES_REQUESTED = "changes-requested"


class AttentionReason(StrEnum):
    """Closed set. Adding a condition means adding a value here first."""

    REVIEW_REQUESTED = "review_requested"
    ASSIGNED = "assigned"
    MENTIONED = "mentioned"
    THREAD_REPLY = "thread_reply"
    WATCHED_ACTIVITY = "watched_activity"
    MANUALLY_ADDED = "manually_added"
    REMINDER = "reminder"
    EXCLUSIVE_SWEEP = "exclusive_sweep"
    AUTHORED = "authored"


class EventKind(StrEnum):
    # --- observed GitHub activity -------------------------------------------
    ITEM_CREATED = "github.item_created"
    ITEM_METADATA = "github.item_metadata"
    COMMENT = "github.comment"
    REVIEW = "github.review"
    REVIEW_REQUESTED = "github.review_requested"
    REVIEW_REQUEST_REMOVED = "github.review_request_removed"
    ASSIGNED = "github.assigned"
    UNASSIGNED = "github.unassigned"
    MENTIONED = "github.mentioned"
    PUSHED = "github.pushed"
    CLOSED = "github.closed"
    MERGED = "github.merged"
    REOPENED = "github.reopened"

    # --- in-tool actions -----------------------------------------------------
    ITEM_ADDED = "tool.item_added"
    MARKED_DONE = "tool.marked_done"
    SYNTHETIC_DONE = "tool.synthetic_done"
    SNOOZED = "tool.snoozed"
    SNOOZE_WOKE = "tool.snooze_woke"
    REMINDER_SET = "tool.reminder_set"
    REMINDER_FIRED = "tool.reminder_fired"
    REMINDER_CANCELLED = "tool.reminder_cancelled"
    PRIORITY_CHANGED = "tool.priority_changed"
    MADE_ACTIVE = "tool.made_active"
    REPO_KIND_CHANGED = "tool.repo_kind_changed"
    MARKED_READ = "tool.marked_read"
    KEPT_UNREAD = "tool.kept_unread"

    @property
    def is_github(self) -> bool:
        return self.value.startswith("github.")

    @property
    def is_tool(self) -> bool:
        return self.value.startswith("tool.")


#: Actions I took in this tool. ``tool.synthetic_done`` is deliberately absent:
#: the tool wrote it, I did not.
IN_TOOL_ACTION_KINDS: frozenset[EventKind] = frozenset(
    {
        EventKind.ITEM_ADDED,
        EventKind.MARKED_DONE,
        EventKind.SNOOZED,
        EventKind.REMINDER_SET,
        EventKind.REMINDER_CANCELLED,
        EventKind.PRIORITY_CHANGED,
        EventKind.MADE_ACTIVE,
        EventKind.MARKED_READ,
        EventKind.KEPT_UNREAD,
    }
)

#: Observed activity that stands an item unread: what someone did on GitHub,
#: not what the item looked like. `github.item_metadata` names no actor, so a
#: metadata move alone — my own included — marks nothing unread.
UNREAD_RAISING_KINDS: frozenset[EventKind] = frozenset(
    {
        EventKind.ITEM_CREATED,
        EventKind.COMMENT,
        EventKind.REVIEW,
        EventKind.REVIEW_REQUESTED,
        EventKind.REVIEW_REQUEST_REMOVED,
        EventKind.ASSIGNED,
        EventKind.UNASSIGNED,
        EventKind.MENTIONED,
        EventKind.PUSHED,
        EventKind.CLOSED,
        EventKind.MERGED,
        EventKind.REOPENED,
    }
)

#: The in-tool actions the archive sorts done items by. Putting an item *on* the
#: list is not one of them, so an item added by hand and later closed sorts by
#: its close, not by its add. A `tool.marked_done` a later reactivation rescinds
#: does not count either: the fold reads it as if it had never been pressed.
ARCHIVE_SORT_KINDS: frozenset[EventKind] = frozenset(
    {
        EventKind.MARKED_DONE,
        EventKind.SNOOZED,
        EventKind.PRIORITY_CHANGED,
        EventKind.MADE_ACTIVE,
        EventKind.REMINDER_SET,
    }
)

#: Events that write a dismissal watermark — the timestamp at which the item
#: last became done, whether I marked it or the tool wrote it. Making an item
#: active again rescinds the most recent one of these before it.
DISMISSAL_KINDS: frozenset[EventKind] = frozenset(
    {
        EventKind.MARKED_DONE,
        EventKind.SYNTHETIC_DONE,
        EventKind.CLOSED,
        EventKind.MERGED,
    }
)

#: Events that end a pending snooze. A wake fires it; anything that marks the
#: item done replaces it; making the item active again cancels it; a reminder
#: firing brings the item back, which ends the suppression the snooze had left.
#: ``tool.reminder_cancelled`` is deliberately absent — calling off a reminder
#: leaves a snooze written alongside it standing.
SNOOZE_ENDING_KINDS: frozenset[EventKind] = frozenset(
    {
        EventKind.SNOOZE_WOKE,
        EventKind.MARKED_DONE,
        EventKind.SYNTHETIC_DONE,
        EventKind.CLOSED,
        EventKind.MERGED,
        EventKind.MADE_ACTIVE,
        EventKind.REMINDER_FIRED,
    }
)

#: Events that end a pending reminder. Marking the item done is deliberately not
#: one of them: a reminder guarantees a return, so it fires on a done item. Only
#: cancelling it, or setting another that supersedes it, ends it early.
REMINDER_ENDING_KINDS: frozenset[EventKind] = frozenset(
    {
        EventKind.REMINDER_FIRED,
        EventKind.REMINDER_CANCELLED,
    }
)

def github_natural_key(kind: EventKind, node_id: str) -> str:
    """Natural key for observed GitHub activity: kind plus the GraphQL node id.

    The kind is part of the key because one node can produce more than one
    event (a comment that also mentions me yields both ``github.comment`` and
    ``github.mentioned``).
    """
    return f"{kind.value}:{node_id}"


def tool_natural_key(kind: EventKind) -> str:
    """Natural key for an in-tool action: kind plus a fresh uuid4."""
    return f"{kind.value}:{uuid.uuid4()}"


def repo_kind_change_natural_key(item_id: str, kind: RepoKind, at: datetime) -> str:
    """Natural key for one repository-kind change, per item.

    Deterministic rather than a uuid, so replaying the same reconciliation
    against the same log appends nothing. A later change to the same kind is a
    different instant and so a different key.
    """
    return (
        f"{EventKind.REPO_KIND_CHANGED.value}:{item_id}:"
        f"{RepoKind(kind).value}:{at.isoformat()}"
    )


@dataclass(frozen=True, slots=True)
class ItemIdentity:
    """The immutable identity of an item. Never derived, never changes.

    `item_type` is None for a GitHub item whose kind is not known yet: `#2345`
    typed into the add field names an item without saying whether it is an issue
    or a pull request. The first refresh that sees the item fills it in.
    """

    item_id: str
    item_type: ItemType | None = None
    owner: str | None = None
    repo: str | None = None
    number: int | None = None

    @classmethod
    def for_github(
        cls, owner: str, repo: str, number: int, item_type: ItemType | None = None
    ) -> Self:
        if item_type is ItemType.TODO:
            raise ValueError("GitHub items cannot have item_type TODO")
        owner_l, repo_l = owner.lower(), repo.lower()
        return cls(
            item_id=f"gh:{owner_l}/{repo_l}#{number}",
            item_type=item_type,
            owner=owner_l,
            repo=repo_l,
            number=number,
        )

    @classmethod
    def for_todo(cls, item_uuid: str | None = None) -> Self:
        return cls(
            item_id=f"todo:{item_uuid or uuid.uuid4()}",
            item_type=ItemType.TODO,
        )

    @property
    def is_github(self) -> bool:
        return self.item_type is not ItemType.TODO

    @property
    def full_name(self) -> str | None:
        if self.owner is None or self.repo is None:
            return None
        return f"{self.owner}/{self.repo}"


@dataclass(frozen=True, slots=True)
class Event:
    """One entry in the append-only log.

    ``occurred_at`` is when the thing happened (GitHub's timestamp for observed
    activity, the action time for in-tool actions) and is what every projection
    orders by. ``recorded_at`` is when this process wrote the row; it exists for
    debugging and never affects a projection.

    ``by_me`` means the viewer performed the action. The GitHub layer sets it;
    projections trust it rather than comparing login strings.
    """

    item_id: str
    kind: EventKind
    occurred_at: datetime
    natural_key: str
    actor: str | None = None
    by_me: bool = False
    payload: Mapping[str, Any] = field(default_factory=dict)
    seq: int | None = None
    recorded_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.occurred_at.tzinfo is None:
            raise ValueError("Event.occurred_at must be timezone-aware")

    def with_seq(self, seq: int, recorded_at: datetime) -> Event:
        return replace(self, seq=seq, recorded_at=recorded_at)


def github_event(
    identity: ItemIdentity,
    kind: EventKind,
    occurred_at: datetime,
    node_id: str,
    *,
    actor: str | None = None,
    by_me: bool = False,
    payload: Mapping[str, Any] | None = None,
) -> Event:
    """Build an observed-GitHub event with the standard natural key."""
    if not kind.is_github:
        raise ValueError(f"{kind} is not an observed-GitHub event kind")
    return Event(
        item_id=identity.item_id,
        kind=kind,
        occurred_at=occurred_at,
        natural_key=github_natural_key(kind, node_id),
        actor=actor,
        by_me=by_me,
        payload=dict(payload or {}),
    )


def tool_event(
    identity: ItemIdentity,
    kind: EventKind,
    occurred_at: datetime,
    *,
    payload: Mapping[str, Any] | None = None,
    natural_key: str | None = None,
) -> Event:
    """Build an in-tool action event, with a fresh uuid natural key by default.

    `natural_key` is for the actions that are not one-per-press: a repository
    kind change lands on every tracked item in the repo, and wants a key that
    replays to the same row rather than a new one.
    """
    if not kind.is_tool:
        raise ValueError(f"{kind} is not an in-tool event kind")
    return Event(
        item_id=identity.item_id,
        kind=kind,
        occurred_at=occurred_at,
        natural_key=natural_key or tool_natural_key(kind),
        by_me=True,
        payload=dict(payload or {}),
    )
