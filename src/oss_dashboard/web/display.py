"""Presentation helpers for the templates.

Formatting only. Nothing here decides what an item *is*; it decides how a
projection is spelled on screen. Every rule that changes behaviour lives in
`evaluate`, `service`, or `snooze`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..evaluate import Projection
from ..events import (
    PRIORITY_ORDER,
    AttentionReason,
    Event,
    EventKind,
    ItemState,
    ItemType,
    Priority,
    RepoKind,
)
from ..service import (
    TODO_REPOSITORY_BUCKET,
    TODO_REPOSITORY_LABEL,
    GroupKey,
    SortKey,
)
from ..snooze import local_timezone

__all__ = [
    "ICONS",
    "PRIORITY_CHOICES",
    "REASON_LABELS",
    "WAITING_BAD",
    "WAITING_WARN",
    "GroupInfo",
    "format_waiting",
    "format_when",
    "group_descriptor",
    "history_line",
    "icon_for",
    "item_href",
    "priority_class",
    "priority_label",
    "reason_class",
    "reason_label",
    "sort_descending",
    "sort_key_string",
    "waiting_tier",
]

#: Waiting-clock display tiers. The document does not fix these numbers; they
#: line up with the two longer "waiting longer than" filter thresholds so the
#: colour on a row and the filter that would select it agree.
WAITING_WARN = timedelta(days=3)
WAITING_BAD = timedelta(weeks=1)


# --- durations and timestamps -------------------------------------------------


def format_waiting(delta: timedelta | None) -> str:
    """A compact `6h` / `4d` / `3w` clock, as in the approved row layout."""
    if delta is None:
        return "—"
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "now"
    minutes = seconds // 60
    if minutes < 1:
        return "now"
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h"
    days = hours // 24
    if days < 7:
        return f"{days}d"
    weeks = days // 7
    if days < 365:
        return f"{weeks}w"
    return f"{days // 365}y"


def waiting_tier(delta: timedelta | None) -> str:
    """`""` / `warn` / `bad`, matching the row layout's three clock styles."""
    if delta is None:
        return ""
    if delta >= WAITING_BAD:
        return "bad"
    if delta >= WAITING_WARN:
        return "warn"
    return ""


def format_when(moment: datetime | None) -> str:
    """An absolute local timestamp, for history lines and wake times."""
    if moment is None:
        return "—"
    return moment.astimezone(local_timezone()).strftime("%Y-%m-%d %H:%M")


def local_form_value(moment: datetime | None) -> str:
    """A local `datetime-local` input value."""
    if moment is None:
        return ""
    return moment.astimezone(local_timezone()).strftime("%Y-%m-%dT%H:%M")


# --- reasons and priorities ---------------------------------------------------

REASON_LABELS: dict[AttentionReason, str] = {
    AttentionReason.REVIEW_REQUESTED: "review requested",
    AttentionReason.ASSIGNED: "assigned",
    AttentionReason.MENTIONED: "mentioned",
    AttentionReason.THREAD_REPLY: "thread reply",
    AttentionReason.MANUALLY_ADDED: "manually added",
    AttentionReason.REMINDER: "reminder",
    AttentionReason.EXCLUSIVE_SWEEP: "exclusive sweep",
}

_REASON_CLASSES: dict[AttentionReason, str] = {
    AttentionReason.REVIEW_REQUESTED: "review",
    AttentionReason.REMINDER: "reminder",
    AttentionReason.EXCLUSIVE_SWEEP: "sweep",
}

_PRIORITY_CLASSES: dict[Priority, str] = {
    Priority.TRIAGE: "triage",
    Priority.HIGH: "high",
    Priority.MEDIUM: "med",
    Priority.LOW: "low",
}

#: The order priorities are offered in, wherever one is picked.
PRIORITY_CHOICES: tuple[Priority, ...] = (
    Priority.TRIAGE,
    Priority.HIGH,
    Priority.MEDIUM,
    Priority.LOW,
)


def reason_label(reason: AttentionReason) -> str:
    return REASON_LABELS.get(reason, str(reason))


def reason_class(reason: AttentionReason) -> str:
    return _REASON_CLASSES.get(reason, "")


def priority_label(priority: Priority) -> str:
    return priority.value.capitalize()


def priority_class(priority: Priority) -> str:
    return _PRIORITY_CLASSES.get(priority, "")


# --- icons --------------------------------------------------------------------

#: Octicon paths, taken from the approved row layout. `unknown` is the outer
#: ring of `issue-opened` without its centre dot: a GitHub item whose type is
#: not fetched yet must not be drawn as an issue.
ICONS: dict[str, str] = {
    "pr": (
        '<path d="M1.5 3.25a2.25 2.25 0 1 1 3 2.122v5.256a2.251 2.251 0 1 1-1.5 0V5.372A2.25 '
        '2.25 0 0 1 1.5 3.25Zm5.677-.177L9.573.677A.25.25 0 0 1 10 .854V2.5h1A2.5 2.5 0 0 1 '
        '13.5 5v5.628a2.251 2.251 0 1 1-1.5 0V5a1 1 0 0 0-1-1h-1v1.646a.25.25 0 0 1-.427.177L7.177 '
        '3.427a.25.25 0 0 1 0-.354ZM3.75 2.5a.75.75 0 1 0 0 1.5.75.75 0 0 0 0-1.5Zm0 9.5a.75.75 0 '
        '1 0 0 1.5.75.75 0 0 0 0-1.5Zm8.25.75a.75.75 0 1 0 1.5 0 .75.75 0 0 0-1.5 0Z"/>'
    ),
    "merged": (
        '<path d="M5.45 5.154A4.25 4.25 0 0 0 9.25 7.5h1.378a2.251 2.251 0 1 1 0 1.5H9.25A5.734 '
        '5.734 0 0 1 5 7.123v3.505a2.25 2.25 0 1 1-1.5 0V5.372a2.25 2.25 0 1 1 1.95-.218ZM4.25 '
        '13.5a.75.75 0 1 0 0-1.5.75.75 0 0 0 0 1.5Zm8.5-4.5a.75.75 0 1 0 0-1.5.75.75 0 0 0 0 '
        '1.5ZM5 3.25a.75.75 0 1 0-1.5 0 .75.75 0 0 0 1.5 0Z"/>'
    ),
    "issue": (
        '<path d="M8 9.5a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3Z"/>'
        '<path d="M8 0a8 8 0 1 1 0 16A8 8 0 0 1 8 0ZM1.5 8a6.5 6.5 0 1 0 13 0 6.5 6.5 0 0 0-13 0Z"/>'
    ),
    "issue-closed": (
        '<path d="M11.28 6.78a.75.75 0 0 0-1.06-1.06L7.25 8.69 5.78 7.22a.75.75 0 0 '
        '0-1.06 1.06l2 2a.75.75 0 0 0 1.06 0l3.5-3.5Z"/>'
        '<path d="M16 8A8 8 0 1 1 0 8a8 8 0 0 1 16 0Zm-1.5 0a6.5 6.5 0 1 0-13 0 6.5 6.5 0 0 0 13 0Z"/>'
    ),
    "todo": (
        '<path d="M2 2.75C2 1.784 2.784 1 3.75 1h8.5c.966 0 1.75.784 1.75 1.75v10.5A1.75 1.75 0 0 '
        '1 12.25 15h-8.5A1.75 1.75 0 0 1 2 13.25Zm1.75-.25a.25.25 0 0 0-.25.25v10.5c0 .138.112.25.25.25h8.5a.25.25 '
        '0 0 0 .25-.25V2.75a.25.25 0 0 0-.25-.25Z"/>'
    ),
    "unknown": (
        '<path d="M8 0a8 8 0 1 1 0 16A8 8 0 0 1 8 0ZM1.5 8a6.5 6.5 0 1 0 13 0 6.5 6.5 0 0 0-13 0Z"/>'
    ),
    "history": (
        '<path d="m.427 1.927 1.215 1.215a8.002 8.002 0 1 1-1.6 5.702.75.75 0 1 1 1.493-.154 6.5 '
        '6.5 0 1 0 1.18-4.458l1.358 1.358A.25.25 0 0 1 3.896 6H.25A.25.25 0 0 1 0 5.75V2.104a.25.25 '
        '0 0 1 .427-.177ZM7.75 4a.75.75 0 0 1 .75.75v2.992l2.028.812a.75.75 0 0 1-.557 1.392l-2.5-1A.75.75 '
        '0 0 1 7 8.25v-3.5A.75.75 0 0 1 7.75 4Z"/>'
    ),
    "snooze": (
        '<path d="M8 1.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13ZM0 8a8 8 0 1 1 16 0A8 8 0 0 1 0 '
        '8Zm8.75-4.25v3.5l2.25 1.5-.75 1.25L7.25 8V3.75Z"/>'
    ),
    "bell": (
        '<path d="M8 16a2 2 0 0 0 1.985-1.75c.017-.137-.097-.25-.235-.25h-3.5c-.138 '
        '0-.252.113-.235.25A2 2 0 0 0 8 16ZM3 5a5 5 0 0 1 10 0v2.947c0 .05.015.098.042.139l1.703 '
        '2.555A1.519 1.519 0 0 1 13.482 13H2.518a1.516 1.516 0 0 1-1.263-2.36l1.703-2.554A.255.255 '
        '0 0 0 3 7.947Zm5-3.5A3.5 3.5 0 0 0 4.5 5v2.947c0 .346-.102.683-.294.97l-1.703 '
        '2.556a.017.017 0 0 0-.003.01l.001.006.004.006.006.004.007.001h10.964l.007-.001.006-.004.004-.006.001-.007-.003-.01-1.703-2.554a1.745 '
        '1.745 0 0 1-.294-.97V5A3.5 3.5 0 0 0 8 1.5Z"/>'
    ),
    "done": (
        '<path d="M13.78 4.22a.75.75 0 0 1 0 1.06l-7.25 7.25a.75.75 0 0 1-1.06 0L2.22 9.28a.75.75 '
        '0 0 1 1.06-1.06L6 10.94l6.72-6.72a.75.75 0 0 1 1.06 0Z"/>'
    ),
    "refresh": (
        '<path d="M8 2.5a5.5 5.5 0 1 0 5.5 5.5.75.75 0 0 1 1.5 0A7 7 0 1 1 8 1v1.5Z"/>'
        '<path d="M8 4.466V.534a.25.25 0 0 1 .41-.192l2.36 1.966c.12.1.12.284 0 .384L8.41 '
        '4.658A.25.25 0 0 1 8 4.466Z"/>'
    ),
    "check-circle": (
        '<path d="M8 0a8 8 0 1 0 0 16A8 8 0 0 0 8 0Zm0 1.5a6.5 6.5 0 1 1 0 13 6.5 6.5 0 0 1 '
        '0-13Zm2.28 4.22a.75.75 0 0 1 0 1.06l-3 3a.75.75 0 0 1-1.06 0l-1.5-1.5a.75.75 0 1 1 '
        '1.06-1.06l.97.97 2.47-2.47a.75.75 0 0 1 1.06 0Z"/>'
    ),
}


@dataclass(frozen=True, slots=True)
class Icon:
    name: str
    css: str


def icon_for(projection: Projection) -> Icon:
    """The type icon and its colour class.

    A GitHub item that no refresh has seen yet has no type: it gets the neutral
    ring, never the issue icon. A merged pull request is the merge glyph in
    purple; one closed without merging keeps the pull-request glyph, muted.
    """
    item_type = projection.item_type
    if item_type is None:
        return Icon("unknown", "unknown")
    if item_type is ItemType.TODO:
        return Icon("todo", "todo")
    if item_type is ItemType.PR:
        if projection.is_open:
            return Icon("pr", "open")
        if projection.is_merged:
            return Icon("merged", "merged")
        return Icon("pr", "closed")
    if projection.is_open:
        return Icon("issue", "open")
    return Icon("issue-closed", "closed")


# --- references and links -----------------------------------------------------


def item_reference(projection: Projection) -> str:
    """`owner/name#number` for a GitHub item, an em dash for a plain TODO."""
    identity = projection.identity
    if identity.full_name is None or identity.number is None:
        return "—"
    return f"{identity.full_name}#{identity.number}"


def item_title(projection: Projection) -> str:
    """What the row's link says.

    A GitHub item added by hand has no title until a refresh fetches one; it
    shows its reference rather than the internal item id.
    """
    return projection.title or projection.text or item_reference(projection)


def item_href(projection: Projection) -> str | None:
    """Where clicking the title goes on github.com, or None for a plain TODO.

    Falls back to the `/issues/N` form when no refresh has recorded the real
    URL yet; GitHub redirects that to the pull request when it is one.
    """
    if projection.item_type is ItemType.TODO:
        return None
    if projection.url:
        return projection.url
    identity = projection.identity
    if identity.full_name is None or identity.number is None:
        return None
    return f"https://github.com/{identity.full_name}/issues/{identity.number}"


# --- grouping and ordering ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class GroupInfo:
    key: str
    label: str
    sort: str


def group_descriptor(projection: Projection, key: GroupKey) -> GroupInfo:
    """Which group a projection belongs to, matching `Service.group_items`."""
    if key is GroupKey.PRIORITY:
        return GroupInfo(
            key=projection.priority.value,
            label=priority_label(projection.priority),
            sort=f"{PRIORITY_ORDER[projection.priority]:02d}",
        )
    name = projection.identity.full_name
    if name is None:
        return GroupInfo(
            key=TODO_REPOSITORY_BUCKET,
            label=TODO_REPOSITORY_LABEL,
            sort=TODO_REPOSITORY_BUCKET,
        )
    return GroupInfo(key=name, label=name, sort=name)


_FAR_PAST = datetime.min.replace(tzinfo=timezone.utc)
_FAR_FUTURE = datetime.max.replace(tzinfo=timezone.utc)


#: Separator between the segments of a sort key. Below every character legal in
#: an owner or repository name, so `gfx-rs/wgpu` sorts before `gfx-rs/wgpu-native`
#: in the browser exactly as it does in `Service.sort_items`.
_SORT_SEPARATOR = "!"


def sort_key_string(projection: Projection, key: SortKey) -> str:
    """An ascending, lexicographically comparable form of the server's sort key.

    The browser uses it to slot a live-updated row into the right place without
    re-fetching the list.
    """
    waiting = (projection.waiting_since or _FAR_FUTURE).isoformat()
    match key:
        case SortKey.PRIORITY:
            return f"{PRIORITY_ORDER[projection.priority]:02d}{_SORT_SEPARATOR}{waiting}"
        case SortKey.REPOSITORY:
            name = projection.identity.full_name or "￿"
            return f"{name}{_SORT_SEPARATOR}{waiting}"
        case SortKey.WAITING:
            return waiting
        case SortKey.ARCHIVED:
            return (projection.archive_sort_at or _FAR_PAST).isoformat()
    return waiting


def sort_descending(key: SortKey, descending: bool) -> bool:
    """Whether the rendered order runs backwards through `sort_key_string`."""
    return (key is SortKey.ARCHIVED) != descending


# --- history ------------------------------------------------------------------


def _actor(event: Event) -> str:
    if event.by_me:
        return "you"
    return event.actor or "someone"


def history_line(event: Event) -> str:
    """One human-readable sentence for an event in the history modal."""
    payload = event.payload
    who = _actor(event)
    match event.kind:
        case EventKind.ITEM_CREATED:
            return f"Opened by {who}"
        case EventKind.ITEM_METADATA:
            return "Details updated"
        case EventKind.COMMENT:
            return "You commented" if event.by_me else f"{who} commented"
        case EventKind.REVIEW:
            return "You reviewed" if event.by_me else f"{who} reviewed"
        case EventKind.REVIEW_REQUESTED:
            return f"Review requested by {who}"
        case EventKind.REVIEW_REQUEST_REMOVED:
            return "Review request withdrawn"
        case EventKind.ASSIGNED:
            return f"Assigned to you by {who}"
        case EventKind.UNASSIGNED:
            return "Unassigned"
        case EventKind.MENTIONED:
            return f"Mentioned by {who}"
        case EventKind.PUSHED:
            return "You pushed" if event.by_me else f"{who} pushed commits"
        case EventKind.CLOSED:
            return f"Closed by {who}"
        case EventKind.MERGED:
            return f"Merged by {who}"
        case EventKind.REOPENED:
            return f"Reopened by {who}"
        case EventKind.ITEM_ADDED:
            return "Added to the list by hand"
        case EventKind.MARKED_DONE:
            return "Marked done"
        case EventKind.SYNTHETIC_DONE:
            return "Nothing was waiting; filed as done"
        case EventKind.SNOOZED:
            raw = payload.get("wake_at")
            when = format_when(_as_datetime(raw))
            return f"Snoozed until {when}"
        case EventKind.SNOOZE_WOKE:
            return "Snooze expired; back on the list"
        case EventKind.REMINDER_SET:
            when = format_when(_as_datetime(payload.get("wake_at")))
            if payload.get("also_snooze"):
                return f"Reminder set for {when}, asleep until then"
            return f"Reminder set for {when}"
        case EventKind.REMINDER_FIRED:
            return "Reminder fired; back on the list"
        case EventKind.REMINDER_CANCELLED:
            return "Reminder cancelled"
        case EventKind.PRIORITY_CHANGED:
            raw = str(payload.get("priority", ""))
            return f"Priority set to {raw.capitalize() or 'unknown'}"
        case EventKind.MADE_ACTIVE:
            return "Made active again"
    return event.kind.value


def _as_datetime(raw: object) -> datetime | None:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            return None
    return None


def state_label(projection: Projection) -> str:
    if projection.state is ItemState.ACTIVE:
        return "active"
    return "asleep" if projection.snooze is not None else "done"


def repo_kind_label(kind: RepoKind) -> str:
    """`TODO` in capitals, as the document spells it; the rest as they read."""
    if kind is RepoKind.TODO:
        return TODO_REPOSITORY_LABEL
    return kind.value
