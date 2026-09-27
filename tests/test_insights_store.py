from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conftest import at, ev, pr

from oss_dashboard.events import EventKind as LogEventKind
from oss_dashboard.insights.models import (
    FORCE_PUSH_KEY_PREFIX,
    REPAIRED_STATE_KINDS,
    EventKind,
    FetchBound,
    PrSnapshot,
    PrState,
    RepoFetchState,
    TimelineEvent,
)
from oss_dashboard.insights.store import InsightsStore
from oss_dashboard.storage import storage_report
from oss_dashboard.store import MIGRATIONS, SCHEMA, Store

REPO = "gfx-rs/wgpu"


def snap(number: int = 1, **overrides: object) -> PrSnapshot:
    fields: dict[str, object] = {
        "number": number,
        "node_id": f"PR_{number}",
        "title": f"pull request {number}",
        "author": "dev",
        "author_association": "CONTRIBUTOR",
        "state": PrState.OPEN,
        "is_draft": False,
        "created_at": at(),
        "updated_at": at(days=1),
        "closed_at": None,
        "merged_at": None,
        "assignees": (),
    }
    fields.update(overrides)
    return PrSnapshot(**fields)  # type: ignore[arg-type]


def tev(
    key: str,
    kind: EventKind = EventKind.COMMENT,
    when: datetime | None = None,
    *,
    number: int = 1,
    actor: str = "someone",
    association: str = "MEMBER",
    review_state: str | None = None,
    subject: str | None = None,
) -> TimelineEvent:
    return TimelineEvent(
        key=key,
        number=number,
        kind=kind,
        actor=actor,
        actor_association=association,
        review_state=review_state,
        subject=subject,
        occurred_at=when if when is not None else at(hours=1),
    )


def test_migration_creates_the_insights_tables(store: Store) -> None:
    assert "0005_insights" in store.applied_migrations()
    assert store.applied_migrations() == [m.name for m in MIGRATIONS]
    names = {
        row["name"]
        for row in store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {
        "insights_prs",
        "insights_timeline",
        "insights_repo_state",
        "insights_permissions",
    } <= names


def _indexes(store: Store) -> dict[str, str]:
    return {
        row["name"]: row["sql"] or ""
        for row in store.connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    }


def test_migration_covers_the_timeline_in_time_order(store: Store) -> None:
    assert "0010_insights_timeline_covering" in store.applied_migrations()
    indexes = _indexes(store)
    # The index it replaces is gone: two indexes over the same read cost writes
    # twice and buy nothing.
    assert "insights_timeline_by_time" not in indexes
    covering = indexes["insights_timeline_covering"]
    for column in (
        "repo",
        "occurred_at",
        "key",
        "number",
        "kind",
        "actor",
        "actor_association",
        "review_state",
        "subject",
    ):
        assert column in covering


def test_migration_adds_the_unreadable_mark(store: Store) -> None:
    assert "0009_insights_unreadable" in store.applied_migrations()
    assert store.applied_migrations() == [m.name for m in MIGRATIONS]
    columns = {
        row["name"]: row
        for row in store.connection.execute(
            "PRAGMA table_info(insights_prs)"
        ).fetchall()
    }
    assert columns["unreadable"]["notnull"] == 1
    assert columns["unreadable"]["dflt_value"] == "0"


def test_the_read_the_page_makes_never_reaches_the_table(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.replace_events(REPO, 1, [tev("k1")])
    plan = " ".join(
        row["detail"]
        for row in store.connection.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT * FROM insights_timeline
            WHERE repo = ? AND number NOT IN (
                SELECT number FROM insights_prs WHERE repo = ? AND unreadable = 1
            )
            ORDER BY occurred_at, key
            """,
            (REPO, REPO),
        ).fetchall()
    )

    assert "COVERING INDEX insights_timeline_covering" in plan
    assert "TEMP B-TREE" not in plan.upper()
    # Only the mark subquery touches a table; the timeline rows come whole from
    # the index.
    assert "SCAN insights_timeline" not in plan


def test_every_write_moves_the_repositorys_data_version(store: Store) -> None:
    insights = InsightsStore(store)
    assert insights.data_version(REPO) == 0

    seen = [insights.data_version(REPO)]
    insights.upsert_pr(REPO, snap(1))
    seen.append(insights.data_version(REPO))
    insights.replace_events(REPO, 1, [tev("k1")])
    seen.append(insights.data_version(REPO))
    insights.set_permissions(REPO, {"alice": "write"}, at())
    seen.append(insights.data_version(REPO))
    insights.set_repo_state(REPO, RepoFetchState(last_refreshed_at=at()))
    seen.append(insights.data_version(REPO))
    insights.mark_unreadable(REPO, 1)
    seen.append(insights.data_version(REPO))
    insights.replace_events(REPO, 1, [tev("k1")])
    seen.append(insights.data_version(REPO))

    assert seen == sorted(set(seen))
    assert len(seen) == 7
    assert insights.data_version("other/repo") == 0


def test_the_data_version_is_shared_by_every_wrapper_over_one_store(
    store: Store,
) -> None:
    reader = InsightsStore(store)
    writer = InsightsStore(store)
    before = reader.data_version(REPO)
    writer.upsert_pr("GFX-RS/WGPU", snap(1))

    assert reader.data_version(REPO) > before


def test_pr_roundtrip_and_repo_key_is_lowercased(store: Store) -> None:
    insights = InsightsStore(store)
    pr = snap(
        7,
        author="Connorf",
        assignees=("alice", "bob"),
        state=PrState.MERGED,
        is_draft=True,
        closed_at=at(days=2),
        merged_at=at(days=2),
    )
    insights.upsert_pr("GFX-RS/WGPU", pr)

    assert insights.prs(REPO) == [pr]
    assert insights.pr_count(REPO) == 1
    assert insights.prs("other/repo") == []


def test_upsert_pr_replaces_the_stored_row(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(3, title="first", assignees=("alice",)))
    insights.upsert_pr(REPO, snap(3, title="second", assignees=()))

    stored = insights.prs(REPO)
    assert len(stored) == 1
    assert stored[0].title == "second"
    assert stored[0].assignees == ()


def test_prs_are_ordered_by_number(store: Store) -> None:
    insights = InsightsStore(store)
    for number in (12, 3, 7):
        insights.upsert_pr(REPO, snap(number))
    assert [pr.number for pr in insights.prs(REPO)] == [3, 7, 12]


def test_an_unreadable_pr_leaves_every_read_a_derivation_makes(store: Store) -> None:
    insights = InsightsStore(store)
    for number in (1, 2):
        insights.upsert_pr(REPO, snap(number))
        insights.replace_events(REPO, number, [tev(f"k{number}", number=number)])
    insights.mark_unreadable(REPO, 2)

    assert [pr.number for pr in insights.prs(REPO)] == [1]
    assert insights.pr_count(REPO) == 1
    assert [event.key for event in insights.events(REPO)] == ["k1"]
    assert insights.unreadable_numbers(REPO) == (2,)


def test_an_excluded_author_leaves_every_read_a_derivation_makes(
    store: Store,
) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.upsert_pr(REPO, snap(2, author="Mergify"))
    insights.upsert_pr(REPO, snap(3, author="mergify"))
    insights.upsert_pr(REPO, snap(4))
    for number in (1, 2):
        insights.replace_events(REPO, number, [tev(f"k{number}", number=number)])
    insights.mark_unreadable(REPO, 3)
    insights.mark_unreadable(REPO, 4)

    assert [pr.number for pr in insights.prs(REPO, ["MERGIFY"])] == [1]
    assert insights.skipped_count(REPO, ["mergify"]) == 1
    # The store still holds them: only the reads that pass the list skip them.
    assert [pr.number for pr in insights.prs(REPO)] == [1, 2]
    assert insights.skipped_count(REPO) == 2


def test_author_counts_cover_every_repository_and_every_row(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1, author="mergify"))
    insights.upsert_pr(REPO, snap(2, author="Mergify"))
    insights.upsert_pr("bevyengine/bevy", snap(1, author="mergify"))
    insights.upsert_pr(REPO, snap(3))
    insights.mark_unreadable(REPO, 2)

    assert insights.author_counts(["Mergify", "nobody"]) == {
        "Mergify": 3,
        "nobody": 0,
    }
    assert insights.author_counts([]) == {}


def test_a_whole_timeline_clears_the_unreadable_mark(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(2))
    insights.mark_unreadable(REPO, 2)
    insights.replace_events(REPO, 2, [tev("k2", number=2)])

    assert insights.unreadable_numbers(REPO) == ()
    assert [pr.number for pr in insights.prs(REPO)] == [2]
    assert [event.key for event in insights.events(REPO)] == ["k2"]


def test_the_unreadable_mark_belongs_to_one_repository(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.upsert_pr("other/repo", snap(1))
    insights.mark_unreadable("GFX-RS/WGPU", 1)

    assert insights.unreadable_numbers(REPO) == (1,)
    assert insights.unreadable_numbers("other/repo") == ()
    assert insights.prs("other/repo") != []


def test_events_roundtrip_ordered_by_time_then_key(store: Store) -> None:
    insights = InsightsStore(store)
    late = tev("c", EventKind.PUSH, at(days=2))
    early_b = tev("b", EventKind.REVIEW, at(days=1), review_state="APPROVED")
    early_a = tev("a", EventKind.ASSIGNED, at(days=1), subject="alice")
    insights.replace_events(REPO, 1, [late, early_b, early_a])

    assert insights.events(REPO) == [early_a, early_b, late]


def test_replace_events_is_idempotent(store: Store) -> None:
    insights = InsightsStore(store)
    events = [tev("k1"), tev("k2", EventKind.PUSH, at(hours=2))]
    insights.replace_events(REPO, 1, events)
    insights.replace_events(REPO, 1, events)

    assert insights.events(REPO) == events


def test_replace_events_corrects_and_drops_what_went_away(store: Store) -> None:
    insights = InsightsStore(store)
    insights.replace_events(REPO, 1, [tev("k1", actor="wrong"), tev("k2")])
    insights.replace_events(REPO, 1, [tev("k1", actor="right")])

    stored = insights.events(REPO)
    assert [event.key for event in stored] == ["k1"]
    assert stored[0].actor == "right"


def test_replace_events_touches_one_pr_only(store: Store) -> None:
    insights = InsightsStore(store)
    insights.replace_events(REPO, 1, [tev("k1", number=1)])
    insights.replace_events(REPO, 2, [tev("k2", number=2)])
    insights.replace_events(REPO, 2, [])

    assert [event.key for event in insights.events(REPO)] == ["k1"]


def test_replace_events_moves_a_key_that_changed_pr(store: Store) -> None:
    insights = InsightsStore(store)
    insights.replace_events(REPO, 1, [tev("k1", number=1)])
    insights.replace_events(REPO, 2, [tev("k1", number=2)])

    stored = insights.events(REPO)
    assert [(event.key, event.number) for event in stored] == [("k1", 2)]


def test_repo_state_roundtrip(store: Store) -> None:
    insights = InsightsStore(store)
    assert insights.repo_state(REPO) is None

    empty = RepoFetchState()
    insights.set_repo_state(REPO, empty)
    assert insights.repo_state(REPO) == empty

    full = RepoFetchState(
        last_refreshed_at=at(days=1),
        watermark=at(hours=6),
        resume_cursor="Y3Vyc29y",
        pending_watermark=at(hours=2),
        backfill_done=True,
        has_push_access=False,
    )
    insights.set_repo_state("GFX-RS/wgpu", full)
    assert insights.repo_state(REPO) == full


def test_the_fetch_bound_and_the_depth_it_reached_round_trip(store: Store) -> None:
    """Both are read on the next press, so both have to survive a restart."""
    insights = InsightsStore(store)
    bounded = RepoFetchState(
        backfill_done=True,
        bound=FetchBound.FIVE_YEARS,
        backfill_cutoff=at(days=1800),
    )
    insights.set_repo_state(REPO, bounded)
    assert insights.repo_state(REPO) == bounded

    # All time is the absence of a bound, and no cutoff stopped that walk.
    unbounded = RepoFetchState(backfill_done=True)
    insights.set_repo_state(REPO, unbounded)
    stored = insights.repo_state(REPO)
    assert stored == unbounded
    assert stored is not None and stored.bound is None


def test_a_stored_bound_this_build_cannot_read_is_all_time(store: Store) -> None:
    """A row a later build wrote must not make the whole state unreadable."""
    insights = InsightsStore(store)
    insights.set_repo_state(REPO, RepoFetchState(backfill_done=True))
    store.connection.execute(
        "UPDATE insights_repo_state SET bound = ? WHERE repo = ?", ("42y", REPO)
    )

    stored = insights.repo_state(REPO)

    assert stored is not None
    assert stored.bound is None
    assert stored.backfill_done is True


def test_permissions_are_replaced_wholesale(store: Store) -> None:
    insights = InsightsStore(store)
    assert insights.permissions(REPO) == {}

    insights.set_permissions(
        REPO, {"alice": "write", "bob": "read"}, at(days=1)
    )
    assert insights.permissions(REPO) == {"alice": "write", "bob": "read"}

    insights.set_permissions(REPO, {"alice": "admin"}, at(days=2))
    assert insights.permissions(REPO) == {"alice": "admin"}

    insights.set_permissions(REPO, {}, at(days=3))
    assert insights.permissions(REPO) == {}


def test_permission_caches_are_per_repository(store: Store) -> None:
    insights = InsightsStore(store)
    insights.set_permissions(REPO, {"alice": "write"}, at())
    insights.set_permissions("gfx-rs/naga", {"bob": "admin"}, at())

    assert insights.permissions(REPO) == {"alice": "write"}
    assert insights.permissions("gfx-rs/naga") == {"bob": "admin"}


def test_timestamps_are_stored_as_utc(store: Store) -> None:
    insights = InsightsStore(store)
    elsewhere = at(hours=5).astimezone(timezone(timedelta(hours=-7)))
    insights.upsert_pr(REPO, snap(1, created_at=elsewhere))

    row = store.connection.execute(
        "SELECT created_at FROM insights_prs WHERE repo = ?", (REPO,)
    ).fetchone()
    assert row["created_at"] == at(hours=5).isoformat()
    assert insights.prs(REPO)[0].created_at == at(hours=5)


def test_unreadable_pr_rows_are_skipped(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.upsert_pr(REPO, snap(2))
    insights.upsert_pr(REPO, snap(3))
    insights.upsert_pr(REPO, snap(4))
    store.connection.execute(
        "UPDATE insights_prs SET state = 'exploded' WHERE number = 2"
    )
    store.connection.execute(
        "UPDATE insights_prs SET created_at = 'not a time' WHERE number = 3"
    )
    store.connection.execute("UPDATE insights_prs SET assignees = '{}' WHERE number = 4")

    assert [pr.number for pr in insights.prs(REPO)] == [1]
    # The rows stay where they are; nothing rewrites what it cannot read.
    assert insights.pr_count(REPO) == 4


def test_unreadable_event_rows_are_skipped(store: Store) -> None:
    insights = InsightsStore(store)
    insights.replace_events(REPO, 1, [tev("k1"), tev("k2"), tev("k3")])
    store.connection.execute(
        "UPDATE insights_timeline SET kind = 'teleported' WHERE key = 'k2'"
    )
    store.connection.execute(
        "UPDATE insights_timeline SET occurred_at = 'soon' WHERE key = 'k3'"
    )

    assert [event.key for event in insights.events(REPO)] == ["k1"]


def test_unreadable_repo_state_reads_as_absent(store: Store) -> None:
    insights = InsightsStore(store)
    insights.set_repo_state(REPO, RepoFetchState(watermark=at()))
    store.connection.execute(
        "UPDATE insights_repo_state SET watermark = 'whenever' WHERE repo = ?", (REPO,)
    )

    assert insights.repo_state(REPO) is None


# --- pending timelines -------------------------------------------------------


def _pending(store: Store) -> dict[int, int]:
    return {
        int(row["number"]): int(row["timeline_pending"])
        for row in store.connection.execute(
            "SELECT number, timeline_pending FROM insights_prs WHERE repo = ?",
            (REPO,),
        ).fetchall()
    }


def test_migration_adds_the_pending_flag(store: Store) -> None:
    assert _PENDING_MIGRATION in store.applied_migrations()
    assert store.applied_migrations() == [m.name for m in MIGRATIONS]
    columns = {
        row["name"]: row
        for row in store.connection.execute(
            "PRAGMA table_info(insights_prs)"
        ).fetchall()
    }
    assert columns["timeline_pending"]["notnull"] == 1
    assert columns["timeline_pending"]["dflt_value"] == "0"
    # A fresh cache owes no timeline: nothing there to hold out of a derivation.
    assert SCHEMA[0].startswith("\nCREATE TABLE IF NOT EXISTS migrations")
    assert InsightsStore(store).skipped_count(REPO) == 0


def test_migration_marks_a_row_that_predates_it_and_holds_no_event(
    tmp_path,
) -> None:
    path = tmp_path / "data.db"
    with Store(path) as old:
        insights = InsightsStore(old)
        for number in (1, 2):
            insights.upsert_pr(REPO, snap(number))
        insights.replace_events(REPO, 1, [tev("k1", number=1)])
    _unapply(path, _PENDING_MIGRATION, column="timeline_pending")

    with Store(path) as upgraded:
        insights = InsightsStore(upgraded)
        # #2 is a snapshot a press stopped before the timeline of. It is marked
        # unreadable, which is what gets it read again every press until a whole
        # timeline lands; #1 holds events and is left alone.
        assert insights.unreadable_numbers(REPO) == (2,)
        assert [pr.number for pr in insights.prs(REPO)] == [1]
        assert insights.skipped_count(REPO) == 1
        assert _pending(upgraded) == {1: 0, 2: 0}


def test_a_pending_snapshot_leaves_every_read_a_derivation_makes(
    store: Store,
) -> None:
    insights = InsightsStore(store)
    for number in (1, 2):
        insights.upsert_pr(REPO, snap(number))
        insights.replace_events(REPO, number, [tev(f"k{number}", number=number)])
    # The walk upserting a changed snapshot it has not read the timeline of yet.
    insights.upsert_pr(REPO, snap(2, title="changed"), timeline_pending=True)

    # A snapshot with no timeline beside it would derive a whole fabricated
    # lifetime: filed, never reviewed, waiting since.
    assert [pr.number for pr in insights.prs(REPO)] == [1]
    assert [event.key for event in insights.events(REPO)] == ["k1"]
    assert insights.skipped_count(REPO) == 1
    # The retry's list is the marked ones; this one is the walk's to land.
    assert insights.unreadable_numbers(REPO) == ()


def test_a_whole_timeline_clears_the_pending_flag(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1), timeline_pending=True)

    insights.replace_events(REPO, 1, [tev("k1")])

    assert _pending(store) == {1: 0}
    assert [pr.number for pr in insights.prs(REPO)] == [1]
    assert insights.skipped_count(REPO) == 0


def test_a_pending_upsert_repeated_changes_nothing(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1), timeline_pending=True)
    once = store.connection.execute(
        "SELECT * FROM insights_prs WHERE repo = ?", (REPO,)
    ).fetchone()

    insights.upsert_pr(REPO, snap(1), timeline_pending=True)

    twice = store.connection.execute(
        "SELECT * FROM insights_prs WHERE repo = ?", (REPO,)
    ).fetchone()
    assert tuple(twice) == tuple(once)


def test_the_skipped_count_counts_one_pull_request_once(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1), timeline_pending=True)
    insights.mark_unreadable(REPO, 1)
    insights.upsert_pr("other/repo", snap(9), timeline_pending=True)

    assert insights.skipped_count(REPO) == 1
    assert insights.skipped_count("other/repo") == 1


def test_a_current_timeline_is_a_whole_one_stored_at_this_updated_at(
    store: Store,
) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.replace_events(REPO, 1, [tev("k1")])
    stored = snap(1)

    assert insights.has_current_timeline(REPO, 1, stored.updated_at) is True
    # GitHub touched the pull request since: the stored timeline is not its
    # timeline any more.
    assert (
        insights.has_current_timeline(REPO, 1, stored.updated_at + timedelta(hours=1))
        is False
    )
    # Nothing stored for it at all.
    assert insights.has_current_timeline(REPO, 2, stored.updated_at) is False


def test_no_timeline_is_current_while_one_is_owed(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.replace_events(REPO, 1, [tev("k1")])
    insights.upsert_pr(REPO, snap(1), timeline_pending=True)

    assert insights.has_current_timeline(REPO, 1, snap(1).updated_at) is False

    insights.replace_events(REPO, 1, [tev("k1")])
    insights.mark_unreadable(REPO, 1)

    # An unreadable pull request is read again every press, so the walk must not
    # skip it either.
    assert insights.has_current_timeline(REPO, 1, snap(1).updated_at) is False


def test_suspect_prs_leaves_out_a_pending_pull_request(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1), timeline_pending=True)
    store.connection.execute(
        "UPDATE insights_prs SET state_suspect = 1 WHERE repo = ?", (REPO,)
    )

    # The walk is about to replace the whole timeline; repairing part of it first
    # buys nothing.
    assert insights.suspect_prs(REPO) == ()


# --- the state repair --------------------------------------------------------

_SUSPECT_MIGRATION = "0011_insights_state_suspect"
_ASSIGNMENT_MIGRATION = "0012_insights_assignment_repair"
_PENDING_MIGRATION = "0013_insights_timeline_pending"


def _unapply(path: Path, name: str, *, column: str | None = None) -> None:
    """Take one migration back off a cache, leaving what it held.

    The only honest way to test what a migration does to a cache that predates
    it: the next `Store` over this file applies it for real.
    """
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        if column is not None:
            connection.execute(f"ALTER TABLE insights_prs DROP COLUMN {column}")
        connection.execute("DELETE FROM migrations WHERE name = ?", (name,))
    finally:
        connection.close()


def _unapply_split(path: Path) -> None:
    _unapply(path, _SUSPECT_MIGRATION, column="state_suspect")
    _unapply(path, _ASSIGNMENT_MIGRATION)


def _flags(store: Store) -> dict[int, int]:
    return {
        int(row["number"]): int(row["state_suspect"])
        for row in store.connection.execute(
            "SELECT number, state_suspect FROM insights_prs WHERE repo = ?",
            (REPO,),
        ).fetchall()
    }


def test_migration_adds_the_suspect_flag(store: Store) -> None:
    assert _SUSPECT_MIGRATION in store.applied_migrations()
    assert store.applied_migrations() == [m.name for m in MIGRATIONS]
    columns = {
        row["name"]: row
        for row in store.connection.execute(
            "PRAGMA table_info(insights_prs)"
        ).fetchall()
    }
    assert columns["state_suspect"]["notnull"] == 1
    assert columns["state_suspect"]["dflt_value"] == "0"
    # A fresh cache was never read with the joined document.
    assert SCHEMA[0].startswith("\nCREATE TABLE IF NOT EXISTS migrations")
    assert InsightsStore(store).suspect_prs(REPO) == ()


def test_migration_flags_every_row_that_predates_the_split(tmp_path) -> None:
    path = tmp_path / "data.db"
    with Store(path) as old:
        insights = InsightsStore(old)
        for number in (1, 2, 3):
            insights.upsert_pr(REPO, snap(number))
        # #2 holds no timeline rows. A pull request whose whole timeline was
        # droppable types looks exactly like this, so it is flagged too.
        insights.replace_events(REPO, 1, [tev("k1", number=1)])
        insights.replace_events(REPO, 3, [tev("k3", number=3)])
    _unapply_split(path)

    with Store(path) as upgraded:
        assert _SUSPECT_MIGRATION in upgraded.applied_migrations()
        assert _flags(upgraded) == {1: 1, 2: 1, 3: 1}
        assert InsightsStore(upgraded).suspect_prs(REPO) == (
            (1, "PR_1"),
            (2, "PR_2"),
            (3, "PR_3"),
        )


def test_migration_reflags_every_row_the_first_repair_cleared(tmp_path) -> None:
    path = tmp_path / "data.db"
    with Store(path) as old:
        insights = InsightsStore(old)
        for number in (1, 2):
            insights.upsert_pr(REPO, snap(number))
            insights.replace_events(REPO, number, [tev(f"k{number}", number=number)])
        # A cache the first repair walked: every flag cleared, and the assignment
        # events it never read still missing.
        assert insights.suspect_prs(REPO) == ()
    _unapply(path, _ASSIGNMENT_MIGRATION)

    with Store(path) as upgraded:
        assert _ASSIGNMENT_MIGRATION in upgraded.applied_migrations()
        assert _flags(upgraded) == {1: 1, 2: 1}
        assert InsightsStore(upgraded).suspect_prs(REPO) == ((1, "PR_1"), (2, "PR_2"))


def test_migration_leaves_a_fresh_cache_unflagged(store: Store) -> None:
    # Both blanket flaggings run over a fresh schema and must find nothing to
    # flag, or every new cache starts owing a repair it does not need.
    assert _ASSIGNMENT_MIGRATION in store.applied_migrations()
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))

    assert _flags(store) == {1: 0}
    assert insights.suspect_prs(REPO) == ()


def test_a_row_stored_since_the_split_is_not_suspect(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))

    assert _flags(store) == {1: 0}
    assert insights.suspect_prs(REPO) == ()


def test_a_timeline_stored_since_the_split_is_not_suspect(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.replace_events(REPO, 1, [tev("k1")])

    assert _flags(store) == {1: 0}
    assert insights.suspect_prs(REPO) == ()


def test_the_repaired_kinds_are_the_ones_the_truncation_drops() -> None:
    # Assignments were selected by the same document as the state events, so a
    # repair that left them alone would clear the flag on a pull request whose
    # assignee history is still missing — which the default response rule reads.
    assert set(REPAIRED_STATE_KINDS) == {
        EventKind.READY,
        EventKind.DRAFT,
        EventKind.CLOSED,
        EventKind.MERGED,
        EventKind.REOPENED,
        EventKind.ASSIGNED,
        EventKind.UNASSIGNED,
    }


def _suspect_timeline(store: Store, *, force_key: str = "HRFP_1") -> InsightsStore:
    """A stored timeline of every kind, flagged the way the migration flags one.

    `force_key` is the force push's stored key: bare, as a press before the
    split wrote it, or prefixed, as one since does.
    """
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.replace_events(
        REPO,
        1,
        [
            tev("IC_1", EventKind.COMMENT, at(hours=1)),
            tev("PRR_1", EventKind.REVIEW, at(hours=2), review_state="APPROVED"),
            tev("PRRC_1", EventKind.THREAD_COMMENT, at(hours=3)),
            tev("PRC_1", EventKind.PUSH, at(hours=4)),
            tev(force_key, EventKind.PUSH, at(hours=5)),
            tev("AE_1", EventKind.ASSIGNED, at(hours=6), subject="alice"),
            tev("CE_old", EventKind.CLOSED, at(hours=7)),
        ],
    )
    store.connection.execute(
        "UPDATE insights_prs SET state_suspect = 1 WHERE repo = ?", (REPO,)
    )
    return insights


#: The events a repair reads, and nothing else.
_KEPT_KEYS = frozenset({"IC_1", "PRR_1", "PRRC_1", "PRC_1"})


def _fresh() -> list[TimelineEvent]:
    """What a repair's two documents answer with."""
    return [
        tev(f"{FORCE_PUSH_KEY_PREFIX}HRFP_1", EventKind.PUSH, at(hours=5)),
        tev("UAE_1", EventKind.UNASSIGNED, at(hours=6), subject="alice"),
        tev("RFR_1", EventKind.READY, at(hours=8)),
        tev("ME_1", EventKind.MERGED, at(hours=9)),
    ]


def test_repair_replaces_the_fragile_events_and_keeps_the_rest(store: Store) -> None:
    insights = _suspect_timeline(store)
    kept = [
        event for event in insights.events(REPO) if event.key in _KEPT_KEYS
    ]

    insights.repair_events(REPO, 1, _fresh())

    stored = insights.events(REPO)
    # The stale close and the stale assignment are gone, the bare-keyed force
    # push is now keyed as one and is not stored twice, and the state and
    # assignment events are the fresh ones.
    assert [event.key for event in stored] == [
        "IC_1",
        "PRR_1",
        "PRRC_1",
        "PRC_1",
        f"{FORCE_PUSH_KEY_PREFIX}HRFP_1",
        "UAE_1",
        "RFR_1",
        "ME_1",
    ]
    # Comments, reviews, thread comments and commit pushes are not read by a
    # repair and come back exactly as they were.
    assert [event for event in stored if event.key in _KEPT_KEYS] == kept


def test_repair_clears_the_suspect_flag_and_leaves_the_mark(store: Store) -> None:
    insights = _suspect_timeline(store)
    insights.mark_unreadable(REPO, 1)

    insights.repair_events(REPO, 1, _fresh())

    assert _flags(store) == {1: 0}
    # A repair is not a whole timeline, so it does not answer the question the
    # unreadable mark asks.
    assert insights.unreadable_numbers(REPO) == (1,)


def test_repair_is_idempotent(store: Store) -> None:
    insights = _suspect_timeline(store)
    insights.repair_events(REPO, 1, _fresh())
    once = insights.events(REPO)

    store.connection.execute(
        "UPDATE insights_prs SET state_suspect = 1 WHERE repo = ?", (REPO,)
    )
    insights.repair_events(REPO, 1, _fresh())

    assert insights.events(REPO) == once
    assert _flags(store) == {1: 0}


def test_a_repair_that_found_nothing_still_clears_what_was_there(
    store: Store,
) -> None:
    insights = _suspect_timeline(store, force_key=f"{FORCE_PUSH_KEY_PREFIX}HRFP_1")

    # A pull request GitHub answers with no state event, no assignment and no
    # force push: the rows that claim otherwise are the ones that were never
    # true.
    insights.repair_events(REPO, 1, [])

    assert [event.key for event in insights.events(REPO)] == [
        "IC_1",
        "PRR_1",
        "PRRC_1",
        "PRC_1",
    ]
    assert _flags(store) == {1: 0}


def test_repair_touches_one_pull_request_only(store: Store) -> None:
    insights = _suspect_timeline(store)
    insights.upsert_pr(REPO, snap(2))
    insights.replace_events(
        REPO, 2, [tev("CE_2", EventKind.CLOSED, at(hours=7), number=2)]
    )

    insights.repair_events(REPO, 1, _fresh())

    assert [event.key for event in insights.events(REPO) if event.number == 2] == [
        "CE_2"
    ]


def test_repair_moves_the_repositorys_data_version(store: Store) -> None:
    insights = _suspect_timeline(store)
    before = insights.data_version(REPO)

    insights.repair_events(REPO, 1, _fresh())

    assert insights.data_version(REPO) > before


def test_a_whole_timeline_clears_the_suspect_flag(store: Store) -> None:
    insights = _suspect_timeline(store)
    assert insights.suspect_prs(REPO) == ((1, "PR_1"),)

    insights.replace_events(REPO, 1, [tev("k1")])

    assert insights.suspect_prs(REPO) == ()
    assert _flags(store) == {1: 0}


def test_an_upsert_keeps_the_suspect_flag(store: Store) -> None:
    insights = _suspect_timeline(store)
    # The walk upserts a snapshot before it stores a timeline. A flag lost there
    # would leave the timeline unrepaired for good.
    insights.upsert_pr(REPO, snap(1, title="changed"))

    assert insights.suspect_prs(REPO) == ((1, "PR_1"),)


def test_suspect_prs_leaves_out_an_unreadable_pull_request(store: Store) -> None:
    insights = _suspect_timeline(store)
    insights.mark_unreadable(REPO, 1)

    assert insights.suspect_prs(REPO) == ()


def test_suspect_prs_belongs_to_one_repository(store: Store) -> None:
    insights = _suspect_timeline(store)
    insights.upsert_pr("other/repo", snap(1))
    store.connection.execute(
        "UPDATE insights_prs SET state_suspect = 1 WHERE repo = 'other/repo'"
    )

    assert insights.suspect_prs("GFX-RS/WGPU") == ((1, "PR_1"),)
    assert insights.suspect_prs("other/repo") == ((1, "PR_1"),)
    assert insights.suspect_prs("third/repo") == ()


def test_suspect_prs_are_ordered_by_number(store: Store) -> None:
    insights = InsightsStore(store)
    for number in (12, 3, 7):
        insights.upsert_pr(REPO, snap(number))
    store.connection.execute(
        "UPDATE insights_prs SET state_suspect = 1 WHERE repo = ?", (REPO,)
    )

    assert [number for number, _ in insights.suspect_prs(REPO)] == [3, 7, 12]


def test_the_dashboard_log_is_untouched(store: Store) -> None:
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.replace_events(REPO, 1, [tev("k1")])
    insights.set_repo_state(REPO, RepoFetchState(last_refreshed_at=at()))
    insights.set_permissions(REPO, {"alice": "write"}, at())

    assert store.event_count() == 0
    assert store.item_count() == 0
    assert store.run_count() == 0


# --- what the file holds ------------------------------------------------------


def test_the_insights_share_grows_with_the_rows(store: Store) -> None:
    insights = InsightsStore(store)
    before = storage_report(store).insights
    insights.upsert_pr(REPO, snap(1, title="t" * 400))
    after = storage_report(store).insights

    assert after > before
    assert after > 400  # the title it just stored, at least


def test_the_insights_share_is_broken_down_by_repository(store: Store) -> None:
    """Every insights table carries its own `repo`, so the breakdown reaches all
    of the share and no remainder is left over."""
    insights = InsightsStore(store)
    insights.upsert_pr(REPO, snap(1))
    insights.replace_events(REPO, 1, [tev("k1")])
    insights.set_repo_state(REPO, RepoFetchState(last_refreshed_at=at()))
    insights.set_permissions(REPO, {"alice": "write"}, at())
    insights.upsert_pr("other/repo", snap(2))

    report = storage_report(store)
    shares = {share.repo: share for share in report.repos}
    assert set(shares) == {REPO, "other/repo"}
    assert shares[REPO].insights > shares["other/repo"].insights
    assert sum(share.insights for share in report.repos) == report.insights
    assert report.dashboard == 0


def test_a_repository_on_both_sides_is_one_row(store: Store) -> None:
    """The dashboard and the insights store both name `owner/name`, lowercased,
    so one repository must not read as two."""
    store.append(ev(store.ensure_item(pr(1)), LogEventKind.COMMENT, at(hours=1)))
    InsightsStore(store).upsert_pr(REPO, snap(1))

    report = storage_report(store)
    assert len(report.repos) == 1
    assert report.repos[0].repo == REPO
    assert report.repos[0].dashboard > 0
    assert report.repos[0].insights > 0
