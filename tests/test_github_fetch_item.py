"""The single-item fetch behind the add field.

Driven through the fake transport, so nothing here opens a socket.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import fake_github as fake
import pytest

from oss_dashboard.bus import Bus
from oss_dashboard.config import Config
from oss_dashboard.events import (
    AttentionReason,
    EventKind,
    ItemState,
    ItemType,
    RepoKind,
)
from oss_dashboard.github.client import GitHubClient
from oss_dashboard.github.fetch_item import fetch_item
from oss_dashboard.github.fetch_state import (
    WATERMARK_MARGIN,
    FetchState,
    item_node_id_key,
    item_timeline_since_key,
    notifications_since_key,
    repo_watermark_key,
)
from oss_dashboard.github.refresh import run_refresh
from oss_dashboard.github.sources import SEARCH_REVIEW_REQUESTED
from oss_dashboard.routing import GitHubRef
from oss_dashboard.runs import RunCollector
from oss_dashboard.service import Filters, Service
from oss_dashboard.store import Store
from oss_dashboard.web.display import icon_for

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
WGPU = ("gfx-rs", "wgpu")
REF = GitHubRef("gfx-rs", "wgpu", 7412)
ITEM_ID = "gh:gfx-rs/wgpu#7412"
NODE_ID = "PR7412"
TEAM = "gfx-rs/wgpu-core"
#: What the add-time corroboration asks GitHub, which resolves my team
#: memberships on its own side.
TEAM_SEARCH = "review-requested:@me repo:gfx-rs/wgpu is:pr sort:updated-desc"
REQUESTED_AT = datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc)


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.store = Store(tmp_path / "data.db")
        self.config = Config.defaults()
        self.config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED, make_default=True)
        self.service = Service(self.store, self.config, Bus(), clock=lambda: NOW)
        self.transport = fake.FakeTransport()
        self.client = GitHubClient(self.transport)
        self.fetch_state = FetchState(self.store)

    def add(self) -> None:
        """What the route does first: the add can never be lost to a fetch."""
        self.service.add_github_item(REF)

    def fetch(self, github: GitHubClient | None = None):
        return asyncio.run(fetch_item(self.service, REF, github or self.client))

    def kinds(self) -> set[EventKind]:
        return {event.kind for event in self.store.events_for(ITEM_ID)}

    def close(self) -> None:
        self.store.close()


@pytest.fixture
def harness(tmp_path: Path):
    built = Harness(tmp_path)
    yield built
    built.close()


def with_the_item(harness: Harness, **kwargs) -> None:
    """The item exists, with one comment on its timeline."""
    node = fake.pull_request(
        7412, node_id=NODE_ID, owner=WGPU[0], name=WGPU[1], **kwargs
    )
    harness.transport.by_number[(*WGPU, 7412)] = node
    harness.transport.nodes[NODE_ID] = fake.pull_request(
        7412,
        node_id=NODE_ID,
        owner=WGPU[0],
        name=WGPU[1],
        timeline=(fake.comment("IC_1", author="someone"),),
        **kwargs,
    )


# --- the happy path ----------------------------------------------------------


def test_the_fetch_claims_its_own_events_and_not_the_add(harness: Harness) -> None:
    """`tool.item_added` is my action and happened before the run opened; the
    fetch's collector holds what the fetch itself wrote and nothing else."""
    with_the_item(harness)
    harness.add()
    added = {event.seq for event in harness.store.events_for(ITEM_ID)}
    collector = RunCollector()

    result = asyncio.run(
        fetch_item(harness.service, REF, harness.client, collector=collector)
    )

    assert result.ok, result.error
    assert collector.seqs
    assert not set(collector.seqs) & added
    assert set(collector.seqs) | added == {
        event.seq for event in harness.store.events_for(ITEM_ID)
    }


def test_the_item_arrives_with_its_state_and_timeline(harness: Harness) -> None:
    with_the_item(harness)
    harness.add()

    result = harness.fetch()

    assert result.ok, result.error
    assert result.item_id == ITEM_ID
    assert EventKind.ITEM_CREATED in harness.kinds()
    assert EventKind.COMMENT in harness.kinds()

    projection = harness.service.projection(ITEM_ID)
    assert projection.title == "A pull request"
    assert projection.item_type is not None
    # Added by hand, so it stays on the list whatever the fetch found.
    assert projection.state is ItemState.ACTIVE
    assert AttentionReason.MANUALLY_ADDED in projection.reasons


def test_the_node_id_and_the_timeline_watermark_are_stored(harness: Harness) -> None:
    """The watermark stops one margin short of what was read, so a second thing
    sharing that whole second is not filtered out of the next window."""
    with_the_item(harness)
    harness.add()
    harness.fetch()

    assert harness.fetch_state.get(item_node_id_key(ITEM_ID)) == NODE_ID
    assert (
        harness.fetch_state.get_time(item_timeline_since_key(ITEM_ID))
        == datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc) - WATERMARK_MARGIN
    )


def test_first_contact_asks_for_the_whole_history(harness: Harness) -> None:
    with_the_item(harness)
    harness.add()
    harness.fetch()

    timeline_calls = [
        variables
        for query, variables in harness.transport.graphql_calls
        if "nodes(ids:" in query
    ]
    assert timeline_calls and timeline_calls[0]["since"] is None


def test_only_the_item_is_fetched(harness: Harness) -> None:
    """No source runs: no notification, search or per-repo watermark moves."""
    with_the_item(harness)
    harness.add()
    harness.fetch()

    assert harness.fetch_state.get(notifications_since_key()) is None
    assert harness.fetch_state.get(repo_watermark_key(*WGPU, "pulls")) is None
    assert harness.fetch_state.get(repo_watermark_key(*WGPU, "issues")) is None
    assert [url for url, _ in harness.transport.rest_calls] == ["/user"]


def test_fetching_the_same_item_twice_changes_nothing(harness: Harness) -> None:
    with_the_item(harness)
    harness.add()
    harness.fetch()
    after_first = harness.store.event_count()

    assert harness.fetch().ok
    assert harness.store.event_count() == after_first


# --- failing without losing the add ------------------------------------------


def test_a_number_that_does_not_exist_is_a_result_not_a_traceback(
    harness: Harness,
) -> None:
    harness.add()

    result = harness.fetch()

    assert not result.ok
    assert "no such issue or pull request" in (result.error or "")
    # The add stands: the item is tracked, active, and waiting for a refresh.
    projection = harness.service.projection(ITEM_ID)
    assert projection is not None
    assert projection.state is ItemState.ACTIVE
    assert harness.kinds() == {EventKind.ITEM_ADDED}


def test_a_network_failure_is_a_result_not_a_traceback(harness: Harness) -> None:
    with_the_item(harness)
    harness.add()
    harness.transport.fail.add("nodes")

    result = harness.fetch()

    assert not result.ok
    assert "nodes is set to fail" in (result.error or "")
    assert harness.service.projection(ITEM_ID).state is ItemState.ACTIVE


def test_a_missing_token_is_a_result_not_a_traceback(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oss_dashboard.github import refresh as refresh_module
    from oss_dashboard.github.auth import TokenError

    def no_token() -> str:
        raise TokenError("`gh` has no token for github.com; run `gh auth login`")

    monkeypatch.setattr(refresh_module, "resolve_token", no_token)
    harness.add()

    result = asyncio.run(fetch_item(harness.service, REF))

    assert not result.ok
    assert "gh auth login" in (result.error or "")
    assert harness.kinds() == {EventKind.ITEM_ADDED}


def test_a_client_this_call_built_is_closed_on_the_way_out(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from oss_dashboard.github import refresh as refresh_module

    with_the_item(harness)
    monkeypatch.setattr(refresh_module, "resolve_token", lambda: "token")
    monkeypatch.setattr(
        refresh_module, "open_client", lambda *a, **k: GitHubClient(harness.transport)
    )
    harness.add()

    assert asyncio.run(fetch_item(harness.service, REF)).ok
    assert harness.transport.closed


def _with_a_force_pushed_item(harness: Harness) -> None:
    """The item, with a force push and a comment on its timeline."""
    with_the_item(harness)
    harness.transport.nodes[NODE_ID] = fake.pull_request(
        7412,
        node_id=NODE_ID,
        owner=WGPU[0],
        name=WGPU[1],
        timeline=(
            fake.comment("IC_1", author="someone", at="2026-03-01T09:00:00Z"),
            fake.force_pushed("HRFP_1", at="2026-03-01T10:00:00Z"),
        ),
    )


def test_a_single_fetch_asks_for_and_records_a_force_push(harness: Harness) -> None:
    """A force push arrives in its own document, and the single-item path reads
    that document like any other read does."""
    _with_a_force_pushed_item(harness)
    harness.add()

    assert harness.fetch().ok
    sent = [query for query, _ in harness.transport.graphql_calls]
    assert any("HEAD_REF_FORCE_PUSHED_EVENT" in query for query in sent)
    pushes = [
        event
        for event in harness.store.events_for(ITEM_ID)
        if event.kind is EventKind.PUSHED
    ]
    assert [event.payload.get("force") for event in pushes] == [True]


def _log(harness: Harness) -> list[tuple]:
    """The item's log, less the in-tool actions, whose keys are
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
        for event in harness.store.events_for(ITEM_ID)
        if event.kind.is_github
    ]


def test_a_single_fetch_records_what_a_refresh_would_have(
    harness: Harness, tmp_path: Path
) -> None:
    """Which path read the item is not allowed to change the log either.

    `fetch_item` is one trigger through the same batch fetch, so the pair fetch
    covers it; this pins the answer against the refresh that reads the same data
    and reaches the item through the tracked source instead.
    """
    _with_a_force_pushed_item(harness)
    harness.add()
    assert harness.fetch().ok

    swept = Harness(tmp_path / "swept")
    try:
        _with_a_force_pushed_item(swept)
        swept.add()
        assert asyncio.run(run_refresh(swept.service, swept.client)).ok
        assert _log(swept) == _log(harness)
    finally:
        swept.close()


def test_an_abandoned_timeline_resumes_where_it_stopped(harness: Harness) -> None:
    """What was read is recorded, and the watermark moves to the end of it, so
    the next read asks for the tail rather than these pages over again. It never
    reaches the item's own `updatedAt`, which is what says there is more."""
    with_the_item(harness)
    harness.transport.nodes[NODE_ID] = fake.pull_request(
        7412,
        node_id=NODE_ID,
        owner=WGPU[0],
        name=WGPU[1],
        timeline=(fake.comment("IC_1", author="someone", at="2026-03-01T10:00:00Z"),),
        has_next_page=True,
        end_cursor=None,
    )
    harness.add()

    result = harness.fetch()

    assert not result.ok
    assert "cursor" in (result.error or "")
    assert EventKind.COMMENT in harness.kinds()
    assert harness.fetch_state.get(item_node_id_key(ITEM_ID)) == NODE_ID
    assert (
        harness.fetch_state.get_time(item_timeline_since_key(ITEM_ID))
        == datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc) - WATERMARK_MARGIN
    )


def test_a_failed_timeline_page_keeps_what_the_first_one_said(
    harness: Harness,
) -> None:
    """Page two failing is an unread tail, not a lost page one."""
    with_the_item(harness)
    harness.transport.nodes[NODE_ID] = fake.pull_request(
        7412,
        node_id=NODE_ID,
        owner=WGPU[0],
        name=WGPU[1],
        timeline=(fake.comment("IC_1", author="someone", at="2026-03-01T10:00:00Z"),),
        has_next_page=True,
        end_cursor="c1",
    )
    harness.transport.fail.add("timeline_page")
    harness.add()

    result = harness.fetch()

    assert not result.ok
    assert "timeline_page is set to fail" in (result.error or "")
    assert EventKind.COMMENT in harness.kinds()
    assert (
        harness.fetch_state.get_time(item_timeline_since_key(ITEM_ID))
        == datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc) - WATERMARK_MARGIN
    )


# --- what the reference claims, and what GitHub says --------------------------


def test_an_issues_url_that_is_really_a_pull_request(harness: Harness) -> None:
    """GitHub redirects `/issues/N` for a pull request, so the URL's type is a
    claim. Asking the union again costs one query; believing it costs the item."""
    with_the_item(harness)
    # A node id an earlier fetch cached, with nothing having confirmed a type.
    harness.fetch_state.set(item_node_id_key(ITEM_ID), NODE_ID)
    ref = GitHubRef(*WGPU, 7412, ItemType.ISSUE)

    result = asyncio.run(fetch_item(harness.service, ref, harness.client))

    assert result.ok, result.error
    stored = harness.store.get_item(ITEM_ID)
    assert stored is not None and stored.item_type is ItemType.PR
    assert EventKind.COMMENT in harness.kinds()


def test_the_claimed_type_the_add_stored_is_corrected_by_the_fetch(
    harness: Harness,
) -> None:
    """The add writes the URL's claim before anything has asked GitHub. What the
    fetch is told outranks it, in the row's icon and in the type filter."""
    with_the_item(harness)
    ref = GitHubRef(*WGPU, 7412, ItemType.ISSUE)
    harness.service.add_github_item(ref)
    assert harness.store.get_item(ITEM_ID).item_type is ItemType.ISSUE

    assert asyncio.run(fetch_item(harness.service, ref, harness.client)).ok

    projection = harness.service.projection(ITEM_ID)
    assert projection.item_type is ItemType.PR
    assert icon_for(projection).name == "pr"
    as_pr = Filters(item_types=frozenset({ItemType.PR}))
    as_issue = Filters(item_types=frozenset({ItemType.ISSUE}))
    assert harness.service.filter_items([projection], as_pr, NOW) == [projection]
    assert harness.service.filter_items([projection], as_issue, NOW) == []


# --- review requests routed through a team ------------------------------------


def with_a_team_review_request(harness: Harness) -> None:
    """The item's only review request names a team.

    Which team is mine is not in the timeline and not in the item's state, so
    nothing here can attribute the request on its own.
    """
    common = {"owner": WGPU[0], "name": WGPU[1], "requested_teams": (TEAM,)}
    harness.transport.by_number[(*WGPU, 7412)] = fake.pull_request(
        7412, node_id=NODE_ID, **common
    )
    harness.transport.nodes[NODE_ID] = fake.pull_request(
        7412,
        node_id=NODE_ID,
        timeline=(
            fake.review_requested("RRE_1", team=TEAM, at="2026-03-01T10:00:00Z"),
        ),
        **common,
    )


def _found_by_search() -> dict:
    return {
        "issueCount": 1,
        "nodes": [
            fake.pull_request(7412, node_id=NODE_ID, owner=WGPU[0], name=WGPU[1])
        ],
    }


def test_a_team_routed_request_shows_up_at_add_time(harness: Harness) -> None:
    harness.transport.searches[TEAM_SEARCH] = _found_by_search()
    with_a_team_review_request(harness)
    harness.add()

    assert harness.fetch().ok

    projection = harness.service.projection(ITEM_ID)
    assert AttentionReason.REVIEW_REQUESTED in projection.reasons
    requested = next(
        event
        for event in harness.store.events_for(ITEM_ID)
        if event.kind is EventKind.REVIEW_REQUESTED
    )
    assert requested.payload["reviewer"] == f"team:{TEAM}"


def test_the_team_corroboration_search_sorts_recent_first_in_busy_repos(
    harness: Harness,
) -> None:
    """A busy repo can return far more than fits one page; sorting the search
    by recency puts the item just added near the top of the page it does ask
    for, instead of losing it to an unsorted `first: 5`."""
    harness.transport.searches[TEAM_SEARCH] = _found_by_search()
    with_a_team_review_request(harness)
    harness.add()

    assert harness.fetch().ok

    query, variables = next(
        call
        for call in harness.transport.graphql_calls
        if "search(query:" in call[0]
    )
    assert "first: 25" in query
    assert variables["q"] == TEAM_SEARCH
    assert "sort:updated-desc" in variables["q"]


def test_a_team_request_nobody_could_attribute_waits_for_the_next_refresh(
    harness: Harness,
) -> None:
    """Never never: with no corroboration the request is not shown, and the
    watermark stops short of it so the next refresh can still read it."""
    with_a_team_review_request(harness)  # nothing answers the scoped search
    harness.add()

    assert harness.fetch().ok
    assert AttentionReason.REVIEW_REQUESTED not in (
        harness.service.projection(ITEM_ID).reasons
    )
    held = harness.fetch_state.get_time(item_timeline_since_key(ITEM_ID))
    assert held == REQUESTED_AT - WATERMARK_MARGIN

    # A refresh has what the add did not: the review-requested search names the
    # item, and the window it asks for still reaches back to the request.
    harness.transport.searches[SEARCH_REVIEW_REQUESTED] = _found_by_search()
    assert asyncio.run(run_refresh(harness.service, harness.client)).ok

    assert AttentionReason.REVIEW_REQUESTED in (
        harness.service.projection(ITEM_ID).reasons
    )
