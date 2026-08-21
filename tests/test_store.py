from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from conftest import at, ev, issue, pr

from oss_dashboard.events import (
    Event,
    EventKind,
    ItemIdentity,
    ItemType,
    github_natural_key,
)
from oss_dashboard.runs import RunKind, RunRecord
from oss_dashboard.storage import NO_REPOSITORY_LABEL, format_size, storage_report
from oss_dashboard.store import MIGRATIONS, Store


def test_wal_and_migrations(store: Store) -> None:
    mode = store.connection.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    assert store.applied_migrations() == [m.name for m in MIGRATIONS]
    assert store.pending_migrations() == []


def test_migrations_are_not_reapplied(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    with Store(path) as first:
        first.ensure_item(pr(1))
    with Store(path) as second:
        assert second.applied_migrations() == [m.name for m in MIGRATIONS]
        assert second.get_item(pr(1).item_id) is not None


# --- the rate-limit observation -----------------------------------------------


def test_the_rate_limit_migration_applies(store: Store) -> None:
    assert "0006_rate_limit_observation" in store.applied_migrations()
    columns = {
        row["name"]
        for row in store.connection.execute(
            "PRAGMA table_info(rate_limit_observation)"
        ).fetchall()
    }
    assert columns == {"id", "remaining", "limit", "reset_at", "observed_at"}


def test_a_store_that_has_seen_no_fetch_holds_no_reading(store: Store) -> None:
    assert store.rate_limit_observation() is None


def test_the_last_reading_replaces_the_one_before_it(store: Store) -> None:
    reset = at(hours=1)
    store.record_rate_limit(4990, 5000, reset)
    store.record_rate_limit(3214, 5000, reset)

    rows = store.connection.execute(
        "SELECT COUNT(*) AS n FROM rate_limit_observation"
    ).fetchone()["n"]
    assert rows == 1
    stored = store.rate_limit_observation()
    assert stored is not None
    assert (stored.remaining, stored.limit) == (3214, 5000)
    assert stored.reset_at == reset
    assert stored.observed_at.tzinfo is not None


def test_a_reading_without_a_reset_time_is_still_stored(store: Store) -> None:
    store.record_rate_limit(4990, 5000)
    stored = store.rate_limit_observation()
    assert stored is not None
    assert stored.reset_at is None


def test_the_reading_survives_a_reopen(tmp_path: Path) -> None:
    path = tmp_path / "data.db"
    reset = at(hours=2)
    with Store(path) as first:
        first.record_rate_limit(1200, 5000, reset)
    with Store(path) as second:
        stored = second.rate_limit_observation()
        assert stored is not None
        assert (stored.remaining, stored.limit, stored.reset_at) == (
            1200,
            5000,
            reset,
        )


def test_double_append_of_the_same_natural_key_is_a_no_op(store: Store) -> None:
    identity = store.ensure_item(pr(7))
    event = ev(identity, EventKind.COMMENT, at(hours=1), key="github.comment:node-1")

    assert store.append(event) is not None
    assert store.append(event) is None
    # A second observation of the same activity, freshly constructed, as an
    # overlapping refresh source would produce it.
    again = Event(
        item_id=identity.item_id,
        kind=EventKind.COMMENT,
        occurred_at=at(hours=1),
        natural_key="github.comment:node-1",
        actor="someone",
    )
    assert store.append(again) is None
    assert store.event_count() == 1


def test_append_many_skips_duplicates_and_reports_new(store: Store) -> None:
    identity = store.ensure_item(pr(8))
    first = ev(identity, EventKind.COMMENT, at(hours=1), key="k1")
    second = ev(identity, EventKind.COMMENT, at(hours=2), key="k2")

    assert len(store.append_many([first, second])) == 2
    assert store.append_many([first, second]) == []
    assert store.event_count() == 2


def test_same_node_id_under_two_kinds_is_two_events(store: Store) -> None:
    identity = store.ensure_item(pr(9))
    node = "MDEyOklzc3VlQ29tbWVudDE="
    comment = ev(
        identity,
        EventKind.COMMENT,
        at(hours=1),
        key=github_natural_key(EventKind.COMMENT, node),
    )
    mention = ev(
        identity,
        EventKind.MENTIONED,
        at(hours=1),
        key=github_natural_key(EventKind.MENTIONED, node),
    )
    assert store.append(comment) is not None
    assert store.append(mention) is not None
    assert store.event_count() == 2


def test_item_identity_is_stable_and_type_fills_in_later(store: Store) -> None:
    bare = ItemIdentity.for_github("GFX-RS", "WGPU", 42)
    assert bare.item_id == "gh:gfx-rs/wgpu#42"
    stored = store.ensure_item(bare)
    assert stored.item_type is None

    filled = store.ensure_item(ItemIdentity.for_github("gfx-rs", "wgpu", 42, ItemType.PR))
    assert filled.item_type is ItemType.PR
    assert store.item_count() == 1

    # A known type is never overwritten by a later unknown one.
    assert store.ensure_item(bare).item_type is ItemType.PR


def test_todo_identity_is_unique(store: Store) -> None:
    first = store.ensure_item(ItemIdentity.for_todo())
    second = store.ensure_item(ItemIdentity.for_todo())
    assert first.item_id != second.item_id
    assert store.item_count() == 2


def test_events_are_ordered_and_grouped(store: Store) -> None:
    a = store.ensure_item(pr(1))
    b = store.ensure_item(pr(2))
    store.append(ev(a, EventKind.COMMENT, at(hours=3)))
    store.append(ev(a, EventKind.COMMENT, at(hours=1)))
    store.append(ev(b, EventKind.COMMENT, at(hours=2)))

    assert [e.occurred_at for e in store.events_for(a.item_id)] == [
        at(hours=1),
        at(hours=3),
    ]
    grouped = store.events_by_item()
    assert set(grouped) == {a.item_id, b.item_id}
    assert len(grouped[b.item_id]) == 1


def test_no_delete_statements_in_the_store_module() -> None:
    source = Path(__file__).parents[1] / "src" / "oss_dashboard" / "store.py"
    text = source.read_text(encoding="utf-8").upper()
    assert "DELETE FROM" not in text
    assert "DROP TABLE" not in text


def test_events_require_an_existing_item(store: Store) -> None:
    orphan = pr(404)
    with pytest.raises(sqlite3.IntegrityError):
        store.append(ev(orphan, EventKind.COMMENT, at(hours=1)))


def test_a_run_row_this_build_cannot_read_is_skipped(store: Store) -> None:
    """A row a newer version wrote must not fail the whole Log page. Nothing is
    rewritten; the row stays where it is."""
    good = RunRecord(
        run_id="good",
        kind=RunKind.REFRESH,
        started_at=at(hours=1),
        finished_at=at(hours=1, minutes=1),
        seq_from=0,
        seq_to=0,
        event_seqs=(),
    )
    store.record_run(good)
    store.connection.execute(
        """
        INSERT INTO refresh_runs
            (run_id, kind, started_at, finished_at, viewer,
             seq_from, seq_to, outcome, event_seqs)
        VALUES ('future', 'something_new', ?, ?, NULL, 0, 0, '{}', '[]')
        """,
        (at(hours=2).isoformat(), at(hours=2).isoformat()),
    )

    assert [record.run_id for record in store.runs()] == ["good"]
    assert store.get_run("future") is None
    assert store.run_count() == 2  # the row is still there


# --- what the file holds ------------------------------------------------------


def test_an_empty_store_holds_a_file_and_no_rows(store: Store) -> None:
    """The file exists the moment it is migrated, so the total is never zero
    while both shares are."""
    report = storage_report(store)
    assert report.total > 0
    assert (report.dashboard, report.insights) == (0, 0)
    assert report.repos == ()


def test_the_dashboard_share_grows_with_the_rows(store: Store) -> None:
    before = storage_report(store).dashboard
    item = store.ensure_item(pr(1))
    store.append(ev(item, EventKind.COMMENT, at(hours=1), body="x" * 400))
    after = storage_report(store).dashboard

    assert after > before
    assert after > 400  # the payload it just stored, at least


def test_the_breakdown_names_the_repositories_the_rows_are_for(store: Store) -> None:
    store.append(ev(store.ensure_item(pr(1)), EventKind.COMMENT, at(hours=1)))
    store.append(ev(store.ensure_item(issue(2)), EventKind.COMMENT, at(hours=2)))

    report = storage_report(store)
    sizes = [share.dashboard for share in report.repos]
    assert {share.repo for share in report.repos} == {"gfx-rs/wgpu", "connorf/solo"}
    assert all(size > 0 for size in sizes)
    assert sizes == sorted(sizes, reverse=True)  # largest first
    assert all(share.insights == 0 for share in report.repos)


def test_rows_belonging_to_no_repository_land_in_one_row(store: Store) -> None:
    """A plain TODO, the run records and the fetch cache name no repository, and
    the breakdown must still meet the share it came from."""
    todo = store.ensure_item(ItemIdentity.for_todo())
    store.append(ev(todo, EventKind.ITEM_CREATED, at(hours=1), text="buy milk"))
    store.set_fetch_state("cursor:notifications", "2026-03-01T12:00:00+00:00")
    store.record_run(
        RunRecord(
            run_id="r1",
            kind=RunKind.REFRESH,
            started_at=at(hours=1),
            finished_at=at(hours=1, minutes=1),
            seq_from=0,
            seq_to=1,
            event_seqs=(1,),
        )
    )

    report = storage_report(store)
    assert [share.repo for share in report.repos] == [NO_REPOSITORY_LABEL]
    assert sum(share.dashboard for share in report.repos) == report.dashboard


def test_the_breakdown_puts_the_repositoryless_row_last(store: Store) -> None:
    """It is not a repository, so it sorts outside the largest-first order."""
    store.append(ev(store.ensure_item(pr(1)), EventKind.COMMENT, at(hours=1)))
    store.append(
        ev(
            store.ensure_item(ItemIdentity.for_todo()),
            EventKind.ITEM_CREATED,
            at(hours=2),
            text="t" * 800,
        )
    )

    repos = [share.repo for share in storage_report(store).repos]
    assert repos[-1] == NO_REPOSITORY_LABEL
    assert "gfx-rs/wgpu" in repos


def test_the_shares_never_claim_more_than_the_file(store: Store) -> None:
    """Rows are measured column by column and the file by its pages: the two
    cannot be compared, and the section says so rather than pretending."""
    for number in range(1, 20):
        store.append(
            ev(store.ensure_item(pr(number)), EventKind.COMMENT, at(hours=number))
        )

    report = storage_report(store)
    assert report.dashboard + report.insights < report.total


def test_measuring_the_file_writes_nothing_to_it() -> None:
    """The settings page measures as it loads, so this must stay a read."""
    source = Path(__file__).parents[1] / "src" / "oss_dashboard" / "storage.py"
    text = source.read_text(encoding="utf-8").upper()
    for statement in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "CREATE "):
        assert statement not in text


def test_sizes_read_as_bytes_then_one_decimal() -> None:
    assert format_size(0) == "0 B"
    assert format_size(1023) == "1023 B"
    assert format_size(1024) == "1.0 KB"
    assert format_size(1536) == "1.5 KB"
    assert format_size(1024**2) == "1.0 MB"
    assert format_size(1024**3) == "1.0 GB"
