"""The insights tables.

A rebuildable cache of GitHub, not a record. GitHub is the source of truth, so a
refetch may correct or replace what is here, and `DELETE` is legal — the event
log's ban on it does not reach these tables. Losing them costs one backfill.

Synchronous, over the main store's single connection, called from the loop
thread. Every write stays small.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from datetime import datetime, timezone
from typing import NamedTuple
from weakref import WeakKeyDictionary

from ..store import Store
from .models import (
    FORCE_PUSH_KEY_PREFIX,
    REPAIRED_STATE_KINDS,
    EventKind,
    FetchBound,
    PrSnapshot,
    PrState,
    RepoFetchState,
    TimelineEvent,
)

__all__ = ["InsightsStore", "StoredTotals"]

#: Per-repository write counters, held against the underlying store rather
#: than against one `InsightsStore`: separate wrapper instances over the same
#: connection must share invalidation, or a reader could hold a derivation the
#: writer already invalidated.
_VERSIONS: MutableMapping[Store, dict[str, int]] = WeakKeyDictionary()


#: What makes one `insights_prs` row fit to derive from: a whole timeline is
#: stored for it. An unreadable pull request is one GitHub would not answer for
#: whole; a timeline-pending one is one a press owes a read.
_DERIVABLE = "unreadable = 0 AND timeline_pending = 0"


def _not_authored_by(excluded: Iterable[str]) -> tuple[str, tuple[str, ...]]:
    """An SQL condition and its parameters: no author in `excluded`, ignoring case."""
    logins = tuple(sorted({login.lower() for login in excluded}))
    if not logins:
        return "", ()
    marks = ", ".join("?" for _ in logins)
    return f" AND lower(author) NOT IN ({marks})", logins


class StoredTotals(NamedTuple):
    """How much the insights store holds, over every repository."""

    repos: int
    prs: int


def _repo_key(repo: str) -> str:
    return repo.strip().lower()


def _format_ts(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("insights timestamps must be timezone-aware")
    return moment.astimezone(timezone.utc).isoformat()


def _format_opt(moment: datetime | None) -> str | None:
    return None if moment is None else _format_ts(moment)


def _parse_ts(raw: str) -> datetime:
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _parse_opt(raw: object) -> datetime | None:
    return None if raw is None else _parse_ts(str(raw))


def _assignees(raw: object) -> tuple[str, ...]:
    loaded = json.loads(str(raw))
    if not isinstance(loaded, list):
        raise ValueError("assignees must be a JSON array")
    return tuple(str(login) for login in loaded)


def _row_to_pr(row: sqlite3.Row) -> PrSnapshot | None:
    """One snapshot row, or None when this build cannot read it."""
    try:
        return PrSnapshot(
            number=int(row["number"]),
            node_id=row["node_id"],
            title=row["title"],
            author=row["author"],
            author_association=row["author_association"],
            state=PrState(row["state"]),
            is_draft=bool(row["is_draft"]),
            created_at=_parse_ts(row["created_at"]),
            updated_at=_parse_ts(row["updated_at"]),
            closed_at=_parse_opt(row["closed_at"]),
            merged_at=_parse_opt(row["merged_at"]),
            assignees=_assignees(row["assignees"]),
        )
    except (TypeError, ValueError):
        return None


def _row_to_event(row: sqlite3.Row) -> TimelineEvent | None:
    """One timeline row, or None when this build cannot read it."""
    try:
        return TimelineEvent(
            key=row["key"],
            number=int(row["number"]),
            kind=EventKind(row["kind"]),
            actor=row["actor"],
            actor_association=row["actor_association"],
            review_state=row["review_state"],
            subject=row["subject"],
            occurred_at=_parse_ts(row["occurred_at"]),
        )
    except (TypeError, ValueError):
        return None


def _parse_bound(raw: object) -> FetchBound | None:
    """A stored fetch bound. A value this build cannot read means all time."""
    try:
        return None if raw is None else FetchBound(str(raw))
    except ValueError:
        return None


def _row_to_repo_state(row: sqlite3.Row) -> RepoFetchState | None:
    """One repository's fetch bookkeeping, or None when it cannot be read."""
    try:
        push = row["has_push_access"]
        return RepoFetchState(
            last_refreshed_at=_parse_opt(row["last_refreshed_at"]),
            watermark=_parse_opt(row["watermark"]),
            resume_cursor=row["resume_cursor"],
            pending_watermark=_parse_opt(row["pending_watermark"]),
            backfill_done=bool(row["backfill_done"]),
            has_push_access=None if push is None else bool(push),
            bound=_parse_bound(row["bound"]),
            backfill_cutoff=_parse_opt(row["backfill_cutoff"]),
        )
    except (TypeError, ValueError):
        return None


class InsightsStore:
    """Snapshots, timelines, fetch state, and permissions, per repository."""

    def __init__(self, store: Store) -> None:
        self._store = store
        self._versions = _VERSIONS.setdefault(store, {})

    # -- data version ---------------------------------------------------------

    def data_version(self, repo: str) -> int:
        """How many writes this repository has taken in this process.

        Not persisted: a restart starts from zero, which retires nothing that
        outlived the process.
        """
        return self._versions.get(_repo_key(repo), 0)

    def _bump(self, repo: str) -> None:
        key = _repo_key(repo)
        self._versions[key] = self._versions.get(key, 0) + 1

    def invalidate(self, repos: Iterable[str] = ()) -> None:
        """Retire every derivation held over these repositories.

        A write bumps the repository it wrote, which is enough while rows only
        ever arrive. An erase takes rows away, so it also has to reach a
        repository this process has only ever read: that one still stands at the
        version it was read at, and a trace cached under it must not outlive the
        rows it came from.
        """
        for repo in {*self._versions, *(_repo_key(name) for name in repos)}:
            self._bump(repo)

    # -- pull requests --------------------------------------------------------

    def upsert_pr(
        self, repo: str, pr: PrSnapshot, *, timeline_pending: bool = False
    ) -> None:
        """Store one pull request's snapshot.

        `timeline_pending` is the caller saying it owes this pull request a
        timeline read: the store holds a snapshot and no timeline it can trust,
        so the page derives nothing from it until one lands. The default is the
        caller saying the timeline beside the snapshot is the whole one.
        """
        self._bump(repo)
        self._store.connection.execute(
            """
            INSERT INTO insights_prs
                (repo, number, node_id, title, author, author_association, state,
                 is_draft, created_at, updated_at, closed_at, merged_at, assignees,
                 timeline_pending)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (repo, number) DO UPDATE SET
                node_id            = excluded.node_id,
                title              = excluded.title,
                author             = excluded.author,
                author_association = excluded.author_association,
                state              = excluded.state,
                is_draft           = excluded.is_draft,
                created_at         = excluded.created_at,
                updated_at         = excluded.updated_at,
                closed_at          = excluded.closed_at,
                merged_at          = excluded.merged_at,
                assignees          = excluded.assignees,
                timeline_pending   = excluded.timeline_pending
            """,
            (
                _repo_key(repo),
                int(pr.number),
                pr.node_id,
                pr.title,
                pr.author,
                pr.author_association,
                PrState(pr.state).value,
                1 if pr.is_draft else 0,
                _format_ts(pr.created_at),
                _format_ts(pr.updated_at),
                _format_opt(pr.closed_at),
                _format_opt(pr.merged_at),
                json.dumps(list(pr.assignees), separators=(",", ":")),
                1 if timeline_pending else 0,
            ),
        )

    def prs(self, repo: str, excluded: Iterable[str] = ()) -> list[PrSnapshot]:
        """Every pull request a timeline can be derived from.

        An unreadable one is left out, and so is one whose timeline a press still
        owes: nothing on the page may rest on a timeline we do not hold whole. A
        snapshot on its own would derive a lifetime the events never showed. A
        pull request whose author is in `excluded` is left out too.
        """
        authored, logins = _not_authored_by(excluded)
        rows = self._store.connection.execute(
            f"SELECT * FROM insights_prs WHERE repo = ? AND {_DERIVABLE}{authored}"
            " ORDER BY number",
            (_repo_key(repo), *logins),
        ).fetchall()
        return [pr for row in rows if (pr := _row_to_pr(row)) is not None]

    def skipped_count(self, repo: str, excluded: Iterable[str] = ()) -> int:
        """Pull requests no derivation may read, so the page can say how many.

        Unreadable and timeline-pending both: either way the store holds no whole
        timeline, and either way a later press tries again. A pull request whose
        author is in `excluded` is not counted.
        """
        authored, logins = _not_authored_by(excluded)
        row = self._store.connection.execute(
            "SELECT COUNT(*) AS n FROM insights_prs WHERE repo = ?"
            f" AND NOT ({_DERIVABLE}){authored}",
            (_repo_key(repo), *logins),
        ).fetchone()
        return int(row["n"])

    def author_counts(self, logins: Iterable[str]) -> dict[str, int]:
        """How many stored pull requests each login authored, over every repository.

        Every stored row counts, unreadable ones included. Keys are the logins
        as given; the match ignores case.
        """
        given = tuple(logins)
        counts = {login.lower(): 0 for login in given}
        if counts:
            marks = ", ".join("?" for _ in counts)
            rows = self._store.connection.execute(
                "SELECT lower(author) AS login, COUNT(*) AS n FROM insights_prs"
                f" WHERE lower(author) IN ({marks}) GROUP BY lower(author)",
                tuple(counts),
            ).fetchall()
            for row in rows:
                counts[row["login"]] = int(row["n"])
        return {login: counts[login.lower()] for login in given}

    def has_current_timeline(
        self, repo: str, number: int, updated_at: datetime
    ) -> bool:
        """Whether the stored timeline is whole and as new as `updated_at`.

        What lets a press re-walking an unfinished page leave a timeline it
        already stored alone, so every press makes forward progress through the
        page instead of paying for its front again.
        """
        row = self._store.connection.execute(
            "SELECT 1 AS hit FROM insights_prs"
            f" WHERE repo = ? AND number = ? AND updated_at = ? AND {_DERIVABLE}",
            (_repo_key(repo), int(number), _format_ts(updated_at)),
        ).fetchone()
        return row is not None

    def pr_count(self, repo: str) -> int:
        row = self._store.connection.execute(
            "SELECT COUNT(*) AS n FROM insights_prs"
            " WHERE repo = ? AND unreadable = 0",
            (_repo_key(repo),),
        ).fetchone()
        return int(row["n"])

    def stored_totals(self) -> StoredTotals:
        """What the store holds over every repository, unreadable rows included.

        For the screen that offers to erase it: what an erase would take, and
        what reads back as zero once it has.
        """
        conn = self._store.connection
        prs = conn.execute("SELECT COUNT(*) AS n FROM insights_prs").fetchone()["n"]
        repos = conn.execute(
            "SELECT COUNT(*) AS n FROM insights_repo_state"
        ).fetchone()["n"]
        return StoredTotals(repos=int(repos), prs=int(prs))

    def unreadable_numbers(self, repo: str) -> tuple[int, ...]:
        """The pull requests GitHub would not answer whole for.

        The retry's list, so it holds only the marked ones: a timeline-pending
        pull request is the walk's to land, not the retry's.
        """
        rows = self._store.connection.execute(
            "SELECT number FROM insights_prs WHERE repo = ? AND unreadable = 1"
            " ORDER BY number",
            (_repo_key(repo),),
        ).fetchall()
        return tuple(int(row["number"]) for row in rows)

    def mark_unreadable(self, repo: str, number: int) -> None:
        """Take this pull request out of every derivation until it can be read."""
        self._bump(repo)
        self._store.connection.execute(
            "UPDATE insights_prs SET unreadable = 1 WHERE repo = ? AND number = ?",
            (_repo_key(repo), int(number)),
        )

    def suspect_prs(self, repo: str) -> tuple[tuple[int, str], ...]:
        """The pull requests a repair has yet to read the fragile events of.

        One nothing derives from is left out: repairing part of a timeline the
        retry or the walk is about to replace whole buys nothing.
        """
        rows = self._store.connection.execute(
            "SELECT number, node_id FROM insights_prs"
            f" WHERE repo = ? AND state_suspect = 1 AND {_DERIVABLE}"
            " ORDER BY number",
            (_repo_key(repo),),
        ).fetchall()
        return tuple((int(row["number"]), row["node_id"]) for row in rows)

    # -- timelines ------------------------------------------------------------

    def replace_events(
        self, repo: str, number: int, events: Sequence[TimelineEvent]
    ) -> None:
        """Store one PR's timeline as the whole truth about that PR.

        Old rows go and new ones take their place, together or not at all. Only
        a whole timeline reaches here, so this is also what clears an unreadable
        mark and the pending mark a bare snapshot left.
        """
        self._bump(repo)
        key = _repo_key(repo)
        with self._store.transaction() as conn:
            conn.execute(
                "DELETE FROM insights_timeline WHERE repo = ? AND number = ?",
                (key, int(number)),
            )
            conn.executemany(
                """
                INSERT INTO insights_timeline
                    (repo, key, number, kind, actor, actor_association,
                     review_state, subject, occurred_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (repo, key) DO UPDATE SET
                    number            = excluded.number,
                    kind              = excluded.kind,
                    actor             = excluded.actor,
                    actor_association = excluded.actor_association,
                    review_state      = excluded.review_state,
                    subject           = excluded.subject,
                    occurred_at       = excluded.occurred_at
                """,
                [
                    (
                        key,
                        event.key,
                        int(number),
                        EventKind(event.kind).value,
                        event.actor,
                        event.actor_association,
                        event.review_state,
                        event.subject,
                        _format_ts(event.occurred_at),
                    )
                    for event in events
                ],
            )
            conn.execute(
                "UPDATE insights_prs"
                " SET unreadable = 0, state_suspect = 0, timeline_pending = 0"
                " WHERE repo = ? AND number = ?",
                (key, int(number)),
            )

    def repair_events(
        self, repo: str, number: int, events: Sequence[TimelineEvent]
    ) -> None:
        """Replace one PR's fragile events and leave the rest of its timeline be.

        What a truncated answer could have dropped goes, `events` takes its
        place, and the suspect flag clears — together or not at all. Comments,
        reviews and commit pushes are not read by a repair and not written by it.

        Idempotent: repairing a pull request nothing was missing from writes the
        same rows back and clears the flag.
        """
        self._bump(repo)
        key = _repo_key(repo)
        kinds = [EventKind(kind).value for kind in REPAIRED_STATE_KINDS]
        # A force push stored before the split carries GitHub's bare node id, so
        # it is matched by id instead. That reaches every one of them, because
        # GitHub does not retract a timeline event a press once read.
        bare = [
            event.key.removeprefix(FORCE_PUSH_KEY_PREFIX)
            for event in events
            if event.kind is EventKind.PUSH
        ]
        with self._store.transaction() as conn:
            conn.execute(
                f"""
                DELETE FROM insights_timeline
                WHERE repo = ? AND number = ? AND (
                    kind IN ({",".join("?" * len(kinds))})
                    OR (
                        kind = ?
                        AND (
                            key LIKE ?
                            OR key IN ({",".join("?" * len(bare)) or "NULL"})
                        )
                    )
                )
                """,
                (
                    key,
                    int(number),
                    *kinds,
                    EventKind.PUSH.value,
                    f"{FORCE_PUSH_KEY_PREFIX}%",
                    *bare,
                ),
            )
            conn.executemany(
                """
                INSERT INTO insights_timeline
                    (repo, key, number, kind, actor, actor_association,
                     review_state, subject, occurred_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (repo, key) DO UPDATE SET
                    number            = excluded.number,
                    kind              = excluded.kind,
                    actor             = excluded.actor,
                    actor_association = excluded.actor_association,
                    review_state      = excluded.review_state,
                    subject           = excluded.subject,
                    occurred_at       = excluded.occurred_at
                """,
                [
                    (
                        key,
                        event.key,
                        int(number),
                        EventKind(event.kind).value,
                        event.actor,
                        event.actor_association,
                        event.review_state,
                        event.subject,
                        _format_ts(event.occurred_at),
                    )
                    for event in events
                ],
            )
            conn.execute(
                "UPDATE insights_prs SET state_suspect = 0"
                " WHERE repo = ? AND number = ?",
                (key, int(number)),
            )

    def events(self, repo: str) -> list[TimelineEvent]:
        """Every event a derivation may read, oldest first.

        What a pull request no derivation may read left behind stays stored and
        unread: it is half a story, and a later press may replace it with the
        whole one. The pull requests left out here are the ones `prs` leaves out.
        """
        key = _repo_key(repo)
        rows = self._store.connection.execute(
            f"""
            SELECT * FROM insights_timeline
            WHERE repo = ? AND number NOT IN (
                SELECT number FROM insights_prs
                WHERE repo = ? AND NOT ({_DERIVABLE})
            )
            ORDER BY occurred_at, key
            """,
            (key, key),
        ).fetchall()
        return [event for row in rows if (event := _row_to_event(row)) is not None]

    def known_repos(self) -> tuple[str, ...]:
        """Every repository the store holds anything for, for the suggestions.

        Fetch state or rows, either counts: an import lands both, a press lands
        state first.
        """
        rows = self._store.connection.execute(
            "SELECT repo FROM insights_repo_state"
            " UNION SELECT repo FROM insights_prs ORDER BY repo"
        ).fetchall()
        return tuple(row["repo"] for row in rows)

    # -- fetch state ----------------------------------------------------------

    def repo_state(self, repo: str) -> RepoFetchState | None:
        row = self._store.connection.execute(
            "SELECT * FROM insights_repo_state WHERE repo = ?", (_repo_key(repo),)
        ).fetchone()
        return _row_to_repo_state(row) if row is not None else None

    def set_repo_state(self, repo: str, state: RepoFetchState) -> None:
        self._bump(repo)
        self._store.connection.execute(
            """
            INSERT INTO insights_repo_state
                (repo, last_refreshed_at, watermark, resume_cursor,
                 pending_watermark, backfill_done, has_push_access, bound,
                 backfill_cutoff)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (repo) DO UPDATE SET
                last_refreshed_at = excluded.last_refreshed_at,
                watermark         = excluded.watermark,
                resume_cursor     = excluded.resume_cursor,
                pending_watermark = excluded.pending_watermark,
                backfill_done     = excluded.backfill_done,
                has_push_access   = excluded.has_push_access,
                bound             = excluded.bound,
                backfill_cutoff   = excluded.backfill_cutoff
            """,
            (
                _repo_key(repo),
                _format_opt(state.last_refreshed_at),
                _format_opt(state.watermark),
                state.resume_cursor,
                _format_opt(state.pending_watermark),
                1 if state.backfill_done else 0,
                None if state.has_push_access is None else int(state.has_push_access),
                None if state.bound is None else FetchBound(state.bound).value,
                _format_opt(state.backfill_cutoff),
            ),
        )

    # -- permissions ----------------------------------------------------------

    def permissions(self, repo: str) -> dict[str, str]:
        rows = self._store.connection.execute(
            """
            SELECT login, permission FROM insights_permissions
            WHERE repo = ? ORDER BY login
            """,
            (_repo_key(repo),),
        ).fetchall()
        return {row["login"]: row["permission"] for row in rows}

    def set_permissions(
        self, repo: str, permissions: Mapping[str, str], fetched_at: datetime
    ) -> None:
        """Replace the repository's permission cache. It is cached per refresh,
        so a login absent from `permissions` is no longer known."""
        self._bump(repo)
        key = _repo_key(repo)
        stamp = _format_ts(fetched_at)
        with self._store.transaction() as conn:
            conn.execute("DELETE FROM insights_permissions WHERE repo = ?", (key,))
            conn.executemany(
                """
                INSERT INTO insights_permissions (repo, login, permission, fetched_at)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (key, login, permission, stamp)
                    for login, permission in permissions.items()
                ],
            )

    # -- rate limit -----------------------------------------------------------

    def record_rate_limit(
        self, remaining: int, limit: int, reset_at: datetime | None = None
    ) -> None:
        """A press's last reading. It belongs to the token, so it goes to the
        main store's one row rather than to any insights table."""
        self._store.record_rate_limit(remaining, limit, reset_at)
