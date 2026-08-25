"""Where the last fetch got to.

Notification `since` watermarks and ETags, per-repo `updated_at` watermarks,
per-item node ids and per-item timeline watermarks. None of this is item
history: it is a cache of how far a source has read, so overwriting a key is
fine and nothing here is ever deleted.

Deliberately outside the event log. The log holds what happened on GitHub; this
holds what this process has already looked at. Losing the whole table costs one
expensive refresh and nothing else.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from ..events import ItemType, utcnow
from ..store import Store

__all__ = [
    "WATERMARK_MARGIN",
    "FetchState",
    "confirmed_item_type",
    "item_node_id_key",
    "item_timeline_since_key",
    "item_type_key",
    "notifications_etag_key",
    "notifications_since_key",
    "repo_backfill_cursor_key",
    "repo_backfill_started_key",
    "repo_watermark_key",
    "held_search_backfills",
    "search_backfill_before_key",
]

#: How far short of what it read a watermark is stored. GitHub timestamps are
#: whole seconds, so two things can share the instant a watermark names and a
#: `since` filter that excludes the boundary would drop the second of them.
#: Re-reading the boundary costs nothing — natural keys dedupe it — while
#: skipping it loses it for good.
WATERMARK_MARGIN = timedelta(seconds=1)


def notifications_since_key() -> str:
    return "notifications:since"


def notifications_etag_key() -> str:
    return "notifications:etag"


def repo_watermark_key(owner: str, name: str, kind: str) -> str:
    """`kind` is `issues` or `pulls`; the two streams walk independently."""
    return f"repo:{owner.lower()}/{name.lower()}:{kind}:updated_at"


def repo_backfill_cursor_key(owner: str, name: str, kind: str) -> str:
    """Where a backfill that ran out of pages should carry on from.

    Empty when there is nothing to resume, which is every repository whose first
    walk finished inside the page budget.
    """
    return f"repo:{owner.lower()}/{name.lower()}:{kind}:backfill_cursor"


def repo_backfill_started_key(owner: str, name: str, kind: str) -> str:
    """When a backfill spanning several refreshes first began.

    The watermark written when it finally finishes, so that everything updated
    while it was running is newer than the watermark and the first incremental
    walk picks it up.
    """
    return f"repo:{owner.lower()}/{name.lower()}:{kind}:backfill_started"


def search_backfill_before_key(source: str) -> str:
    """The updated-time boundary for a search capped at 1,000 results."""
    return f"search:{source}:before"


def held_search_backfills(
    state: FetchState, sources: Iterable[str]
) -> dict[str, datetime]:
    """Which searches are reading older matches, and how far back they have read.

    A source in here cannot see a new item, so the top bar names it for as long
    as it is behind. Local reads only.
    """
    held = {}
    for source in sources:
        boundary = state.get_time(search_backfill_before_key(source))
        if boundary is not None:
            held[source] = boundary
    return held


def item_node_id_key(item_id: str) -> str:
    return f"item:{item_id}:node_id"


def item_timeline_since_key(item_id: str) -> str:
    return f"item:{item_id}:timeline_since"


def item_type_key(item_id: str) -> str:
    """The type GitHub itself gave the item, written after it answered.

    A reference typed into the add field only claims a type: `/issues/12` is the
    URL GitHub redirects a pull request from, so the URL is not evidence. This
    key is, which is what lets a repeat fetch skip the resolve.
    """
    return f"item:{item_id}:item_type"


class FetchState:
    """A string-keyed cache over the `fetch_state` table."""

    def __init__(self, store: Store) -> None:
        self._store = store

    def get(self, key: str) -> str | None:
        row = self._store.connection.execute(
            "SELECT value FROM fetch_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row is not None else None

    def set(self, key: str, value: str) -> None:
        self._store.connection.execute(
            """
            INSERT INTO fetch_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT (key) DO UPDATE
                SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, utcnow().astimezone(timezone.utc).isoformat()),
        )

    def get_time(self, key: str) -> datetime | None:
        raw = self.get(key)
        if raw is None:
            return None
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)

    def set_time(self, key: str, moment: datetime) -> None:
        if moment.tzinfo is None:
            raise ValueError("fetch-state timestamps must be timezone-aware")
        self.set(key, moment.astimezone(timezone.utc).isoformat())


def confirmed_item_type(fetch_state: FetchState, item_id: str) -> ItemType | None:
    """The type GitHub itself gave this item, or None if it never has.

    A reference typed into the add field only claims a type, so this is the one
    thing that lets a repeat fetch skip the resolve. Both the refresh and the
    single-item fetch gate on it, so neither can act on a claim the other would
    have checked.
    """
    raw = fetch_state.get(item_type_key(item_id))
    if raw is None:
        return None
    try:
        item_type = ItemType(raw)
    except ValueError:
        return None
    return item_type if item_type in (ItemType.PR, ItemType.ISSUE) else None
