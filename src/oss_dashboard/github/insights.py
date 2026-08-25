"""Fetches one repository's pull requests and timelines.

Runs only when `refresh_repository` is called; importing this module fetches
nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Protocol

from ..bus import Bus, Message
from ..insights.models import (
    FORCE_PUSH_KEY_PREFIX,
    EventKind,
    FetchBound,
    PrSnapshot,
    PrState,
    RepoFetchState,
    TimelineEvent,
)
from ..service import TOPIC_REFRESH
from .auth import resolve_token
from .client import GitHubClient, NotFound, describe_error, open_client
from .insights_queries import (
    COLLABORATOR_PERMISSION,
    PR_FORCE_PUSH_BATCH,
    PR_FORCE_PUSH_PAGE,
    PR_LIST_PAGE_SIZE,
    PR_STATE_BATCH,
    PR_STATE_PAGE,
    PR_TIMELINE,
    PR_TIMELINE_BATCH,
    REPO_PULL_REQUEST_PAGE,
    REVIEW_COMMENT_PAGE,
)

__all__ = [
    "FORCE_PUSH_BATCH_SIZE",
    "NODES_BATCH_SIZE",
    "SOURCE_PERMISSIONS",
    "SOURCE_PULLS",
    "SOURCE_REPAIR",
    "SOURCE_TIMELINES",
    "STATE_BATCH_SIZE",
    "InsightsRefreshResult",
    "InsightsWriter",
    "refresh_repository",
]

#: Remaining GraphQL points below which a press stops sending requests, checked
#: across every request kind. GitHub's hourly budget is 5000 points.
_RATE_LIMIT_FLOOR = 1000

#: List pages whose timelines may be in flight at once.
_PIPELINE_PAGES = 2

#: What a press says when the floor stopped it.
_FLOOR_NOTE = "rate limit floor reached, press again after reset"

#: Pull requests one batched timeline document asks for. Measured against the
#: live API, which documents none of this.
#:
#: Asking a many-pull-request document for `HEAD_REF_FORCE_PUSHED_EVENT` makes
#: GitHub silently drop event types from every node in it — force pushes,
#: ready-for-review, convert-to-draft and merge, all or nothing per pull request
#: and type, pull requests with no force push included. Comments, reviews and
#: commits were never dropped. The assignment types were selected by the same
#: document and never seen dropped or seen cleared: nothing was measured either
#: way, so a repair reads them again with the state types rather than trusting
#: them. Nothing in the answer admits to any of it: no error, no null,
#: `hasNextPage` false on a truncated connection, and `totalCount` the unfiltered
#: timeline total. There is no tripwire to build, so the sizes here are what keep
#: a document whole.
#:
#: There are two regimes. A document that selects force pushes truncates, and
#: where it starts to truncate depends on the document, so no one entry count
#: bounds them all: the narrow force-push shape came back whole at 334 asked
#: entries and short from 373, and the older shape that read force pushes beside
#: everything else came back whole at 1061 and short at 1083. A document that
#: selects no force pushes has never lost anything: this shape was whole at 10
#: nodes, whole at 20, and whole over 2,203 entries.
#:
#: So the 334/373 bracket bounds the documents that select force pushes, and
#: those are the narrow ones, which stay under it by construction. This document
#: asks for 10 × `TIMELINE_PAGE_SIZE` = 1000 entries, well past that bracket;
#: what keeps it whole is the other regime — it selects no force pushes at all.
NODES_BATCH_SIZE = 10

#: Pull requests one force-push-only document asks for. This document selects
#: force pushes, so the 334/373 bracket is its bound: 12 ×
#: `FORCE_PUSH_PAGE_SIZE` = 300 is under it by construction. The count is of
#: entries asked for, not of nodes.
FORCE_PUSH_BATCH_SIZE = 12

#: Pull requests one repair's state document asks for. It selects no force
#: pushes, but it is narrow and held to the same bracket, so it needs no
#: measurement of its own: 25 × `STATE_PAGE_SIZE` = 300 asked entries. The
#: bracket counts entries asked for, so the assignment types the document also
#: selects cost it nothing here.
STATE_BATCH_SIZE = 25

#: GitHub timestamps are whole seconds, so two pull requests can share the
#: instant a watermark names; stopping there would drop the second one.
_WATERMARK_MARGIN = timedelta(seconds=1)

SOURCE_PULLS = "pull requests"
SOURCE_TIMELINES = "timelines"
SOURCE_PERMISSIONS = "permissions"
SOURCE_REPAIR = "state repair"

#: The bus payloads carry this so a listener can tell an insights press from the
#: dashboard refresh on the same channel.
_SCOPE = "insights"

_PR_STATES = {
    "OPEN": PrState.OPEN,
    "CLOSED": PrState.CLOSED,
    "MERGED": PrState.MERGED,
}

_PUSH_PERMISSIONS = frozenset({"ADMIN", "MAINTAIN", "WRITE"})


class InsightsWriter(Protocol):
    """The store, as the fetch needs it. Implemented by the insights store."""

    def repo_state(self, repo: str) -> RepoFetchState | None: ...

    def set_repo_state(self, repo: str, state: RepoFetchState) -> None: ...

    def pr_count(self, repo: str) -> int: ...

    def upsert_pr(
        self, repo: str, pr: PrSnapshot, *, timeline_pending: bool = False
    ) -> None: ...

    def has_current_timeline(
        self, repo: str, number: int, updated_at: datetime
    ) -> bool: ...

    def replace_events(
        self, repo: str, number: int, events: Sequence[TimelineEvent]
    ) -> None: ...

    def repair_events(
        self, repo: str, number: int, events: Sequence[TimelineEvent]
    ) -> None: ...

    def mark_unreadable(self, repo: str, number: int) -> None: ...

    def unreadable_numbers(self, repo: str) -> tuple[int, ...]: ...

    def suspect_prs(self, repo: str) -> tuple[tuple[int, str], ...]: ...

    def set_permissions(
        self, repo: str, permissions: Mapping[str, str], fetched_at: datetime
    ) -> None: ...

    #: Token-global, not per-repository.
    def record_rate_limit(
        self, remaining: int, limit: int, reset_at: datetime | None = None
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class InsightsRefreshResult:
    """What one press did. Returned to whoever pressed the button."""

    repo: str
    pages: int = 0
    prs_updated: int = 0
    timelines_fetched: int = 0
    #: True when the floor stopped the press, not when it finished.
    rate_limited: bool = False
    #: True once the walk reached the end of what it wanted to read.
    completed: bool = False
    error: str | None = None
    rate_limit: Mapping[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


async def refresh_repository(
    writer: InsightsWriter,
    owner: str,
    name: str,
    *,
    github: GitHubClient | None = None,
    bus: Bus | None = None,
    assignees_to_check: Collection[str] = (),
    clock: Callable[[], datetime] | None = None,
    rate_limit_floor: int = _RATE_LIMIT_FLOOR,
) -> InsightsRefreshResult:
    """Fetch one repository's pull requests and timelines.

    Pass `github` to reuse a client and test without a network; otherwise one
    is opened from a resolved token and closed on return. Makes no scope check
    and no viewer lookup - insights does not need them.
    """
    now = clock or _utcnow
    repo = f"{owner}/{name}".lower()
    reporter = _Reporter(bus, repo, now)
    reporter.publish("refresh_started", detail=f"{repo} refresh started")

    owns_client = github is None
    try:
        client = github if github is not None else open_client(resolve_token())
    except Exception as exc:  # noqa: BLE001 - returned as a result, never raised
        message = describe_error(exc)
        reporter.publish("refresh_error", detail=message)
        return InsightsRefreshResult(repo=repo, error=message)

    try:
        return await _press(
            writer,
            client,
            repo=repo,
            owner=owner,
            name=name,
            reporter=reporter,
            assignees=assignees_to_check,
            now=now,
            rate_limit_floor=rate_limit_floor,
        )
    finally:
        if owns_client:
            await client.aclose()


async def _press(
    writer: InsightsWriter,
    client: GitHubClient,
    *,
    repo: str,
    owner: str,
    name: str,
    reporter: _Reporter,
    assignees: Collection[str],
    now: Callable[[], datetime],
    rate_limit_floor: int,
) -> InsightsRefreshResult:
    floor = _Floor(client, rate_limit_floor)
    state = writer.repo_state(repo) or RepoFetchState()
    cutoff = None if state.bound is None else state.bound.cutoff(now())
    # A bound wider than the depth the last backfill reached opens the backfill
    # again, from the front: this press has history to read that no press read.
    reopened = state.backfill_done and _reopens(cutoff, state.backfill_cutoff)
    backfilling = not state.backfill_done or reopened
    watermark = None if backfilling else state.watermark
    cursor = None if reopened else state.resume_cursor
    resumed = cursor is not None
    mark = state.pending_watermark if resumed else None
    #: Where the walk stops. A backfill has no watermark, so the bound alone
    #: holds it; a delta walk stops at whichever of the two is later.
    stop_floor = _later(watermark, cutoff)

    walk = _Walk()
    progress = _Progress(
        writer=writer,
        repo=repo,
        walk=walk,
        backfilling=backfilling,
        resumed=resumed,
        watermark=watermark,
        bound=state.bound,
        stored=writer.pr_count(repo),
    )
    reporter.publish("source_started", source=SOURCE_PULLS, detail=progress.pulls())

    pipeline: list[_PageWork] = []
    page_task: asyncio.Task[dict[str, Any] | None] | None = None
    finished = False
    #: True once a pull request older than the stop floor ended the walk. Set at
    #: most once: such a node is the last one the walk reads.
    stop = False
    #: True once the floor left a page's timelines unread, or a page failed.
    broken = False

    def hold_lookups() -> None:
        """Keep floor room for the permission lookups, which run last.

        Held again each page: page one says whether the token may ask at all,
        and a later page finds assignees the store did not know. A login found
        after the last request went out waits for the next press, which reads it
        from the store.
        """
        if state.has_push_access:
            floor.hold(len(_distinct([*assignees, *walk.assignees])))

    def start_page(after: str | None) -> asyncio.Task[dict[str, Any] | None]:
        return asyncio.create_task(
            floor.graphql(
                REPO_PULL_REQUEST_PAGE,
                {"owner": owner, "name": name, "cursor": after},
            )
        )

    async def settle() -> None:
        """Wait for the oldest page's timelines, then advance the cursor.

        The cursor for page N is written only once pages 1..N are stored whole.
        A press that stops inside a page leaves the cursor before that page, and
        the next press walks it again — skipping every timeline it already stored
        whole, so each press gets further into the page than the last.
        """
        nonlocal state, broken
        work = pipeline.pop(0)
        try:
            floored = await work.task
        except Exception as exc:  # noqa: BLE001 - reported, returned as a result
            broken = True
            if walk.error is None:
                walk.error = f"{type(exc).__name__}: {describe_error(exc)}"
            return
        if floored:
            broken = True
            return
        if broken or work.cursor is None:
            return
        state = replace(state, pending_watermark=mark, resume_cursor=work.cursor)
        writer.set_repo_state(repo, state)

    try:
        try:
            hold_lookups()
            await _retry_unreadable(
                writer, client, floor, walk, repo=repo, owner=owner, name=name
            )
            await _repair_states(
                writer,
                client,
                floor,
                walk,
                reporter,
                repo=repo,
                owner=owner,
                name=name,
            )
            page_task = start_page(cursor)
            while page_task is not None:
                data = await page_task
                page_task = None
                if data is None:
                    break
                walk.pages += 1
                repository = data.get("repository")
                if not isinstance(repository, Mapping):
                    raise NotFound(f"{repo} is not visible to this token")
                connection = repository.get("pullRequests")
                if not isinstance(connection, Mapping):
                    walk.error = (
                        f"page {walk.pages} carried no pullRequests connection"
                    )
                    break
                if walk.pages == 1:
                    state = replace(
                        state,
                        has_push_access=_has_push_access(
                            repository.get("viewerPermission")
                        ),
                    )
                    progress.total = _total_count(connection)

                fresh: list[PrSnapshot] = []
                for node in connection.get("nodes") or []:
                    snapshot = _parse_pull_request(node)
                    if snapshot is None:
                        continue
                    if mark is None:
                        mark = snapshot.updated_at - _WATERMARK_MARGIN
                    if stop_floor is not None and snapshot.updated_at < stop_floor:
                        stop = True
                        break
                    # A pull request GitHub has not touched since the press that
                    # stored its timeline whole needs no second read: this is
                    # what makes a re-walked page cost less every press.
                    stored_whole = writer.has_current_timeline(
                        repo, snapshot.number, snapshot.updated_at
                    )
                    writer.upsert_pr(
                        repo, snapshot, timeline_pending=not stored_whole
                    )
                    walk.prs += 1
                    if snapshot.state is PrState.OPEN:
                        walk.assignees.update(snapshot.assignees)
                    if not stored_whole:
                        fresh.append(snapshot)

                hold_lookups()
                reporter.publish(
                    "source_started",
                    source=SOURCE_PULLS,
                    detail=progress.pulls(),
                    count=walk.prs,
                    rate_limit=client.rate_limit_payload(),
                )

                page_info = connection.get("pageInfo")
                page_info = page_info if isinstance(page_info, Mapping) else {}
                has_next = bool(page_info.get("hasNextPage"))
                next_cursor = page_info.get("endCursor")
                next_cursor = next_cursor if isinstance(next_cursor, str) else ""
                more = has_next and not stop
                if more and not next_cursor:
                    walk.error = (
                        f"page {walk.pages} promised a next page but named no"
                        " cursor"
                    )
                    break
                if more:
                    page_task = start_page(next_cursor)
                pipeline.append(
                    _PageWork(
                        cursor=next_cursor if more else None,
                        task=asyncio.create_task(
                            _store_timelines(
                                writer,
                                client,
                                floor,
                                walk,
                                reporter,
                                progress,
                                repo=repo,
                                owner=owner,
                                name=name,
                                snapshots=fresh,
                            )
                        ),
                    )
                )
                while len(pipeline) >= _PIPELINE_PAGES:
                    await settle()
                if broken:
                    break
                if not more:
                    finished = True
                    break
        except Exception as exc:  # noqa: BLE001 - reported, returned as a result
            walk.error = f"{type(exc).__name__}: {describe_error(exc)}"

        while pipeline:
            await settle()
    finally:
        await _abandon([work.task for work in pipeline], page_task)

    walk.completed = finished and not broken and walk.error is None

    if walk.error is not None:
        reporter.publish(
            "source_error",
            source=SOURCE_PULLS,
            detail=walk.error,
            rate_limit=client.rate_limit_payload(),
        )
    else:
        reporter.publish(
            "source_done",
            source=SOURCE_PULLS,
            detail=f"{walk.pages} pages · {walk.prs} changed",
            count=walk.prs,
            rate_limit=client.rate_limit_payload(),
        )
        reporter.publish(
            "source_done",
            source=SOURCE_TIMELINES,
            detail=progress.timelines(),
            rate_limit=client.rate_limit_payload(),
        )
        if walk.completed:
            passed = state.watermark
            if backfilling or (
                mark is not None and (passed is None or mark > passed)
            ):
                passed = mark
            # How deep this backfill got: the bound stopped it, or it ran out of
            # pages and reached the true beginning. A delta walk keeps whatever
            # depth an earlier backfill recorded — narrowing discards nothing.
            reached = state.backfill_cutoff
            if backfilling:
                reached = cutoff if stop else None
            state = replace(
                state,
                watermark=passed,
                resume_cursor=None,
                pending_watermark=None,
                backfill_done=True,
                backfill_cutoff=reached,
            )
        state = await _resolve_permissions(
            writer,
            client,
            floor,
            walk,
            state,
            repo=repo,
            owner=owner,
            name=name,
            reporter=reporter,
            assignees=assignees,
            now=now,
        )

    state = replace(state, last_refreshed_at=now())
    writer.set_repo_state(repo, state)

    observed = client.rate_limit
    if observed is not None:
        writer.record_rate_limit(
            observed.remaining, observed.limit, observed.reset_at
        )
    rate_limit = client.rate_limit_payload()
    if walk.error is not None:
        reporter.publish("refresh_error", detail=walk.error, rate_limit=rate_limit)
    else:
        landed = walk.timelines + walk.recovered
        detail = f"{walk.prs} pull requests, {landed} timelines"
        if floor.reached:
            detail = f"{detail} · {_FLOOR_NOTE}"
        reporter.publish(
            "refresh_done", detail=detail, count=walk.prs, rate_limit=rate_limit
        )

    return InsightsRefreshResult(
        repo=repo,
        pages=walk.pages,
        prs_updated=walk.prs,
        timelines_fetched=walk.timelines + walk.recovered,
        rate_limited=floor.reached,
        completed=walk.completed,
        error=walk.error,
        rate_limit=rate_limit,
    )


# --- the walk ----------------------------------------------------------------


@dataclass(slots=True)
class _Walk:
    """Counts and outcome of one press's page walk."""

    pages: int = 0
    prs: int = 0
    timelines: int = 0
    #: Timelines the unreadable retry landed. Held apart from `timelines`, which
    #: counts against the pull requests this press found changed.
    recovered: int = 0
    #: Pull requests whose fragile events the repair replaced.
    repaired: int = 0
    completed: bool = False
    error: str | None = None
    #: Logins assigned to an open pull request this press walked.
    assignees: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _PageWork:
    """One list page's timelines, and the cursor that starts the page after it."""

    #: None where this page is the last one the walk wanted.
    cursor: str | None
    #: True from the task means the floor left a timeline of this page unread.
    task: asyncio.Task[bool]


class _Floor:
    """The rate-limit floor. Every request a press sends passes through here."""

    def __init__(self, client: GitHubClient, floor: int) -> None:
        self._client = client
        self._floor = floor
        #: Requests sent but not yet answered, held against the floor since
        #: their cost has not lowered `remaining` yet.
        self._in_flight = 0
        #: Largest cost billed to a request so far this press; assumed 1 until
        #: an answer says otherwise.
        self._cost = 1
        #: Points kept back for the one-point requests a press owes after its
        #: walk. See `hold`.
        self._held = 0
        #: True once a request was turned away.
        self.reached = False

    @property
    def has_room(self) -> bool:
        """Whether one more request may go out now.

        Exact once a request of the costliest kind has answered; before that,
        a first wave of a costlier kind can undershoot the floor. Room `hold`
        kept back is not room.
        """
        return self._room(self._cost, self._held)

    @property
    def has_held_room(self) -> bool:
        """Whether one request the press held room for may go out now."""
        if self._held == 0:
            return self.has_room
        return self._room(1, self._held - 1)

    def _room(self, cost: int, held: int) -> bool:
        current = self._client.rate_limit
        if current is None:
            # No reading yet; let one request through to get one.
            return self._in_flight == 0
        reserved = (self._in_flight + 1) * cost + held
        return current.remaining - reserved >= self._floor

    def hold(self, requests: int) -> None:
        """Keep room for `requests` one-point requests the press owes later.

        Everything before them stops that much earlier, which is what lets work
        that runs last still run on a press the walk takes to the floor. Grows
        only: a later page finds assignees an earlier one did not.
        """
        self._held = max(self._held, requests)

    async def graphql(
        self,
        query: str,
        variables: Mapping[str, Any] | None = None,
        *,
        held: bool = False,
    ) -> dict[str, Any] | None:
        """One request. None means the floor turned it away.

        `held` spends what `hold` kept back, priced at the one point such a
        request bills rather than at the costliest document seen this press.
        """
        if not (self.has_held_room if held else self.has_room):
            self.reached = True
            return None
        if held:
            self._held = max(0, self._held - 1)
        self._in_flight += 1
        try:
            data = await self._client.graphql(query, variables)
        finally:
            self._in_flight -= 1
        self._observe_cost(data)
        return data

    def _observe_cost(self, data: Mapping[str, Any]) -> None:
        raw = data.get("rateLimit")
        cost = raw.get("cost") if isinstance(raw, Mapping) else None
        if isinstance(cost, int) and cost > self._cost:
            self._cost = cost


async def _abandon(
    tasks: Iterable[asyncio.Task[Any]], *extra: asyncio.Task[Any] | None
) -> None:
    """Leave nothing of this press's own running, cancelled press included."""
    running = [
        task for task in (*tasks, *extra) if task is not None and not task.done()
    ]
    for task in running:
        task.cancel()
    for task in running:
        with suppress(BaseException):
            await task


class _Read(Enum):
    """How one timeline read ended."""

    #: The whole timeline landed.
    WHOLE = "whole"
    #: The floor turned a request away. The walk holds its cursor and resumes.
    FLOOR = "floor"
    #: GitHub would not answer for this timeline whole. The pull request is
    #: marked unreadable and the walk goes on past it.
    HOLE = "hole"


@dataclass(slots=True)
class _Timeline:
    events: list[TimelineEvent] = field(default_factory=list)
    #: A hole until a read says otherwise: the cause that wedges nothing.
    outcome: _Read = _Read.HOLE
    #: True where these events are the batched document's half of a timeline and
    #: the force pushes are still to come. Such a half is never stored on its
    #: own; see `_joined`.
    partial: bool = False


@dataclass(frozen=True, slots=True)
class _Ref:
    """Enough of a pull request to ask GitHub about it by node id."""

    number: int
    node_id: str


def _chunks(items: Sequence[Any], size: int) -> list[Sequence[Any]]:
    return [items[start : start + size] for start in range(0, len(items), size)]


def _interleave(first: Sequence[Any], second: Sequence[Any]) -> list[Any]:
    """Both sequences, taken one from each in turn.

    A page's requests go out in this order so the pull requests at the front of
    the page hold both halves of their timeline soonest: a floor stop mid-page
    then stores them rather than dropping the whole page's work.
    """
    out: list[Any] = []
    for index in range(max(len(first), len(second))):
        if index < len(first):
            out.append(first[index])
        if index < len(second):
            out.append(second[index])
    return out


async def _store_timelines(
    writer: InsightsWriter,
    client: GitHubClient,
    floor: _Floor,
    walk: _Walk,
    reporter: _Reporter,
    progress: _Progress,
    *,
    repo: str,
    owner: str,
    name: str,
    snapshots: Sequence[PrSnapshot],
) -> bool:
    """Fetch and store the timelines of one list page, in concurrent batches.

    Two documents make one timeline: the batched one, and the force-push-only
    one it cannot ask for. A pull request is stored once both have answered for
    it and never before.

    True means the floor turned a request away, so a timeline this page needed
    went unread and the cursor must not pass it. A pull request GitHub would not
    answer for whole is marked unreadable instead: its snapshot stays, no part of
    its timeline is stored, and the cursor moves on. A batch that failed outright
    raises.
    """
    if not snapshots:
        return False
    work = _interleave(
        [(True, batch) for batch in _chunks(snapshots, NODES_BATCH_SIZE)],
        [(False, batch) for batch in _chunks(snapshots, FORCE_PUSH_BATCH_SIZE)],
    )
    tasks = [
        asyncio.create_task(
            _tagged(
                wanted_main,
                (
                    _fetch_batch(client, floor, owner=owner, name=name, batch=batch)
                    if wanted_main
                    else _fetch_force_pushes(
                        client, floor, owner=owner, name=name, batch=batch
                    )
                ),
            )
        )
        for wanted_main, batch in work
    ]
    main: dict[int, _Timeline] = {}
    pushes: dict[int, _Timeline] = {}
    failure: BaseException | None = None
    floored = False
    try:
        for coro in asyncio.as_completed(tasks):
            try:
                is_main, landed = await coro
            except Exception as exc:  # noqa: BLE001 - raised once the wave is done
                if failure is None:
                    failure = exc
                continue
            (main if is_main else pushes).update(landed)
            stored = 0
            for number, timeline in _joined(main, pushes):
                if timeline.outcome is _Read.WHOLE:
                    writer.replace_events(repo, number, timeline.events)
                    walk.timelines += 1
                    stored += 1
                elif timeline.outcome is _Read.HOLE:
                    writer.mark_unreadable(repo, number)
                else:
                    floored = True
            if stored:
                reporter.publish(
                    "source_started",
                    source=SOURCE_TIMELINES,
                    detail=progress.timelines(),
                    rate_limit=client.rate_limit_payload(),
                )
    finally:
        await _abandon(tasks)
    if failure is not None:
        raise failure
    # A half with no partner left: its partner's request never went out, which
    # only the floor does without raising.
    return floored or bool(main)


async def _tagged(
    tag: bool, awaitable: Any
) -> tuple[bool, list[tuple[int, _Timeline]]]:
    """One fetch's answer, with the half of the timeline it is."""
    return tag, await awaitable


def _joined(
    main: dict[int, _Timeline], pushes: dict[int, _Timeline]
) -> list[tuple[int, _Timeline]]:
    """The pull requests both halves have now answered for, taken off both."""
    out: list[tuple[int, _Timeline]] = []
    for number in sorted(main):
        timeline = main[number]
        if not timeline.partial:
            del main[number]
            pushes.pop(number, None)
            out.append((number, timeline))
            continue
        answered = pushes.pop(number, None)
        if answered is None:
            continue
        del main[number]
        out.append((number, _merge(timeline, answered)))
    return out


def _merge(first: _Timeline, second: _Timeline) -> _Timeline:
    """Two reads of one pull request, as the one timeline that may be stored.

    A timeline is stored only whole, so the pair takes the worse of the two
    outcomes: the floor holds the walk's cursor, and a hole either side marks
    the pull request unreadable. The floor wins over a hole, because a read that
    never went out says nothing about whether GitHub would have answered it.
    """
    outcomes = (first.outcome, second.outcome)
    if _Read.FLOOR in outcomes:
        return _Timeline(outcome=_Read.FLOOR)
    if _Read.HOLE in outcomes:
        return _Timeline(outcome=_Read.HOLE)
    events = [*first.events, *second.events]
    events.sort(key=lambda event: (event.occurred_at, event.key))
    return _Timeline(events=events, outcome=_Read.WHOLE)


async def _retry_unreadable(
    writer: InsightsWriter,
    client: GitHubClient,
    floor: _Floor,
    walk: _Walk,
    *,
    repo: str,
    owner: str,
    name: str,
) -> None:
    """Read again every timeline an earlier press could not read whole.

    Floor-respecting, and outside the walk's cursor and watermark entirely: a
    press that recovers nothing leaves the marks as it found them.
    """
    for number in writer.unreadable_numbers(repo):
        timeline = await _fetch_timeline(
            client, floor, owner=owner, name=name, number=number
        )
        if timeline.outcome is _Read.FLOOR:
            return
        if timeline.outcome is _Read.WHOLE:
            writer.replace_events(repo, number, timeline.events)
            walk.recovered += 1
        else:
            writer.mark_unreadable(repo, number)


async def _repair_states(
    writer: InsightsWriter,
    client: GitHubClient,
    floor: _Floor,
    walk: _Walk,
    reporter: _Reporter,
    *,
    repo: str,
    owner: str,
    name: str,
) -> None:
    """Replace the fragile events of every pull request stored before the split.

    A timeline read by a document that asked for force pushes may be missing
    state events, assignment events and force pushes, with nothing to show it.
    Those events are read again here and swapped in; the comments, reviews and
    commits beside them were never at risk and are not touched.

    The per-pull-request flag is the resume state, so this is floor-respecting
    the same way the walk is: a press that repairs a hundred of them clears a
    hundred flags and the next press starts at the hundred-and-first.
    """
    suspects = [_Ref(number, node_id) for number, node_id in writer.suspect_prs(repo)]
    if not suspects:
        return
    total = len(suspects)
    reporter.publish(
        "source_started",
        source=SOURCE_REPAIR,
        detail=f"0/{total} to repair",
        rate_limit=client.rate_limit_payload(),
    )
    landed = 0
    for group in _chunks(suspects, STATE_BATCH_SIZE):
        stopped = await _repair_group(
            writer,
            client,
            floor,
            walk,
            repo=repo,
            owner=owner,
            name=name,
            group=group,
        )
        if walk.repaired != landed:
            landed = walk.repaired
            reporter.publish(
                "source_started",
                source=SOURCE_REPAIR,
                detail=f"{landed}/{total} repaired",
                rate_limit=client.rate_limit_payload(),
            )
        if stopped:
            break
    detail = f"{walk.repaired}/{total} repaired"
    if floor.reached:
        detail = f"{detail} · {_FLOOR_NOTE}"
    reporter.publish(
        "source_done",
        source=SOURCE_REPAIR,
        detail=detail,
        count=walk.repaired,
        rate_limit=client.rate_limit_payload(),
    )


async def _repair_group(
    writer: InsightsWriter,
    client: GitHubClient,
    floor: _Floor,
    walk: _Walk,
    *,
    repo: str,
    owner: str,
    name: str,
    group: Sequence[_Ref],
) -> bool:
    """Repair one group of pull requests. True means the floor stopped it.

    One state document for the group and one force-push document per
    `FORCE_PUSH_BATCH_SIZE` of it. Each pull request is repaired on its own,
    once both have answered for it, so a group cut short leaves what landed
    stored and everything else flagged as it was.
    """
    states = dict(
        await _fetch_states(client, floor, owner=owner, name=name, batch=group)
    )
    pushes: dict[int, _Timeline] = {}
    for chunk in _chunks(group, FORCE_PUSH_BATCH_SIZE):
        pushes.update(
            await _fetch_force_pushes(
                client, floor, owner=owner, name=name, batch=chunk
            )
        )
    for ref in group:
        state = states.get(ref.number)
        force = pushes.get(ref.number)
        if state is None or force is None:
            # Both fetches answer for every pull request they were given, so
            # this is unreachable; stopping is the answer that loses nothing.
            return True
        repaired = _merge(state, force)
        if repaired.outcome is _Read.FLOOR:
            # The floor only ever tightens within a press, so nothing after this
            # could have landed either: stopping here saves the walking of it.
            return True
        if repaired.outcome is not _Read.WHOLE:
            # A hole here is the same hole the walk knows: the pull request
            # leaves every derivation until a whole timeline lands for it.
            writer.mark_unreadable(repo, ref.number)
            continue
        writer.repair_events(repo, ref.number, repaired.events)
        walk.repaired += 1
    return False


async def _fetch_batch(
    client: GitHubClient,
    floor: _Floor,
    *,
    owner: str,
    name: str,
    batch: Sequence[Any],
) -> list[tuple[int, _Timeline]]:
    """One `nodes(ids:)` query's worth of timelines, less the force pushes.

    A pull request the query could not answer for whole is read again on its
    own, with a document that carries force pushes too — such a read is whole
    and needs no second half.
    """
    ids = [ref.node_id for ref in batch if ref.node_id]
    answers: dict[int, Mapping[str, Any]] = {}
    if ids:
        data = await floor.graphql(PR_TIMELINE_BATCH, {"ids": ids})
        if data is None:
            return [(ref.number, _Timeline(outcome=_Read.FLOOR)) for ref in batch]
        answers = _batch_answers(data)

    out: list[tuple[int, _Timeline]] = []
    for ref in batch:
        items = answers.get(ref.number)
        timeline = None
        if items is not None:
            timeline = await _timeline_from_batch(
                client, floor, number=ref.number, items=items
            )
        if timeline is None:
            timeline = await _fetch_timeline(
                client, floor, owner=owner, name=name, number=ref.number
            )
        out.append((ref.number, timeline))
    return out


async def _fetch_force_pushes(
    client: GitHubClient,
    floor: _Floor,
    *,
    owner: str,
    name: str,
    batch: Sequence[Any],
) -> list[tuple[int, _Timeline]]:
    """One force-push-only document's worth of force pushes."""
    return await _fetch_filtered_batch(
        client,
        floor,
        PR_FORCE_PUSH_BATCH,
        PR_FORCE_PUSH_PAGE,
        owner=owner,
        name=name,
        batch=batch,
    )


async def _fetch_states(
    client: GitHubClient,
    floor: _Floor,
    *,
    owner: str,
    name: str,
    batch: Sequence[Any],
) -> list[tuple[int, _Timeline]]:
    """One repair document's worth of state and assignment events."""
    return await _fetch_filtered_batch(
        client,
        floor,
        PR_STATE_BATCH,
        PR_STATE_PAGE,
        owner=owner,
        name=name,
        batch=batch,
    )


async def _fetch_filtered_batch(
    client: GitHubClient,
    floor: _Floor,
    document: str,
    page_document: str,
    *,
    owner: str,
    name: str,
    batch: Sequence[Any],
) -> list[tuple[int, _Timeline]]:
    """One narrow batched document's worth of events, paged to the end.

    These documents ask for one small family of types, at a batch size that
    keeps them inside what GitHub answers whole, so `hasNextPage` here can be
    believed and the rest read with `page_document`.
    """
    ids = [ref.node_id for ref in batch if ref.node_id]
    answers: dict[int, Mapping[str, Any]] = {}
    if ids:
        data = await floor.graphql(document, {"ids": ids})
        if data is None:
            return [(ref.number, _Timeline(outcome=_Read.FLOOR)) for ref in batch]
        answers = _batch_answers(data)

    out: list[tuple[int, _Timeline]] = []
    for ref in batch:
        items = answers.get(ref.number)
        if items is None:
            out.append((ref.number, _Timeline()))
            continue
        out.append(
            (
                ref.number,
                await _page_filtered(
                    client,
                    floor,
                    page_document,
                    owner=owner,
                    name=name,
                    number=ref.number,
                    items=items,
                ),
            )
        )
    return out


def _batch_answers(data: Mapping[str, Any]) -> dict[int, Mapping[str, Any]]:
    """The timeline connection each node of one batch answered with, by number."""
    answers: dict[int, Mapping[str, Any]] = {}
    for node in data.get("nodes") or []:
        if not isinstance(node, Mapping):
            continue
        number = node.get("number")
        items = node.get("timelineItems")
        if not isinstance(number, int) or not isinstance(items, Mapping):
            continue
        answers[number] = items
    return answers


async def _page_filtered(
    client: GitHubClient,
    floor: _Floor,
    document: str,
    *,
    owner: str,
    name: str,
    number: int,
    items: Mapping[str, Any],
) -> _Timeline:
    """One filtered connection from its batched first page to its end."""
    timeline = _Timeline()
    page: Mapping[str, Any] = items
    while True:
        outcome = await _collect_entries(
            client, floor, timeline, number=number, nodes=page.get("nodes")
        )
        if outcome is not _Read.WHOLE:
            timeline.outcome = outcome
            return timeline
        page_info = page.get("pageInfo")
        page_info = page_info if isinstance(page_info, Mapping) else {}
        if not page_info.get("hasNextPage"):
            timeline.outcome = _Read.WHOLE
            timeline.events.sort(key=lambda event: (event.occurred_at, event.key))
            return timeline
        cursor = page_info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            return timeline
        data = await floor.graphql(
            document,
            {"owner": owner, "name": name, "number": number, "cursor": cursor},
        )
        if data is None:
            timeline.outcome = _Read.FLOOR
            return timeline
        answered = _single_pr_items(data)
        if answered is None:
            return timeline
        page = answered


def _single_pr_items(data: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The timeline connection one single-pull-request answer carries."""
    repository = data.get("repository")
    pull_request = (
        repository.get("pullRequest") if isinstance(repository, Mapping) else None
    )
    if not isinstance(pull_request, Mapping):
        return None
    items = pull_request.get("timelineItems")
    return items if isinstance(items, Mapping) else None


async def _timeline_from_batch(
    client: GitHubClient,
    floor: _Floor,
    *,
    number: int,
    items: Mapping[str, Any],
) -> _Timeline | None:
    """One batched node's timeline, less force pushes. None means read it alone."""
    page_info = items.get("pageInfo")
    page_info = page_info if isinstance(page_info, Mapping) else {}
    if page_info.get("hasNextPage"):
        # Can't page one node's timeline within a batched query; read it alone.
        return None
    timeline = _Timeline(partial=True)
    outcome = await _collect_entries(
        client, floor, timeline, number=number, nodes=items.get("nodes")
    )
    if outcome is not _Read.WHOLE:
        timeline.outcome = outcome
        return timeline
    timeline.outcome = _Read.WHOLE
    return timeline


async def _fetch_timeline(
    client: GitHubClient,
    floor: _Floor,
    *,
    owner: str,
    name: str,
    number: int,
) -> _Timeline:
    """One pull request's whole timeline, oldest entry first.

    An incomplete read names its cause: only the floor may hold the walk's
    cursor, and every other cause is a hole this pull request is marked for.
    """
    timeline = _Timeline()
    cursor: str | None = None
    while True:
        data = await floor.graphql(
            PR_TIMELINE,
            {"owner": owner, "name": name, "number": number, "cursor": cursor},
        )
        if data is None:
            timeline.outcome = _Read.FLOOR
            return timeline
        items = _single_pr_items(data)
        if items is None:
            return timeline
        outcome = await _collect_entries(
            client, floor, timeline, number=number, nodes=items.get("nodes")
        )
        if outcome is not _Read.WHOLE:
            timeline.outcome = outcome
            return timeline

        page_info = items.get("pageInfo")
        page_info = page_info if isinstance(page_info, Mapping) else {}
        if not page_info.get("hasNextPage"):
            timeline.outcome = _Read.WHOLE
            timeline.events.sort(key=lambda event: (event.occurred_at, event.key))
            return timeline
        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            return timeline
        cursor = next_cursor


async def _collect_entries(
    client: GitHubClient,
    floor: _Floor,
    timeline: _Timeline,
    *,
    number: int,
    nodes: object,
) -> _Read:
    """Add one timeline page's entries, and say how that read ended."""
    for node in nodes if isinstance(nodes, list) else ():
        timeline.events.extend(_events_from_node(number, node))
        if not _more_review_comments(node):
            continue
        outcome = await _fetch_review_comments(
            client, floor, timeline, number=number, review=node
        )
        if outcome is not _Read.WHOLE:
            return outcome
    return _Read.WHOLE


def _review_comment_page_info(node: object) -> Mapping[str, Any]:
    """The `pageInfo` of one review's thread comments, or nothing."""
    if not isinstance(node, Mapping) or node.get("__typename") != "PullRequestReview":
        return {}
    comments = node.get("comments")
    page_info = comments.get("pageInfo") if isinstance(comments, Mapping) else None
    return page_info if isinstance(page_info, Mapping) else {}


def _more_review_comments(node: object) -> bool:
    """Whether a submitted review holds replies past the page just read.

    A pending review carries no events at all, so its replies are left alone.
    """
    if not isinstance(node, Mapping) or _timestamp(node.get("submittedAt")) is None:
        return False
    return bool(_review_comment_page_info(node).get("hasNextPage"))


async def _fetch_review_comments(
    client: GitHubClient,
    floor: _Floor,
    timeline: _Timeline,
    *,
    number: int,
    review: Mapping[str, Any],
) -> _Read:
    """Read one review's remaining thread comments, and how that read ended."""
    review_id = review.get("id")
    if not isinstance(review_id, str) or not review_id:
        return _Read.HOLE
    cursor = _review_comment_page_info(review).get("endCursor")
    while isinstance(cursor, str) and cursor:
        data = await floor.graphql(
            REVIEW_COMMENT_PAGE, {"id": review_id, "cursor": cursor}
        )
        if data is None:
            return _Read.FLOOR
        node = data.get("node")
        comments = node.get("comments") if isinstance(node, Mapping) else None
        if not isinstance(comments, Mapping):
            return _Read.HOLE
        timeline.events.extend(_thread_comments(number, comments.get("nodes")))
        page_info = comments.get("pageInfo")
        page_info = page_info if isinstance(page_info, Mapping) else {}
        if not page_info.get("hasNextPage"):
            return _Read.WHOLE
        cursor = page_info.get("endCursor")
    return _Read.HOLE


async def _resolve_permissions(
    writer: InsightsWriter,
    client: GitHubClient,
    floor: _Floor,
    walk: _Walk,
    state: RepoFetchState,
    *,
    repo: str,
    owner: str,
    name: str,
    reporter: _Reporter,
    assignees: Collection[str],
    now: Callable[[], datetime],
) -> RepoFetchState:
    """Resolve collaborator permissions for the assignees, where the token allows.

    Three answers, not two. Without push access GitHub refuses the collaborator
    connection, so the cache from an earlier press is dropped rather than left
    stale. With it, the cache is replaced by what this press resolved, even when
    that is nothing: an assignee who is gone must not keep a colour. Where push
    access could not be determined the cache is left alone, because a press that
    learned nothing is not evidence that what it holds is wrong.
    """
    logins = _distinct([*assignees, *sorted(walk.assignees)])
    if state.has_push_access is False:
        writer.set_permissions(repo, {}, now())
        return state
    if state.has_push_access is None:
        return state
    if not logins:
        writer.set_permissions(repo, {}, now())
        return state
    if not floor.has_held_room:
        floor.reached = True
        return state

    reporter.publish(
        "source_started",
        source=SOURCE_PERMISSIONS,
        detail=f"{len(logins)} assignees",
    )
    answers = await asyncio.gather(
        *(_permission(floor, owner, name, login) for login in logins),
        return_exceptions=True,
    )
    permissions: dict[str, str] = {}
    partial = False
    for login, answer in zip(logins, answers, strict=True):
        if isinstance(answer, BaseException):
            # FORBIDDEN is expected here: viewerPermission can say push access
            # while the collaborators list disagrees.
            reporter.publish(
                "source_error",
                source=SOURCE_PERMISSIONS,
                detail=describe_error(answer),
                rate_limit=client.rate_limit_payload(),
            )
            writer.set_permissions(repo, {}, now())
            return replace(state, has_push_access=False)
        permission, asked = answer
        if not asked:
            partial = True
        elif permission is not None:
            permissions[login] = permission

    if partial:
        reporter.publish(
            "source_done",
            source=SOURCE_PERMISSIONS,
            detail=_FLOOR_NOTE,
            count=0,
            rate_limit=client.rate_limit_payload(),
        )
        return state

    writer.set_permissions(repo, permissions, now())
    reporter.publish(
        "source_done",
        source=SOURCE_PERMISSIONS,
        detail=f"{len(permissions)}/{len(logins)} resolved",
        count=len(permissions),
        rate_limit=client.rate_limit_payload(),
    )
    return state


async def _permission(
    floor: _Floor, owner: str, name: str, login: str
) -> tuple[str | None, bool]:
    """One login's permission, and whether the floor let it be asked at all."""
    data = await floor.graphql(
        COLLABORATOR_PERMISSION,
        {"owner": owner, "name": name, "login": login},
        held=True,
    )
    if data is None:
        return None, False
    repository = data.get("repository")
    collaborators = (
        repository.get("collaborators") if isinstance(repository, Mapping) else None
    )
    if not isinstance(collaborators, Mapping):
        return None, True
    for edge in collaborators.get("edges") or []:
        if not isinstance(edge, Mapping):
            continue
        if _login(edge.get("node")).lower() != login.lower():
            continue
        permission = edge.get("permission")
        return (
            permission if isinstance(permission, str) and permission else None
        ), True
    return None, True


# --- parsing -----------------------------------------------------------------


def _parse_pull_request(node: object) -> PrSnapshot | None:
    if not isinstance(node, Mapping):
        return None
    number = node.get("number")
    node_id = node.get("id")
    created_at = _timestamp(node.get("createdAt"))
    updated_at = _timestamp(node.get("updatedAt"))
    state = _PR_STATES.get(str(node.get("state")))
    if (
        not isinstance(number, int)
        or not isinstance(node_id, str)
        or created_at is None
        or updated_at is None
        or state is None
    ):
        return None
    title = node.get("title")
    return PrSnapshot(
        number=number,
        node_id=node_id,
        title=title if isinstance(title, str) else "",
        author=_login(node.get("author")),
        author_association=_association(node.get("authorAssociation")),
        state=state,
        is_draft=bool(node.get("isDraft")),
        created_at=created_at,
        updated_at=updated_at,
        closed_at=_timestamp(node.get("closedAt")),
        merged_at=_timestamp(node.get("mergedAt")),
        assignees=_logins(node.get("assignees")),
    )


def _events_from_node(number: int, node: object) -> list[TimelineEvent]:
    """One timeline entry, as the events the waiting engine reads.

    An entry with no stable key or no timestamp is dropped: it could not be
    replaced by a later refetch.
    """
    if not isinstance(node, Mapping):
        return []
    typename = node.get("__typename")
    key = node.get("id")
    key = key if isinstance(key, str) else ""
    at = _timestamp(node.get("createdAt"))

    match typename:
        case "IssueComment":
            if not key or at is None:
                return []
            return [_event(key, number, EventKind.COMMENT, node, at)]

        case "PullRequestReview":
            submitted = _timestamp(node.get("submittedAt"))
            if not key or submitted is None:
                return []  # a pending review has not been submitted
            review_state = node.get("state")
            events = [
                _event(
                    key,
                    number,
                    EventKind.REVIEW,
                    node,
                    submitted,
                    review_state=(
                        review_state if isinstance(review_state, str) else None
                    ),
                )
            ]
            comments = node.get("comments")
            nodes = comments.get("nodes") if isinstance(comments, Mapping) else None
            events.extend(_thread_comments(number, nodes))
            return events

        case "PullRequestCommit":
            commit = node.get("commit")
            if not isinstance(commit, Mapping):
                return []
            committed = _timestamp(commit.get("committedDate"))
            if committed is None:
                return []
            oid = commit.get("oid")
            commit_key = key or (f"commit:{oid}" if isinstance(oid, str) else "")
            if not commit_key:
                return []
            actor = _commit_login(commit.get("author")) or _commit_login(
                commit.get("committer")
            )
            return [
                TimelineEvent(
                    key=commit_key,
                    number=number,
                    kind=EventKind.PUSH,
                    actor=actor,
                    actor_association=_association(None),
                    review_state=None,
                    subject=None,
                    occurred_at=committed,
                )
            ]

        case "HeadRefForcePushedEvent":
            # A push like any other to the waiting engine, but keyed apart from
            # a commit so a repair can replace exactly these and no others.
            if not key or at is None:
                return []
            return [
                _event(
                    f"{FORCE_PUSH_KEY_PREFIX}{key}",
                    number,
                    EventKind.PUSH,
                    node,
                    at,
                    actor_key="actor",
                )
            ]
        case "ReadyForReviewEvent":
            kind = EventKind.READY
        case "ConvertToDraftEvent":
            kind = EventKind.DRAFT
        case "ClosedEvent":
            kind = EventKind.CLOSED
        case "MergedEvent":
            kind = EventKind.MERGED
        case "ReopenedEvent":
            kind = EventKind.REOPENED
        case "AssignedEvent" | "UnassignedEvent":
            subject = _login(node.get("assignee"))
            if not key or at is None or not subject:
                return []
            return [
                _event(
                    key,
                    number,
                    (
                        EventKind.ASSIGNED
                        if typename == "AssignedEvent"
                        else EventKind.UNASSIGNED
                    ),
                    node,
                    at,
                    actor_key="actor",
                    subject=subject,
                )
            ]
        case _:
            return []

    if not key or at is None:
        return []
    return [_event(key, number, kind, node, at, actor_key="actor")]


def _thread_comments(number: int, nodes: object) -> list[TimelineEvent]:
    """The review-thread comments one `comments` connection carries."""
    events: list[TimelineEvent] = []
    for entry in nodes if isinstance(nodes, list) else ():
        if not isinstance(entry, Mapping):
            continue
        key = entry.get("id")
        at = _timestamp(entry.get("createdAt"))
        if not isinstance(key, str) or not key or at is None:
            continue
        events.append(_event(key, number, EventKind.THREAD_COMMENT, entry, at))
    return events


def _event(
    key: str,
    number: int,
    kind: EventKind,
    node: Mapping[str, Any],
    at: datetime,
    *,
    actor_key: str = "author",
    review_state: str | None = None,
    subject: str | None = None,
) -> TimelineEvent:
    return TimelineEvent(
        key=key,
        number=number,
        kind=kind,
        actor=_login(node.get(actor_key)),
        actor_association=_association(node.get("authorAssociation")),
        review_state=review_state,
        subject=subject,
        occurred_at=at,
    )


def _timestamp(raw: object) -> datetime | None:
    """GitHub's ISO-8601, as a tz-aware UTC datetime. None stays None."""
    if isinstance(raw, datetime):
        moment = raw
    elif isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _login(raw: object) -> str:
    """A login, or the empty string where GitHub named nobody."""
    if isinstance(raw, Mapping):
        value = raw.get("login")
        if isinstance(value, str):
            return value
    return ""


def _commit_login(raw: object) -> str:
    return _login(raw.get("user")) if isinstance(raw, Mapping) else ""


def _association(raw: object) -> str:
    return raw if isinstance(raw, str) and raw else ""


def _logins(raw: object) -> tuple[str, ...]:
    nodes = raw.get("nodes") if isinstance(raw, Mapping) else None
    return tuple(login for entry in nodes or [] if (login := _login(entry)))


def _distinct(logins: Collection[str]) -> tuple[str, ...]:
    """The logins worth one lookup each, in the order given."""
    out: list[str] = []
    seen: set[str] = set()
    for login in logins:
        folded = login.strip().lower()
        if not folded or folded in seen:
            continue
        seen.add(folded)
        out.append(login.strip())
    return tuple(out)


def _has_push_access(raw: object) -> bool:
    return isinstance(raw, str) and raw.upper() in _PUSH_PERMISSIONS


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _later(first: datetime | None, second: datetime | None) -> datetime | None:
    """The later of two instants, either of which may be no instant at all."""
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


def _reopens(requested: datetime | None, reached: datetime | None) -> bool:
    """Whether a backfill to `requested` asks for history `reached` never read.

    `reached` of None is the true beginning, which nothing is deeper than, so
    nothing reopens it. A requested cutoff shallower than the recorded depth is
    a narrowing, which reads nothing new.
    """
    return reached is not None and (requested is None or requested < reached)


# --- progress ----------------------------------------------------------------


def _walk_detail(
    backfilling: bool,
    resumed: bool,
    watermark: datetime | None,
    bound: FetchBound | None = None,
) -> str:
    if backfilling:
        if bound is None:
            return "resuming backfill" if resumed else "all time backfill"
        kind = "resuming backfill" if resumed else "backfill"
        return f"{kind} · last {bound.value}"
    if watermark is None:
        return "everything"
    day = f"{watermark:%b} {watermark.day}"
    if watermark.year != datetime.now(watermark.tzinfo or timezone.utc).year:
        day = f"{day}, {watermark.year}"
    return f"updated since {day}"


def _total_count(connection: Mapping[str, Any]) -> int | None:
    """How many pull requests the repository holds, per the list connection."""
    total = connection.get("totalCount")
    return total if isinstance(total, int) and total >= 0 else None


@dataclass(slots=True)
class _Progress:
    """The words one press's progress lines are made of."""

    writer: InsightsWriter
    repo: str
    walk: _Walk
    backfilling: bool
    resumed: bool
    watermark: datetime | None
    #: The remembered fetch bound, None for all time.
    bound: FetchBound | None
    #: Pull requests the store already held.
    stored: int
    #: The repository's every-pull-request total, from the first list page.
    total: int | None = None

    def pulls(self) -> str:
        detail = _walk_detail(
            self.backfilling, self.resumed, self.watermark, self.bound
        )
        if not self.walk.pages:
            return detail
        page = f"page {self.walk.pages}"
        pages = self._total_pages()
        if pages is not None:
            page = f"{page} of ~{pages}"
        return f"{detail} · {page}"

    def timelines(self) -> str:
        if self.backfilling and self.total is not None:
            return f"{self._fetched()}/~{self.total} fetched"
        return f"{self.walk.timelines}/{self.walk.prs} fetched"

    def _fetched(self) -> int:
        """Pull requests of the repository the store now holds a timeline for."""
        return min(
            self.stored + self.walk.timelines + self.walk.recovered,
            self.writer.pr_count(self.repo),
        )

    def _total_pages(self) -> int | None:
        """List pages the backfill holds, or None for a resumed press."""
        if self.total is None or not self.backfilling or self.resumed:
            return None
        return max(1, -(-self.total // PR_LIST_PAGE_SIZE))


class _Reporter:
    """Press progress, on the channel the live-run panel already listens to."""

    def __init__(
        self, bus: Bus | None, repo: str, now: Callable[[], datetime]
    ) -> None:
        self._bus = bus
        self._repo = repo
        self._now = now

    def publish(
        self,
        type_: str,
        *,
        source: str | None = None,
        detail: str = "",
        count: int | None = None,
        rate_limit: Mapping[str, Any] | None = None,
    ) -> None:
        if self._bus is None:
            return
        self._bus.publish(
            Message(
                topic=TOPIC_REFRESH,
                payload={
                    "type": type_,
                    "source": source,
                    "detail": detail,
                    "count": count,
                    "rate_limit": dict(rate_limit) if rate_limit else None,
                    "at": self._now().astimezone(timezone.utc).isoformat(),
                    "scope": _SCOPE,
                    "repo": self._repo,
                },
            )
        )
