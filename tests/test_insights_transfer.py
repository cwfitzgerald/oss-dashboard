from __future__ import annotations

from pathlib import Path

import pytest
from conftest import at

from oss_dashboard.insights.models import EventKind, RepoFetchState
from oss_dashboard.insights.store import InsightsStore
from oss_dashboard.insights.transfer import (
    MAGIC,
    VERSION,
    TransferError,
    export_repo,
    import_repo,
)
from oss_dashboard.store import Store
from test_insights_store import REPO, snap, tev


def seed(insights: InsightsStore, repo: str = REPO) -> None:
    insights.upsert_pr(repo, snap(1))
    insights.upsert_pr(repo, snap(2), timeline_pending=True)
    insights.replace_events(repo, 1, [tev("e1"), tev("e2", EventKind.REVIEW)])
    insights.mark_unreadable(repo, 2)
    insights.set_repo_state(
        repo,
        RepoFetchState(
            last_refreshed_at=at(days=2),
            watermark=at(days=1),
            resume_cursor="cursor",
            pending_watermark=None,
            backfill_done=True,
            has_push_access=True,
        ),
    )
    insights.set_permissions(repo, {"alice": "admin", "bob": "write"}, at(days=2))


def slice_of(store: Store, repo: str) -> dict[str, list[tuple]]:
    out = {}
    for table in (
        "insights_prs",
        "insights_timeline",
        "insights_repo_state",
        "insights_permissions",
    ):
        rows = store.connection.execute(
            f"SELECT * FROM {table} WHERE repo = ? ORDER BY rowid", (repo,)
        ).fetchall()
        out[table] = [tuple(row) for row in rows]
    return out


def test_a_round_trip_reproduces_the_slice_exactly(
    store: Store, tmp_path: Path
) -> None:
    """Snapshots, timelines, fetch state, flags, and the permission cache all
    travel: a recipient whose token could not build the cache still gets it."""
    seed(InsightsStore(store))
    blob = export_repo(store, REPO)
    with Store(tmp_path / "other.db") as other:
        assert import_repo(other, blob) == REPO
        assert slice_of(other, REPO) == slice_of(store, REPO)
        theirs = InsightsStore(other)
        assert theirs.permissions(REPO) == {"alice": "admin", "bob": "write"}
        assert theirs.skipped_count(REPO) == 1


def test_import_replaces_the_repository_wholesale(store: Store) -> None:
    insights = InsightsStore(store)
    seed(insights)
    blob = export_repo(store, REPO)
    insights.upsert_pr(REPO, snap(9))
    insights.set_permissions(REPO, {"mallory": "read"}, at(days=3))
    import_repo(store, blob)
    numbers = [pr.number for pr in insights.prs(REPO)]
    assert 9 not in numbers
    assert insights.permissions(REPO) == {"alice": "admin", "bob": "write"}


def test_import_leaves_other_repositories_alone(store: Store) -> None:
    insights = InsightsStore(store)
    seed(insights)
    insights.upsert_pr("other/repo", snap(5))
    import_repo(store, export_repo(store, REPO))
    assert [pr.number for pr in insights.prs("other/repo")] == [5]


def test_import_retires_cached_derivations(store: Store) -> None:
    insights = InsightsStore(store)
    seed(insights)
    before = insights.data_version(REPO)
    import_repo(store, export_repo(store, REPO))
    assert insights.data_version(REPO) > before


def test_the_file_names_the_repository(store: Store, tmp_path: Path) -> None:
    """Import accepts any owner/name — the file is the authority, so a slice can
    land in a config that never mentions the repository."""
    seed(InsightsStore(store))
    blob = export_repo(store, REPO)
    with Store(tmp_path / "other.db") as other:
        assert import_repo(other, blob) == REPO


def test_wrong_magic_wrong_version_and_junk_are_rejected(store: Store) -> None:
    seed(InsightsStore(store))
    blob = export_repo(store, REPO)
    with pytest.raises(TransferError):
        import_repo(store, b"PKZIP" + blob)
    with pytest.raises(TransferError):
        import_repo(store, MAGIC + b"insights-v0\n" + blob[blob.find(b"\n") + 1 :])
    with pytest.raises(TransferError):
        import_repo(store, MAGIC + VERSION + b"\n" + b"not zstd at all")


def test_a_rejected_import_changes_nothing(store: Store) -> None:
    insights = InsightsStore(store)
    seed(insights)
    before = slice_of(store, REPO)
    with pytest.raises(TransferError):
        import_repo(store, MAGIC + VERSION + b"\n" + b"garbage")
    assert slice_of(store, REPO) == before


def test_export_rejects_a_name_that_is_not_a_repository(store: Store) -> None:
    with pytest.raises(TransferError):
        export_repo(store, "no-slash-here")
