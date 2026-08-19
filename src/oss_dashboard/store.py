"""SQLite event log.

Append-only. There is no `DELETE` statement anywhere in this module and there
must never be one: items move between states, nothing is removed.

The API is synchronous and backed by a single connection. It is called from the
async server on the loop thread, so every write must stay small — append a row,
return. Anything that would take real time belongs outside this module.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, NamedTuple, Self

from .config import database_path
from .events import Event, EventKind, ItemIdentity, ItemType, utcnow
from .runs import RunKind, RunOutcome, RunRecord

__all__ = ["MIGRATIONS", "SCHEMA", "Migration", "Store", "StoreError"]


class StoreError(Exception):
    """The database cannot be used as it stands."""


class Migration(NamedTuple):
    """A named, ordered batch of DDL statements."""

    name: str
    statements: tuple[str, ...]


_MIGRATIONS_TABLE = """
CREATE TABLE IF NOT EXISTS migrations (
    name        TEXT PRIMARY KEY,
    applied_at  TEXT NOT NULL
)
"""

_0001 = (
    """
    CREATE TABLE items (
        item_id    TEXT PRIMARY KEY,
        item_type  TEXT,
        owner      TEXT,
        repo       TEXT,
        number     INTEGER,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX items_github_key
        ON items (owner, repo, number)
        WHERE owner IS NOT NULL
    """,
    """
    CREATE TABLE events (
        seq         INTEGER PRIMARY KEY AUTOINCREMENT,
        natural_key TEXT NOT NULL UNIQUE,
        item_id     TEXT NOT NULL REFERENCES items (item_id),
        kind        TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        actor       TEXT,
        by_me       INTEGER NOT NULL DEFAULT 0,
        payload     TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX events_by_item ON events (item_id, occurred_at, seq)",
    "CREATE INDEX events_by_kind ON events (kind, occurred_at)",
)

# Operational fetch state: notification watermarks and ETags, per-repo
# `updated_at` watermarks, per-item node ids and timeline watermarks. This is a
# cache of where the last fetch got to, not item history, so overwriting a key
# is fine. Rows are never deleted; the event log above is still the only source
# of truth for anything the UI shows.
_0002 = (
    """
    CREATE TABLE fetch_state (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)

# Fetch runs: one row per refresh and per single-item fetch, written when the
# fetch ends. Append-only like the log beside it — this module holds no `UPDATE`
# and no `DELETE` against this table, and must never grow one. The row records
# what the run did and which events of the log it wrote; what those events did
# to any item is derived from the log, never stored here.
_0003 = (
    """
    CREATE TABLE refresh_runs (
        run_id      TEXT PRIMARY KEY,
        kind        TEXT NOT NULL,
        started_at  TEXT NOT NULL,
        finished_at TEXT NOT NULL,
        viewer      TEXT,
        seq_from    INTEGER NOT NULL,
        seq_to      INTEGER NOT NULL,
        outcome     TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX refresh_runs_by_time ON refresh_runs (started_at, run_id)",
)

# The exact events a run wrote, as a JSON list of `seq`. A column rather than a
# key in `outcome`, because `outcome` is the run's own report on itself — what
# the fetch said it did — and this is the log's account of what was written,
# which is what `seq_from` and `seq_to` beside it already are.
#
# NULL is not an empty list. A row written before this column existed cannot say
# which events were its own, and the span is all it has; a run recorded since
# always writes a list, empty when it wrote nothing.
_0004 = ("ALTER TABLE refresh_runs ADD COLUMN event_seqs TEXT",)

MIGRATIONS: tuple[Migration, ...] = (
    Migration("0001_initial", _0001),
    Migration("0002_fetch_state", _0002),
    Migration("0003_refresh_runs", _0003),
    Migration("0004_run_event_seqs", _0004),
)

#: Every DDL statement the current schema is made of, in order.
SCHEMA: tuple[str, ...] = (
    _MIGRATIONS_TABLE,
    *(statement for migration in MIGRATIONS for statement in migration.statements),
)


#: How many `seq` values one `IN (...)` may carry. SQLite's own limit is far
#: higher; this stays well under it.
_SEQ_CHUNK = 500


def _dumps(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, default=str)


def _parse_ts(raw: str) -> datetime:
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _format_ts(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return moment.astimezone(timezone.utc).isoformat()


class Store:
    """The event log and the item identity registry."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._path = Path(db_path) if db_path is not None else database_path()
        self._depth = 0
        if str(self._path) != ":memory:":
            self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._conn = sqlite3.connect(self._path, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._apply_migrations()
        except sqlite3.Error as exc:
            raise StoreError(f"{self._path}: {exc}") from exc

    # -- lifecycle ------------------------------------------------------------

    @property
    def path(self) -> Path:
        return self._path

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Group writes so they land together or not at all.

        Re-entrant: an inner block joins the transaction already open rather
        than starting a second one, so a caller can wrap several appends that
        each know how to write on their own. Reads inside see the writes.
        """
        if self._depth:
            self._depth += 1
            try:
                yield self._conn
            finally:
                self._depth -= 1
            return
        self._conn.execute("BEGIN IMMEDIATE")
        self._depth = 1
        try:
            yield self._conn
        except BaseException:
            self._depth = 0
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._depth = 0
            self._conn.execute("COMMIT")

    # -- migrations -----------------------------------------------------------

    def _apply_migrations(self) -> None:
        self._conn.execute(_MIGRATIONS_TABLE)
        applied = set(self.applied_migrations())
        for migration in MIGRATIONS:
            if migration.name in applied:
                continue
            with self.transaction() as conn:
                for statement in migration.statements:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO migrations (name, applied_at) VALUES (?, ?)",
                    (migration.name, _format_ts(utcnow())),
                )

    def applied_migrations(self) -> list[str]:
        rows = self._conn.execute("SELECT name FROM migrations ORDER BY name").fetchall()
        return [row["name"] for row in rows]

    def pending_migrations(self) -> list[str]:
        applied = set(self.applied_migrations())
        return [m.name for m in MIGRATIONS if m.name not in applied]

    @property
    def schema_version(self) -> int:
        """Number of migrations this build defines."""
        return len(MIGRATIONS)

    # -- items ----------------------------------------------------------------

    def ensure_item(self, identity: ItemIdentity) -> ItemIdentity:
        """Register an item identity if absent, and fill in a still-unknown
        `item_type`. Idempotent; never overwrites a known type.

        Returns the identity as now stored, which may carry an `item_type` that
        an earlier call supplied.
        """
        self._conn.execute(
            """
            INSERT INTO items (item_id, item_type, owner, repo, number, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (item_id) DO UPDATE
                SET item_type = COALESCE(items.item_type, excluded.item_type)
            """,
            (
                identity.item_id,
                identity.item_type.value if identity.item_type else None,
                identity.owner,
                identity.repo,
                identity.number,
                _format_ts(utcnow()),
            ),
        )
        stored = self.get_item(identity.item_id)
        return stored if stored is not None else identity

    def update_item_type(self, item_id: str, item_type: ItemType) -> ItemIdentity | None:
        """Set an item's type from what GitHub said it is.

        `ensure_item` only ever fills a blank, because the type it is handed may
        be a guess: `/issues/5` is the URL GitHub redirects a pull request to, so
        an add through that URL claims `issue` for something that is not one.
        Only the path recording an observation calls this — a routing guess must
        never reach it. Nothing is removed; the identity row is a cache of what
        the log already says, and this is it catching up.
        """
        self._conn.execute(
            "UPDATE items SET item_type = ? WHERE item_id = ?",
            (ItemType(item_type).value, item_id),
        )
        return self.get_item(item_id)

    def get_item(self, item_id: str) -> ItemIdentity | None:
        row = self._conn.execute(
            "SELECT * FROM items WHERE item_id = ?", (item_id,)
        ).fetchone()
        return _row_to_identity(row) if row is not None else None

    def list_items(self) -> list[ItemIdentity]:
        rows = self._conn.execute("SELECT * FROM items ORDER BY item_id").fetchall()
        return [_row_to_identity(row) for row in rows]

    def items_in_repo(self, owner: str, repo: str) -> list[ItemIdentity]:
        rows = self._conn.execute(
            "SELECT * FROM items WHERE owner = ? AND repo = ? ORDER BY number",
            (owner.lower(), repo.lower()),
        ).fetchall()
        return [_row_to_identity(row) for row in rows]

    def item_count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"])

    # -- events ---------------------------------------------------------------

    def append(self, event: Event) -> Event | None:
        """Append one event.

        Returns the stored event (with `seq` and `recorded_at` filled in), or
        None when an event with the same natural key is already present. A
        duplicate is a silent no-op: refresh is repeatable, and overlapping
        sources see the same activity twice.
        """
        recorded_at = utcnow()
        cursor = self._conn.execute(
            """
            INSERT INTO events
                (natural_key, item_id, kind, occurred_at, recorded_at, actor, by_me, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (natural_key) DO NOTHING
            """,
            (
                event.natural_key,
                event.item_id,
                event.kind.value,
                _format_ts(event.occurred_at),
                _format_ts(recorded_at),
                event.actor,
                1 if event.by_me else 0,
                _dumps(dict(event.payload)),
            ),
        )
        if cursor.rowcount == 0:
            return None
        return event.with_seq(int(cursor.lastrowid or 0), recorded_at)

    def append_many(self, events: Iterable[Event]) -> list[Event]:
        """Append a batch. Duplicates are skipped; the returned list holds only
        the events that were new."""
        stored: list[Event] = []
        with self.transaction():
            for event in events:
                result = self.append(event)
                if result is not None:
                    stored.append(result)
        return stored

    def events_for(self, item_id: str) -> list[Event]:
        rows = self._conn.execute(
            "SELECT * FROM events WHERE item_id = ? ORDER BY occurred_at, seq",
            (item_id,),
        ).fetchall()
        return [_row_to_event(row) for row in rows]

    def all_events(self) -> list[Event]:
        rows = self._conn.execute(
            "SELECT * FROM events ORDER BY occurred_at, seq"
        ).fetchall()
        return [_row_to_event(row) for row in rows]

    def events_by_item(self) -> dict[str, list[Event]]:
        """Every event, grouped by item and ordered within each item.

        An item with no events is absent; every caller supplies its own empty.
        """
        grouped: dict[str, list[Event]] = {}
        for event in self.all_events():
            grouped.setdefault(event.item_id, []).append(event)
        return grouped

    def event_count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"])

    def max_event_seq(self) -> int:
        """The highest `seq` in the log, or 0 when it is empty.

        What a run's span is measured with. A count would do the same job only
        while `seq` has no gaps; this asks the column the span is expressed in.
        """
        row = self._conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS seq FROM events"
        ).fetchone()
        return int(row["seq"])

    def events_in_span(self, seq_from: int, seq_to: int) -> list[Event]:
        """Every event in a range: `seq_from` exclusive, `seq_to` inclusive.

        What a run wrote is named event by event; this is only for a run row
        recorded before that was so, which has nothing better to offer.
        """
        rows = self._conn.execute(
            "SELECT * FROM events WHERE seq > ? AND seq <= ? ORDER BY seq",
            (int(seq_from), int(seq_to)),
        ).fetchall()
        return [_row_to_event(row) for row in rows]

    def events_with_seqs(self, seqs: Sequence[int]) -> list[Event]:
        """The named events, in log order. An empty list asks nothing."""
        wanted = [int(seq) for seq in seqs]
        if not wanted:
            return []
        out: list[Event] = []
        # SQLite caps how many parameters one statement may carry, and a refresh
        # can write more events than that.
        for start in range(0, len(wanted), _SEQ_CHUNK):
            chunk = wanted[start : start + _SEQ_CHUNK]
            placeholders = ",".join("?" * len(chunk))
            rows = self._conn.execute(
                f"SELECT * FROM events WHERE seq IN ({placeholders})", chunk
            ).fetchall()
            out.extend(_row_to_event(row) for row in rows)
        out.sort(key=lambda event: event.seq or 0)
        return out

    # -- fetch runs -----------------------------------------------------------
    #
    # Written once, at the end of the run they describe. There is no statement
    # here that updates or removes one, and there must never be: a run record is
    # the proof that a fetch happened, and a rewritten one proves nothing.

    def record_run(self, record: RunRecord) -> RunRecord:
        """Append one finished run."""
        self._conn.execute(
            """
            INSERT INTO refresh_runs
                (run_id, kind, started_at, finished_at, viewer,
                 seq_from, seq_to, outcome, event_seqs)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.run_id,
                RunKind(record.kind).value,
                _format_ts(record.started_at),
                _format_ts(record.finished_at),
                record.viewer,
                int(record.seq_from),
                int(record.seq_to),
                _dumps(record.outcome.to_payload()),
                None
                if record.event_seqs is None
                else _dumps([int(seq) for seq in record.event_seqs]),
            ),
        )
        return record

    def runs(self, limit: int | None = None, offset: int = 0) -> list[RunRecord]:
        """Recorded runs, newest first.

        A row this build cannot read — one a newer version wrote, or one that
        got corrupted — is skipped rather than allowed to fail the whole page.
        Nothing is rewritten; the row stays where it is.
        """
        sql = "SELECT * FROM refresh_runs ORDER BY started_at DESC, run_id DESC"
        params: tuple[int, ...] = ()
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = (int(limit), int(offset))
        rows = self._conn.execute(sql, params).fetchall()
        return [
            record for row in rows if (record := _row_to_run(row)) is not None
        ]

    def get_run(self, run_id: str) -> RunRecord | None:
        row = self._conn.execute(
            "SELECT * FROM refresh_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return _row_to_run(row) if row is not None else None

    def run_count(self) -> int:
        return int(
            self._conn.execute("SELECT COUNT(*) AS n FROM refresh_runs").fetchone()["n"]
        )

    # -- fetch state ----------------------------------------------------------
    #
    # A string-keyed cache beside the log: how far a fetch has read, and what
    # the tool last saw of the configuration. Overwriting a key is fine; nothing
    # the UI shows is derived from it.

    def get_fetch_state(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM fetch_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row is not None else None

    def set_fetch_state(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO fetch_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT (key) DO UPDATE
                SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, _format_ts(utcnow())),
        )


def _row_to_identity(row: sqlite3.Row) -> ItemIdentity:
    return ItemIdentity(
        item_id=row["item_id"],
        item_type=ItemType(row["item_type"]) if row["item_type"] else None,
        owner=row["owner"],
        repo=row["repo"],
        number=row["number"],
    )


def _row_to_run(row: sqlite3.Row) -> RunRecord | None:
    """One run row, or None when this build cannot read it."""
    try:
        payload = json.loads(row["outcome"])
    except ValueError:
        payload = {}
    try:
        return RunRecord(
            run_id=row["run_id"],
            kind=RunKind(row["kind"]),
            started_at=_parse_ts(row["started_at"]),
            finished_at=_parse_ts(row["finished_at"]),
            seq_from=int(row["seq_from"]),
            seq_to=int(row["seq_to"]),
            viewer=row["viewer"],
            outcome=RunOutcome.from_payload(
                payload if isinstance(payload, dict) else {}
            ),
            event_seqs=_event_seqs(row["event_seqs"]),
        )
    except (TypeError, ValueError):
        return None


def _event_seqs(raw: object) -> tuple[int, ...] | None:
    """The events a run named, or None for a row that named none.

    None means "this row cannot say", not "this run wrote nothing"; the two read
    very differently on the Log page.
    """
    if raw is None:
        return None
    try:
        loaded = json.loads(str(raw))
    except ValueError:
        return None
    if not isinstance(loaded, list):
        return None
    out: list[int] = []
    for value in loaded:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return tuple(sorted(set(out)))


def _row_to_event(row: sqlite3.Row) -> Event:
    return Event(
        item_id=row["item_id"],
        kind=EventKind(row["kind"]),
        occurred_at=_parse_ts(row["occurred_at"]),
        natural_key=row["natural_key"],
        actor=row["actor"],
        by_me=bool(row["by_me"]),
        payload=json.loads(row["payload"]),
        seq=row["seq"],
        recorded_at=_parse_ts(row["recorded_at"]),
    )
