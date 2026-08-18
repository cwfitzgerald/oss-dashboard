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

from datetime import datetime, timezone

from ..events import utcnow
from ..store import Store

__all__ = [
    "FetchState",
    "item_node_id_key",
    "item_timeline_since_key",
    "item_type_key",
    "notifications_etag_key",
    "notifications_since_key",
    "repo_watermark_key",
]


def notifications_since_key() -> str:
    return "notifications:since"


def notifications_etag_key() -> str:
    return "notifications:etag"


def repo_watermark_key(owner: str, name: str, kind: str) -> str:
    """`kind` is `issues` or `pulls`; the two streams walk independently."""
    return f"repo:{owner.lower()}/{name.lower()}:{kind}:updated_at"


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

    def all(self) -> dict[str, str]:
        rows = self._store.connection.execute(
            "SELECT key, value FROM fetch_state ORDER BY key"
        ).fetchall()
        return {row["key"]: row["value"] for row in rows}
