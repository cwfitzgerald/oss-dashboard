"""The whole filter and view state, encoded in the URL query string.

A bare URL means defaults. Nothing here is persisted anywhere else, so a
bookmark is how a filter is kept.

Parsing is total: an unrecognised value on any axis is dropped rather than
raising, because a hand-edited or stale URL must still render a page.

Matching lives in `service.filter_items`; this module only turns a query string
into a `Filters` and back.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlencode

from ..events import (
    AttentionReason,
    ItemState,
    ItemType,
    RepoKind,
)
from ..evaluate import reason_order
from ..lengths import length_text, parse_length
from ..service import (
    Filters,
    GroupKey,
    ReminderFilter,
    SnoozeFilter,
    SortKey,
)
from ..snooze import resolve_explicit

__all__ = [
    "DEFAULT_GROUP",
    "PARAM_NAMES",
    "View",
    "clear_query",
    "default_sort",
    "parse_view",
    "set_query",
    "toggle_query",
    "view_query",
    "view_to_params",
]

DEFAULT_GROUP = GroupKey.PRIORITY
_DEFAULT_STATES = frozenset({ItemState.ACTIVE})
_ALL_STATES = frozenset({ItemState.ACTIVE, ItemState.DONE})

#: Query parameter names, one per filter axis plus the three view controls.
PARAM_NAMES: tuple[str, ...] = (
    "unread",
    "state",
    "snooze",
    "waking_before",
    "reminder",
    "priority",
    "repo",
    "kind",
    "type",
    "reason",
    "waiting",
    "q",
    "group",
    "sort",
    "desc",
)

#: Axes that hold several values at once; everything else is single-valued.
MULTI_AXES: frozenset[str] = frozenset(
    {"snooze", "reminder", "priority", "repo", "kind", "type", "reason"}
)


@dataclass(frozen=True, slots=True)
class View:
    """One rendering of the list: what to show, how to group it, how to order it."""

    filters: Filters = Filters()
    group: GroupKey = DEFAULT_GROUP
    sort: SortKey = SortKey.PRIORITY
    descending: bool = False

    @property
    def shows_done_only(self) -> bool:
        f = self.filters
        return f.snooze_axis_active or f.states == frozenset({ItemState.DONE})


def default_sort(filters: Filters) -> SortKey:
    """Priority for the todo list; archive order once only done items can show.

    "Done items sort by their most recent in-tool action" is the archive
    default, so a view that cannot contain an active item gets it.
    """
    if filters.snooze_axis_active or filters.states == frozenset({ItemState.DONE}):
        return SortKey.ARCHIVED
    return SortKey.PRIORITY


# --- parsing ------------------------------------------------------------------


def _enum_set(values: list[str], ctor: type) -> frozenset:
    out = set()
    for raw in values:
        try:
            out.add(ctor(raw))
        except ValueError:
            continue
    return frozenset(out)


def _parse_moment(raw: str) -> datetime | None:
    # A hand-typed URL often loses the `+` of a UTC offset to `+`-as-space
    # decoding; recover it rather than dropping the whole filter.
    for candidate in (raw, raw.replace(" ", "+", 1) if " " in raw else raw):
        try:
            return resolve_explicit(datetime.fromisoformat(candidate))
        except ValueError:
            continue
    return None


def parse_view(params) -> View:
    """Build a `View` from query parameters. Unknown values are ignored.

    `params` is anything with `getlist(name)` — a Starlette `QueryParams` or a
    plain mapping of name to list.
    """
    get = params.getlist

    raw_states = [s for s in get("state") if s]
    if not raw_states:
        states = _DEFAULT_STATES
    elif "all" in raw_states:
        states = _ALL_STATES
    else:
        states = _enum_set(raw_states, ItemState) or _DEFAULT_STATES

    waking_before = None
    for raw in get("waking_before"):
        if raw:
            waking_before = _parse_moment(raw)

    # A length, not one of a fixed set of labels: the menu offers the configured
    # tiers, and anything else here is a length I typed.
    waiting_longer_than: timedelta | None = None
    for raw in get("waiting"):
        try:
            waiting_longer_than = parse_length(raw)
        except ValueError:
            continue

    title = next((t for t in get("q") if t.strip()), None)

    filters = Filters(
        states=states,
        snooze=_enum_set(get("snooze"), SnoozeFilter),
        waking_before=waking_before,
        # Both values together constrain nothing, which is what an absent axis
        # already means, so they are kept as picked rather than collapsed: the
        # menu has to show what I ticked, and untick one of the two.
        reminders=_enum_set(get("reminder"), ReminderFilter),
        # Level identifiers, kept as written. This module has no configuration to
        # check them against, and it must not need one: a token naming a level I
        # have since removed simply selects nothing, and starts selecting again
        # if I add that level back.
        priorities=frozenset(p.strip() for p in get("priority") if p.strip()),
        repositories=frozenset(r.lower() for r in get("repo") if r),
        repo_kinds=_enum_set(get("kind"), RepoKind),
        item_types=_enum_set(get("type"), ItemType),
        reasons=_enum_set(get("reason"), AttentionReason),
        waiting_longer_than=waiting_longer_than,
        title_contains=title.strip() if title else None,
        unread=any(raw in ("1", "true", "yes") for raw in get("unread")),
    )

    group = DEFAULT_GROUP
    for raw in get("group"):
        try:
            group = GroupKey(raw)
        except ValueError:
            continue

    sort = default_sort(filters)
    for raw in get("sort"):
        try:
            sort = SortKey(raw)
        except ValueError:
            continue

    descending = any(raw in ("1", "true", "yes") for raw in get("desc"))
    return View(filters=filters, group=group, sort=sort, descending=descending)


# --- encoding -----------------------------------------------------------------


def view_to_params(view: View) -> list[tuple[str, str]]:
    """The canonical parameter list for `view`, with every default omitted."""
    f = view.filters
    out: list[tuple[str, str]] = []

    if f.unread:
        out.append(("unread", "1"))
    if f.states != _DEFAULT_STATES:
        if not f.states or f.states >= _ALL_STATES:
            out.append(("state", "all"))
        else:
            out.extend(("state", s.value) for s in sorted(f.states))

    out.extend(("snooze", s.value) for s in sorted(f.snooze))
    if f.waking_before is not None:
        out.append(("waking_before", f.waking_before.isoformat()))
    out.extend(("reminder", r.value) for r in sorted(f.reminders))
    out.extend(("priority", p) for p in sorted(f.priorities))
    out.extend(("repo", r) for r in sorted(f.repositories))
    out.extend(("kind", k.value) for k in sorted(f.repo_kinds))
    out.extend(("type", t.value) for t in sorted(f.item_types))
    out.extend(("reason", r.value) for r in sorted(f.reasons, key=reason_order))
    if f.waiting_longer_than is not None:
        out.append(("waiting", length_text(f.waiting_longer_than)))
    if f.title_contains:
        out.append(("q", f.title_contains))

    if view.group is not DEFAULT_GROUP:
        out.append(("group", view.group.value))
    if view.sort is not default_sort(f):
        out.append(("sort", view.sort.value))
    if view.descending:
        out.append(("desc", "1"))
    return out


def view_query(view: View) -> str:
    """The canonical query string for `view`; empty for the default view."""
    return urlencode(view_to_params(view))


def _encode(pairs: list[tuple[str, str]]) -> str:
    return urlencode(pairs)


def toggle_query(view: View, name: str, value: str) -> str:
    """Query string with one value on a multi-value axis flipped on or off."""
    pairs = view_to_params(view)
    key = (name, value)
    if key in pairs:
        pairs = [pair for pair in pairs if pair != key]
    else:
        pairs = [*pairs, key]
    return _encode(pairs)


def clear_query(view: View, *names: str) -> str:
    """Query string with every named axis dropped.

    One axis can span more than one parameter — the Snooze axis holds its ticks
    and its waking bound — so clearing it is not `set_query` with a None.
    """
    return _encode([pair for pair in view_to_params(view) if pair[0] not in names])


def set_query(view: View, name: str, value: str | None) -> str:
    """Query string with a single-valued axis replaced, or cleared when None."""
    pairs = [pair for pair in view_to_params(view) if pair[0] != name]
    if name == "state":
        # State is exclusive with the snooze axis in the UI: choosing a state
        # clears a snooze selection rather than being silently overridden.
        pairs = [pair for pair in pairs if pair[0] not in ("snooze", "waking_before")]
    if value is not None:
        pairs.append((name, value))
    return _encode(pairs)
