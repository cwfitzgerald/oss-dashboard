"""The two Data management erasures.

Nothing else in this tool ever deletes. Both erasures are whole and deliberate:
one press each, behind a phrase I typed, from the settings screen and from
nowhere else. Neither contacts GitHub. Neither runs on a timer, on startup, or
beside anything else, and no code path but the two settings routes may call
them.

Rows go; the schema stays. An erase is not a migration undone, so what comes
back is the same store with nothing in it.
"""

from __future__ import annotations

from collections.abc import Iterable

from .insights.store import InsightsStore
from .store import Store

__all__ = [
    "DASHBOARD_TABLES",
    "INSIGHTS_TABLES",
    "KEPT_TABLES",
    "erase_dashboard_data",
    "erase_insights_data",
]

#: Every table the insights store owns: the snapshots, their timelines, the
#: per-repository fetch record, and the permission cache. The unreadable,
#: suspect and pending marks are columns of a snapshot and go with the row.
#: The store is a rebuildable cache of GitHub, so this costs one backfill.
INSIGHTS_TABLES: tuple[str, ...] = (
    "insights_timeline",
    "insights_prs",
    "insights_repo_state",
    "insights_permissions",
)

#: Every table the dashboard owns: the event log, the item registry it points
#: at, the run records, and the fetch cache that holds the watermarks, cursors
#: and ETags. Emptying the last of those is what makes the next refresh a first
#: refresh. `events` goes before `items`, which it references.
DASHBOARD_TABLES: tuple[str, ...] = (
    "events",
    "items",
    "refresh_runs",
    "fetch_state",
)

#: Tables neither erasure touches, and why. `migrations` is the schema's own
#: record: an erase empties tables and applies nothing. The rate-limit reading
#: is a fact about the token that either subsystem may record, so it belongs to
#: neither store; it is not derived from the event log, and it returns to the
#: full limit on its own once its reset time passes.
KEPT_TABLES: tuple[str, ...] = ("migrations", "rate_limit_observation")


def erase_insights_data(store: Store) -> None:
    """Empty the insights store. Nothing the dashboard owns is touched.

    Every derivation held over the rows is retired with them, a repository this
    process has only ever read included: a trace cached under the version it
    was read at would otherwise outlive the rows it came from.
    """
    with store.transaction() as conn:
        repos = _insights_repos(conn)
        for table in INSIGHTS_TABLES:
            conn.execute(f"DELETE FROM {table}")
    InsightsStore(store).invalidate(repos)


def erase_dashboard_data(store: Store) -> None:
    """Empty the event log, the item registry, the run records and the fetch cache.

    The insights tables are not touched, and neither is the settings file. What
    is left derives an empty list — no items, no states, no clocks, no
    watermarks — so the next refresh is a first refresh.
    """
    with store.transaction() as conn:
        for table in DASHBOARD_TABLES:
            conn.execute(f"DELETE FROM {table}")


def _insights_repos(conn) -> Iterable[str]:
    """Every repository the insights tables name, read before they are emptied."""
    rows = conn.execute(
        "SELECT repo FROM insights_prs UNION SELECT repo FROM insights_repo_state"
    ).fetchall()
    return [str(row[0]) for row in rows]
