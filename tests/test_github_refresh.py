from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import fake_github as fake
import pytest

from oss_dashboard.bus import Bus, Message
from oss_dashboard.config import Config
from oss_dashboard.events import (
    AttentionReason,
    EventKind,
    ItemIdentity,
    ItemState,
    ItemType,
    RepoKind,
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
)
from oss_dashboard.github.queries import TIMELINE_PAGE_SIZE
from oss_dashboard.github.refresh import (
    NODES_BATCH_SIZE,
    TIMELINE_BATCH_BUDGET,
    fetch_batch,
    run_refresh,
)
from oss_dashboard.github.sources import (
    SOURCE_EXCLUSIVE_PULLS,
    SOURCE_NOTIFICATIONS,
    Trigger,
    exclusive_pulls_source,
)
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


def test_a_later_team_mention_re_arms_the_reason(harness: Harness) -> None:
    """A thread that moved keys anew, so a second @team mention is a second
    trigger. The accepted cost: any activity moves `updated_at`, so this can arm
    on a reply that was not itself a mention."""
    harness.transport.by_number[("connorf", "solo", 4)] = fake.issue(4, node_id="I4")
    harness.transport.nodes["I4"] = fake.issue(4, node_id="I4", timeline=())

    _team_mention_thread(harness, "2026-03-09T10:00:00Z")
    assert harness.refresh().ok
    _team_mention_thread(harness, "2026-03-09T18:00:00Z")  # mentioned again
    assert harness.refresh().ok

    assert [event.occurred_at for event in _mentions(harness)] == [
        datetime(2026, 3, 9, 10, 0, tzinfo=timezone.utc),
        datetime(2026, 3, 9, 18, 0, tzinfo=timezone.utc),
    ]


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


# --- the batch budget --------------------------------------------------------
#
# GitHub answers a `nodes(ids:)` query holding too many timeline entries by
# leaving some of them out — from the middle, with `hasNextPage` still false and
# no error. A refresh cannot detect that, so it must not provoke it.


def _busy_pull_request(number: int, entries: int = 100) -> tuple[str, list[dict]]:
    """One item with a full page of timeline, force pushes scattered through it.

    The force pushes are what a budget-exhausted answer drops, and they sit
    between comments rather than at the end, so losing them leaves a timeline
    that reads as complete.
    """
    node_id = f"PR{number}"
    timeline: list[dict] = []
    for index in range(entries):
        at = f"2026-02-{1 + index // 24:02d}T{index % 24:02d}:30:00Z"
        if index % 25 == 24:
            timeline.append(fake.force_pushed(f"HRFP_{number}_{index}", at=at))
        else:
            timeline.append(fake.comment(f"IC_{number}_{index}", at=at))
    return node_id, timeline


def _with_busy_pull_requests(harness: Harness, count: int) -> int:
    """`count` open items in the exclusive repo. Returns the force pushes."""
    nodes = []
    expected = 0
    for number in range(1, count + 1):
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


def test_one_query_never_asks_for_more_timeline_than_github_answers() -> None:
    assert NODES_BATCH_SIZE * TIMELINE_PAGE_SIZE <= TIMELINE_BATCH_BUDGET


def test_a_spent_budget_loses_entries_without_saying_so(harness: Harness) -> None:
    """What the batch size is defending against, asked of one oversized query.

    Nothing in the answer admits to it: the walk is not abandoned, the page says
    it is the last one, and the entries are simply not there.
    """
    harness.transport.timeline_budget = TIMELINE_BATCH_BUDGET
    _with_busy_pull_requests(harness, 12)
    triggers = [
        Trigger(
            identity=ItemIdentity.for_github("connorf", "solo", number, ItemType.PR),
            node_id=f"PR{number}",
            item_type=ItemType.PR,
        )
        for number in range(1, 13)
    ]

    fetched = asyncio.run(
        fetch_batch(harness.client, triggers, ItemType.PR, harness.fetch_state)
    )

    short = [entry for entry in fetched.items if len(entry.timeline) < 100]
    assert short, "the fake did not model a spent budget"
    assert all(entry.abandoned is None for entry in short)


def test_a_refresh_stays_inside_the_budget_that_drops_entries(
    harness: Harness,
) -> None:
    harness.transport.timeline_budget = TIMELINE_BATCH_BUDGET
    expected = _with_busy_pull_requests(harness, 12)

    result = harness.refresh()

    assert result.ok, result.error
    recorded = sum(
        1
        for number in range(1, 13)
        for event in harness.store.events_for(f"gh:connorf/solo#{number}")
        if event.kind is EventKind.PUSHED
    )
    assert recorded == expected
    # Nothing went unread, so every watermark is entitled to move.
    for number in range(1, 13):
        key = item_timeline_since_key(f"gh:connorf/solo#{number}")
        assert harness.fetch_state.get(key) is not None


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


# --- progress ----------------------------------------------------------------


REQUIRED_KEYS = {"type", "source", "detail", "count", "rate_limit", "at"}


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
        assert datetime.fromisoformat(message.payload["at"]).tzinfo is not None

    with_rate_limit = [m for m in published if m.payload["rate_limit"]]
    assert with_rate_limit
    assert set(with_rate_limit[0].payload["rate_limit"]) == {"remaining", "limit"}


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
    assert len(names) == 6
