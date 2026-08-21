"""The two Data management erasures.

Each one is whole: every row of every table it owns, and not a row of anything
else. These tests hold both halves of that — what goes and what stays — because
a partial erase is the failure that would look like a success.
"""

from __future__ import annotations

from pathlib import Path

from conftest import at, ev, pr

from oss_dashboard.config import Config
from oss_dashboard.erase import (
    DASHBOARD_TABLES,
    INSIGHTS_TABLES,
    KEPT_TABLES,
    erase_dashboard_data,
    erase_insights_data,
)
from oss_dashboard.events import EventKind, ItemState, RepoKind
from oss_dashboard.insights.derivation import DerivationKey, Derivations
from oss_dashboard.insights.models import (
    EventKind as TimelineKind,
)
from oss_dashboard.insights.models import (
    PrSnapshot,
    PrState,
    RepoFetchState,
    Rule,
    TimelineEvent,
)
from oss_dashboard.insights.store import InsightsStore
from oss_dashboard.runs import RunKind, RunRecord
from oss_dashboard.service import Service
from oss_dashboard.store import Store

REPO = "gfx-rs/wgpu"


def count(store: Store, table: str) -> int:
    row = store.connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
    return int(row["n"])


def counts(store: Store, tables: tuple[str, ...]) -> dict[str, int]:
    return {table: count(store, table) for table in tables}


def seed_dashboard(service: Service) -> str:
    """Items, events of both kinds, a run record, and fetch state."""
    store = service.store
    identity = store.ensure_item(pr(1))
    store.append(
        ev(identity, EventKind.REVIEW_REQUESTED, at(hours=1), actor="someone")
    )
    service.mark_done(identity.item_id, now=at(hours=2))
    service.snooze(identity.item_id, at(days=40), now=at(hours=3))
    service.set_reminder(identity.item_id, at(days=41), now=at(hours=4))
    service.add_manual_item("write the release notes", now=at(hours=5))
    store.record_run(
        RunRecord(
            run_id="run-1",
            kind=RunKind.REFRESH,
            started_at=at(hours=6),
            finished_at=at(hours=6, minutes=1),
            seq_from=0,
            seq_to=store.max_event_seq(),
            event_seqs=(),
        )
    )
    store.set_fetch_state("repo:gfx-rs/wgpu:issues:watermark", at(hours=6).isoformat())
    store.set_fetch_state("notifications:since", at(hours=6).isoformat())
    store.record_rate_limit(4800, 5000, at(hours=7))
    return identity.item_id


def seed_insights(store: Store) -> InsightsStore:
    """A snapshot, its timeline, a fetch record, and a permission cache row."""
    insights = InsightsStore(store)
    insights.upsert_pr(
        REPO,
        PrSnapshot(
            number=7,
            node_id="PR_7",
            title="mipmap generation",
            author="quartzvale",
            author_association="CONTRIBUTOR",
            state=PrState.OPEN,
            is_draft=False,
            created_at=at(days=-10),
            updated_at=at(days=-1),
            closed_at=None,
            merged_at=None,
            assignees=("cwfitzgerald",),
        ),
    )
    insights.replace_events(
        REPO,
        7,
        [
            TimelineEvent(
                key="c7",
                number=7,
                kind=TimelineKind.COMMENT,
                actor="cwfitzgerald",
                actor_association="MEMBER",
                review_state=None,
                subject=None,
                occurred_at=at(days=-5),
            )
        ],
    )
    insights.set_repo_state(
        REPO,
        RepoFetchState(
            last_refreshed_at=at(hours=1),
            watermark=at(hours=1),
            resume_cursor="Y3Vyc29y",
            backfill_done=True,
            has_push_access=True,
        ),
    )
    insights.set_permissions(REPO, {"cwfitzgerald": "admin"}, at(hours=1))
    return insights


# --- scope --------------------------------------------------------------------


def test_erasing_the_insights_data_empties_every_insights_table(
    service: Service,
) -> None:
    store = service.store
    seed_dashboard(service)
    seed_insights(store)
    assert all(n > 0 for n in counts(store, INSIGHTS_TABLES).values())
    before = counts(store, DASHBOARD_TABLES)

    erase_insights_data(store)

    assert counts(store, INSIGHTS_TABLES) == dict.fromkeys(INSIGHTS_TABLES, 0)
    # Nothing out of scope: the dashboard's own tables are untouched, and so is
    # the rate-limit reading, which belongs to the token rather than to a store.
    assert counts(store, DASHBOARD_TABLES) == before
    assert count(store, "rate_limit_observation") == 1


def test_erasing_the_dashboard_data_empties_the_log_the_runs_and_the_cache(
    service: Service,
) -> None:
    store = service.store
    seed_dashboard(service)
    seed_insights(store)
    before = counts(store, INSIGHTS_TABLES)

    erase_dashboard_data(store)

    assert counts(store, DASHBOARD_TABLES) == dict.fromkeys(DASHBOARD_TABLES, 0)
    assert counts(store, INSIGHTS_TABLES) == before
    assert count(store, "rate_limit_observation") == 1


def test_every_table_belongs_to_an_erasure_or_is_deliberately_kept(
    store: Store,
) -> None:
    """A table added later has to be assigned, not forgotten. Both lists plus
    the kept ones account for the whole schema."""
    rows = store.connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
        " AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    assert {row["name"] for row in rows} == {
        *INSIGHTS_TABLES,
        *DASHBOARD_TABLES,
        *KEPT_TABLES,
    }


# --- what an erase leaves behind ----------------------------------------------


def test_after_a_dashboard_erase_the_list_is_empty_and_the_next_refresh_is_first(
    service: Service,
) -> None:
    seed_dashboard(service)
    store = service.store
    assert service.projections(at(days=30))
    assert store.get_fetch_state("notifications:since") is not None

    erase_dashboard_data(store)

    assert service.projections(at(days=30)) == []
    assert store.item_count() == 0
    assert store.event_count() == 0
    assert store.run_count() == 0
    # No watermark and no cursor: every source starts where a first refresh does.
    assert store.get_fetch_state("notifications:since") is None
    assert store.get_fetch_state("repo:gfx-rs/wgpu:issues:watermark") is None
    assert service.due_snoozes(at(days=45)) == []
    assert service.due_reminders(at(days=45)) == []
    assert service.next_wake_at(at(days=30)) is None


def test_after_an_insights_erase_the_repository_reads_as_new(store: Store) -> None:
    insights = seed_insights(store)

    erase_insights_data(store)

    assert insights.prs(REPO) == []
    assert insights.events(REPO) == []
    assert insights.permissions(REPO) == {}
    assert insights.skipped_count(REPO) == 0
    assert insights.pr_count(REPO) == 0
    assert insights.stored_totals() == (0, 0)
    # No cursor and no watermark, so the next press is a first backfill.
    assert insights.repo_state(REPO) is None


def test_both_erasures_are_idempotent(service: Service) -> None:
    store = service.store
    seed_dashboard(service)
    seed_insights(store)

    for _ in range(2):
        erase_insights_data(store)
        erase_dashboard_data(store)

    assert counts(store, INSIGHTS_TABLES) == dict.fromkeys(INSIGHTS_TABLES, 0)
    assert counts(store, DASHBOARD_TABLES) == dict.fromkeys(DASHBOARD_TABLES, 0)


def test_an_erase_deletes_rows_and_keeps_the_schema(service: Service) -> None:
    """Rows, never tables: the migrations stand and the store goes on working."""
    store = service.store
    applied = store.applied_migrations()
    seed_dashboard(service)
    seed_insights(store)

    erase_insights_data(store)
    erase_dashboard_data(store)

    assert store.applied_migrations() == applied
    assert store.pending_migrations() == []
    # And it still takes writes, from an empty log forward.
    added = service.add_manual_item("after the erase", now=at(days=31))
    assert added.state is ItemState.ACTIVE
    assert store.event_count() == 1
    insights = InsightsStore(store)
    seed_insights(store)
    assert len(insights.prs(REPO)) == 1


# --- derived state held in this process ---------------------------------------


def test_an_insights_erase_retires_a_derivation_over_a_repository_only_read(
    store: Store,
) -> None:
    """A write bumps its own repository; an erase has to reach one this process
    has only ever read, or a cached trace outlives the rows it came from."""
    fresh = InsightsStore(store)
    seed_insights(store)
    # A restart over rows already stored: nothing has been written in this
    # process, so every repository stands at its opening version.
    fresh._versions.clear()
    version = fresh.data_version(REPO)
    derivations = Derivations()
    key = DerivationKey(REPO, Rule.ASSIGNEE, version)
    derivations.put(key, ())

    erase_insights_data(store)

    assert fresh.data_version(REPO) != version
    assert derivations.get(DerivationKey(REPO, Rule.ASSIGNEE, version)) is not None
    assert derivations.get(
        DerivationKey(REPO, Rule.ASSIGNEE, fresh.data_version(REPO))
    ) is None


def test_the_derivation_cache_can_be_thrown_away_whole() -> None:
    derivations = Derivations()
    key = DerivationKey(REPO, Rule.ASSIGNEE, 3)
    derivations.put(key, ())
    derivations.clear()
    assert derivations.get(key) is None


# --- the ban this is the exception to -----------------------------------------

SRC = Path(__file__).parents[1] / "src" / "oss_dashboard"

#: Where a `DELETE` may appear. `erase.py` holds the two erasures; the insights
#: store owns the scoped replacements its own rebuildable cache is made of, and
#: an import replaces one repository's slice of that same cache wholesale.
DELETE_ALLOWED = {"erase.py", "insights/store.py", "insights/transfer.py"}


def test_the_erasures_are_the_only_deletes_outside_the_insights_store() -> None:
    offenders = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "DELETE FROM" in path.read_text(encoding="utf-8").upper()
        and str(path.relative_to(SRC)) not in DELETE_ALLOWED
    )
    assert offenders == []


def test_nothing_drops_a_table() -> None:
    """An erase empties tables. Losing the schema would lose the migrations with
    it, and a `DROP` is how that happens by accident."""
    for path in SRC.rglob("*.py"):
        assert "DROP TABLE" not in path.read_text(encoding="utf-8").upper()


def test_only_the_two_settings_routes_call_an_erasure() -> None:
    """Nothing automatic may reach these. The routes are the one caller, so a
    refresh, a timer, a migration or a doctor check cannot erase anything."""
    callers = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if path.name != "erase.py"
        and "erase_dashboard_data" in path.read_text(encoding="utf-8")
    )
    assert callers == ["web/routes.py"]


# --- the settings file is not data --------------------------------------------


def test_neither_erasure_touches_the_settings_file(
    tmp_path: Path, service: Service
) -> None:
    path = tmp_path / "config.toml"
    path.write_text("# a hand-written comment\nschema_version = 1\n", encoding="utf-8")
    config = Config.load(path)
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED, make_default=True)
    config.save()
    before = path.read_text(encoding="utf-8")

    seed_dashboard(service)
    seed_insights(service.store)
    erase_insights_data(service.store)
    erase_dashboard_data(service.store)

    assert path.read_text(encoding="utf-8") == before
    reread = Config.load(path)
    assert [repo.full_name for repo in reread.repositories] == ["gfx-rs/wgpu"]


def test_the_erase_module_contacts_nothing() -> None:
    """Local deletes: nothing the module imports can reach GitHub."""
    imports = [
        line.strip()
        for line in (SRC / "erase.py").read_text(encoding="utf-8").splitlines()
        if line.startswith(("import ", "from "))
    ]
    assert imports == [
        "from __future__ import annotations",
        "from collections.abc import Iterable",
        "from .insights.store import InsightsStore",
        "from .store import Store",
    ]
