from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

import fake_github as fake
import pytest

from oss_dashboard.bus import Bus, Message
from oss_dashboard.config import Config
from oss_dashboard.events import (
    AttentionReason,
    Event,
    EventKind,
    ItemIdentity,
    ItemState,
    ItemType,
    RepoKind,
    ReviewDecision,
)
from oss_dashboard.github.client import GitHubClient
from oss_dashboard.github.fetch_state import (
    WATERMARK_MARGIN,
    FetchState,
    item_node_id_key,
    item_timeline_since_key,
    item_type_key,
    notifications_etag_key,
    notifications_since_key,
    repo_backfill_cursor_key,
    repo_watermark_key,
    search_backfill_before_key,
)
from oss_dashboard.github.queries import (
    FORCE_PUSH_ITEM_TYPES,
    FORCE_PUSH_PAGE_SIZE,
    PULL_REQUEST_BATCH_ITEM_TYPES,
    PULL_REQUEST_TIMELINE_ITEM_TYPES,
    REPO_PULL_REQUESTS,
    RESOLVE_ITEM,
    SEARCH_ISSUES,
    TIMELINE_PAGE_SIZE,
    TIMELINE_PULL_REQUESTS,
)
from oss_dashboard.github.refresh import NODES_BATCH_SIZE, fetch_batch, run_refresh
from oss_dashboard.github.sources import (
    SOURCE_EXCLUSIVE_PULLS,
    SOURCE_NOTIFICATIONS,
    Trigger,
    exclusive_pulls_source,
)
from oss_dashboard.github.translate import timeline_moment
from oss_dashboard.routing import GitHubRef
from oss_dashboard.runs import RunCollector
from oss_dashboard.service import Service
from oss_dashboard.store import Store

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
VIEWER = fake.VIEWER
SOLO = ("connorf", "solo")


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.store = Store(tmp_path / "data.db")
        self.config = Config.defaults()
        self.config.add_repository(
            "connorf", "solo", RepoKind.EXCLUSIVE, make_default=True
        )
        self.bus = Bus()
        self.messages = self.bus.subscribe()
        #: Settable, so a test can put two refreshes on either side of an action.
        self.now = NOW
        self.service = Service(
            self.store, self.config, self.bus, clock=lambda: self.now
        )
        self.transport = fake.FakeTransport()
        self.client = GitHubClient(self.transport)
        self.fetch_state = FetchState(self.store)

    def refresh(self):
        return asyncio.run(run_refresh(self.service, self.client))

    def drain(self) -> list[Message]:
        out: list[Message] = []
        while True:
            try:
                out.append(self.messages._queue.get_nowait())
            except asyncio.QueueEmpty:
                return [m for m in out if m is not None]

    def close(self) -> None:
        self.store.close()


@pytest.fixture
def harness(tmp_path: Path):
    built = Harness(tmp_path)
    yield built
    built.close()


def with_one_pull_request(harness: Harness, **kwargs) -> None:
    """One open PR in the exclusive repo, visible to the bulk sweep."""
    node_id = "PR1"
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id=node_id, **kwargs)]}
    ]
    harness.transport.nodes[node_id] = fake.pull_request(
        1, node_id=node_id, timeline=(fake.comment("IC_1", author="someone"),), **kwargs
    )


# --- the happy path ----------------------------------------------------------


def test_a_refresh_records_what_it_saw(harness: Harness) -> None:
    with_one_pull_request(harness)
    result = harness.refresh()

    assert result.ok, result.error
    assert result.viewer == VIEWER
    assert result.items_recorded == 1
    assert harness.store.item_count() == 1

    kinds = {event.kind for event in harness.store.events_for("gh:connorf/solo#1")}
    assert EventKind.ITEM_CREATED in kinds
    assert EventKind.COMMENT in kinds


def test_a_refresh_hands_every_event_it_wrote_to_the_run_collector(
    harness: Harness,
) -> None:
    """What the Log page shows against a run comes from this, so the plumbing
    has to reach all the way down from the caller to `record_observed`."""
    with_one_pull_request(harness)
    collector = RunCollector()

    result = asyncio.run(
        run_refresh(harness.service, harness.client, collector=collector)
    )

    assert result.ok, result.error
    written = {
        event.seq
        for event in harness.store.events_for("gh:connorf/solo#1")
        if event.seq is not None
    }
    assert collector.seqs
    assert set(collector.seqs) == written

    # Repeating it writes nothing, so the second run claims nothing.
    again = RunCollector()
    asyncio.run(run_refresh(harness.service, harness.client, collector=again))
    assert again.seqs == ()


def test_a_second_identical_refresh_changes_nothing(harness: Harness) -> None:
    with_one_pull_request(harness)
    harness.refresh()
    after_first = harness.store.event_count()

    second = harness.refresh()

    assert second.ok, second.error
    assert harness.store.event_count() == after_first


def test_every_document_that_carries_a_pull_request_asks_what_it_draws() -> None:
    """The badge and the draft icon are GitHub's own `reviewDecision` and
    `isDraft`. A pull request that arrives without them draws as neither, so
    every document that can carry one has to ask — the single-item resolve
    behind the add field included."""
    for document in (
        REPO_PULL_REQUESTS,
        SEARCH_ISSUES,
        RESOLVE_ITEM,
        TIMELINE_PULL_REQUESTS,
    ):
        assert "reviewDecision" in document
        assert "isDraft" in document


def test_a_refresh_records_the_review_decision_and_repeating_writes_nothing(
    harness: Harness,
) -> None:
    """It rides on the metadata observation the refresh already writes, so the
    second press of an unchanged pull request appends no row."""
    with_one_pull_request(harness, review_decision="APPROVED")
    harness.refresh()
    after_first = harness.store.event_count()

    assert (
        harness.service.projection("gh:connorf/solo#1").review_decision
        is ReviewDecision.APPROVED
    )

    harness.refresh()
    assert harness.store.event_count() == after_first
    assert (
        harness.service.projection("gh:connorf/solo#1").review_decision
        is ReviewDecision.APPROVED
    )


def test_a_decision_that_changed_is_one_new_event_and_the_projection_follows(
    harness: Harness,
) -> None:
    """Deciding again moves the item's `updatedAt`, which keys one new metadata
    observation. The latest one wins, and nothing earlier is rewritten."""
    with_one_pull_request(harness, review_decision="APPROVED")
    harness.refresh()
    after_first = harness.store.event_count()

    with_one_pull_request(
        harness,
        review_decision="CHANGES_REQUESTED",
        updated_at="2026-03-09T12:00:00Z",
    )
    harness.refresh()

    assert harness.store.event_count() == after_first + 1
    assert (
        harness.service.projection("gh:connorf/solo#1").review_decision
        is ReviewDecision.CHANGES_REQUESTED
    )


def test_a_refresh_records_a_draft_and_repeating_writes_nothing(
    harness: Harness,
) -> None:
    """Draft rides on the metadata observation the refresh already writes, so a
    second press of an unchanged draft appends no row."""
    with_one_pull_request(harness, is_draft=True)
    harness.refresh()
    after_first = harness.store.event_count()

    assert harness.service.projection("gh:connorf/solo#1").is_draft is True

    harness.refresh()
    assert harness.store.event_count() == after_first
    assert harness.service.projection("gh:connorf/solo#1").is_draft is True


def test_a_draft_marked_ready_is_one_new_event_and_the_projection_follows(
    harness: Harness,
) -> None:
    """Marking a draft ready moves its `updatedAt`, which keys one new metadata
    observation. The latest one wins."""
    with_one_pull_request(harness, is_draft=True)
    harness.refresh()
    after_first = harness.store.event_count()

    with_one_pull_request(harness, is_draft=False, updated_at="2026-03-09T12:00:00Z")
    harness.refresh()

    assert harness.store.event_count() == after_first + 1
    assert harness.service.projection("gh:connorf/solo#1").is_draft is False


def test_nothing_is_ever_sent_but_a_get(harness: Harness) -> None:
    with_one_pull_request(harness)
    harness.refresh()
    assert harness.transport.rest_calls  # the fake asserts the method itself


def test_the_transport_refuses_to_write(harness: Harness) -> None:
    from oss_dashboard.github.client import GitHubKitTransport, WriteAttempted

    transport = GitHubKitTransport("unused", github=object())
    with pytest.raises(WriteAttempted):
        asyncio.run(transport.rest("PATCH", "/notifications/threads/1"))


def test_a_truncated_search_is_never_silent(harness: Harness) -> None:
    from oss_dashboard.github.sources import SEARCH_ASSIGNED, assigned_source

    harness.transport.searches[SEARCH_ASSIGNED] = {"issueCount": 4321, "nodes": []}
    result = asyncio.run(assigned_source(harness.client))

    assert result.ok
    assert any("4321" in warning for warning in result.warnings)


def test_a_search_that_gives_up_part_way_is_not_a_success(harness: Harness) -> None:
    from oss_dashboard.github.sources import SEARCH_ASSIGNED, assigned_source

    harness.transport.searches[SEARCH_ASSIGNED] = {
        "issueCount": 2,
        "nodes": [fake.pull_request(9, node_id="PR9")],
        "pageInfo": {"hasNextPage": True, "endCursor": None},
    }

    result = asyncio.run(assigned_source(harness.client))

    assert result.incomplete and not result.ok
    assert any("cursor" in warning for warning in result.warnings)
    assert [t.node_id for t in result.triggers] == ["PR9"]  # what it read stands


def test_a_search_stopped_by_githubs_own_limit_says_so(
    harness: Harness, monkeypatch
) -> None:
    """Running out of results GitHub will hand over is the one exit that used to
    leave the loop without a word. `issueCount` is capped too, so it cannot be
    relied on to notice."""
    from oss_dashboard.github.sources import SEARCH_ASSIGNED, assigned_source

    monkeypatch.setattr("oss_dashboard.github.sources.SEARCH_RESULT_CAP", 50)
    harness.transport.searches[SEARCH_ASSIGNED] = {
        "issueCount": 50,
        "nodes": [fake.pull_request(9, node_id="PR9")],
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
    }

    result = asyncio.run(assigned_source(harness.client))

    assert result.incomplete and not result.ok
    assert any("limit" in warning for warning in result.warnings)
    assert [t.node_id for t in result.triggers] == ["PR9"]


def test_a_capped_search_continues_with_older_matches(
    harness: Harness, monkeypatch
) -> None:
    from oss_dashboard.github.sources import SEARCH_ASSIGNED, assigned_source

    monkeypatch.setattr("oss_dashboard.github.sources.SEARCH_RESULT_CAP", 50)
    first = fake.pull_request(
        9, node_id="PR9", updated_at="2026-03-09T12:00:00Z"
    )
    harness.transport.searches[SEARCH_ASSIGNED] = {
        "issueCount": 51,
        "nodes": [first],
        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
    }

    result = asyncio.run(assigned_source(harness.client, harness.fetch_state))
    key = search_backfill_before_key("assigned")
    assert result.watermarks[key] == "2026-03-09T12:00:00+00:00"
    for stored, value in result.watermarks.items():
        harness.fetch_state.set(stored, value)

    continued = f"{SEARCH_ASSIGNED} updated:<=2026-03-09T12:00:00Z"
    harness.transport.searches[continued] = {
        "issueCount": 1,
        "nodes": [
            fake.pull_request(
                2, node_id="PR2", updated_at="2025-01-01T12:00:00Z"
            )
        ],
    }
    result = asyncio.run(assigned_source(harness.client, harness.fetch_state))

    assert [trigger.node_id for trigger in result.triggers] == ["PR2"]
    assert result.watermarks[key] == ""
    assert any(call[1].get("q") == continued for call in harness.transport.graphql_calls)


def test_items_seen_counts_items_not_sources_that_named_them(
    harness: Harness,
) -> None:
    """Overlapping sources is the normal case: one pull request is named by the
    sweep, by its notification and by the tracked source. Summing the sources
    reports it three times."""
    with_one_pull_request(harness)
    harness.transport.notifications = [fake.notification(number=1)]

    result = harness.refresh()

    assert result.ok, result.error
    assert sum(outcome.count for outcome in result.sources) > 1
    assert result.items_seen == 1
    assert result.items_recorded == 1


# --- notifications -----------------------------------------------------------


def test_a_team_mention_becomes_a_mention_on_the_item(harness: Harness) -> None:
    harness.transport.notifications = [
        fake.notification(
            thread_id="77",
            reason="team_mention",
            subject_type="Issue",
            number=4,
            updated_at="2026-03-09T10:00:00Z",
        )
    ]
    node = fake.issue(4, node_id="I4")
    harness.transport.by_number[("connorf", "solo", 4)] = node
    harness.transport.nodes["I4"] = fake.issue(4, node_id="I4", timeline=())

    result = harness.refresh()
    assert result.ok, result.error

    events = harness.store.events_for("gh:connorf/solo#4")
    mention = next(e for e in events if e.kind is EventKind.MENTIONED)
    assert mention.payload["via"] == "team"
    assert mention.occurred_at == datetime(2026, 3, 9, 10, 0, tzinfo=timezone.utc)


def test_a_notification_names_a_pull_request_by_its_plural_url(
    harness: Harness,
) -> None:
    harness.transport.notifications = [
        fake.notification(reason="comment", subject_type="PullRequest", number=1)
    ]
    with_one_pull_request(harness)
    harness.refresh()

    stored = harness.store.get_item("gh:connorf/solo#1")
    assert stored is not None
    assert stored.item_type is ItemType.PR


def _team_mention_thread(harness: Harness, when: str) -> None:
    harness.transport.notifications = [
        fake.notification(
            thread_id="77",
            reason="team_mention",
            subject_type="Issue",
            number=4,
            updated_at=when,
        )
    ]


def _mentions(harness: Harness) -> list:
    return [
        event
        for event in harness.store.events_for("gh:connorf/solo#4")
        if event.kind is EventKind.MENTIONED
    ]


def test_re_reading_an_unmoved_team_mention_thread_records_nothing(
    harness: Harness,
) -> None:
    """The key is the thread and its `updated_at`, and a thread nothing touched
    comes back with the same one — so a repeated refresh adds no event. This is
    also why the `since` watermark keeps existing logs from re-firing in bulk:
    an unchanged thread is not even returned."""
    harness.transport.by_number[("connorf", "solo", 4)] = fake.issue(4, node_id="I4")
    harness.transport.nodes["I4"] = fake.issue(4, node_id="I4", timeline=())

    _team_mention_thread(harness, "2026-03-09T10:00:00Z")
    assert harness.refresh().ok
    assert harness.refresh().ok

    mentions = _mentions(harness)
    assert len(mentions) == 1
    assert mentions[0].occurred_at == datetime(2026, 3, 9, 10, 0, tzinfo=timezone.utc)


def test_later_activity_on_a_team_mention_thread_does_not_rearm(
    harness: Harness,
) -> None:
    harness.transport.by_number[("connorf", "solo", 4)] = fake.issue(4, node_id="I4")
    harness.transport.nodes["I4"] = fake.issue(4, node_id="I4", timeline=())

    _team_mention_thread(harness, "2026-03-09T10:00:00Z")
    assert harness.refresh().ok
    _team_mention_thread(harness, "2026-03-09T18:00:00Z")
    assert harness.refresh().ok

    assert [event.occurred_at for event in _mentions(harness)] == [
        datetime(2026, 3, 9, 10, 0, tzinfo=timezone.utc),
    ]


def test_an_old_team_mention_key_does_not_rearm_after_upgrade(
    harness: Harness,
) -> None:
    identity = ItemIdentity.for_github("connorf", "solo", 4, ItemType.ISSUE)
    harness.store.ensure_item(identity)
    harness.store.append(
        Event(
            item_id=identity.item_id,
            kind=EventKind.MENTIONED,
            occurred_at=datetime(2026, 3, 9, 10, 0, tzinfo=timezone.utc),
            natural_key="github.mentioned:team_mention:77:old-timestamp",
            payload={"via": "team", "thread_id": "77"},
        )
    )
    harness.transport.by_number[("connorf", "solo", 4)] = fake.issue(
        4, node_id="I4"
    )
    harness.transport.nodes["I4"] = fake.issue(4, node_id="I4", timeline=())
    _team_mention_thread(harness, "2026-03-09T18:00:00Z")

    assert harness.refresh().ok
    assert len(_mentions(harness)) == 1


def test_a_truncated_notification_walk_advances_no_watermark(
    harness: Harness,
) -> None:
    harness.transport.notifications = [
        fake.notification(thread_id=str(index), number=1) for index in range(50)
    ]
    harness.transport.notifications_bad_page = 2
    with_one_pull_request(harness)

    result = harness.refresh()

    notifications = next(
        outcome for outcome in result.sources if outcome.name == SOURCE_NOTIFICATIONS
    )
    assert notifications.incomplete and not notifications.ok
    assert any("page 2" in warning for warning in result.warnings)
    # Neither watermark moves: `since` would step over the unread rest of the
    # window, and the ETag would make the next refresh a 304 across the gap.
    assert harness.fetch_state.get(notifications_since_key()) is None
    assert harness.fetch_state.get(notifications_etag_key()) is None
    # The sweep that did finish is not made to pay for it.
    assert harness.fetch_state.get(repo_watermark_key(*SOLO, "pulls")) is not None


def test_an_unchanged_inbox_costs_nothing(harness: Harness) -> None:
    harness.transport.notifications_status = 304
    result = harness.refresh()

    assert result.ok, result.error
    notifications = next(
        outcome for outcome in result.sources if outcome.name == SOURCE_NOTIFICATIONS
    )
    assert notifications.ok and notifications.count == 0
    assert harness.fetch_state.get(notifications_since_key()) is None


# --- watermarks --------------------------------------------------------------


def test_the_bulk_walk_stops_at_the_watermark(harness: Harness) -> None:
    harness.fetch_state.set_time(
        repo_watermark_key(*SOLO, "pulls"),
        datetime(2026, 3, 5, tzinfo=timezone.utc),
    )
    harness.transport.repo_pulls[SOLO] = [
        {
            "nodes": [
                fake.pull_request(3, node_id="PR3", updated_at="2026-03-08T00:00:00Z"),
                fake.pull_request(2, node_id="PR2", updated_at="2026-03-06T00:00:00Z"),
                fake.pull_request(1, node_id="PR1", updated_at="2026-03-01T00:00:00Z"),
            ],
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        },
        {"nodes": [fake.pull_request(0, node_id="PR0", updated_at="2026-02-01T00:00:00Z")]},
    ]

    result = asyncio.run(
        exclusive_pulls_source(harness.client, harness.config, harness.fetch_state)
    )

    assert [t.node_id for t in result.triggers] == ["PR3", "PR2"]
    assert result.watermarks[repo_watermark_key(*SOLO, "pulls")].startswith(
        "2026-03-08"
    )
    pull_queries = [
        call for call in harness.transport.graphql_calls if "pullRequests(" in call[0]
    ]
    assert len(pull_queries) == 1  # the second page is never asked for


def test_an_item_sharing_the_watermarks_second_is_still_read(
    harness: Harness,
) -> None:
    """GitHub timestamps are whole seconds, so several items can carry the
    watermark's own instant and be split across pages. Stopping *at* it drops
    every one after the first."""
    boundary = "2026-03-05T00:00:00Z"
    harness.fetch_state.set_time(
        repo_watermark_key(*SOLO, "pulls"), datetime(2026, 3, 5, tzinfo=timezone.utc)
    )
    harness.transport.repo_pulls[SOLO] = [
        {
            "nodes": [
                fake.pull_request(3, node_id="PR3", updated_at="2026-03-08T00:00:00Z"),
                fake.pull_request(2, node_id="PR2", updated_at=boundary),
            ],
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
        },
        {
            "nodes": [
                fake.pull_request(1, node_id="PR1", updated_at=boundary),
                fake.pull_request(0, node_id="PR0", updated_at="2026-03-04T00:00:00Z"),
            ]
        },
    ]

    result = asyncio.run(
        exclusive_pulls_source(harness.client, harness.config, harness.fetch_state)
    )

    assert result.ok
    assert [t.node_id for t in result.triggers] == ["PR3", "PR2", "PR1"]


def test_a_backfill_watermark_is_when_it_started_not_the_newest_item(
    harness: Harness, monkeypatch
) -> None:
    """The newest *open* item can be years old. A watermark there would make the
    next walk — which also asks for closed and merged — import every item closed
    since, which is a great deal of history the design never asked for."""
    begun = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("oss_dashboard.github.sources.utcnow", lambda: begun)
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1", updated_at="2024-01-01T00:00:00Z")]}
    ]

    result = asyncio.run(
        exclusive_pulls_source(harness.client, harness.config, harness.fetch_state)
    )

    assert result.ok
    assert result.watermarks[repo_watermark_key(*SOLO, "pulls")] == begun.isoformat()


def _apply(fetch_state: FetchState, result) -> None:
    """What a refresh that got through does with the watermarks a source earned."""
    for key, value in result.watermarks.items():
        fetch_state.set(key, value)


def test_a_backfill_that_runs_out_of_pages_carries_on_next_time(
    harness: Harness, monkeypatch
) -> None:
    """The page budget is per refresh, not a limit on the backfill: each run
    resumes where the last one stopped, so every run covers new ground and the
    import finishes instead of re-reading page one for ever."""
    begun = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("oss_dashboard.github.sources.utcnow", lambda: begun)
    monkeypatch.setattr("oss_dashboard.github.sources._BULK_MAX_PAGES", 1)
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(number, node_id=f"PR{number}")]}
        for number in (1, 2, 3)
    ]
    cursor_key = repo_backfill_cursor_key(*SOLO, "pulls")
    watermark_key = repo_watermark_key(*SOLO, "pulls")

    seen: list[str] = []
    for expected_cursor in ("c1", "c2", ""):
        result = asyncio.run(
            exclusive_pulls_source(harness.client, harness.config, harness.fetch_state)
        )
        seen += [trigger.node_id for trigger in result.triggers]
        _apply(harness.fetch_state, result)
        assert harness.fetch_state.get(cursor_key) == expected_cursor

    # Every page read exactly once, and no page read twice.
    assert seen == ["PR1", "PR2", "PR3"]
    # Only the run that finished writes the watermark, and it writes the instant
    # the backfill began, so anything that moved while it ran is newer than it.
    assert harness.fetch_state.get(watermark_key) == begun.isoformat()


def test_a_truncated_repository_walk_advances_no_watermark(harness: Harness) -> None:
    harness.transport.repo_pulls[SOLO] = [
        {
            "nodes": [fake.pull_request(3, node_id="PR3")],
            "pageInfo": {"hasNextPage": True, "endCursor": None},
        }
    ]
    harness.transport.nodes["PR3"] = fake.pull_request(3, node_id="PR3", timeline=())

    result = harness.refresh()

    pulls = next(
        outcome for outcome in result.sources if outcome.name == SOURCE_EXCLUSIVE_PULLS
    )
    assert pulls.incomplete and not pulls.ok
    assert any("cursor" in warning for warning in result.warnings)
    assert harness.fetch_state.get(repo_watermark_key(*SOLO, "pulls")) is None
    # What it did read is still recorded; only the claim of how far it read is
    # withheld.
    assert harness.store.get_item("gh:connorf/solo#3") is not None


def test_one_repos_truncation_leaves_another_repos_watermark_alone(
    harness: Harness,
) -> None:
    harness.config.add_repository("connorf", "other", RepoKind.EXCLUSIVE)
    harness.transport.repo_pulls[SOLO] = [
        {
            "nodes": [fake.pull_request(3, node_id="PR3")],
            "pageInfo": {"hasNextPage": True, "endCursor": None},
        }
    ]
    harness.transport.repo_pulls[("connorf", "other")] = [
        {"nodes": [fake.pull_request(1, node_id="PRO1", owner="connorf", name="other")]}
    ]

    result = asyncio.run(
        exclusive_pulls_source(harness.client, harness.config, harness.fetch_state)
    )

    assert not result.ok
    assert repo_watermark_key(*SOLO, "pulls") not in result.watermarks
    assert repo_watermark_key("connorf", "other", "pulls") in result.watermarks


@pytest.mark.parametrize("how", ["null", "not_found"])
def test_one_unreadable_repo_does_not_silence_the_whole_sweep(
    harness: Harness, how: str
) -> None:
    """A renamed, deleted or newly private exclusive repo used to take the sweep
    down with it: the source raised, so it reported no items and earned no
    watermark for *any* repo, and every other exclusive repo went unswept for as
    long as this one stayed broken."""
    harness.config.add_repository("connorf", "gone", RepoKind.EXCLUSIVE)
    harness.transport.unreadable_repos[("connorf", "gone")] = how
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1")]}
    ]

    result = asyncio.run(
        exclusive_pulls_source(harness.client, harness.config, harness.fetch_state)
    )

    assert not result.ok  # the range it could not read is still said out loud
    assert any("connorf/gone" in warning for warning in result.warnings)
    # The repo that answered is swept, and keeps the watermark it earned.
    assert [trigger.node_id for trigger in result.triggers] == ["PR1"]
    assert repo_watermark_key(*SOLO, "pulls") in result.watermarks
    assert repo_watermark_key("connorf", "gone", "pulls") not in result.watermarks


def test_a_truncated_item_timeline_resumes_at_what_it_read(
    harness: Harness,
) -> None:
    """A walk that gave up part way makes forward progress: the watermark lands
    at the end of the stretch it read, not back where it started and not at the
    item's `updatedAt`, which is the far side of the tail it never got to."""
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1")]}
    ]
    harness.transport.nodes["PR1"] = fake.pull_request(
        1,
        node_id="PR1",
        timeline=(fake.comment("IC_1", author="someone", at="2026-03-01T10:00:00Z"),),
        has_next_page=True,
        end_cursor=None,
    )

    result = harness.refresh()

    assert any("gh:connorf/solo#1" in message for message in result.item_errors)
    assert harness.fetch_state.get_time(
        item_timeline_since_key("gh:connorf/solo#1")
    ) == datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc) - WATERMARK_MARGIN
    kinds = {event.kind for event in harness.store.events_for("gh:connorf/solo#1")}
    assert EventKind.COMMENT in kinds  # the page it did read still counts
    # One item's unread tail is that item's problem, not every source's.
    assert harness.fetch_state.get(repo_watermark_key(*SOLO, "pulls")) is not None


def test_a_closed_items_unread_timeline_holds_the_sources_back(
    harness: Harness,
) -> None:
    """An open item comes back through the tracked source, so its own watermark
    is enough. Nothing names a closed one again, so the sources wait for it."""
    closed = {"state": "CLOSED", "closed_at": "2026-03-02T10:00:00Z"}
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1", **closed)]}
    ]
    harness.transport.nodes["PR1"] = fake.pull_request(
        1,
        node_id="PR1",
        timeline=(fake.comment("IC_1", author="someone"),),
        has_next_page=True,
        end_cursor=None,
        **closed,
    )

    result = harness.refresh()

    assert any("gh:connorf/solo#1" in message for message in result.item_errors)
    assert harness.fetch_state.get(repo_watermark_key(*SOLO, "pulls")) is None


# --- the force-push pair -----------------------------------------------------
#
# A `nodes(ids:)` query asking for force pushes alongside other types, across
# more than one node, comes back with event types missing from every node in it
# — from the middle, with `hasNextPage` still false and no error. A refresh
# cannot detect that, so it asks in two documents and folds the answers back
# together. What is recorded is what one whole document used to record, for
# every arity.


#: Force pushes `_busy_pull_request` scatters through one item's timeline.
_FORCE_PUSHES_PER_ITEM = 4


def _busy_pull_request(number: int, entries: int = 100) -> tuple[str, list[dict]]:
    """One item with a full page of timeline, events scattered through it.

    The force pushes, the close and the reopen are what the co-selection drops,
    and they sit between comments rather than at the end, so losing them leaves
    a timeline that reads as complete. The close and reopen cancel out, so the
    item is still open at the end of the window.
    """
    node_id = f"PR{number}"
    timeline: list[dict] = []
    for index in range(entries):
        at = f"2026-02-{1 + index // 24:02d}T{index % 24:02d}:30:00Z"
        if index % 25 == 24:
            timeline.append(fake.force_pushed(f"HRFP_{number}_{index}", at=at))
        elif index == 40:
            timeline.append(fake.closed(f"CE_{number}", at=at))
        elif index == 41:
            timeline.append(fake.reopened(f"RE_{number}", at=at))
        else:
            timeline.append(fake.comment(f"IC_{number}_{index}", at=at))
    return node_id, timeline


def _register_busy(harness: Harness, numbers: Sequence[int]) -> int:
    """These items, open in the exclusive repo. Returns the force pushes."""
    nodes = []
    expected = 0
    for number in numbers:
        node_id, timeline = _busy_pull_request(number)
        nodes.append(fake.pull_request(number, node_id=node_id))
        harness.transport.nodes[node_id] = fake.pull_request(
            number, node_id=node_id, timeline=tuple(timeline)
        )
        expected += sum(
            1 for e in timeline if e["__typename"] == "HeadRefForcePushedEvent"
        )
    harness.transport.repo_pulls[SOLO] = [{"nodes": nodes}]
    return expected


def _with_busy_pull_requests(harness: Harness, count: int) -> int:
    return _register_busy(harness, range(1, count + 1))


def _pr_triggers(count: int) -> list[Trigger]:
    return [
        Trigger(
            identity=ItemIdentity.for_github("connorf", "solo", number, ItemType.PR),
            node_id=f"PR{number}",
            item_type=ItemType.PR,
        )
        for number in range(1, count + 1)
    ]


def _recorded(harness: Harness, number: int) -> list[tuple]:
    """One item's log, less the in-tool actions, whose keys are
    fresh uuids, and less the row numbers and the wall clock."""
    return [
        (
            event.kind,
            event.occurred_at,
            event.natural_key,
            event.actor,
            event.by_me,
            dict(event.payload),
        )
        for event in harness.store.events_for(f"gh:connorf/solo#{number}")
        if event.kind.is_github
    ]


def _refreshed_alone(at: Path, number: int) -> list[tuple]:
    """One item's log after a refresh that read nothing else. The reference."""
    harness = Harness(at)
    try:
        _register_busy(harness, [number])
        assert harness.refresh().ok
        return _recorded(harness, number)
    finally:
        harness.close()


#: Asked entries a narrow document that selects force pushes was measured whole
#: for against the live API. Past 373 it came back short and said nothing. The
#: count is of entries asked for, not of nodes, and it bounds the documents that
#: select force pushes only.
_MEASURED_FORCE_PUSH_CEILING = 334

#: Asked entries a document that selects no force pushes was measured whole
#: over. That shape has never been measured lossy at any arity, so this is the
#: bound for it rather than `_MEASURED_FORCE_PUSH_CEILING`.
_MEASURED_CLEAN_VOLUME = 2000


def test_the_two_documents_split_the_timeline_between_them() -> None:
    # Asking for a force push alongside anything else costs the document entries
    # of other types, everywhere in it, with nothing in the answer to show it.
    # Neither half may be dropped, so the split has to be exhaustive.
    assert "HEAD_REF_FORCE_PUSHED_EVENT" not in PULL_REQUEST_BATCH_ITEM_TYPES
    assert FORCE_PUSH_ITEM_TYPES == ("HEAD_REF_FORCE_PUSHED_EVENT",)
    assert set(PULL_REQUEST_BATCH_ITEM_TYPES) | set(FORCE_PUSH_ITEM_TYPES) == set(
        PULL_REQUEST_TIMELINE_ITEM_TYPES
    )
    assert "HEAD_REF_FORCE_PUSHED_EVENT" not in TIMELINE_PULL_REQUESTS
    assert "HeadRefForcePushedEvent" not in TIMELINE_PULL_REQUESTS


def test_each_half_of_the_pair_stays_inside_the_bound_that_governs_it() -> None:
    # Two regimes, two bounds. The main half selects no force pushes, so what
    # bounds it is where that shape was measured whole; the companion selects
    # them alone, so the narrow bracket bounds it. Raising either page size
    # without moving these reintroduces truncation nothing in the answer admits
    # to, and a watermark that steps over entries never seen buries them.
    assert NODES_BATCH_SIZE * TIMELINE_PAGE_SIZE <= _MEASURED_CLEAN_VOLUME
    assert NODES_BATCH_SIZE * FORCE_PUSH_PAGE_SIZE <= _MEASURED_FORCE_PUSH_CEILING


def test_asking_for_force_pushes_with_everything_else_still_loses_entries(
    harness: Harness,
) -> None:
    """The combination the split exists to avoid, sent by hand.

    Nothing in the answer admits to the loss: no error, the page says it is the
    last one, and the entries are simply not there. This is why the main
    document may not simply add the type back.
    """
    _with_busy_pull_requests(harness, 12)
    lossy = TIMELINE_PULL_REQUESTS.replace(
        f"itemTypes: [{', '.join(PULL_REQUEST_BATCH_ITEM_TYPES)}]",
        f"itemTypes: [{', '.join(PULL_REQUEST_TIMELINE_ITEM_TYPES)}]",
    )

    data = asyncio.run(
        harness.client.graphql(
            lossy, {"ids": [f"PR{n}" for n in range(1, 13)], "since": None}
        )
    )

    for node in data["nodes"]:
        timeline = node["timelineItems"]
        kinds = {entry["__typename"] for entry in timeline["nodes"]}
        assert len(timeline["nodes"]) < 100
        assert "ReopenedEvent" not in kinds
        assert timeline["pageInfo"]["hasNextPage"] is False


def test_a_batched_read_folds_both_halves_into_one_timeline(
    harness: Harness,
) -> None:
    """The pair, read the way a refresh reads it: one timeline, in order."""
    _with_busy_pull_requests(harness, 12)

    fetched = asyncio.run(
        fetch_batch(harness.client, _pr_triggers(12), ItemType.PR, harness.fetch_state)
    )

    assert len(fetched.items) == 12
    for entry in fetched.items:
        kinds = [node["__typename"] for node in entry.timeline]
        assert entry.abandoned is None and not entry.unpaired
        assert kinds.count("HeadRefForcePushedEvent") == _FORCE_PUSHES_PER_ITEM
        assert kinds.count("ClosedEvent") == 1
        assert kinds.count("ReopenedEvent") == 1
        assert len(entry.timeline) == 100
        moments = [timeline_moment(node) for node in entry.timeline]
        assert moments == sorted(moments)


def test_a_refresh_records_the_force_pushes_of_a_batched_read(
    harness: Harness,
) -> None:
    expected = _with_busy_pull_requests(harness, 12)
    assert expected, "the fake did not register a force push to record"

    result = harness.refresh()

    assert result.ok, result.error
    for number in range(1, 13):
        events = harness.store.events_for(f"gh:connorf/solo#{number}")
        kinds = [event.kind for event in events]
        forced = [e for e in events if e.payload and e.payload.get("force")]
        assert len(forced) == _FORCE_PUSHES_PER_ITEM
        assert all(event.kind is EventKind.PUSHED for event in forced)
        # The state events the co-selection used to take with them, too.
        assert kinds.count(EventKind.REOPENED) == 1
        # Both halves arrived, so every watermark is entitled to move.
        key = item_timeline_since_key(f"gh:connorf/solo#{number}")
        assert harness.fetch_state.get(key) is not None


@pytest.mark.parametrize(
    "population", [1, 3, NODES_BATCH_SIZE, NODES_BATCH_SIZE + 1]
)
def test_what_is_recorded_does_not_depend_on_the_batch_it_was_read_in(
    tmp_path: Path, population: int
) -> None:
    """The point of the pair: chunking is not allowed to change the log.

    Every item of a population is compared against the same item read by itself,
    so the batch of one, the part-full batch, the full batch and — at
    `NODES_BATCH_SIZE + 1` — the remainder chunk of exactly one are all held to
    one answer. It is the last of those that used to differ.
    """
    numbers = list(range(1, population + 1))
    harness = Harness(tmp_path / "batched")
    try:
        _register_busy(harness, numbers)
        assert harness.refresh().ok
        chunk_sizes = {
            len(variables["ids"])
            for _, variables in harness.transport.graphql_calls
            if "ids" in variables and not variables.get("cursor")
        }
        recorded = {number: _recorded(harness, number) for number in numbers}
    finally:
        harness.close()

    assert chunk_sizes == {
        len(numbers[start : start + NODES_BATCH_SIZE])
        for start in range(0, len(numbers), NODES_BATCH_SIZE)
    }
    for number in numbers:
        assert recorded[number] == _refreshed_alone(tmp_path / f"one{number}", number)


def _rebased(harness: Harness, number: int, *, landed: bool) -> dict:
    """One pull request in the exclusive repo, before and after a push.

    Registers the timeline the batched read will answer with and returns the node
    the sweep names it by. Before the push the item is assigned to me and quiet.
    After it, a commit dated a week earlier has landed — a rebase carrying its old
    `committedDate` — and `updatedAt` says when it arrived.
    """
    node_id = f"PR{number}"
    timeline = [
        fake.assigned(f"AE_{number}", assignee=VIEWER, at="2026-03-01T09:00:00Z")
    ]
    updated_at = "2026-03-01T12:00:00Z"
    if landed:
        timeline.append(
            fake.pushed(f"PRC_{number}", author="someone", at="2026-03-02T10:00:00Z")
        )
        updated_at = "2026-03-09T10:00:00Z"
    harness.transport.nodes[node_id] = fake.pull_request(
        number, node_id=node_id, timeline=tuple(timeline), updated_at=updated_at
    )
    return fake.pull_request(number, node_id=node_id, updated_at=updated_at)


def _sweep(harness: Harness, *nodes: dict) -> None:
    """These pull requests, as the incremental sweep of the exclusive repo.

    The repo watermark is seeded, so the sweep is past its backfill and reports
    every item that moved since — which is what lets a second refresh discover a
    pull request the first one never saw.
    """
    harness.fetch_state.set_time(
        repo_watermark_key(*SOLO, "pulls"), datetime(2026, 1, 1, tzinfo=timezone.utc)
    )
    harness.transport.repo_pulls[SOLO] = [{"nodes": list(nodes)}]


def _read_twice_alone(at: Path, number: int) -> list[tuple]:
    """One item's log after two refreshes that read nothing else. The reference
    for an item whose second read is windowed by its own watermark."""
    harness = Harness(at)
    try:
        _sweep(harness, _rebased(harness, number, landed=False))
        assert harness.refresh().ok
        _sweep(harness, _rebased(harness, number, landed=True))
        assert harness.refresh().ok
        return _recorded(harness, number)
    finally:
        harness.close()


def _read_once_alone(at: Path, number: int) -> list[tuple]:
    """One item's log after a single first read of it, by itself."""
    harness = Harness(at)
    try:
        _sweep(harness, _rebased(harness, number, landed=True))
        assert harness.refresh().ok
        return _recorded(harness, number)
    finally:
        harness.close()


def test_a_newcomer_in_the_batch_does_not_redate_its_batch_mates(
    tmp_path: Path,
) -> None:
    """A batch-mate with no history of its own widens the query to a full read,
    because that newcomer needs its whole history and the batch carries one
    `since`. What the other items *record* may not move with it: the window an
    item writes against is its own watermark, not its batch's.

    Item 1 has been read before and item 2 never has, so they share a batch whose
    query carries no `since` at all. Item 1's log has to match the same item read
    twice by itself, and item 2's a first read by itself. Reading the window off
    the batch instead files item 1's rebased commit at its old commit date — a
    week before the push landed, and behind any done pressed in between.
    """
    mixed = Harness(tmp_path / "mixed")
    try:
        _sweep(mixed, _rebased(mixed, 1, landed=False))
        assert mixed.refresh().ok
        _sweep(
            mixed, _rebased(mixed, 1, landed=True), _rebased(mixed, 2, landed=True)
        )
        assert mixed.refresh().ok
        batched = [
            variables
            for query, variables in mixed.transport.graphql_calls
            if "nodes(ids:" in query and not variables.get("cursor")
        ]
        recorded = {number: _recorded(mixed, number) for number in (1, 2)}
    finally:
        mixed.close()

    # The two really did share one batch, and it really did ask for everything.
    assert any(len(v["ids"]) == 2 and v["since"] is None for v in batched)
    assert recorded[1] == _read_twice_alone(tmp_path / "one1", 1)
    assert recorded[2] == _read_once_alone(tmp_path / "one2", 2)


def test_a_continuation_pages_the_document_its_cursor_came_from(
    harness: Harness,
) -> None:
    """A cursor names a position in one filtered connection and nothing else, so
    the page after it is asked for with the same document and the same
    `itemTypes`. One document per arity is what makes that automatic.

    The continuation is set to fail, which is what stops the walk here; the query
    it sent is recorded either way.
    """
    for number in (1, 2):
        _, timeline = _busy_pull_request(number)
        harness.transport.nodes[f"PR{number}"] = fake.pull_request(
            number,
            node_id=f"PR{number}",
            timeline=tuple(timeline),
            has_next_page=True,
            end_cursor="c1",
        )
    harness.transport.fail.add("timeline_page")

    fetched = asyncio.run(
        fetch_batch(harness.client, _pr_triggers(2), ItemType.PR, harness.fetch_state)
    )

    assert all(entry.abandoned for entry in fetched.items)
    continuations = [
        (query, variables)
        for query, variables in harness.transport.graphql_calls
        if variables.get("cursor")
    ]
    assert len(continuations) == 2
    for query, variables in continuations:
        assert query == TIMELINE_PULL_REQUESTS
        assert len(variables["ids"]) == 1


def test_a_companion_that_fails_holds_the_whole_window_back(
    harness: Harness,
) -> None:
    """Half a window is not a window. The force pushes belong among the entries
    that came with them, so a watermark that stepped over them would bury them:
    nothing moves, and the next refresh reads the same window again."""
    _with_busy_pull_requests(harness, 12)
    harness.transport.fail.add("force_pushes")

    result = harness.refresh()

    assert result.ok, result.error
    assert any("force pushes failed" in error for error in result.item_errors)
    for number in range(1, 13):
        key = item_timeline_since_key(f"gh:connorf/solo#{number}")
        assert harness.fetch_state.get(key) is None
        # What the main half read is still recorded; only the claim of how far
        # the read got is withheld.
        assert harness.store.get_item(f"gh:connorf/solo#{number}") is not None

    harness.transport.fail.clear()
    assert harness.refresh().ok
    for number in range(1, 13):
        forced = [
            event
            for event in harness.store.events_for(f"gh:connorf/solo#{number}")
            if event.payload and event.payload.get("force")
        ]
        assert len(forced) == _FORCE_PUSHES_PER_ITEM
        key = item_timeline_since_key(f"gh:connorf/solo#{number}")
        assert harness.fetch_state.get(key) is not None


def test_a_force_push_past_an_abandoned_walk_is_left_for_next_time(
    harness: Harness,
) -> None:
    """The two halves page independently, so the companion can cover more of the
    window than the main half managed. A force push past where the main half
    stopped would carry the watermark over entries this read never saw, so it
    waits with them.
    """
    early = fake.comment("IC_1", at="2026-02-01T00:00:00Z")
    late = fake.force_pushed("HRFP_LATE", at="2026-02-09T00:00:00Z")
    harness.transport.nodes["PR1"] = fake.pull_request(
        1, node_id="PR1", timeline=(early, late), has_next_page=True, end_cursor="c1"
    )
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1")]}
    ]
    harness.transport.fail.add("timeline_page")

    result = harness.refresh()

    assert result.ok, result.error
    events = harness.store.events_for("gh:connorf/solo#1")
    assert not [e for e in events if e.payload and e.payload.get("force")]
    # The resume point is the main half's newest entry, not the companion's.
    assert harness.fetch_state.get_time(
        item_timeline_since_key("gh:connorf/solo#1")
    ) == datetime(2026, 2, 1, tzinfo=timezone.utc) - WATERMARK_MARGIN


def test_a_companion_page_that_fails_holds_the_window_back_too(
    harness: Harness,
) -> None:
    """The overflow walk is the other way the pair can come apart."""
    timeline = [
        fake.force_pushed(f"HRFP_{index}", at=f"2026-02-01T{index % 24:02d}:00:00Z")
        for index in range(FORCE_PUSH_PAGE_SIZE + 1)
    ]
    harness.transport.nodes["PR1"] = fake.pull_request(
        1, node_id="PR1", timeline=tuple(timeline)
    )
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1")]}
    ]
    harness.transport.fail.add("force_push_page")

    result = harness.refresh()

    assert result.ok, result.error
    assert any("force push page 1 failed" in e for e in result.item_errors)
    assert harness.fetch_state.get(item_timeline_since_key("gh:connorf/solo#1")) is None


def test_a_pair_that_came_apart_after_the_walk_gave_up_reports_both(
    harness: Harness,
) -> None:
    """Two shortfalls on one item, and the operator is told about both. Naming
    only the first hides that the pair came apart as well as the walk."""
    harness.transport.nodes["PR1"] = fake.pull_request(
        1,
        node_id="PR1",
        timeline=(fake.comment("IC_1", at="2026-02-01T00:00:00Z"),),
        has_next_page=True,
        end_cursor="c1",
    )
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1")]}
    ]
    harness.transport.fail.update({"timeline_page", "force_pushes"})

    result = harness.refresh()

    assert result.ok, result.error
    reported = next(e for e in result.item_errors if "gh:connorf/solo#1" in e)
    assert "timeline page 1 failed" in reported
    assert "force pushes failed" in reported


# --- a close nobody can be credited with -------------------------------------


def _closed_by_me(harness: Harness, *, timeline, **kwargs) -> str:
    """One pull request in the exclusive repo, closed by me on GitHub.

    The state fields always report the close; whether the timeline entry that
    names who did it is inside the read is what the registered timeline decides.
    """
    closed_at = "2026-03-09T10:00:00Z"
    common = {
        "state": "CLOSED",
        "closed_at": closed_at,
        "updated_at": closed_at,
    }
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1", **common)]}
    ]
    harness.transport.nodes["PR1"] = fake.pull_request(
        1, node_id="PR1", timeline=timeline, **common, **kwargs
    )
    return "gh:connorf/solo#1"


def test_an_abandoned_walk_leaves_the_close_to_the_next_press(
    harness: Harness,
) -> None:
    """The state-derived close names no actor and shares the natural key of the
    timeline event that does, so whichever lands first keeps that key for good.
    A walk that gave up before the close moment has the attributed event still
    ahead of it: nothing is written now, and the next press writes the one that
    knows the close was mine.
    """
    early = fake.comment("IC_1", at="2026-03-01T10:00:00Z")
    item_id = _closed_by_me(
        harness, timeline=(early,), has_next_page=True, end_cursor="c1"
    )
    harness.transport.fail.add("timeline_page")

    assert harness.refresh().ok

    assert not [
        event
        for event in harness.store.events_for(item_id)
        if event.kind in (EventKind.CLOSED, EventKind.MERGED)
    ]
    # No close means the item is still derived open, so the tracked source names
    # it again — and the watermark stopped short of the close, so the next read
    # covers it.
    assert harness.service.projection(item_id).is_open
    held = harness.fetch_state.get_time(item_timeline_since_key(item_id))
    assert held is not None
    assert held < datetime(2026, 3, 9, 10, 0, tzinfo=timezone.utc)

    harness.transport.fail.clear()
    _closed_by_me(
        harness,
        timeline=(early, fake.closed("CE_1", actor=VIEWER, at="2026-03-09T10:00:00Z")),
    )
    assert harness.refresh().ok

    closes = [
        event
        for event in harness.store.events_for(item_id)
        if event.kind is EventKind.CLOSED
    ]
    assert len(closes) == 1
    assert closes[0].actor == VIEWER
    assert closes[0].by_me is True
    assert not harness.service.projection(item_id).is_open


def test_a_complete_read_still_falls_back_on_the_items_own_close(
    harness: Harness,
) -> None:
    """The fallback is the only thing recording a close the timeline never
    carried, so a read that reached the end of its window keeps it."""
    item_id = _closed_by_me(harness, timeline=())

    assert harness.refresh().ok

    closes = [
        event
        for event in harness.store.events_for(item_id)
        if event.kind is EventKind.CLOSED
    ]
    assert len(closes) == 1
    assert closes[0].actor is None
    assert not harness.service.projection(item_id).is_open


def test_a_walk_that_read_past_the_close_falls_back_as_well(
    harness: Harness,
) -> None:
    """Gave up, but not before the close moment. The close is not in the stretch
    ahead of the next read, so withholding the fallback would leave the item
    open with nothing left to close it."""
    item_id = _closed_by_me(
        harness,
        timeline=(fake.comment("IC_1", at="2026-03-09T11:00:00Z"),),
        has_next_page=True,
        end_cursor="c1",
    )
    harness.transport.fail.add("timeline_page")

    assert harness.refresh().ok

    closes = [
        event
        for event in harness.store.events_for(item_id)
        if event.kind is EventKind.CLOSED
    ]
    assert len(closes) == 1
    assert closes[0].actor is None


def test_a_first_walk_asks_only_for_open_items(harness: Harness) -> None:
    harness.transport.repo_pulls[SOLO] = [{"nodes": []}]
    asyncio.run(
        exclusive_pulls_source(harness.client, harness.config, harness.fetch_state)
    )
    _, variables = next(
        call for call in harness.transport.graphql_calls if "pullRequests(" in call[0]
    )
    assert variables["states"] == ["OPEN"]


def test_a_later_walk_also_asks_for_closed_and_merged(harness: Harness) -> None:
    harness.fetch_state.set_time(
        repo_watermark_key(*SOLO, "pulls"), datetime(2026, 3, 5, tzinfo=timezone.utc)
    )
    harness.transport.repo_pulls[SOLO] = [{"nodes": []}]
    asyncio.run(
        exclusive_pulls_source(harness.client, harness.config, harness.fetch_state)
    )
    _, variables = next(
        call for call in harness.transport.graphql_calls if "pullRequests(" in call[0]
    )
    assert variables["states"] == ["OPEN", "CLOSED", "MERGED"]


def test_a_failing_source_advances_no_watermark(harness: Harness) -> None:
    harness.transport.notifications = [fake.notification(number=1)]
    with_one_pull_request(harness)
    harness.transport.fail = {"notifications"}

    result = harness.refresh()

    assert result.ok, result.error  # one source failing does not fail the refresh
    notifications = next(
        outcome for outcome in result.sources if outcome.name == SOURCE_NOTIFICATIONS
    )
    assert not notifications.ok
    assert harness.fetch_state.get(notifications_since_key()) is None
    # ...while the sources that did finish still moved.
    assert harness.fetch_state.get(repo_watermark_key(*SOLO, "pulls")) is not None


def test_a_failed_item_batch_holds_every_watermark_back(harness: Harness) -> None:
    with_one_pull_request(harness)
    harness.transport.fail = {"nodes"}

    result = harness.refresh()

    assert result.item_errors
    assert harness.fetch_state.get(repo_watermark_key(*SOLO, "pulls")) is None


def test_an_item_watermark_follows_the_item(harness: Harness) -> None:
    with_one_pull_request(harness, updated_at="2026-03-07T08:00:00Z")
    harness.refresh()
    assert harness.fetch_state.get_time(
        item_timeline_since_key("gh:connorf/solo#1")
    ) == datetime(2026, 3, 7, 8, 0, tzinfo=timezone.utc) - WATERMARK_MARGIN


# --- review requests ---------------------------------------------------------


def test_a_team_removal_is_believed_because_the_log_remembers_the_request(
    harness: Harness,
) -> None:
    """The removal arrives in a later window than the request it withdraws, and
    with nothing left saying a review is wanted from me. What makes it mine is
    the request this tool already recorded for that same team."""
    from oss_dashboard.github.sources import SEARCH_REVIEW_REQUESTED

    def timeline(*nodes) -> None:
        harness.transport.nodes["PR1"] = fake.pull_request(
            1, node_id="PR1", timeline=nodes
        )

    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1")]}
    ]
    harness.transport.searches[SEARCH_REVIEW_REQUESTED] = {
        "issueCount": 1,
        "nodes": [fake.pull_request(1, node_id="PR1")],
    }
    timeline(fake.review_requested("RRE_1", team="gfx-rs/wgpu-core"))
    assert harness.refresh().ok

    harness.transport.searches[SEARCH_REVIEW_REQUESTED] = {"issueCount": 0, "nodes": []}
    timeline(
        fake.review_requested(
            "RRE_2",
            team="gfx-rs/wgpu-core",
            at="2026-03-02T10:00:00Z",
            removed=True,
        )
    )
    assert harness.refresh().ok

    events = harness.store.events_for("gh:connorf/solo#1")
    assert [
        event.payload["reviewer"]
        for event in events
        if event.kind is EventKind.REVIEW_REQUESTED
    ] == ["team:gfx-rs/wgpu-core"]
    assert [
        event.payload["reviewer"]
        for event in events
        if event.kind is EventKind.REVIEW_REQUEST_REMOVED
    ] == ["team:gfx-rs/wgpu-core"]


# --- authored pull requests --------------------------------------------------


def test_my_authored_pr_is_discovered_and_active(harness: Harness) -> None:
    from oss_dashboard.github.sources import SEARCH_AUTHORED

    node = fake.pull_request(7, node_id="PR7", owner="gfx-rs", name="wgpu", author=VIEWER)
    harness.transport.searches[SEARCH_AUTHORED] = {"issueCount": 1, "nodes": [node]}
    harness.transport.nodes["PR7"] = fake.pull_request(
        7, node_id="PR7", owner="gfx-rs", name="wgpu", author=VIEWER, timeline=()
    )

    result = harness.refresh()
    assert result.ok, result.error

    projection = harness.service.projection("gh:gfx-rs/wgpu#7")
    assert projection.state is ItemState.ACTIVE
    assert projection.reasons == (AttentionReason.AUTHORED,)
    assert projection.waiting_since == datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)


# --- when a push happened ----------------------------------------------------


def _shared_pull_request(harness: Harness, timeline, updated_at: str) -> str:
    """One pull request in a shared repo, reached by number.

    Shared, so the exclusive sweep is not standing behind it: whether the item is
    on the list is decided by the activity alone.
    """
    harness.config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED)
    node_id = "PR42"
    common = {"owner": "gfx-rs", "name": "wgpu", "updated_at": updated_at}
    harness.transport.by_number[("gfx-rs", "wgpu", 42)] = fake.pull_request(
        42, node_id=node_id, **common
    )
    harness.transport.nodes[node_id] = fake.pull_request(
        42, node_id=node_id, timeline=timeline, **common
    )
    return "gh:gfx-rs/wgpu#42"


def test_a_commit_pushed_after_a_done_is_not_filed_before_it(
    harness: Harness,
) -> None:
    """A commit made on the 2nd and pushed on the 8th sits at the 2nd in the
    timeline: `committedDate` is where GitHub files it, not when it arrived, and
    `pushedDate` is dead. Recording the 2nd puts the push behind a done pressed
    on the 5th, and the item never comes back — the trigger is lost silently.

    A windowed read cannot date a commit inside its window, so the item's
    `updatedAt` stands in: the one timestamp in the answer that cannot be earlier
    than the moment the push landed. The item is assigned to me, which is what
    makes somebody else's push a trigger at all.
    """
    assigned = fake.assigned("AE_1", assignee=VIEWER, at="2026-03-01T09:00:00Z")
    item_id = _shared_pull_request(
        harness,
        timeline=(assigned,),
        updated_at="2026-03-01T12:00:00Z",
    )
    harness.now = datetime(2026, 3, 4, tzinfo=timezone.utc)
    harness.service.add_github_item(GitHubRef("gfx-rs", "wgpu", 42), now=harness.now)
    assert harness.refresh().ok

    harness.now = datetime(2026, 3, 5, tzinfo=timezone.utc)
    harness.service.mark_done(item_id)
    assert harness.service.projection(item_id).state is ItemState.DONE

    # The rebased branch lands, carrying its old commit date.
    harness.transport.nodes["PR42"] = fake.pull_request(
        42,
        node_id="PR42",
        owner="gfx-rs",
        name="wgpu",
        updated_at="2026-03-08T09:00:00Z",
        timeline=(
            assigned,
            fake.pushed("PRC_1", author="someone", at="2026-03-02T10:00:00Z"),
        ),
    )
    harness.now = datetime(2026, 3, 8, 10, 0, tzinfo=timezone.utc)
    assert harness.refresh().ok

    pushed = [
        event
        for event in harness.store.events_for(item_id)
        if event.kind is EventKind.PUSHED
    ]
    assert len(pushed) == 1
    assert pushed[0].occurred_at == datetime(2026, 3, 8, 9, 0, tzinfo=timezone.utc)
    projection = harness.service.projection(item_id)
    assert projection is not None
    assert projection.state is ItemState.ACTIVE
    assert AttentionReason.ASSIGNED in projection.reasons


def test_a_full_read_keeps_every_commit_date_it_is_given(harness: Harness) -> None:
    """First contact has no window, so nothing about a commit's date is in doubt
    and the history keeps the dates GitHub gave it."""
    item_id = _shared_pull_request(
        harness,
        timeline=(
            fake.pushed("PRC_1", author="someone", at="2026-01-05T10:00:00Z"),
            fake.pushed("PRC_2", author="someone", at="2026-02-09T10:00:00Z"),
        ),
        updated_at="2026-03-01T12:00:00Z",
    )
    harness.service.add_github_item(GitHubRef("gfx-rs", "wgpu", 42), now=NOW)

    assert harness.refresh().ok

    assert sorted(
        event.occurred_at
        for event in harness.store.events_for(item_id)
        if event.kind is EventKind.PUSHED
    ) == [
        datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc),
        datetime(2026, 2, 9, 10, 0, tzinfo=timezone.utc),
    ]


def test_a_commit_already_recorded_keeps_the_date_it_was_recorded_with(
    harness: Harness,
) -> None:
    """A push read on first contact is re-read by every later window. Its natural
    key is unchanged, so the append is dropped and the row keeps its own date
    rather than being re-dated by the window that saw it again."""
    item_id = _shared_pull_request(
        harness,
        timeline=(fake.pushed("PRC_1", author="someone", at="2026-02-09T10:00:00Z"),),
        updated_at="2026-03-01T12:00:00Z",
    )
    harness.service.add_github_item(GitHubRef("gfx-rs", "wgpu", 42), now=NOW)
    assert harness.refresh().ok
    assert harness.refresh().ok

    pushed = [
        event
        for event in harness.store.events_for(item_id)
        if event.kind is EventKind.PUSHED
    ]
    assert len(pushed) == 1
    assert pushed[0].occurred_at == datetime(2026, 2, 9, 10, 0, tzinfo=timezone.utc)


# --- items added by hand -----------------------------------------------------


def test_a_hand_added_item_is_resolved_by_number(harness: Harness) -> None:
    harness.service.add_github_item(GitHubRef("gfx-rs", "wgpu", 42), now=NOW)
    node = fake.pull_request(42, node_id="PR42", owner="gfx-rs", name="wgpu")
    harness.transport.by_number[("gfx-rs", "wgpu", 42)] = node
    harness.transport.nodes["PR42"] = fake.pull_request(
        42, node_id="PR42", owner="gfx-rs", name="wgpu", timeline=()
    )

    result = harness.refresh()

    assert result.ok, result.error
    stored = harness.store.get_item("gh:gfx-rs/wgpu#42")
    assert stored is not None and stored.item_type is ItemType.PR


def test_a_node_id_github_no_longer_answers_for_is_reported(
    harness: Harness,
) -> None:
    """A transfer changes an item's node id and a deletion retires it, so the id
    this tool cached can stop resolving. Dropping the item quietly leaves it
    triggered by the tracked source every refresh and read by none of them."""
    harness.service.add_github_item(GitHubRef("gfx-rs", "wgpu", 42), now=NOW)
    item_id = "gh:gfx-rs/wgpu#42"
    harness.fetch_state.set(item_node_id_key(item_id), "PR_RETIRED")
    harness.fetch_state.set(item_type_key(item_id), ItemType.PR.value)
    with_one_pull_request(harness)

    result = harness.refresh()

    assert result.ok, result.error
    assert any(item_id in message for message in result.item_errors)
    # Like a number that does not exist: it will not resolve next time either, so
    # it holds no watermark back.
    assert harness.fetch_state.get(repo_watermark_key(*SOLO, "pulls")) is not None


def test_a_number_that_does_not_exist_is_one_items_problem(harness: Harness) -> None:
    harness.service.add_github_item(GitHubRef("gfx-rs", "wgpu", 999), now=NOW)
    with_one_pull_request(harness)

    result = harness.refresh()

    assert result.ok, result.error
    assert any("999" in message for message in result.item_errors)
    # A number that will never resolve does not block everything else.
    assert harness.fetch_state.get(repo_watermark_key(*SOLO, "pulls")) is not None


# --- failing loudly ----------------------------------------------------------


def test_a_token_without_the_notifications_scope_fails_the_refresh(
    harness: Harness,
) -> None:
    harness.transport.scopes = "repo, gist"
    result = harness.refresh()

    assert not result.ok
    assert "notifications" in (result.error or "")
    assert harness.store.event_count() == 0


def test_a_network_error_is_a_result_not_a_traceback(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused connection has to come back as `RefreshResult(ok=False)`, and
    the client this refresh built has to be closed on the way out."""
    from oss_dashboard.github import refresh as refresh_module
    from oss_dashboard.github.client import GitHubError

    class Unreachable(fake.FakeTransport):
        async def rest(self, method, url, **kwargs):
            raise GitHubError(f"GET {url} failed: no route to host")

    transport = Unreachable()
    monkeypatch.setattr(refresh_module, "resolve_token", lambda: "token")
    monkeypatch.setattr(
        refresh_module, "open_client", lambda *a, **k: GitHubClient(transport)
    )

    result = asyncio.run(run_refresh(harness.service))

    assert not result.ok
    assert "no route to host" in (result.error or "")
    assert transport.closed
    assert harness.store.event_count() == 0


def test_a_fine_grained_token_says_so(harness: Harness) -> None:
    harness.transport.scopes = None
    result = harness.refresh()

    assert not result.ok
    assert "fine-grained" in (result.error or "")


# --- the rate-limit reading ---------------------------------------------------


def test_a_refresh_stores_the_last_reading_it_saw(harness: Harness) -> None:
    with_one_pull_request(harness)
    harness.refresh()

    stored = harness.store.rate_limit_observation()
    assert stored is not None
    assert stored.limit == 5000
    assert stored.remaining == harness.transport.rate_limit_remaining
    assert stored.reset_at == datetime.fromisoformat(fake.RATE_LIMIT_RESET_AT)


def test_a_refresh_that_fell_over_stores_what_it_had_seen(
    harness: Harness, monkeypatch
) -> None:
    """The reading a failed refresh spent is still the newest one there is."""
    from oss_dashboard.github import refresh as refresh_module

    def explode(*args, **kwargs):
        raise RuntimeError("recording broke")

    with_one_pull_request(harness)
    monkeypatch.setattr(refresh_module, "record_item", explode)
    result = harness.refresh()

    assert not result.ok
    stored = harness.store.rate_limit_observation()
    assert stored is not None
    assert stored.remaining == harness.transport.rate_limit_remaining
    assert stored.remaining < 5000


# --- progress ----------------------------------------------------------------


REQUIRED_KEYS = {"type", "source", "detail", "count", "unread", "rate_limit", "at"}


def test_progress_messages_have_exactly_the_agreed_shape(harness: Harness) -> None:
    with_one_pull_request(harness)
    harness.refresh()

    published = [m for m in harness.drain() if m.topic == "refresh"]
    assert published
    types = {m.payload["type"] for m in published}
    assert "refresh_started" in types
    assert "refresh_done" in types
    assert "source_done" in types
    for message in published:
        assert set(message.payload) == REQUIRED_KEYS
        assert isinstance(message.payload["type"], str)
        assert isinstance(message.payload["detail"], str)
        assert message.payload["source"] is None or isinstance(
            message.payload["source"], str
        )
        assert message.payload["count"] is None or isinstance(
            message.payload["count"], int
        )
        assert message.payload["unread"] is None or isinstance(
            message.payload["unread"], int
        )
        assert datetime.fromisoformat(message.payload["at"]).tzinfo is not None

    with_rate_limit = [m for m in published if m.payload["rate_limit"]]
    assert with_rate_limit
    reading = with_rate_limit[0].payload["rate_limit"]
    assert set(reading) == {"remaining", "limit", "reset_at"}
    assert datetime.fromisoformat(reading["reset_at"]).tzinfo is not None


def test_refresh_done_counts_only_new_unread_items(harness: Harness) -> None:
    with_one_pull_request(harness)
    harness.refresh()
    first = [
        message.payload
        for message in harness.drain()
        if message.topic == "refresh" and message.payload["type"] == "refresh_done"
    ]
    harness.refresh()
    second = [
        message.payload
        for message in harness.drain()
        if message.topic == "refresh" and message.payload["type"] == "refresh_done"
    ]

    assert first[-1]["unread"] == 1
    assert second[-1]["unread"] == 0


def test_a_failing_source_is_reported_on_the_bus(harness: Harness) -> None:
    harness.transport.fail = {"search"}
    harness.refresh()

    errors = [
        m.payload
        for m in harness.drain()
        if m.topic == "refresh" and m.payload["type"] == "source_error"
    ]
    assert errors
    assert {payload["source"] for payload in errors} >= {"assigned"}


def test_the_bulk_sweep_names_its_source(harness: Harness) -> None:
    with_one_pull_request(harness)
    result = harness.refresh()
    names = {outcome.name for outcome in result.sources}
    assert SOURCE_EXCLUSIVE_PULLS in names
    assert len(names) == 7
