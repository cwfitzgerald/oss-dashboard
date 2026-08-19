from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import fake_github as fake
import pytest

from oss_dashboard.bus import Bus, Message
from oss_dashboard.config import Config
from oss_dashboard.events import EventKind, ItemIdentity, ItemType, RepoKind
from oss_dashboard.github.client import GitHubClient
from oss_dashboard.github.fetch_state import (
    FetchState,
    item_timeline_since_key,
    notifications_etag_key,
    notifications_since_key,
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
        self.service = Service(self.store, self.config, self.bus, clock=lambda: NOW)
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


def test_a_truncated_item_timeline_holds_that_items_watermark_back(
    harness: Harness,
) -> None:
    harness.transport.repo_pulls[SOLO] = [
        {"nodes": [fake.pull_request(1, node_id="PR1")]}
    ]
    harness.transport.nodes["PR1"] = fake.pull_request(
        1,
        node_id="PR1",
        timeline=(fake.comment("IC_1", author="someone"),),
        has_next_page=True,
        end_cursor=None,
    )

    result = harness.refresh()

    assert any("gh:connorf/solo#1" in message for message in result.item_errors)
    assert (
        harness.fetch_state.get(item_timeline_since_key("gh:connorf/solo#1")) is None
    )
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
    assert (
        harness.fetch_state.get(item_timeline_since_key("gh:connorf/solo#1")) is None
    )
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

    short = [entry for entry in fetched if len(entry.timeline) < 100]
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
    ) == datetime(2026, 3, 7, 8, 0, tzinfo=timezone.utc)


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
