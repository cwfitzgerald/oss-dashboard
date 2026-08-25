from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone

import fake_github as fake

from oss_dashboard.bus import Bus, Message
from oss_dashboard.github.client import GitHubClient
from oss_dashboard.github.insights import (
    FORCE_PUSH_BATCH_SIZE,
    NODES_BATCH_SIZE,
    SOURCE_PERMISSIONS,
    SOURCE_PULLS,
    SOURCE_REPAIR,
    SOURCE_TIMELINES,
    STATE_BATCH_SIZE,
    InsightsRefreshResult,
    refresh_repository,
)
from oss_dashboard.github.insights_queries import (
    FORCE_PUSH_ITEM_TYPES,
    FORCE_PUSH_PAGE_SIZE,
    PR_BATCH_ITEM_TYPES,
    PR_FORCE_PUSH_PAGE,
    PR_STATE_PAGE,
    PR_TIMELINE,
    PR_TIMELINE_ITEM_TYPES,
    REPO_PULL_REQUEST_PAGE,
    REVIEW_COMMENT_PAGE,
    STATE_ITEM_TYPES,
    STATE_PAGE_SIZE,
    TIMELINE_PAGE_SIZE,
)
from oss_dashboard.insights.models import (
    FORCE_PUSH_KEY_PREFIX,
    EventKind,
    FetchBound,
    PrSnapshot,
    PrState,
    RepoFetchState,
    TimelineEvent,
)
from oss_dashboard.insights.store import InsightsStore
from oss_dashboard.store import Store

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
#: What the fake says about when the budget comes back.
RESET_AT = datetime.fromisoformat(fake.RATE_LIMIT_RESET_AT)
OWNER, NAME = "connorf", "solo"
REPO = "connorf/solo"

#: What a repair replaces, as the fake writer has to know it too.
_REPAIRED_KINDS = frozenset(
    {
        EventKind.READY,
        EventKind.DRAFT,
        EventKind.CLOSED,
        EventKind.MERGED,
        EventKind.REOPENED,
        EventKind.ASSIGNED,
        EventKind.UNASSIGNED,
    }
)


class FakeWriter:
    """The insights store, in a dictionary."""

    def __init__(self) -> None:
        self.states: dict[str, RepoFetchState] = {}
        self.prs: dict[tuple[str, int], PrSnapshot] = {}
        self.events: dict[tuple[str, int], list[TimelineEvent]] = {}
        self.unreadable: set[tuple[str, int]] = set()
        self.suspect: set[tuple[str, int]] = set()
        #: Snapshots stored with a timeline still owed.
        self.pending: set[tuple[str, int]] = set()
        self.permissions: dict[str, Mapping[str, str]] = {}
        self.permission_writes = 0
        self.upserts = 0
        self.replacements = 0
        self.repairs = 0
        self.marks = 0
        self.rate_limits: list[tuple[int, int, datetime | None]] = []

    def repo_state(self, repo: str) -> RepoFetchState | None:
        return self.states.get(repo)

    def set_repo_state(self, repo: str, state: RepoFetchState) -> None:
        self.states[repo] = state

    def pr_count(self, repo: str) -> int:
        return sum(
            1
            for key in self.prs
            if key[0] == repo and key not in self.unreadable
        )

    def upsert_pr(
        self, repo: str, pr: PrSnapshot, *, timeline_pending: bool = False
    ) -> None:
        self.prs[(repo, pr.number)] = pr
        if timeline_pending:
            self.pending.add((repo, pr.number))
        else:
            self.pending.discard((repo, pr.number))
        self.upserts += 1

    def has_current_timeline(
        self, repo: str, number: int, updated_at: datetime
    ) -> bool:
        key = (repo, number)
        stored = self.prs.get(key)
        return (
            stored is not None
            and stored.updated_at == updated_at
            and key not in self.pending
            and key not in self.unreadable
        )

    def replace_events(
        self, repo: str, number: int, events: Sequence[TimelineEvent]
    ) -> None:
        self.events[(repo, number)] = list(events)
        self.unreadable.discard((repo, number))
        self.suspect.discard((repo, number))
        self.pending.discard((repo, number))
        self.replacements += 1

    def repair_events(
        self, repo: str, number: int, events: Sequence[TimelineEvent]
    ) -> None:
        """The store's surgical swap, as a dictionary can do it."""
        kept = [
            event
            for event in self.events.get((repo, number), [])
            if event.kind not in _REPAIRED_KINDS
            and not (
                event.kind is EventKind.PUSH
                and event.key.startswith(FORCE_PUSH_KEY_PREFIX)
            )
        ]
        merged = [*kept, *events]
        merged.sort(key=lambda event: (event.occurred_at, event.key))
        self.events[(repo, number)] = merged
        self.suspect.discard((repo, number))
        self.repairs += 1

    def mark_unreadable(self, repo: str, number: int) -> None:
        self.unreadable.add((repo, number))
        self.marks += 1

    def unreadable_numbers(self, repo: str) -> tuple[int, ...]:
        return tuple(
            sorted(number for stored, number in self.unreadable if stored == repo)
        )

    def suspect_prs(self, repo: str) -> tuple[tuple[int, str], ...]:
        return tuple(
            (number, self.prs[(stored, number)].node_id)
            for stored, number in sorted(self.suspect)
            if stored == repo
            and (stored, number) not in self.unreadable
            and (stored, number) not in self.pending
        )

    def set_permissions(
        self, repo: str, permissions: Mapping[str, str], fetched_at: datetime
    ) -> None:
        self.permissions[repo] = dict(permissions)
        self.permission_writes += 1

    def record_rate_limit(
        self, remaining: int, limit: int, reset_at: datetime | None = None
    ) -> None:
        self.rate_limits.append((remaining, limit, reset_at))

    # -- reading back ---------------------------------------------------------

    def kinds(self, number: int) -> list[EventKind]:
        return [event.kind for event in self.events[(REPO, number)]]

    def numbers(self) -> list[int]:
        return sorted(number for _, number in self.prs)


class Harness:
    def __init__(self) -> None:
        self.transport = fake.FakeTransport()
        self.client = GitHubClient(self.transport)
        self.writer = FakeWriter()
        self.bus = Bus()
        self.messages = self.bus.subscribe()

    def press(self, **kwargs) -> InsightsRefreshResult:
        return asyncio.run(
            refresh_repository(
                self.writer,
                OWNER,
                NAME,
                github=self.client,
                bus=self.bus,
                clock=lambda: NOW,
                **kwargs,
            )
        )

    def drain(self) -> list[Message]:
        out: list[Message] = []
        while True:
            try:
                out.append(self.messages._queue.get_nowait())
            except Exception:
                return out

    def payloads(self) -> list[dict]:
        return [message.payload for message in self.drain()]

    def calls(self, operation: str) -> list[Mapping]:
        """What one named document was asked, in the order it was asked."""
        marker = f"query {operation}("
        return [
            variables
            for query, variables in self.transport.graphql_calls
            if marker in query
        ]

    def list_calls(self) -> list[Mapping]:
        return self.calls("InsightsPullRequestPage")

    def timeline_calls(self) -> list[Mapping]:
        """The single-pull-request timeline reads: the fallback, not the batch."""
        return self.calls("InsightsTimeline")

    def batch_calls(self) -> list[list[str]]:
        """The node ids each batched main-timeline query asked for, in order."""
        return [list(call["ids"]) for call in self.calls("InsightsTimelineBatch")]

    def force_push_calls(self) -> list[list[str]]:
        """The node ids each batched force-push query asked for, in order."""
        return [list(call["ids"]) for call in self.calls("InsightsForcePushBatch")]

    def state_calls(self) -> list[list[str]]:
        """The node ids each repair's state query asked for, in order."""
        return [list(call["ids"]) for call in self.calls("InsightsStateBatch")]

    def state(self) -> RepoFetchState:
        return self.writer.states[REPO]


def node_id(number: int) -> str:
    """The node id the fake gives one pull request of the test repository."""
    return f"PR_{OWNER}_{NAME}_{number}"


def floor_after(calls: int) -> int:
    """A floor the fake's rate limit reaches after exactly `calls` requests.

    The fake spends one point an answer, and the first request of a press goes
    out before any reading exists, so a floor this far under the starting
    reading turns request `calls + 1` away and every later one with it.
    """
    return int(fake.RATE_LIMIT["remaining"]) - calls


def stored_pr(number: int) -> PrSnapshot:
    """A pull request an earlier press left in the store."""
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return PrSnapshot(
        number=number,
        node_id=node_id(number),
        title=f"#{number}",
        author="someone",
        author_association="NONE",
        state=PrState.OPEN,
        is_draft=False,
        created_at=at,
        updated_at=at,
        closed_at=None,
        merged_at=None,
        assignees=(),
    )


def page(*nodes, has_next: bool = False, cursor: str | None = None) -> dict:
    info = {"hasNextPage": has_next, "endCursor": cursor}
    return {"nodes": list(nodes), "pageInfo": info}


def timeline_page(*nodes, has_next: bool = False, cursor: str | None = None) -> dict:
    return page(*nodes, has_next=has_next, cursor=cursor)


def full_timeline() -> tuple[dict, ...]:
    """One of every timeline kind the engine reads."""
    return (
        fake.insight_comment("IC_1", author="alice", at="2026-03-01T10:00:00Z"),
        fake.insight_review(
            "PRR_1",
            author="bob",
            state="CHANGES_REQUESTED",
            submitted="2026-03-01T10:10:00Z",
            comments=(
                fake.review_comment(
                    "PRRC_1", author="bob", at="2026-03-01T10:12:00Z"
                ),
            ),
        ),
        fake.pushed("PRC_1", author="alice", at="2026-03-01T10:20:00Z"),
        fake.force_pushed("HRFP_1", actor="alice", at="2026-03-01T10:25:00Z"),
        fake.ready_for_review("RFR_1", actor="alice", at="2026-03-01T10:30:00Z"),
        fake.convert_to_draft("CTD_1", actor="alice", at="2026-03-01T10:35:00Z"),
        fake.assigned("AE_1", actor="bob", assignee="carol", at="2026-03-01T10:40:00Z"),
        fake.assigned(
            "UAE_1",
            actor="bob",
            assignee="carol",
            at="2026-03-01T10:45:00Z",
            removed=True,
        ),
        fake.closed("CE_1", actor="bob", at="2026-03-01T10:50:00Z"),
        fake.reopened("RE_1", actor="bob", at="2026-03-01T10:55:00Z"),
        fake.closed("ME_1", actor="bob", at="2026-03-01T11:00:00Z", merged=True),
    )


def one_pr_repo(harness: Harness, **pr) -> None:
    node = fake.insight_pull_request(1, **pr)
    harness.transport.insight_pulls[(OWNER, NAME)] = [page(node)]
    harness.transport.insight_timelines[(OWNER, NAME, 1)] = [
        timeline_page(*full_timeline())
    ]


# --- backfill ----------------------------------------------------------------


def test_backfill_stores_prs_timelines_and_every_event_kind():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",), association="MEMBER")

    result = harness.press()

    assert result.ok and result.completed
    assert (result.prs_updated, result.timelines_fetched) == (1, 1)

    snapshot = harness.writer.prs[(REPO, 1)]
    assert snapshot.number == 1
    assert snapshot.author == "someone"
    assert snapshot.author_association == "MEMBER"
    assert snapshot.state is PrState.OPEN
    assert snapshot.is_draft is False
    assert snapshot.assignees == ("carol",)
    assert snapshot.updated_at == datetime(2026, 3, 1, 12, tzinfo=timezone.utc)

    assert harness.writer.kinds(1) == [
        EventKind.COMMENT,
        EventKind.REVIEW,
        EventKind.THREAD_COMMENT,
        EventKind.PUSH,
        EventKind.PUSH,
        EventKind.READY,
        EventKind.DRAFT,
        EventKind.ASSIGNED,
        EventKind.UNASSIGNED,
        EventKind.CLOSED,
        EventKind.REOPENED,
        EventKind.MERGED,
    ]

    events = {event.kind: event for event in harness.writer.events[(REPO, 1)]}
    review = events[EventKind.REVIEW]
    assert (review.key, review.actor, review.review_state) == (
        "PRR_1",
        "bob",
        "CHANGES_REQUESTED",
    )
    assert review.actor_association == "MEMBER"
    thread = events[EventKind.THREAD_COMMENT]
    assert (thread.key, thread.actor) == ("PRRC_1", "bob")
    assert events[EventKind.ASSIGNED].subject == "carol"
    assert events[EventKind.UNASSIGNED].subject == "carol"
    assert events[EventKind.COMMENT].actor_association == "CONTRIBUTOR"

    state = harness.state()
    assert state.backfill_done is True
    assert state.resume_cursor is None
    assert state.last_refreshed_at == NOW
    # The newest updatedAt the walk saw, less the boundary margin.
    assert state.watermark == datetime(
        2026, 3, 1, 12, tzinfo=timezone.utc
    ) - timedelta(seconds=1)


def test_backfill_walks_every_page_and_every_state():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(
            fake.insight_pull_request(3, updated_at="2026-03-03T12:00:00Z"),
            has_next=True,
            cursor="c1",
        ),
        page(
            fake.insight_pull_request(
                2,
                updated_at="2026-03-02T12:00:00Z",
                state="MERGED",
                merged_at="2026-03-02T12:00:00Z",
                closed_at="2026-03-02T12:00:00Z",
            ),
            has_next=True,
            cursor="c2",
        ),
        page(
            fake.insight_pull_request(
                1, updated_at="2026-03-01T12:00:00Z", state="CLOSED", is_draft=True
            )
        ),
    ]
    for number in (1, 2, 3):
        harness.transport.insight_timelines[(OWNER, NAME, number)] = [
            timeline_page(fake.insight_comment(f"IC_{number}"))
        ]

    result = harness.press()

    assert (result.pages, result.prs_updated, result.timelines_fetched) == (3, 3, 3)
    assert harness.writer.numbers() == [1, 2, 3]
    assert harness.writer.prs[(REPO, 2)].state is PrState.MERGED
    assert harness.writer.prs[(REPO, 1)].is_draft is True
    assert harness.state().watermark == datetime(
        2026, 3, 3, 11, 59, 59, tzinfo=timezone.utc
    )


def test_timeline_pages_are_followed_to_the_end():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(1))
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 1)] = [
        timeline_page(fake.insight_comment("IC_1"), has_next=True, cursor="c1"),
        timeline_page(fake.insight_comment("IC_2")),
    ]

    harness.press()

    assert [event.key for event in harness.writer.events[(REPO, 1)]] == [
        "IC_1",
        "IC_2",
    ]
    # The batch answers one page per node, so a longer timeline is read again on
    # its own, from the beginning.
    assert harness.batch_calls() == [[node_id(1)]]
    assert [call["cursor"] for call in harness.timeline_calls()] == [None, "c1"]


def test_a_timeline_page_that_names_no_cursor_is_marked_unreadable():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(1))
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 1)] = [
        timeline_page(fake.insight_comment("IC_1"), has_next=True, cursor=None)
    ]

    result = harness.press()

    # Not a part of #1 is stored, and the press still finished its walk.
    assert result.completed is True
    assert result.error is None
    assert result.timelines_fetched == 0
    assert (REPO, 1) not in harness.writer.events
    assert harness.writer.unreadable_numbers(REPO) == (1,)
    assert harness.state().backfill_done is True


# --- batched timelines -------------------------------------------------------


def _bulk_repo(
    harness: Harness,
    *counts: int,
    timeline: Callable[[int], tuple[dict, ...]] | None = None,
) -> None:
    """A repository whose list pages hold `counts` pull requests each."""
    entries = timeline or (lambda number: (fake.insight_comment(f"IC_{number}"),))
    pages: list[dict] = []
    number = 0
    for index, count in enumerate(counts):
        nodes = []
        for _ in range(count):
            number += 1
            nodes.append(fake.insight_pull_request(number))
            harness.transport.insight_timelines[(OWNER, NAME, number)] = [
                timeline_page(*entries(number))
            ]
        last = index + 1 == len(counts)
        pages.append(
            page(*nodes, has_next=not last, cursor=None if last else f"c{index + 1}")
        )
    harness.transport.insight_pulls[(OWNER, NAME)] = pages


def _long_timeline(number: int, *, tail: dict | None = None) -> tuple[dict, ...]:
    """One page's worth of entries, ending in one the batch never carries."""
    return (
        *(
            fake.insight_comment(f"IC_{number}_{index}")
            for index in range(TIMELINE_PAGE_SIZE)
        ),
        tail or fake.force_pushed(f"HRFP_{number}"),
    )


#: Entries a narrow batched document came back whole for when it was measured
#: against the live API. Past 373 it came back short and said nothing. The
#: count is of entries asked for, not of nodes. It bounds the narrow documents
#: only; a document that selects no force pushes was never measured lossy at
#: any size.
_MEASURED_ENTRY_CEILING = 334

#: Entries a force-push-free batched document was measured whole over: 20 nodes
#: of a full page each, which the run answered with 2,203 entries. This is the
#: bound for a document of that shape, not `_MEASURED_ENTRY_CEILING`.
_MEASURED_CLEAN_VOLUME = 2000


def test_the_batched_document_never_asks_for_a_force_push():
    # Asking for one costs the document entries of other types, everywhere in
    # it, with nothing in the answer to show it. The split is the whole defence.
    assert "HEAD_REF_FORCE_PUSHED_EVENT" in PR_TIMELINE_ITEM_TYPES
    assert "HEAD_REF_FORCE_PUSHED_EVENT" not in PR_BATCH_ITEM_TYPES
    assert set(PR_BATCH_ITEM_TYPES) | {"HEAD_REF_FORCE_PUSHED_EVENT"} == set(
        PR_TIMELINE_ITEM_TYPES
    )


def test_the_batched_document_stays_inside_the_measured_clean_volume():
    # This document asks for far more entries than the force-push bracket
    # allows, and is safe because it selects no force pushes. What still bounds
    # it is where the force-push-free shape was measured whole.
    assert NODES_BATCH_SIZE == 10
    assert NODES_BATCH_SIZE * TIMELINE_PAGE_SIZE <= _MEASURED_CLEAN_VOLUME


def test_the_force_push_batch_stays_inside_the_measured_ceiling():
    # The batch size is what keeps every one of these documents under the
    # ceiling by construction.
    assert FORCE_PUSH_BATCH_SIZE * FORCE_PUSH_PAGE_SIZE == 300
    assert FORCE_PUSH_BATCH_SIZE * FORCE_PUSH_PAGE_SIZE <= _MEASURED_ENTRY_CEILING


def test_a_page_of_timelines_costs_two_queries_for_every_batch():
    harness = Harness()
    _bulk_repo(harness, 50)

    result = harness.press()

    assert (result.prs_updated, result.timelines_fetched) == (50, 50)
    # One list page, one main query for every ten pull requests behind it, and
    # one force-push query for every twelve.
    assert len(harness.batch_calls()) == 5
    assert harness.batch_calls()[0] == [node_id(number) for number in range(1, 11)]
    assert [len(ids) for ids in harness.force_push_calls()] == [12, 12, 12, 12, 2]
    assert harness.force_push_calls()[0] == [
        node_id(number) for number in range(1, 13)
    ]
    assert harness.timeline_calls() == []
    assert len(harness.transport.graphql_calls) == 11
    assert harness.writer.replacements == 50


def test_a_batched_timeline_is_stored_with_the_force_pushes_beside_it():
    harness = Harness()
    _bulk_repo(
        harness,
        1,
        timeline=lambda number: (
            fake.insight_comment("IC_1", at="2026-03-01T10:00:00Z"),
            fake.force_pushed("HRFP_1", at="2026-03-01T10:10:00Z"),
            fake.pushed("PRC_1", at="2026-03-01T10:20:00Z"),
        ),
    )

    result = harness.press()

    assert result.ok and result.timelines_fetched == 1
    # One read each, joined into one stored timeline in time order. The force
    # push carries its own key space, so a repair can tell it from a commit.
    assert harness.batch_calls() == [[node_id(1)]]
    assert harness.force_push_calls() == [[node_id(1)]]
    assert [event.key for event in harness.writer.events[(REPO, 1)]] == [
        "IC_1",
        f"{FORCE_PUSH_KEY_PREFIX}HRFP_1",
        "PRC_1",
    ]
    assert harness.writer.kinds(1) == [
        EventKind.COMMENT,
        EventKind.PUSH,
        EventKind.PUSH,
    ]


def test_force_pushes_past_the_first_page_are_paged_on_their_own():
    harness = Harness()
    _bulk_repo(harness, 1)
    harness.transport.insight_force_pushes[(OWNER, NAME, 1)] = [
        page(
            fake.force_pushed("HRFP_1", at="2026-03-01T10:10:00Z"),
            has_next=True,
            cursor="c1",
        ),
        page(fake.force_pushed("HRFP_2", at="2026-03-01T10:20:00Z")),
    ]

    result = harness.press()

    assert result.ok and result.timelines_fetched == 1
    # `hasNextPage` is worth believing in a document sized to answer whole.
    assert [call["cursor"] for call in harness.calls("InsightsForcePushPage")] == [
        "c1"
    ]
    assert [event.key for event in harness.writer.events[(REPO, 1)]] == [
        "IC_1",
        f"{FORCE_PUSH_KEY_PREFIX}HRFP_1",
        f"{FORCE_PUSH_KEY_PREFIX}HRFP_2",
    ]


def test_a_hole_in_the_force_pushes_stores_no_part_of_the_timeline():
    harness = Harness()
    _bulk_repo(harness, 2)
    # A force-push page promising more and naming no cursor: a hole in half of
    # #1's timeline, and the whole of it is what may be stored.
    harness.transport.insight_force_pushes[(OWNER, NAME, 1)] = [
        page(fake.force_pushed("HRFP_1"), has_next=True, cursor=None)
    ]

    result = harness.press()

    assert result.ok and result.completed is True
    assert result.timelines_fetched == 1
    assert (REPO, 1) not in harness.writer.events
    assert (REPO, 2) in harness.writer.events
    assert harness.writer.unreadable_numbers(REPO) == (1,)


def test_a_hole_in_the_main_half_stores_no_part_of_the_timeline():
    harness = Harness()

    def timeline(number: int) -> tuple[dict, ...]:
        if number != 1:
            return (fake.insight_comment(f"IC_{number}"),)
        # A review whose replies name no cursor: a hole the fallback cannot
        # close either.
        return (fake.insight_review("PRR_1", more_comments=""),)

    _bulk_repo(harness, 2, timeline=timeline)

    result = harness.press()

    assert result.ok and result.completed is True
    assert result.timelines_fetched == 1
    assert (REPO, 1) not in harness.writer.events
    assert harness.writer.replacements == 1
    assert harness.writer.unreadable_numbers(REPO) == (1,)


def test_the_floor_mid_wave_stores_what_landed_and_loses_nothing():
    harness = Harness()
    _bulk_repo(harness, 25)

    # The list page, the first main batch, and the force pushes of the twelve
    # that batch overlaps.
    first = harness.press(rate_limit_floor=floor_after(3))

    assert first.rate_limited is True
    assert first.completed is False
    assert first.error is None
    # Ten pull requests hold both halves of their timeline; the rest hold
    # neither or only one, and none of those is stored.
    assert (first.prs_updated, first.timelines_fetched) == (25, 10)
    # Exactly three requests: no batch was sent that would cross the floor.
    assert len(harness.transport.graphql_calls) == 3
    assert harness.writer.replacements == 10
    state = harness.state()
    assert state.resume_cursor is None
    assert state.backfill_done is False

    harness.transport.graphql_calls.clear()
    second = harness.press()

    assert second.completed is True
    assert second.rate_limited is False
    # The page is read again from its first entry, so the five that went unread
    # are read now.
    assert [call["cursor"] for call in harness.list_calls()] == [None]
    assert len(harness.writer.events) == 25
    assert harness.state().backfill_done is True


def test_every_press_gets_further_into_a_page_than_the_last():
    harness = Harness()
    _bulk_repo(harness, 25)

    # Three requests a press: less than the page's timelines cost. The resume
    # cursor cannot hold a part of a page, so what keeps the walk moving is the
    # store: a timeline already stored whole is not read again.
    landed: list[int] = []
    asked: list[str] = []
    for index in range(1, 4):
        result = harness.press(rate_limit_floor=floor_after(3 * index))
        landed.append(len(harness.writer.events))
        asked.extend(node for call in harness.batch_calls() for node in call)
        harness.transport.graphql_calls.clear()

    assert landed == [10, 20, 25]
    assert result.completed is True
    # No pull request's timeline was asked for twice in all three presses.
    assert len(asked) == len(set(asked)) == 25
    assert harness.state().backfill_done is True


def _store_press(
    harness: Harness, writer: InsightsStore, **kwargs
) -> InsightsRefreshResult:
    """One press against the real store rather than the fake writer."""
    return asyncio.run(
        refresh_repository(
            writer,
            OWNER,
            NAME,
            github=harness.client,
            clock=lambda: NOW,
            **kwargs,
        )
    )


def test_a_snapshot_whose_timeline_never_landed_derives_nothing():
    harness = Harness()
    _bulk_repo(harness, 12)
    with Store(":memory:") as store:
        insights = InsightsStore(store)

        # The list page, the main batch of the first ten, and the force pushes of
        # the twelve it overlaps: #11 and #12 hold a snapshot and no timeline.
        first = _store_press(harness, insights, rate_limit_floor=floor_after(3))

        assert first.rate_limited is True
        assert [pr.number for pr in insights.prs(REPO)] == list(range(1, 11))
        # Serving one would derive a lifetime from a snapshot, wait and all.
        assert insights.skipped_count(REPO) == 2
        assert insights.unreadable_numbers(REPO) == ()
        assert {event.number for event in insights.events(REPO)} == set(range(1, 11))

        second = _store_press(harness, insights)

        assert second.completed is True
        assert [pr.number for pr in insights.prs(REPO)] == list(range(1, 13))
        assert insights.skipped_count(REPO) == 0
        # Only the two that were owed were read again.
        assert second.timelines_fetched == 2


def test_a_failed_batch_keeps_the_cursor_and_what_landed():
    harness = Harness()
    _bulk_repo(harness, 1, 1)

    class Flaky(fake.FakeTransport):
        async def graphql(self, query, variables):
            ids = variables.get("ids") or []
            if "nodes(ids:" in query and node_id(2) in ids:
                raise fake.FakeError("the batch is unreadable")
            return await super().graphql(query, variables)

    flaky = Flaky()
    flaky.insight_pulls = harness.transport.insight_pulls
    flaky.insight_timelines = harness.transport.insight_timelines
    harness.transport = flaky
    harness.client = GitHubClient(flaky)

    result = harness.press()

    assert result.error is not None
    assert "the batch is unreadable" in result.error
    assert result.completed is False
    # The first page's timeline landed and stays; the second page's did not, and
    # its cursor is where the next press starts.
    assert (REPO, 1) in harness.writer.events
    assert (REPO, 2) not in harness.writer.events
    state = harness.state()
    assert state.resume_cursor == "c1"
    assert state.backfill_done is False


# --- the state repair --------------------------------------------------------


def stored_event(
    key: str,
    kind: EventKind,
    at: str,
    *,
    number: int = 1,
    actor: str = "someone",
) -> TimelineEvent:
    """One event an older press left in the store."""
    return TimelineEvent(
        key=key,
        number=number,
        kind=kind,
        actor=actor,
        actor_association="NONE",
        review_state=None,
        subject=None,
        occurred_at=datetime.fromisoformat(at),
    )


def _quiet_walk(harness: Harness) -> None:
    """A repository the walk finds nothing changed in, so only a repair runs."""
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 9, tzinfo=timezone.utc),
        backfill_done=True,
        has_push_access=False,
    )
    harness.transport.insight_pulls[(OWNER, NAME)] = [page()]


def _suspect(
    harness: Harness,
    number: int,
    *,
    stored: Sequence[TimelineEvent] = (),
    truth: tuple[dict, ...] = (),
) -> None:
    """One pull request the store holds a timeline of unknown fitness for."""
    harness.writer.prs[(REPO, number)] = stored_pr(number)
    harness.writer.events[(REPO, number)] = list(stored)
    harness.writer.suspect.add((REPO, number))
    harness.transport.insight_timelines[(OWNER, NAME, number)] = [
        timeline_page(*truth)
    ]


def test_a_repair_replaces_the_fragile_events_and_keeps_the_rest():
    harness = Harness()
    _quiet_walk(harness)
    kept = [
        stored_event("IC_1", EventKind.COMMENT, "2026-03-01T10:00:00+00:00"),
        stored_event("PRR_1", EventKind.REVIEW, "2026-03-01T10:10:00+00:00"),
        stored_event("PRC_1", EventKind.PUSH, "2026-03-01T10:20:00+00:00"),
    ]
    _suspect(
        harness,
        1,
        stored=[
            *kept,
            # A close the timeline no longer holds: what a repair has to drop.
            stored_event("CE_old", EventKind.CLOSED, "2026-03-01T10:50:00+00:00"),
        ],
        truth=(
            fake.insight_comment("IC_1", at="2026-03-01T10:00:00Z"),
            fake.pushed("PRC_1", at="2026-03-01T10:20:00Z"),
            fake.force_pushed("HRFP_1", at="2026-03-01T10:25:00Z"),
            fake.ready_for_review("RFR_1", at="2026-03-01T10:30:00Z"),
            fake.closed("ME_1", at="2026-03-01T11:00:00Z", merged=True),
        ),
    )

    result = harness.press()

    assert result.ok and result.completed
    assert harness.writer.repairs == 1
    stored = harness.writer.events[(REPO, 1)]
    assert [event.key for event in stored] == [
        "IC_1",
        "PRR_1",
        "PRC_1",
        f"{FORCE_PUSH_KEY_PREFIX}HRFP_1",
        "RFR_1",
        "ME_1",
    ]
    # The events a repair never reads come back exactly as they were, the commit
    # push included: only a force-push-keyed push is replaced.
    assert [event for event in stored if event.key in {"IC_1", "PRR_1", "PRC_1"}] == kept
    assert harness.writer.suspect == set()


def test_a_repair_replaces_the_assignments_the_same_document_dropped():
    harness = Harness()
    _quiet_walk(harness)
    _suspect(
        harness,
        1,
        stored=[stored_event("IC_1", EventKind.COMMENT, "2026-03-01T10:00:00+00:00")],
        truth=(
            fake.insight_comment("IC_1", at="2026-03-01T10:00:00Z"),
            fake.ready_for_review("RFR_1", at="2026-03-01T10:30:00Z"),
            fake.assigned(
                "AE_1", actor="bob", assignee="carol", at="2026-03-01T10:40:00Z"
            ),
            fake.assigned(
                "UAE_1",
                actor="bob",
                assignee="carol",
                at="2026-03-01T10:45:00Z",
                removed=True,
            ),
        ),
    )

    harness.press()

    # The document that predates the split asked for the assignment types beside
    # the state ones, so a repair that read the states only would clear the flag
    # on a pull request whose assignee history is still empty — which the default
    # response rule and the snapshot assignee column both read.
    stored = harness.writer.events[(REPO, 1)]
    assert [event.key for event in stored] == ["IC_1", "RFR_1", "AE_1", "UAE_1"]
    assert [(event.kind, event.subject) for event in stored[2:]] == [
        (EventKind.ASSIGNED, "carol"),
        (EventKind.UNASSIGNED, "carol"),
    ]
    assert harness.writer.suspect == set()


def test_a_repair_reads_the_states_and_the_force_pushes_and_nothing_else():
    harness = Harness()
    _quiet_walk(harness)
    for number in range(1, 61):
        _suspect(harness, number, truth=(fake.ready_for_review(f"RFR_{number}"),))

    harness.press()

    # Twenty-five pull requests to a state document, twelve to a force-push one,
    # and a group's force-push queries stay inside that group.
    assert [len(ids) for ids in harness.state_calls()] == [25, 25, 10]
    assert [len(ids) for ids in harness.force_push_calls()] == [
        12,
        12,
        1,
        12,
        12,
        1,
        10,
    ]
    # The repair never reads a whole timeline: the main batch is the walk's, and
    # the walk found nothing.
    assert harness.batch_calls() == []
    assert harness.timeline_calls() == []
    assert harness.writer.repairs == 60


def test_a_repair_changes_nothing_the_second_time():
    harness = Harness()
    _quiet_walk(harness)
    _suspect(
        harness,
        1,
        stored=[stored_event("IC_1", EventKind.COMMENT, "2026-03-01T10:00:00+00:00")],
        truth=(
            fake.insight_comment("IC_1", at="2026-03-01T10:00:00Z"),
            fake.force_pushed("HRFP_1", at="2026-03-01T10:25:00Z"),
            fake.ready_for_review("RFR_1", at="2026-03-01T10:30:00Z"),
        ),
    )

    harness.press()
    once = list(harness.writer.events[(REPO, 1)])
    assert harness.writer.repairs == 1

    # The flag is what a repair spends, so a second press has nothing to do.
    harness.transport.graphql_calls.clear()
    harness.press()

    assert harness.writer.repairs == 1
    assert harness.writer.events[(REPO, 1)] == once
    assert harness.state_calls() == []
    assert harness.force_push_calls() == []

    # Flagged again, the same repair writes the same rows back.
    harness.writer.suspect.add((REPO, 1))
    harness.press()

    assert harness.writer.repairs == 2
    assert harness.writer.events[(REPO, 1)] == once


def test_a_repair_the_floor_stops_resumes_at_the_next_press():
    harness = Harness()
    _quiet_walk(harness)
    for number in range(1, 61):
        _suspect(harness, number, truth=(fake.ready_for_review(f"RFR_{number}"),))

    # The first group: one state query and three force-push queries. The second
    # group's state query is the request the floor turns away.
    first = harness.press(rate_limit_floor=floor_after(4))

    assert first.rate_limited is True
    assert harness.writer.repairs == 25
    assert [number for _, number in sorted(harness.writer.suspect)] == list(
        range(26, 61)
    )
    assert [
        payload["detail"]
        for payload in harness.payloads()
        if payload["source"] == SOURCE_REPAIR
    ] == [
        "0/60 to repair",
        "25/60 repaired",
        "25/60 repaired · rate limit floor reached, press again after reset",
    ]

    harness.transport.graphql_calls.clear()
    second = harness.press()

    assert second.ok and second.completed
    assert harness.writer.repairs == 60
    assert harness.writer.suspect == set()
    # Forward progress: the twenty-five already repaired are not read again.
    assert [len(ids) for ids in harness.state_calls()] == [25, 10]


def test_a_hole_during_a_repair_marks_the_pull_request_and_moves_on():
    harness = Harness()
    _quiet_walk(harness)
    for number in (1, 2):
        _suspect(harness, number, truth=(fake.ready_for_review(f"RFR_{number}"),))
    # #1's force pushes promise more and name no cursor: a hole a repair cannot
    # close, and must not wedge on.
    harness.transport.insight_force_pushes[(OWNER, NAME, 1)] = [
        page(fake.force_pushed("HRFP_1"), has_next=True, cursor=None)
    ]

    result = harness.press()

    assert result.ok and result.completed is True
    assert harness.writer.repairs == 1
    assert harness.writer.unreadable_numbers(REPO) == (1,)
    assert (REPO, 2) not in harness.writer.suspect


def test_a_repair_cut_short_mid_group_keeps_what_landed():
    harness = Harness()
    _quiet_walk(harness)
    for number in range(1, 25):
        _suspect(harness, number, truth=(fake.ready_for_review(f"RFR_{number}"),))

    # The group's one state query and the first of its two force-push queries.
    result = harness.press(rate_limit_floor=floor_after(2))

    assert result.rate_limited is True
    # Twelve pull requests hold both halves and are repaired; the rest keep the
    # flag that brings the next press back to them.
    assert harness.writer.repairs == 12
    assert [number for _, number in sorted(harness.writer.suspect)] == list(
        range(13, 25)
    )


def test_a_suspect_the_retry_lands_whole_needs_no_repair():
    harness = Harness()
    _quiet_walk(harness)
    _suspect(
        harness,
        1,
        truth=(
            fake.insight_comment("IC_1", at="2026-03-01T10:00:00Z"),
            fake.force_pushed("HRFP_1", at="2026-03-01T10:25:00Z"),
        ),
    )
    harness.writer.unreadable.add((REPO, 1))

    result = harness.press()

    assert result.ok and result.completed
    # A whole timeline supersedes a repair: the retry stores every kind at once,
    # which clears both marks.
    assert [call["number"] for call in harness.timeline_calls()] == [1]
    assert harness.state_calls() == []
    assert harness.writer.repairs == 0
    assert harness.writer.unreadable_numbers(REPO) == ()
    assert harness.writer.suspect == set()
    assert [event.key for event in harness.writer.events[(REPO, 1)]] == [
        "IC_1",
        f"{FORCE_PUSH_KEY_PREFIX}HRFP_1",
    ]


def test_a_suspect_still_unreadable_is_no_repair_candidate():
    harness = Harness()
    _quiet_walk(harness)
    # Suspect, unreadable, and registered nowhere: the retry cannot close it.
    harness.writer.prs[(REPO, 1)] = stored_pr(1)
    harness.writer.events[(REPO, 1)] = []
    harness.writer.suspect.add((REPO, 1))
    harness.writer.unreadable.add((REPO, 1))

    result = harness.press()

    assert result.ok and result.completed
    # Nothing derives from an unreadable timeline, so repairing it buys nothing.
    assert harness.state_calls() == []
    assert harness.force_push_calls() == []
    assert harness.writer.repairs == 0
    assert harness.writer.unreadable_numbers(REPO) == (1,)
    assert (REPO, 1) in harness.writer.suspect


def test_a_repair_names_itself_in_the_progress_stream():
    harness = Harness()
    _quiet_walk(harness)
    for number in (1, 2):
        _suspect(harness, number, truth=(fake.ready_for_review(f"RFR_{number}"),))

    harness.press()
    lines = [
        (payload["type"], payload["detail"])
        for payload in harness.payloads()
        if payload["source"] == SOURCE_REPAIR
    ]

    assert lines == [
        ("source_started", "0/2 to repair"),
        ("source_started", "2/2 repaired"),
        ("source_done", "2/2 repaired"),
    ]


def test_a_press_with_nothing_to_repair_says_nothing_about_it():
    harness = Harness()
    one_pr_repo(harness)

    harness.press()

    assert not any(
        payload["source"] == SOURCE_REPAIR for payload in harness.payloads()
    )


def test_a_state_page_that_promises_more_is_paged_on_its_own():
    harness = Harness()
    _quiet_walk(harness)
    # A pull request drafted and readied more times than one page carries.
    churn = tuple(
        (
            fake.convert_to_draft(f"CTD_{index}", at=f"2026-03-01T10:{index:02d}:00Z")
            if index % 2
            else fake.ready_for_review(
                f"RFR_{index}", at=f"2026-03-01T10:{index:02d}:00Z"
            )
        )
        for index in range(STATE_PAGE_SIZE + 3)
    )
    _suspect(harness, 1, truth=churn)

    result = harness.press()

    assert result.ok and result.completed
    # The batched page carried twelve and said so; the rest came from the cursor
    # it named, which is worth believing in a document sized to answer whole.
    assert [len(ids) for ids in harness.state_calls()] == [1]
    assert [call["cursor"] for call in harness.calls("InsightsStatePage")] == ["c1"]
    assert harness.writer.repairs == 1
    assert [event.key for event in harness.writer.events[(REPO, 1)]] == [
        entry["id"] for entry in churn
    ]


def test_the_state_batch_stays_inside_the_measured_ceiling():
    # This document selects no force pushes, but it is narrow and held to the
    # force-push bracket anyway, by nodes times page size — the count the
    # bracket is of. The bracket counts entries asked for, so the seven item
    # types it selects cost it nothing.
    assert len(STATE_ITEM_TYPES) == 7
    assert STATE_BATCH_SIZE * STATE_PAGE_SIZE == 300
    assert STATE_BATCH_SIZE * STATE_PAGE_SIZE <= _MEASURED_ENTRY_CEILING


def test_a_repair_reads_every_type_the_truncation_could_drop():
    # The dropped types are whatever the lossy document selected beside the
    # content types, which were never dropped. A type missing here is a type a
    # repair clears the flag without having read.
    content = {"ISSUE_COMMENT", "PULL_REQUEST_REVIEW", "PULL_REQUEST_COMMIT"}
    droppable = set(PR_TIMELINE_ITEM_TYPES) - content
    assert droppable == set(STATE_ITEM_TYPES) | set(FORCE_PUSH_ITEM_TYPES)


def test_every_paged_document_spends_the_cursor_it_takes():
    # A document that declares `$cursor` and never passes it answers its first
    # page for ever, and a loop that believes `hasNextPage` never ends. Nothing
    # about the answers says which page they are.
    for document in (
        REPO_PULL_REQUEST_PAGE,
        PR_TIMELINE,
        PR_FORCE_PUSH_PAGE,
        PR_STATE_PAGE,
        REVIEW_COMMENT_PAGE,
    ):
        assert "$cursor: String" in document
        assert "after: $cursor" in document


def test_the_repair_batch_sizes_are_the_measured_ones():
    assert (STATE_BATCH_SIZE, FORCE_PUSH_BATCH_SIZE, NODES_BATCH_SIZE) == (25, 12, 10)


# --- review-thread comments --------------------------------------------------


def _review_comment_calls(harness: Harness) -> list[Mapping]:
    return [
        variables
        for query, variables in harness.transport.graphql_calls
        if "node(id: $id)" in query
    ]


def _one_review_repo(harness: Harness, review: Mapping) -> None:
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(1))
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 1)] = [timeline_page(review)]


def test_a_reviews_extra_thread_comments_are_paged_and_stored():
    harness = Harness()
    _one_review_repo(
        harness,
        fake.insight_review(
            "PRR_1",
            comments=(fake.review_comment("PRRC_1", at="2026-03-01T10:01:00Z"),),
            more_comments="c1",
        ),
    )
    harness.transport.review_comments["PRR_1"] = [
        page(),
        page(
            fake.review_comment("PRRC_2", at="2026-03-01T10:02:00Z"),
            has_next=True,
            cursor="c2",
        ),
        page(fake.review_comment("PRRC_3", at="2026-03-01T10:03:00Z")),
    ]

    result = harness.press()

    assert result.ok and result.timelines_fetched == 1
    assert [event.key for event in harness.writer.events[(REPO, 1)]] == [
        "PRR_1",
        "PRRC_1",
        "PRRC_2",
        "PRRC_3",
    ]
    assert [call["cursor"] for call in _review_comment_calls(harness)] == ["c1", "c2"]


def test_a_review_whose_extra_comments_name_no_cursor_is_marked_unreadable():
    harness = Harness()
    _one_review_repo(
        harness,
        fake.insight_review(
            "PRR_1",
            comments=(fake.review_comment("PRRC_1"),),
            more_comments="",
        ),
    )

    result = harness.press()

    assert result.completed is True
    assert result.timelines_fetched == 0
    assert (REPO, 1) not in harness.writer.events
    assert harness.writer.unreadable_numbers(REPO) == (1,)
    assert _review_comment_calls(harness) == []


def test_a_review_whose_extra_comments_cannot_be_read_is_marked_unreadable():
    harness = Harness()
    _one_review_repo(
        harness,
        fake.insight_review(
            "PRR_1",
            comments=(fake.review_comment("PRRC_1"),),
            more_comments="c1",
        ),
    )
    # No pages registered: the fake answers with a null node.

    result = harness.press()

    assert result.completed is True
    assert result.timelines_fetched == 0
    assert (REPO, 1) not in harness.writer.events
    assert harness.writer.unreadable_numbers(REPO) == (1,)


def test_review_comments_cut_short_by_the_floor_are_not_stored():
    harness = Harness()
    _one_review_repo(
        harness,
        fake.insight_review("PRR_1", more_comments="c1"),
    )
    harness.transport.review_comments["PRR_1"] = [
        page(),
        page(fake.review_comment("PRRC_2"), has_next=True, cursor="c2"),
        page(fake.review_comment("PRRC_3")),
    ]

    # The list page, the timeline page, and one page of review comments.
    result = harness.press(rate_limit_floor=floor_after(3))

    assert result.rate_limited is True
    assert result.timelines_fetched == 0
    assert (REPO, 1) not in harness.writer.events
    # The floor is not a hole: nothing about #1 is unreadable.
    assert harness.writer.unreadable_numbers(REPO) == ()
    assert result.completed is False


def test_a_pending_reviews_extra_comments_are_never_asked_for():
    harness = Harness()
    _one_review_repo(
        harness, fake.insight_review("PRR_1", submitted=None, more_comments="c1")
    )

    result = harness.press()

    assert result.timelines_fetched == 1
    assert harness.writer.events[(REPO, 1)] == []
    assert _review_comment_calls(harness) == []


def test_a_pull_request_that_vanished_keeps_its_stored_timeline():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(1))
    ]
    # No timeline registered: the fake answers with a null `pullRequest`.

    result = harness.press()

    assert result.prs_updated == 1
    assert result.timelines_fetched == 0
    assert result.completed is True
    assert harness.writer.replacements == 0
    assert harness.writer.unreadable_numbers(REPO) == (1,)


# --- the rate-limit floor ----------------------------------------------------


def _two_page_repo(harness: Harness) -> None:
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(2), has_next=True, cursor="c1"),
        page(fake.insight_pull_request(1, updated_at="2026-02-01T12:00:00Z")),
    ]
    for number in (1, 2):
        harness.transport.insight_timelines[(OWNER, NAME, number)] = [
            timeline_page(fake.insight_comment(f"IC_{number}"))
        ]


def test_a_floor_stop_persists_the_cursor_and_the_next_press_finishes():
    harness = Harness()
    _two_page_repo(harness)

    # Both list pages — the second is asked for while the first page's timelines
    # run — and both halves of the first page's one timeline. The second page's
    # timeline is the request the floor turns away.
    first = harness.press(rate_limit_floor=floor_after(4))

    assert first.rate_limited is True
    assert first.completed is False
    assert first.error is None
    # Both pages were walked, so both pull requests are stored. Only the first
    # page's timeline landed, and only that page is cursored.
    assert harness.writer.numbers() == [1, 2]
    assert (REPO, 2) in harness.writer.events
    assert (REPO, 1) not in harness.writer.events
    state = harness.state()
    assert state.resume_cursor == "c1"
    assert state.backfill_done is False
    # The mark this press took, held back until a press finishes the walk.
    assert state.watermark is None
    assert state.pending_watermark == datetime(
        2026, 3, 1, 11, 59, 59, tzinfo=timezone.utc
    )

    harness.transport.graphql_calls.clear()
    second = harness.press()

    assert second.completed is True
    assert second.rate_limited is False
    # Resumed from the stored cursor: the first page is never read again.
    assert [call["cursor"] for call in harness.list_calls()] == ["c1"]
    assert harness.writer.numbers() == [1, 2]
    assert len(harness.writer.events) == 2
    resumed = harness.state()
    assert resumed.backfill_done is True
    assert resumed.resume_cursor is None
    assert resumed.pending_watermark is None
    # The instant the backfill started, not the older page it finished on.
    assert resumed.watermark == datetime(2026, 3, 1, 11, 59, 59, tzinfo=timezone.utc)


def test_the_default_floor_is_a_thousand_points():
    harness = Harness()
    _two_page_repo(harness)
    # Two requests of room above the floor the module holds by default.
    harness.transport.rate_limit_remaining = 1002

    result = harness.press()

    assert result.rate_limited is True
    assert result.completed is False
    assert len(harness.transport.graphql_calls) == 2
    assert harness.transport.rate_limit_remaining == 1000


def test_a_floor_the_caller_chose_is_the_one_the_press_stops_at():
    harness = Harness()
    _bulk_repo(harness, 25)
    harness.transport.rate_limit_remaining = 4003

    result = harness.press(rate_limit_floor=4000)

    assert result.rate_limited is True
    # The list page and the first pair of batches: the third request would have
    # taken the limit to the floor.
    assert len(harness.transport.graphql_calls) == 3
    assert result.timelines_fetched == 10
    assert harness.transport.rate_limit_remaining == 4000


def test_the_floor_reserves_what_a_request_really_costs():
    harness = Harness()
    _bulk_repo(harness, 25)
    # Points are not requests: GitHub bills a batched document several times a
    # list page. The floor has to stop on the points, not on the count.
    harness.transport.rate_limit_cost = 11
    # The list page and the first pair of batches behind it fit above the floor;
    # the third request does not. Reserving a point a request would have sent it
    # and left the limit at 996.
    harness.transport.rate_limit_remaining = 1040
    harness.transport.graphql_turns = 1

    result = harness.press()

    assert result.rate_limited is True
    assert len(harness.transport.graphql_calls) == 3
    assert result.timelines_fetched == 10
    # The reading never goes under the floor once a cost has been observed.
    assert harness.transport.rate_limit_remaining == 1007


def test_requests_in_flight_are_counted_against_the_floor():
    harness = Harness()
    _bulk_repo(harness, 25)
    # Every call now waits a turn before it answers, so all six batches reach
    # their floor check while the reading still says what it said before any of
    # them was sent. Counting only that reading would send all six.
    harness.transport.graphql_turns = 1

    result = harness.press(rate_limit_floor=floor_after(3))

    assert result.rate_limited is True
    assert len(harness.transport.graphql_calls) == 3
    assert result.timelines_fetched == 10
    assert harness.writer.replacements == 10


def test_a_timeline_cut_short_by_the_floor_is_not_stored():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(1))
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 1)] = [
        timeline_page(fake.insight_comment("IC_1"), has_next=True, cursor="c1"),
        timeline_page(fake.insight_comment("IC_2")),
    ]

    result = harness.press(rate_limit_floor=floor_after(2))

    assert result.rate_limited is True
    assert result.timelines_fetched == 0
    assert (REPO, 1) not in harness.writer.events
    assert harness.state().backfill_done is False


def test_the_floor_stop_names_itself_in_the_progress_stream():
    harness = Harness()
    _two_page_repo(harness)

    harness.press(rate_limit_floor=floor_after(3))
    payloads = harness.payloads()

    assert payloads[-1]["type"] == "refresh_done"
    assert payloads[-1]["detail"].endswith(
        "· rate limit floor reached, press again after reset"
    )


# --- the pipeline ------------------------------------------------------------


_OPERATION_KINDS = {
    "InsightsPullRequestPage": "list",
    "InsightsTimelineBatch": "batch",
    "InsightsForcePushBatch": "pushes",
    "InsightsTimeline": "timeline",
    "InsightsStateBatch": "states",
}


def _query_kinds(harness: Harness) -> list[str]:
    """What each GraphQL call asked for, in the order the calls went out."""
    kinds = []
    for query, _ in harness.transport.graphql_calls:
        for operation, kind in _OPERATION_KINDS.items():
            if f"query {operation}(" in query:
                kinds.append(kind)
                break
        else:
            kinds.append("other")
    return kinds


def test_the_next_list_page_is_asked_for_while_the_timelines_run():
    harness = Harness()
    _bulk_repo(harness, 1, 1)

    result = harness.press()

    assert result.ok and result.completed
    # Both list pages go out before either page's timelines land. Walking one
    # page at a time would read list, batch, pushes, list, batch, pushes.
    assert _query_kinds(harness) == [
        "list",
        "list",
        "batch",
        "pushes",
        "batch",
        "pushes",
    ]


def test_the_cursor_never_moves_past_a_page_whose_timelines_failed():
    harness = Harness()
    _bulk_repo(harness, 1, 1)

    class Slow(fake.FakeTransport):
        """The first page's timelines answer last, and answer with a failure."""

        async def graphql(self, query, variables):
            if "nodes(ids:" in query and node_id(1) in (variables.get("ids") or []):
                for _ in range(10):
                    await asyncio.sleep(0)
                raise fake.FakeError("page one's timelines are unreadable")
            return await super().graphql(query, variables)

    slow = Slow()
    slow.insight_pulls = harness.transport.insight_pulls
    slow.insight_timelines = harness.transport.insight_timelines
    harness.transport = slow
    harness.client = GitHubClient(slow)

    result = harness.press()

    assert result.error is not None
    assert "page one's timelines are unreadable" in result.error
    assert result.completed is False
    # The second page's timelines landed first, and are stored: an upsert costs
    # the next press a re-read and loses nothing.
    assert (REPO, 2) in harness.writer.events
    assert (REPO, 1) not in harness.writer.events
    # The cursor stays behind the page that failed, whatever landed after it.
    state = harness.state()
    assert state.resume_cursor is None
    assert state.backfill_done is False


def test_a_failed_page_stops_the_cursor_even_where_later_pages_are_stored():
    harness = Harness()
    _bulk_repo(harness, 1, 1, 1, 1)

    class Flaky(fake.FakeTransport):
        async def graphql(self, query, variables):
            if "nodes(ids:" in query and node_id(2) in (variables.get("ids") or []):
                raise fake.FakeError("page two's timelines are unreadable")
            return await super().graphql(query, variables)

    flaky = Flaky()
    flaky.insight_pulls = harness.transport.insight_pulls
    flaky.insight_timelines = harness.transport.insight_timelines
    harness.transport = flaky
    harness.client = GitHubClient(flaky)

    result = harness.press()

    assert result.error is not None
    assert "page two's timelines are unreadable" in result.error
    # Page three's timelines were in flight when page two failed, and landed.
    # The cursor still names the last page stored whole, which is page one: a
    # cursor at page three would lose page two for good.
    assert harness.state().resume_cursor == "c1"
    assert harness.state().backfill_done is False
    assert (REPO, 1) in harness.writer.events
    assert (REPO, 2) not in harness.writer.events
    assert (REPO, 3) in harness.writer.events


def test_a_timeline_github_would_not_answer_for_is_marked_and_skipped():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(3), has_next=True, cursor="c1"),
        page(fake.insight_pull_request(2), has_next=True, cursor="c2"),
        page(fake.insight_pull_request(1)),
    ]
    for number in (1, 3):
        harness.transport.insight_timelines[(OWNER, NAME, number)] = [
            timeline_page(fake.insight_comment(f"IC_{number}"))
        ]
    # #2's timeline is registered nowhere: the batch answers a null node, and
    # the read that falls back to it answers a null pull request. Nothing about
    # that is the floor.

    first = harness.press()

    assert first.error is None
    assert first.rate_limited is False
    # One pull request GitHub will not answer for cannot hold the walk: the mark
    # takes it out of the page instead, and the walk finishes.
    assert first.completed is True
    assert (REPO, 2) in harness.writer.prs
    assert (REPO, 2) not in harness.writer.events
    assert harness.writer.unreadable_numbers(REPO) == (2,)
    assert harness.state().resume_cursor is None
    assert harness.state().backfill_done is True

    harness.transport.insight_timelines[(OWNER, NAME, 2)] = [
        timeline_page(fake.insight_comment("IC_2"))
    ]
    harness.transport.graphql_calls.clear()
    second = harness.press()

    # The retry read #2 on its own and cleared the mark. The delta walk walks the
    # three the watermark margin holds and reads none of their timelines again:
    # GitHub has not touched them since the press that stored them whole.
    assert second.completed is True
    assert second.timelines_fetched == 1
    assert harness.batch_calls() == []
    assert [call["number"] for call in harness.timeline_calls()] == [2]
    assert [event.key for event in harness.writer.events[(REPO, 2)]] == ["IC_2"]
    assert harness.writer.unreadable_numbers(REPO) == ()
    assert len(harness.writer.events) == 3


def test_a_press_after_a_mark_tries_the_timeline_again_and_re_marks_it():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(1))
    ]
    # Registered nowhere, this press and the next: the hole does not close.

    first = harness.press()

    assert first.completed is True
    assert harness.writer.unreadable_numbers(REPO) == (1,)
    marks = harness.writer.marks

    harness.transport.graphql_calls.clear()
    second = harness.press()

    # The retry goes out before the walk, so the mark costs one read a press.
    assert [call["number"] for call in harness.timeline_calls()] == [1, 1]
    assert second.completed is True
    assert second.timelines_fetched == 0
    assert harness.writer.marks > marks
    assert harness.writer.unreadable_numbers(REPO) == (1,)


def test_the_retry_the_floor_turns_away_leaves_the_mark_and_the_walk_alone():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(1))
    ]

    assert harness.press().completed is True
    assert harness.writer.unreadable_numbers(REPO) == (1,)
    marks = harness.writer.marks

    harness.transport.insight_timelines[(OWNER, NAME, 1)] = [
        timeline_page(fake.insight_comment("IC_1"))
    ]
    harness.transport.graphql_calls.clear()
    second = harness.press(rate_limit_floor=floor_after(0))

    assert second.rate_limited is True
    assert second.completed is False
    assert harness.transport.graphql_calls == []
    # A press the floor turned away leaves the marks exactly as it found them.
    assert harness.writer.marks == marks
    assert harness.writer.unreadable_numbers(REPO) == (1,)


def test_a_timeline_page_naming_no_cursor_does_not_stop_the_list_cursor():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(2), has_next=True, cursor="c1"),
        page(fake.insight_pull_request(1)),
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 1)] = [
        timeline_page(fake.insight_comment("IC_1"))
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 2)] = [
        timeline_page(fake.insight_comment("IC_2"), has_next=True, cursor=None)
    ]

    result = harness.press()

    assert result.error is None
    assert result.rate_limited is False
    assert result.completed is True
    assert (REPO, 2) not in harness.writer.events
    assert harness.writer.unreadable_numbers(REPO) == (2,)
    # The walk finished, so the resume cursor is spent, not held at page one.
    assert harness.state().resume_cursor is None
    assert harness.state().backfill_done is True


def test_a_press_leaves_no_request_of_its_own_running():
    harness = Harness()
    _bulk_repo(harness, 5, 5)
    harness.transport.graphql_turns = 1

    async def press_then_cancel() -> tuple[int, int, int]:
        task = asyncio.create_task(
            refresh_repository(
                harness.writer,
                OWNER,
                NAME,
                github=harness.client,
                clock=lambda: NOW,
            )
        )
        # Far enough in for the pipeline to hold pages either side of a
        # boundary, then taken away mid-flight.
        for _ in range(6):
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        left = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        settled = harness.writer.replacements
        # Nothing of this press can still be waiting to write.
        for _ in range(10):
            await asyncio.sleep(0)
        return len(left), settled, harness.writer.replacements

    leaked, settled, after = asyncio.run(press_then_cancel())

    assert leaked == 0
    assert settled == after
    # It really was cut off part way: the repository holds ten pull requests.
    assert after < 10


# --- delta walks -------------------------------------------------------------


def _delta_harness() -> Harness:
    harness = Harness()
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 2, 12, tzinfo=timezone.utc),
        backfill_done=True,
        has_push_access=False,
    )
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(
            fake.insight_pull_request(3, updated_at="2026-03-05T12:00:00Z"),
            fake.insight_pull_request(2, updated_at="2026-03-01T12:00:00Z"),
            has_next=True,
            cursor="c1",
        ),
        page(fake.insight_pull_request(1, updated_at="2026-01-01T12:00:00Z")),
    ]
    for number in (1, 2, 3):
        harness.transport.insight_timelines[(OWNER, NAME, number)] = [
            timeline_page(fake.insight_comment(f"IC_{number}"))
        ]
    return harness


def test_delta_walk_stops_at_the_watermark():
    harness = _delta_harness()

    result = harness.press()

    assert result.completed is True
    assert result.pages == 1
    # #2 is older than the watermark, so the walk stopped on it and never asked
    # for the second page.
    assert harness.writer.numbers() == [3]
    assert [call["cursor"] for call in harness.list_calls()] == [None]
    # One batch, holding the one pull request the walk did not stop on, and no
    # single-pull-request read behind it.
    assert harness.batch_calls() == [[node_id(3)]]
    assert harness.timeline_calls() == []
    assert harness.state().watermark == datetime(
        2026, 3, 5, 11, 59, 59, tzinfo=timezone.utc
    )


def test_delta_walk_stopped_by_the_floor_leaves_the_watermark_alone():
    harness = _delta_harness()
    before = harness.state().watermark

    result = harness.press(rate_limit_floor=floor_after(1))

    assert result.rate_limited is True
    assert result.completed is False
    assert harness.state().watermark == before
    assert harness.state().last_refreshed_at == NOW


def test_a_repeated_completed_refresh_changes_nothing():
    harness = _delta_harness()
    harness.press()
    stored = dict(harness.writer.prs)
    events = {key: list(value) for key, value in harness.writer.events.items()}
    state = harness.state()

    harness.transport.graphql_calls.clear()
    again = harness.press()

    assert again.completed is True
    assert again.pages == 1
    assert harness.writer.prs == stored
    assert harness.writer.events == events
    assert harness.state().watermark == state.watermark
    # The pull request sitting on the watermark's second is walked again — the
    # boundary is re-walked on purpose — but its stored timeline is whole at the
    # updatedAt GitHub still reports, so no timeline read goes out at all.
    assert harness.batch_calls() == []
    assert harness.force_push_calls() == []
    assert harness.timeline_calls() == []


def test_a_delta_walk_stopped_by_the_floor_resumes_where_it_stopped():
    harness = Harness()
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 2, 12, tzinfo=timezone.utc),
        backfill_done=True,
        has_push_access=False,
    )
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(
            fake.insight_pull_request(3, updated_at="2026-03-05T12:00:00Z"),
            has_next=True,
            cursor="c1",
        ),
        page(
            fake.insight_pull_request(2, updated_at="2026-03-04T12:00:00Z"),
            has_next=True,
            cursor="c2",
        ),
        page(fake.insight_pull_request(1, updated_at="2026-01-01T12:00:00Z")),
    ]
    for number in (1, 2, 3):
        harness.transport.insight_timelines[(OWNER, NAME, number)] = [
            timeline_page(fake.insight_comment(f"IC_{number}"))
        ]

    # Two list pages and both halves of the first page's one timeline.
    first = harness.press(rate_limit_floor=floor_after(4))

    assert first.rate_limited is True
    assert first.completed is False
    assert (REPO, 3) in harness.writer.events
    assert (REPO, 2) not in harness.writer.events
    state = harness.state()
    # A delta walk stores a resume point too, or a changed set larger than one
    # press's headroom is never reached: every press would re-walk page one.
    assert state.resume_cursor == "c1"
    assert state.pending_watermark == datetime(
        2026, 3, 5, 11, 59, 59, tzinfo=timezone.utc
    )
    # The watermark in force does not move until a walk has passed it whole.
    assert state.watermark == datetime(2026, 3, 2, 12, tzinfo=timezone.utc)

    harness.transport.graphql_calls.clear()
    second = harness.press()

    assert second.completed is True
    assert second.rate_limited is False
    # Forward progress: page one is not read again.
    assert [call["cursor"] for call in harness.list_calls()] == ["c1", "c2"]
    # #1 is older than the watermark, so the walk stopped on it and never
    # fetched it: the changed set was #3 and #2.
    assert len(harness.writer.events) == 2
    resumed = harness.state()
    assert resumed.resume_cursor is None
    assert resumed.pending_watermark is None
    # The first press's mark, not this press's newest: #3 changed at 03-05 and a
    # watermark of this press's own 03-04 would claim ground nothing walked.
    assert resumed.watermark == datetime(
        2026, 3, 5, 11, 59, 59, tzinfo=timezone.utc
    )

    harness.transport.graphql_calls.clear()
    again = harness.press()

    assert again.completed is True
    # Nothing changed on GitHub, so the third press walks the watermark's
    # boundary and stores what was already there.
    assert again.prs_updated == 1
    assert len(harness.writer.events) == 2


def test_a_refetched_pull_request_replaces_its_events():
    harness = _delta_harness()
    harness.press()
    assert [event.key for event in harness.writer.events[(REPO, 3)]] == ["IC_3"]

    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 2, 12, tzinfo=timezone.utc),
        backfill_done=True,
    )
    # GitHub says #3 changed, so this press reads its timeline again.
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(3, updated_at="2026-03-06T12:00:00Z"))
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 3)] = [
        timeline_page(fake.insight_comment("IC_9"))
    ]
    harness.press()

    assert [event.key for event in harness.writer.events[(REPO, 3)]] == ["IC_9"]


# --- the fetch bound ---------------------------------------------------------

#: What the bounds cut at, measured from the clock the harness presses with.
CUT_3M = datetime(2025, 12, 10, 12, tzinfo=timezone.utc)
CUT_1Y = datetime(2025, 3, 10, 12, tzinfo=timezone.utc)
CUT_5Y = datetime(2021, 3, 10, 12, tzinfo=timezone.utc)


def _deep_repo(harness: Harness) -> None:
    """Three pull requests spread over years, one to a page."""
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(
            fake.insight_pull_request(3, updated_at="2026-03-05T12:00:00Z"),
            has_next=True,
            cursor="c1",
        ),
        page(
            fake.insight_pull_request(2, updated_at="2023-06-01T12:00:00Z"),
            has_next=True,
            cursor="c2",
        ),
        page(fake.insight_pull_request(1, updated_at="2019-01-01T12:00:00Z")),
    ]
    for number in (1, 2, 3):
        harness.transport.insight_timelines[(OWNER, NAME, number)] = [
            timeline_page(fake.insight_comment(f"IC_{number}"))
        ]


def test_a_bounded_backfill_stops_at_the_cutoff_and_records_it():
    """The bound is what a first press walks to, not all time."""
    harness = Harness()
    _deep_repo(harness)
    harness.writer.states[REPO] = RepoFetchState(bound=FetchBound.THREE_MONTHS)

    result = harness.press()

    assert result.ok and result.completed
    # #2 was last updated before the bound, so the walk stopped on it and never
    # asked for the page behind it.
    assert harness.writer.numbers() == [3]
    assert [call["cursor"] for call in harness.list_calls()] == [None, "c1"]
    assert harness.batch_calls() == [[node_id(3)]]
    state = harness.state()
    assert state.backfill_done is True
    assert state.backfill_cutoff == CUT_3M
    assert state.bound is FetchBound.THREE_MONTHS


def test_an_unbounded_backfill_that_runs_out_records_no_depth():
    """No cutoff stopped it, so it reached the true beginning."""
    harness = Harness()
    one_pr_repo(harness)

    harness.press()

    state = harness.state()
    assert state.backfill_done is True
    assert state.backfill_cutoff is None


def test_widening_the_bound_reopens_the_backfill_from_a_fresh_cursor():
    """A wider bound admits history no press has read, so it is read now."""
    harness = Harness()
    _deep_repo(harness)
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 4, 12, tzinfo=timezone.utc),
        resume_cursor="stale",
        backfill_done=True,
        backfill_cutoff=CUT_1Y,
        bound=FetchBound.FIVE_YEARS,
    )

    result = harness.press()

    assert result.completed is True
    # A fresh walk, not a resume: the stored cursor belongs to the shallower
    # bound and says nothing about where the deeper history starts.
    assert [call["cursor"] for call in harness.list_calls()] == [None, "c1", "c2"]
    # #1 was last updated before the five-year bound; #2 was not.
    assert harness.writer.numbers() == [2, 3]
    assert harness.state().backfill_cutoff == CUT_5Y


def test_widening_to_all_time_reopens_and_records_the_true_beginning():
    """All time is the absence of a bound, and it is wider than any of them."""
    harness = Harness()
    _deep_repo(harness)
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 4, 12, tzinfo=timezone.utc),
        backfill_done=True,
        backfill_cutoff=CUT_5Y,
    )

    result = harness.press()

    assert result.completed is True
    assert harness.writer.numbers() == [1, 2, 3]
    assert harness.state().backfill_cutoff is None


def test_narrowing_the_bound_neither_reopens_nor_forgets_the_depth():
    """Narrowing never discards what is stored."""
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(
            fake.insight_pull_request(3, updated_at="2026-03-05T12:00:00Z"),
            fake.insight_pull_request(2, updated_at="2026-03-01T12:00:00Z"),
            has_next=True,
            cursor="c1",
        ),
        page(fake.insight_pull_request(1, updated_at="2025-06-01T12:00:00Z")),
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 3)] = [
        timeline_page(fake.insight_comment("IC_3"))
    ]
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 2, 12, tzinfo=timezone.utc),
        backfill_done=True,
        backfill_cutoff=CUT_1Y,
        bound=FetchBound.THREE_MONTHS,
    )

    result = harness.press()

    assert result.completed is True
    # A delta walk against the watermark, not a backfill: #2 sits behind it.
    assert harness.writer.numbers() == [3]
    assert harness.state().backfill_cutoff == CUT_1Y


def test_a_delta_walk_stops_at_the_bound_when_it_is_later_than_the_watermark():
    """PRs last updated before the bound are not walked, watermark or not."""
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(
            fake.insight_pull_request(3, updated_at="2026-03-05T12:00:00Z"),
            fake.insight_pull_request(2, updated_at="2025-08-01T12:00:00Z"),
            has_next=True,
            cursor="c1",
        ),
        page(fake.insight_pull_request(1, updated_at="2025-07-01T12:00:00Z")),
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 3)] = [
        timeline_page(fake.insight_comment("IC_3"))
    ]
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2025, 6, 1, 12, tzinfo=timezone.utc),
        backfill_done=True,
        bound=FetchBound.THREE_MONTHS,
    )

    result = harness.press()

    assert result.completed is True
    # #2 is newer than the watermark and older than the bound, so the bound is
    # what stopped the walk.
    assert harness.writer.numbers() == [3]
    assert [call["cursor"] for call in harness.list_calls()] == [None]


def test_the_remembered_bound_survives_a_press():
    """The caret's choice is per repository, so a press carries it through."""
    harness = Harness()
    one_pr_repo(harness)
    harness.writer.states[REPO] = RepoFetchState(bound=FetchBound.ONE_YEAR)

    harness.press()

    assert harness.state().bound is FetchBound.ONE_YEAR


def test_a_bounded_backfill_says_the_bound_it_walks():
    """The progress line has to say how deep this press is going."""
    harness = Harness()
    one_pr_repo(harness)
    harness.writer.states[REPO] = RepoFetchState(bound=FetchBound.FIVE_YEARS)

    harness.press()
    details = [
        payload["detail"]
        for payload in harness.payloads()
        if payload["source"] == SOURCE_PULLS
    ]

    assert details[0] == "backfill · last 5y"


def test_a_resumed_bounded_backfill_says_the_bound_too():
    """Same walk, one press later; the depth it is going to has not changed."""
    harness = Harness()
    _deep_repo(harness)
    harness.writer.states[REPO] = RepoFetchState(
        resume_cursor="c1", bound=FetchBound.FIVE_YEARS
    )

    harness.press()
    details = [
        payload["detail"]
        for payload in harness.payloads()
        if payload["source"] == SOURCE_PULLS
    ]

    assert details[0] == "resuming backfill · last 5y"


# --- permissions -------------------------------------------------------------


def _collaborator_calls(harness: Harness) -> int:
    return sum(
        "collaborators(query:" in query
        for query, _ in harness.transport.graphql_calls
    )


def test_push_access_caches_the_assignees_permissions():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",))
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"
    harness.transport.collaborators[(OWNER, NAME)] = {
        "carol": "WRITE",
        "dave": "READ",
    }

    harness.press(assignees_to_check=("carol", "dave", "carol", "erin"))

    assert harness.state().has_push_access is True
    assert harness.writer.permissions[REPO] == {"carol": "WRITE", "dave": "READ"}
    assert harness.writer.permission_writes == 1


def test_the_first_press_refines_the_assignees_it_just_walked():
    harness = Harness()
    # The caller reads the store before the press, so a first backfill is handed
    # nothing to check.
    one_pr_repo(harness, assignees=("carol",))
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"
    harness.transport.collaborators[(OWNER, NAME)] = {"carol": "WRITE"}

    harness.press()

    assert harness.writer.permissions[REPO] == {"carol": "WRITE"}


def test_a_closed_pull_requests_assignees_are_not_looked_up():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",), state="CLOSED")
    harness.writer.permissions[REPO] = {"carol": "WRITE"}
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"
    harness.transport.collaborators[(OWNER, NAME)] = {"carol": "WRITE"}

    harness.press()

    assert harness.writer.permissions[REPO] == {}
    assert harness.writer.permission_writes == 1


def test_a_press_at_the_floor_keeps_the_cached_permissions():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",))
    harness.writer.permissions[REPO] = {"carol": "WRITE"}
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"

    # The list page alone takes the press to the floor, so not even the point a
    # lookup costs is left.
    result = harness.press(rate_limit_floor=floor_after(1))

    assert result.rate_limited is True
    assert _collaborator_calls(harness) == 0
    assert harness.writer.permissions[REPO] == {"carol": "WRITE"}
    assert harness.writer.permission_writes == 0


def test_a_floor_reached_mid_lookup_keeps_the_cached_permissions():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol", "dave"))
    harness.writer.permissions[REPO] = {"erin": "ADMIN"}
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"
    harness.transport.collaborators[(OWNER, NAME)] = {
        "carol": "WRITE",
        "dave": "READ",
    }

    # A press holds one point a lookup, which is what a lookup bills. Where
    # GitHub bills more, the second of the two lookups is short: the list page,
    # both halves of the timeline, and one lookup spend the eight points here.
    harness.transport.rate_limit_cost = 2
    harness.transport.rate_limit_remaining = 1008

    result = harness.press()

    assert result.rate_limited is True
    # A part of an answer would drop dave and erin both, so nothing is written.
    assert harness.writer.permissions[REPO] == {"erin": "ADMIN"}
    assert harness.writer.permission_writes == 0
    assert _collaborator_calls(harness) == 1
    details = [
        payload["detail"]
        for payload in harness.payloads()
        if payload["source"] == SOURCE_PERMISSIONS
    ]
    assert details[-1] == "rate limit floor reached, press again after reset"


def test_the_permission_lookups_run_at_once():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol", "dave", "erin"))
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"
    harness.transport.collaborators[(OWNER, NAME)] = {
        "carol": "WRITE",
        "dave": "READ",
        "erin": "ADMIN",
    }
    # A lookup that answers only after a turn: run one at a time, the three
    # would take three turns and the floor would see one request in flight at
    # most.
    harness.transport.graphql_turns = 1

    # The list page, both halves of the timeline, and three lookups that are all
    # in flight together — so the floor has to hold three against one reading.
    result = harness.press(rate_limit_floor=floor_after(6))

    assert result.ok and result.completed
    assert harness.writer.permissions[REPO] == {
        "carol": "WRITE",
        "dave": "READ",
        "erin": "ADMIN",
    }
    assert _collaborator_calls(harness) == 3


def test_the_floor_turns_away_the_lookups_it_cannot_afford_together():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol", "dave", "erin"))
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"
    harness.transport.collaborators[(OWNER, NAME)] = {"carol": "WRITE"}
    harness.transport.graphql_turns = 1

    # Room for two of the three lookups. Two of three is a part of an answer,
    # which is thrown away, so the press does not pay for it: it asks none.
    result = harness.press(rate_limit_floor=floor_after(3))

    assert result.rate_limited is True
    assert _collaborator_calls(harness) == 0
    assert harness.writer.permission_writes == 0


def _mid_backfill_with_assignees(harness: Harness) -> None:
    """A repository part way through its backfill, its permission cache erased."""
    _two_page_repo(harness)
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"
    harness.transport.collaborators[(OWNER, NAME)] = {
        "carol": "WRITE",
        "dave": "READ",
    }
    harness.writer.states[REPO] = RepoFetchState(has_push_access=True)


def test_a_walk_that_stops_at_the_floor_still_fills_an_erased_cache():
    harness = Harness()
    _mid_backfill_with_assignees(harness)

    # Both list pages, both halves of the first page's one timeline, and the two
    # lookups the press held room for. The second page's timeline is what the
    # floor turns away, because the lookups are held out of the walk's budget.
    result = harness.press(
        assignees_to_check=("carol", "dave"), rate_limit_floor=floor_after(6)
    )

    assert result.rate_limited is True
    assert result.completed is False
    # The walk stopped where it stopped and lost nothing: page one is cursored.
    assert harness.state().resume_cursor == "c1"
    assert harness.state().backfill_done is False
    assert (REPO, 2) in harness.writer.events
    assert (REPO, 1) not in harness.writer.events
    # A press that never gets past the floor would leave this empty for good.
    assert harness.writer.permissions[REPO] == {"carol": "WRITE", "dave": "READ"}
    assert harness.writer.permission_writes == 1


def test_an_assignee_the_walk_finds_is_held_for_too():
    harness = Harness()
    _mid_backfill_with_assignees(harness)
    # The walk finds an open pull request assigned to a login the store did not
    # know, and a part of an answer is written as nothing at all.
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(
            fake.insight_pull_request(2, assignees=("dave",)),
            has_next=True,
            cursor="c1",
        ),
        page(fake.insight_pull_request(1, updated_at="2026-02-01T12:00:00Z")),
    ]

    result = harness.press(
        assignees_to_check=("carol",), rate_limit_floor=floor_after(6)
    )

    assert result.rate_limited is True
    assert harness.state().resume_cursor == "c1"
    assert harness.writer.permissions[REPO] == {"carol": "WRITE", "dave": "READ"}


def test_a_repair_stopped_by_the_floor_still_fills_an_erased_cache():
    harness = Harness()
    # A repair runs before the walk, so it is what the hold has to survive.
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 9, tzinfo=timezone.utc),
        backfill_done=True,
        has_push_access=True,
    )
    harness.transport.insight_pulls[(OWNER, NAME)] = [page()]
    harness.transport.viewer_permissions[(OWNER, NAME)] = "MAINTAIN"
    harness.transport.collaborators[(OWNER, NAME)] = {"carol": "WRITE"}
    for number in range(1, 61):
        _suspect(harness, number, truth=(fake.ready_for_review(f"RFR_{number}"),))

    # The first group of twenty-five: one state query and three force-push
    # queries. The second group's state query is what the floor turns away.
    result = harness.press(
        assignees_to_check=("carol",), rate_limit_floor=floor_after(5)
    )

    assert result.rate_limited is True
    assert harness.writer.repairs == 25
    assert harness.writer.permissions[REPO] == {"carol": "WRITE"}


def test_a_press_with_nobody_to_check_holds_nothing_back():
    harness = Harness()
    _mid_backfill_with_assignees(harness)

    # No candidate login, so the walk spends every point above the floor: both
    # list pages and both halves of the first page's timeline.
    result = harness.press(rate_limit_floor=floor_after(4))

    assert result.rate_limited is True
    assert len(harness.transport.graphql_calls) == 4
    assert harness.state().resume_cursor == "c1"
    assert harness.writer.permission_writes == 1


def test_pressing_again_at_the_floor_writes_the_same_permissions():
    harness = Harness()
    _mid_backfill_with_assignees(harness)

    first = harness.press(
        assignees_to_check=("carol", "dave"), rate_limit_floor=floor_after(6)
    )
    cached = dict(harness.writer.permissions[REPO])
    # Room enough again for the resumed page and the lookups, not for the rest
    # of that page. Nothing changed upstream, so nothing about the cache does.
    second = harness.press(
        assignees_to_check=("carol", "dave"),
        rate_limit_floor=harness.transport.rate_limit_remaining - 4,
    )

    assert (first.rate_limited, second.rate_limited) == (True, True)
    assert harness.writer.permissions[REPO] == cached
    assert harness.writer.permission_writes == 2


def test_push_access_with_nobody_to_check_clears_the_cache():
    harness = Harness()
    one_pr_repo(harness)
    harness.transport.viewer_permissions[(OWNER, NAME)] = "WRITE"

    harness.press()

    assert harness.state().has_push_access is True
    assert harness.writer.permissions[REPO] == {}
    assert harness.writer.permission_writes == 1


def test_without_push_access_no_permission_is_looked_up_and_the_cache_is_cleared():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",))
    harness.transport.viewer_permissions[(OWNER, NAME)] = "READ"

    harness.press(assignees_to_check=("carol",))

    assert harness.state().has_push_access is False
    assert harness.writer.permissions == {REPO: {}}
    assert not any(
        "collaborators(query:" in query
        for query, _ in harness.transport.graphql_calls
    )


def test_a_refused_collaborator_lookup_degrades_to_no_push_access():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",))
    harness.transport.viewer_permissions[(OWNER, NAME)] = "ADMIN"
    harness.transport.fail.add("collaborators")

    result = harness.press(assignees_to_check=("carol",))

    assert result.ok and result.completed
    assert harness.state().has_push_access is False
    assert harness.writer.permissions == {REPO: {}}
    errors = [
        payload
        for payload in harness.payloads()
        if payload["type"] == "source_error"
    ]
    assert [payload["source"] for payload in errors] == [SOURCE_PERMISSIONS]


def test_a_refused_lookup_drops_what_an_earlier_press_cached():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",))
    harness.writer.permissions[REPO] = {"carol": "WRITE"}
    harness.transport.viewer_permissions[(OWNER, NAME)] = "ADMIN"
    harness.transport.fail.add("collaborators")

    harness.press(assignees_to_check=("carol",))

    # The page now warns that colours rest on `authorAssociation` alone, so the
    # exact answer must not still be there to colour with.
    assert harness.writer.permissions[REPO] == {}


def test_losing_push_access_drops_what_an_earlier_press_cached():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",))
    harness.writer.permissions[REPO] = {"carol": "WRITE"}
    harness.transport.viewer_permissions[(OWNER, NAME)] = "READ"

    harness.press(assignees_to_check=("carol",))

    assert harness.writer.permissions[REPO] == {}


# --- the rate-limit reading ---------------------------------------------------


def test_a_press_stores_the_last_reading_it_saw():
    harness = Harness()
    one_pr_repo(harness)

    harness.press()

    assert harness.writer.rate_limits
    remaining, limit, reset_at = harness.writer.rate_limits[-1]
    assert (remaining, limit) == (harness.transport.rate_limit_remaining, 5000)
    assert reset_at == RESET_AT


def test_a_press_the_floor_stopped_still_stores_its_reading():
    harness = Harness()
    _two_page_repo(harness)
    harness.transport.rate_limit_remaining = 1002

    result = harness.press()

    assert result.rate_limited is True
    assert harness.writer.rate_limits[-1] == (1000, 5000, RESET_AT)


def test_a_press_that_failed_part_way_still_stores_its_reading():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(2), has_next=True, cursor="c1"),
        page(fake.insight_pull_request(1)),
    ]

    class Flaky(fake.FakeTransport):
        async def graphql(self, query, variables):
            if "viewerPermission" in query and variables.get("cursor") == "c1":
                raise fake.FakeError("page two is unreadable")
            return await super().graphql(query, variables)

    flaky = Flaky()
    flaky.insight_pulls = harness.transport.insight_pulls
    harness.transport = flaky
    harness.client = GitHubClient(flaky)

    result = harness.press()

    assert not result.ok
    assert harness.writer.rate_limits[-1] == (
        flaky.rate_limit_remaining,
        5000,
        RESET_AT,
    )


def test_the_press_writes_its_reading_to_the_main_store(tmp_path):
    """The reading belongs to the token, so the insights writer passes it
    through to the one row beside the log rather than to a table of its own."""
    from oss_dashboard.insights.store import InsightsStore
    from oss_dashboard.store import Store

    harness = Harness()
    one_pr_repo(harness)
    with Store(tmp_path / "data.db") as store:
        asyncio.run(
            refresh_repository(
                InsightsStore(store),
                OWNER,
                NAME,
                github=harness.client,
                clock=lambda: NOW,
            )
        )
        stored = store.rate_limit_observation()

    assert stored is not None
    assert (stored.remaining, stored.limit) == (
        harness.transport.rate_limit_remaining,
        5000,
    )
    assert stored.reset_at == RESET_AT


# --- progress ----------------------------------------------------------------


def test_progress_messages_carry_the_insights_scope_and_repo():
    harness = Harness()
    one_pr_repo(harness, assignees=("carol",))
    harness.transport.viewer_permissions[(OWNER, NAME)] = "WRITE"
    harness.transport.collaborators[(OWNER, NAME)] = {"carol": "WRITE"}

    harness.press(assignees_to_check=("carol",))
    payloads = harness.payloads()

    assert all(payload["scope"] == "insights" for payload in payloads)
    assert all(payload["repo"] == REPO for payload in payloads)
    assert set(payloads[0]) == {
        "type",
        "source",
        "detail",
        "count",
        "rate_limit",
        "at",
        "scope",
        "repo",
    }
    assert payloads[0]["type"] == "refresh_started"
    assert payloads[-1]["type"] == "refresh_done"
    assert [payload["type"] for payload in payloads].count("source_error") == 0

    sources = [payload["source"] for payload in payloads if payload["source"]]
    assert sources.count(SOURCE_PULLS) >= 2
    assert SOURCE_TIMELINES in sources
    assert SOURCE_PERMISSIONS in sources

    done = [payload for payload in payloads if payload["type"] == "source_done"]
    assert [payload["source"] for payload in done] == [
        SOURCE_PULLS,
        SOURCE_TIMELINES,
        SOURCE_PERMISSIONS,
    ]
    # Four requests — the list page, both halves of the timeline, the one
    # lookup — and the reading falls by one a request.
    assert payloads[-1]["rate_limit"] == {
        "remaining": 4986,
        "limit": 5000,
        "reset_at": RESET_AT.isoformat(),
    }
    assert payloads[-1]["at"] == NOW.isoformat()


def test_a_delta_press_names_the_window_it_walked():
    harness = _delta_harness()

    harness.press()
    details = [
        payload["detail"]
        for payload in harness.payloads()
        if payload["source"] == SOURCE_PULLS
    ]

    assert details[0] == "updated since Mar 2"
    assert details[1] == "updated since Mar 2 · page 1"


def _timeline_details(harness: Harness) -> list[tuple[str, str, int | None]]:
    return [
        (payload["type"], payload["detail"], payload["count"])
        for payload in harness.payloads()
        if payload["source"] == SOURCE_TIMELINES
    ]


def test_a_backfill_counts_its_timelines_against_the_repositorys_total():
    harness = Harness()
    _bulk_repo(harness, 25, 5)

    harness.press()
    lines = _timeline_details(harness)

    # One line per join that stored anything, the numerator climbing and the
    # denominator the repository's own `totalCount` — approximate, because a
    # backfill this long is walking a repository that keeps changing under it.
    # The steps are uneven because the two documents batch at ten and at twelve.
    assert [detail for _, detail, _ in lines] == [
        "10/~30 fetched",
        "12/~30 fetched",
        "20/~30 fetched",
        "24/~30 fetched",
        "25/~30 fetched",
        "30/~30 fetched",
        "30/~30 fetched",
    ]
    assert [type_ for type_, _, _ in lines] == ["source_started"] * 6 + ["source_done"]
    # The detail already holds both numbers, so the count field would only
    # repeat one of them in brackets.
    assert all(count is None for _, _, count in lines)

    numerators = [int(detail.split("/")[0]) for _, detail, _ in lines]
    assert numerators == sorted(numerators)


def test_a_resumed_backfill_counts_from_what_is_already_stored():
    harness = Harness()
    _bulk_repo(harness, 2, 2)
    harness.transport.insight_pr_totals[(OWNER, NAME)] = 2412
    harness.writer.states[REPO] = RepoFetchState(
        pending_watermark=datetime(2026, 3, 2, 12, tzinfo=timezone.utc),
        resume_cursor="c1",
    )
    for number in range(100, 1938):
        harness.writer.prs[(REPO, number)] = stored_pr(number)
    assert harness.writer.pr_count(REPO) == 1838

    harness.press()
    lines = _timeline_details(harness)

    assert [detail for _, detail, _ in lines] == [
        "1840/~2412 fetched",
        "1840/~2412 fetched",
    ]


def test_a_resumed_backfill_never_counts_past_the_total():
    harness = Harness()
    # Twenty pull requests, every one of them already stored, and a cursor in
    # the middle: the ten this press re-reads are not ten it had not reached.
    _bulk_repo(harness, 10, 10)
    for number in range(1, 21):
        harness.writer.prs[(REPO, number)] = stored_pr(number)
    harness.writer.states[REPO] = RepoFetchState(
        pending_watermark=datetime(2026, 3, 2, 12, tzinfo=timezone.utc),
        resume_cursor="c1",
    )

    harness.press()
    lines = _timeline_details(harness)

    assert [detail for _, detail, _ in lines] == [
        "20/~20 fetched",
        "20/~20 fetched",
    ]
    assert all(
        int(detail.split("/")[0]) <= 20 for _, detail, _ in lines
    )


def test_a_delta_press_counts_against_the_changed_set_it_found():
    harness = _delta_harness()

    harness.press()
    lines = _timeline_details(harness)

    # What changed on GitHub is unknowable up front, so the denominator is what
    # the walk has passed so far.
    assert [detail for _, detail, _ in lines] == ["1/1 fetched", "1/1 fetched"]


def test_a_backfill_press_says_so_and_names_the_pages_it_has_to_walk():
    harness = Harness()
    one_pr_repo(harness)
    harness.transport.insight_pr_totals[(OWNER, NAME)] = 2412

    harness.press()
    details = [
        payload["detail"]
        for payload in harness.payloads()
        if payload["source"] == SOURCE_PULLS
    ]

    assert details[0] == "all time backfill"
    assert details[1] == "all time backfill · page 1 of ~49"


def test_a_resumed_backfill_does_not_number_its_pages_against_the_total():
    harness = Harness()
    _bulk_repo(harness, 2, 2)
    harness.transport.insight_pr_totals[(OWNER, NAME)] = 2412
    harness.writer.states[REPO] = RepoFetchState(resume_cursor="c1")

    harness.press()
    details = [
        payload["detail"]
        for payload in harness.payloads()
        if payload["source"] == SOURCE_PULLS
    ]

    # This press numbers its pages from one, so a total of the repository's
    # would compare two different things.
    assert details[0] == "resuming backfill"
    assert details[1] == "resuming backfill · page 1"


# --- failure -----------------------------------------------------------------


def test_a_failed_list_page_reports_and_keeps_the_stored_state():
    harness = Harness()
    harness.writer.states[REPO] = RepoFetchState(
        watermark=datetime(2026, 3, 2, 12, tzinfo=timezone.utc),
        backfill_done=True,
    )
    harness.transport.fail.add("insight_pulls")

    result = harness.press()

    assert result.error is not None
    assert result.completed is False
    assert harness.writer.prs == {}
    state = harness.state()
    assert state.watermark == datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
    assert state.resume_cursor is None
    assert state.last_refreshed_at == NOW

    types = [payload["type"] for payload in harness.payloads()]
    assert types == [
        "refresh_started",
        "source_started",
        "source_error",
        "refresh_error",
    ]


def test_a_failure_mid_backfill_keeps_the_cursor_it_reached():
    harness = Harness()
    harness.transport.insight_pulls[(OWNER, NAME)] = [
        page(fake.insight_pull_request(2), has_next=True, cursor="c1"),
        page(fake.insight_pull_request(1)),
    ]
    harness.transport.insight_timelines[(OWNER, NAME, 2)] = [
        timeline_page(fake.insight_comment("IC_2"))
    ]

    class Flaky(fake.FakeTransport):
        async def graphql(self, query, variables):
            if "viewerPermission" in query and variables.get("cursor") == "c1":
                raise fake.FakeError("page two is unreadable")
            return await super().graphql(query, variables)

    flaky = Flaky()
    flaky.insight_pulls = harness.transport.insight_pulls
    flaky.insight_timelines = harness.transport.insight_timelines
    harness.transport = flaky
    harness.client = GitHubClient(flaky)

    result = harness.press()

    assert result.error is not None
    assert harness.writer.numbers() == [2]
    state = harness.state()
    assert state.resume_cursor == "c1"
    assert state.backfill_done is False


def test_a_repository_this_token_cannot_see_is_a_clean_error():
    harness = Harness()
    harness.transport.unreadable_repos[(OWNER, NAME)] = "not_found"

    result = harness.press()

    assert result.error is not None
    assert "no such repository" in result.error
    assert result.completed is False


def test_a_null_repository_field_is_a_clean_error():
    harness = Harness()
    harness.transport.unreadable_repos[(OWNER, NAME)] = "null"

    result = harness.press()

    assert result.error is not None
    assert "not visible to this token" in result.error


def test_no_bus_is_no_error():
    harness = Harness()
    one_pr_repo(harness)

    result = asyncio.run(
        refresh_repository(
            harness.writer, OWNER, NAME, github=harness.client, clock=lambda: NOW
        )
    )

    assert result.ok and result.completed
