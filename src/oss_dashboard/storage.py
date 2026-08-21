"""What the SQLite file holds, for the settings screen.

Approximate on purpose. The total is the file's own page count, free pages and
index pages included. A share is what its rows hold: every column of every row,
summed as bytes. Those two are measured differently, so a share runs under the
total and the shares do not have to meet it.

The two shares are the two erasures' scopes, which is what the section below the
erase buttons is for: each says what its button holds.

Read-only, synchronous, over the main store's single connection, called from the
loop thread as the page loads. Nothing here contacts GitHub.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .erase import DASHBOARD_TABLES, INSIGHTS_TABLES
from .store import Store

__all__ = [
    "NO_REPOSITORY_LABEL",
    "RepoShare",
    "StorageReport",
    "format_size",
    "storage_report",
]

#: The row for everything that belongs to no repository: plain TODOs, the run
#: records, and the fetch cache's cursors and ETags.
NO_REPOSITORY_LABEL = "no repository"

_UNITS = ("KB", "MB", "GB", "TB", "PB")


@dataclass(frozen=True, slots=True)
class RepoShare:
    """What one repository's rows hold, on each side of the file."""

    repo: str
    dashboard: int
    insights: int

    @property
    def total(self) -> int:
        return self.dashboard + self.insights


@dataclass(frozen=True, slots=True)
class StorageReport:
    """The file's size, the two shares, and the breakdown of both.

    `repos` is ordered largest first, with `NO_REPOSITORY_LABEL` last where it
    holds anything: it is not a repository.
    """

    total: int
    dashboard: int
    insights: int
    repos: tuple[RepoShare, ...]


def format_size(size: int) -> str:
    """A byte count as GitHub writes one: 1024 to the step, one decimal."""
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in _UNITS:
        value /= 1024
        if value < 1024:
            return f"{value:.1f} {unit}"
    return f"{value:.1f} PB"


def storage_report(store: Store) -> StorageReport:
    """Measure the file and both shares from the rows, as they stand now."""
    conn = store.connection
    dashboard, dashboard_repos = _share(
        conn, DASHBOARD_TABLES, _dashboard_by_repo(conn)
    )
    insights, insights_repos = _share(conn, INSIGHTS_TABLES, _insights_by_repo(conn))
    return StorageReport(
        total=_file_bytes(conn),
        dashboard=dashboard,
        insights=insights,
        repos=_merge(dashboard_repos, insights_repos),
    )


def _file_bytes(conn: sqlite3.Connection) -> int:
    """The size of the database file, which is every page it has."""
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    return page_count * page_size


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [str(row["name"]) for row in rows]


def _row_bytes(conn: sqlite3.Connection, table: str, prefix: str = "") -> str:
    """A SQL expression for the bytes one row of `table` holds.

    `CAST(... AS BLOB)` because `LENGTH` over text counts characters, and a
    number's bytes are the digits it is stored as.
    """
    parts = [
        f'COALESCE(LENGTH(CAST({prefix}"{column}" AS BLOB)), 0)'
        for column in _columns(conn, table)
    ]
    return " + ".join(parts)


def _table_bytes(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(
        f"SELECT COALESCE(SUM({_row_bytes(conn, table)}), 0) AS n FROM {table}"
    ).fetchone()
    return int(row["n"])


def _grouped(
    conn: sqlite3.Connection,
    table: str,
    key: str,
    *,
    join: str = "",
    prefix: str = "",
) -> dict[str, int]:
    """Row bytes of `table` per repository. A row with no repository is left
    out; `_share` accounts for it."""
    rows = conn.execute(
        f"SELECT {key} AS repo,"
        f" COALESCE(SUM({_row_bytes(conn, table, prefix)}), 0) AS n"
        f" FROM {table} {join} WHERE {key} IS NOT NULL GROUP BY {key}"
    ).fetchall()
    return {str(row["repo"]): int(row["n"]) for row in rows}


def _dashboard_by_repo(conn: sqlite3.Connection) -> dict[str, int]:
    """Items by their own repository, events by the item's.

    The run records and the fetch cache name no repository at all, so nothing
    here reads them.
    """
    shares = _grouped(conn, "items", "owner || '/' || repo")
    events = _grouped(
        conn,
        "events",
        "items.owner || '/' || items.repo",
        join="JOIN items ON items.item_id = events.item_id",
        prefix="events.",
    )
    for repo, size in events.items():
        shares[repo] = shares.get(repo, 0) + size
    return shares


def _insights_by_repo(conn: sqlite3.Connection) -> dict[str, int]:
    """Every insights table carries its own `repo`, so all of it is placed."""
    shares: dict[str, int] = {}
    for table in INSIGHTS_TABLES:
        for repo, size in _grouped(conn, table, "repo").items():
            shares[repo] = shares.get(repo, 0) + size
    return shares


def _share(
    conn: sqlite3.Connection, tables: tuple[str, ...], by_repo: dict[str, int]
) -> tuple[int, dict[str, int]]:
    """This side's total, and its breakdown with the remainder placed.

    Whatever the breakdown did not reach belongs to no repository, so the
    breakdown always meets the total it came from.
    """
    total = sum(_table_bytes(conn, table) for table in tables)
    placed = sum(by_repo.values())
    if total > placed:
        by_repo[NO_REPOSITORY_LABEL] = total - placed
    return total, by_repo


def _merge(
    dashboard: dict[str, int], insights: dict[str, int]
) -> tuple[RepoShare, ...]:
    shares = [
        RepoShare(
            repo=repo,
            dashboard=dashboard.get(repo, 0),
            insights=insights.get(repo, 0),
        )
        for repo in dashboard.keys() | insights.keys()
    ]
    shares.sort(key=lambda share: (-share.total, share.repo))
    shares.sort(key=lambda share: share.repo == NO_REPOSITORY_LABEL)
    return tuple(share for share in shares if share.total)
