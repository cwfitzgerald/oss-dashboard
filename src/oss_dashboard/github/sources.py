"""The six sources a refresh fans out across.

Each one answers the same question in a different way — *which items should be
looked at* — and each returns triggers, not conclusions. A trigger names an item
and, at most, hints at why; the authoritative events always come from the item's
own state and timeline, which `refresh` fetches afterwards.

Watermarks are returned rather than written. A source that fails returns none,
which is what keeps a half-finished refresh from claiming it read further than
it did.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from ..config import Config
from ..events import ItemIdentity, ItemType, RepoKind
from ..service import Service
from .client import GitHubClient, GitHubError
from .fetch_state import (
    FetchState,
    notifications_etag_key,
    notifications_since_key,
    repo_watermark_key,
)
from .queries import REPO_ISSUES, REPO_PULL_REQUESTS, SEARCH_ISSUES
from .translate import (
    ItemSnapshot,
    TeamMention,
    parse_item_node,
    parse_notification,
)

__all__ = [
    "SEARCH_ASSIGNED",
    "SEARCH_RESULT_CAP",
    "SEARCH_REVIEW_REQUESTED",
    "SOURCE_ASSIGNED",
    "SOURCE_EXCLUSIVE_ISSUES",
    "SOURCE_EXCLUSIVE_PULLS",
    "SOURCE_ITEMS",
    "SOURCE_NAMES",
    "SOURCE_NOTIFICATIONS",
    "SOURCE_REVIEW_REQUESTED",
    "SOURCE_TRACKED",
    "SourceResult",
    "Trigger",
    "assigned_source",
    "exclusive_issues_source",
    "exclusive_pulls_source",
    "merge_triggers",
    "notifications_source",
    "review_requested_source",
    "tracked_source",
]

SOURCE_NOTIFICATIONS = "notifications"
SOURCE_EXCLUSIVE_ISSUES = "exclusive_issues"
SOURCE_EXCLUSIVE_PULLS = "exclusive_pulls"
SOURCE_ASSIGNED = "assigned"
SOURCE_REVIEW_REQUESTED = "review_requested"
SOURCE_TRACKED = "tracked"

#: Not one of the document's six: the batched state and timeline fetch that runs
#: after the sources have named their items. It reports on the same channel so
#: the log panel shows the second half of a refresh too.
SOURCE_ITEMS = "items"

SOURCE_NAMES: tuple[str, ...] = (
    SOURCE_NOTIFICATIONS,
    SOURCE_EXCLUSIVE_ISSUES,
    SOURCE_EXCLUSIVE_PULLS,
    SOURCE_ASSIGNED,
    SOURCE_REVIEW_REQUESTED,
    SOURCE_TRACKED,
)

#: `review-requested:@me` resolves team-routed requests server-side, so this
#: needs no `read:org` and sees requests aimed at teams I belong to.
SEARCH_ASSIGNED = "assignee:@me is:open sort:updated-desc"
SEARCH_REVIEW_REQUESTED = "review-requested:@me is:open is:pr sort:updated-desc"

#: GitHub search never returns more than this, whatever `issueCount` says.
SEARCH_RESULT_CAP = 1000

_NOTIFICATIONS_PER_PAGE = 50
_NOTIFICATIONS_MAX_PAGES = 100
_SEARCH_PAGE_SIZE = 50
_BULK_MAX_PAGES = 500


@dataclass(slots=True)
class Trigger:
    """One item a refresh should look at, plus whatever the sources knew."""

    identity: ItemIdentity
    sources: set[str] = field(default_factory=set)
    node_id: str | None = None
    item_type: ItemType | None = None
    #: Set when a source established that a review is requested *of me* here.
    #: This is what lets a team-routed request in the timeline be attributed.
    review_requested_to_me: bool = False
    team_mentions: list[TeamMention] = field(default_factory=list)

    @property
    def item_id(self) -> str:
        return self.identity.item_id

    def merge(self, other: Trigger) -> None:
        self.sources |= other.sources
        self.node_id = self.node_id or other.node_id
        self.item_type = self.item_type or other.item_type
        self.review_requested_to_me = (
            self.review_requested_to_me or other.review_requested_to_me
        )
        known = {mention.node_id for mention in self.team_mentions}
        self.team_mentions.extend(
            mention for mention in other.team_mentions if mention.node_id not in known
        )
        if self.identity.item_type is None and other.identity.item_type is not None:
            self.identity = other.identity


@dataclass(slots=True)
class SourceResult:
    """What one source produced, and how far it read."""

    name: str
    triggers: list[Trigger] = field(default_factory=list)
    #: `fetch_state` writes this source earned, applied only once the whole
    #: refresh has got through without a fatal error. A walk that gave up part
    #: way contributes nothing here for the stream it abandoned, so committing
    #: this dictionary can never claim more than was actually read.
    watermarks: dict[str, str] = field(default_factory=dict)
    detail: str = ""
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    #: True when a page walk was abandoned: a null cursor with more pages to
    #: come, a page cap reached, a body that did not parse. The triggers found
    #: so far are still good, but a range went unread, so the source is not ok
    #: and says why in `warnings`.
    incomplete: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and not self.incomplete

    def abandon(self, reason: str) -> None:
        """Record that a walk gave up, and why."""
        self.incomplete = True
        self.warnings.append(f"{self.name}: {reason}")

    @property
    def count(self) -> int:
        return len(self.triggers)


def merge_triggers(results: Iterable[SourceResult]) -> dict[str, Trigger]:
    """Fold every source's triggers into one set, keyed by item."""
    merged: dict[str, Trigger] = {}
    for result in results:
        for trigger in result.triggers:
            existing = merged.get(trigger.item_id)
            if existing is None:
                merged[trigger.item_id] = trigger
            else:
                existing.merge(trigger)
    return merged


# --- notifications -----------------------------------------------------------


async def notifications_source(
    client: GitHubClient, fetch_state: FetchState
) -> SourceResult:
    """Read notifications. Reading is side-effect-free; nothing is marked read.

    Conditional on the stored ETag, so an unchanged inbox costs no rate limit,
    and windowed by the stored `since`. The watermark advances only after the
    whole page walk succeeded.
    """
    result = SourceResult(name=SOURCE_NOTIFICATIONS)
    since = fetch_state.get(notifications_since_key())
    etag = fetch_state.get(notifications_etag_key())

    params: dict[str, object] = {"all": "true", "per_page": _NOTIFICATIONS_PER_PAGE}
    if since:
        params["since"] = since

    raw_threads: list[Mapping[str, object]] = []
    new_etag: str | None = None
    page = 1
    while True:
        headers = {"If-None-Match": etag} if page == 1 and etag else None
        response = await client.get(
            "/notifications", params={**params, "page": page}, headers=headers
        )
        if response.not_modified:
            result.detail = "nothing new"
            return result
        if page == 1:
            new_etag = response.header("ETag")
        body = response.body
        if not isinstance(body, list):
            result.abandon(f"page {page} was not a list of threads")
            break
        raw_threads.extend(entry for entry in body if isinstance(entry, Mapping))
        if len(body) < _NOTIFICATIONS_PER_PAGE:
            break
        if page >= _NOTIFICATIONS_MAX_PAGES:
            result.abandon(
                f"stopped after {_NOTIFICATIONS_MAX_PAGES} pages with more to read"
            )
            break
        page += 1

    newest: datetime | None = None
    for raw in raw_threads:
        parsed = parse_notification(raw)
        if parsed is None:
            continue
        if newest is None or parsed.updated_at > newest:
            newest = parsed.updated_at
        trigger = Trigger(
            identity=parsed.identity,
            sources={SOURCE_NOTIFICATIONS},
            item_type=parsed.item_type,
            review_requested_to_me=parsed.is_review_requested,
        )
        if parsed.is_team_mention:
            trigger.team_mentions.append(
                TeamMention(
                    thread_id=parsed.thread_id, occurred_at=parsed.updated_at
                )
            )
        result.triggers.append(trigger)

    # An abandoned walk read part of a window. Advancing `since` past it would
    # lose the rest, and storing the ETag would turn the next refresh into a
    # 304 over the same gap, so neither moves.
    if not result.incomplete:
        if newest is not None:
            result.watermarks[notifications_since_key()] = newest.isoformat()
        if new_etag:
            result.watermarks[notifications_etag_key()] = new_etag
    result.detail = f"{len(result.triggers)} of {len(raw_threads)} threads name an item"
    return result


# --- exclusive repository sweeps ---------------------------------------------


async def exclusive_pulls_source(
    client: GitHubClient, config: Config, fetch_state: FetchState
) -> SourceResult:
    return await _bulk_source(
        client,
        config,
        fetch_state,
        name=SOURCE_EXCLUSIVE_PULLS,
        query=REPO_PULL_REQUESTS,
        connection="pullRequests",
        kind="pulls",
        backfill_states=("OPEN",),
        incremental_states=("OPEN", "CLOSED", "MERGED"),
    )


async def exclusive_issues_source(
    client: GitHubClient, config: Config, fetch_state: FetchState
) -> SourceResult:
    return await _bulk_source(
        client,
        config,
        fetch_state,
        name=SOURCE_EXCLUSIVE_ISSUES,
        query=REPO_ISSUES,
        connection="issues",
        kind="issues",
        backfill_states=("OPEN",),
        incremental_states=("OPEN", "CLOSED"),
    )


async def _bulk_source(
    client: GitHubClient,
    config: Config,
    fetch_state: FetchState,
    *,
    name: str,
    query: str,
    connection: str,
    kind: str,
    backfill_states: Sequence[str],
    incremental_states: Sequence[str],
) -> SourceResult:
    """Walk one connection per exclusive repository, newest update first.

    With no watermark this is the first-ever look at the repo: every open item
    is imported, which is the exclusive backfill the design asks for, with no
    cutoff and no limit. With a watermark the walk also asks for closed and
    merged items and stops at the first node strictly older than it.

    A repository whose walk was abandoned keeps its old watermark and says so;
    the repositories that finished still move.
    """
    result = SourceResult(name=name)
    repos = [
        repo for repo in config.repositories if repo.kind is RepoKind.EXCLUSIVE
    ]
    if not repos:
        result.detail = "no exclusive repositories configured"
        return result

    walked: list[str] = []
    for repo in repos:
        key = repo_watermark_key(repo.owner, repo.name, kind)
        watermark = fetch_state.get_time(key)
        states = incremental_states if watermark is not None else backfill_states
        walk = await _walk_connection(
            client,
            query,
            owner=repo.owner,
            name=repo.name,
            connection=connection,
            states=states,
            watermark=watermark,
        )
        for snapshot in walk.snapshots:
            result.triggers.append(
                Trigger(
                    identity=snapshot.identity,
                    sources={name},
                    node_id=snapshot.node_id,
                    item_type=snapshot.item_type,
                )
            )
        # One repo giving up holds back that repo's watermark and no other's:
        # the next refresh re-walks the range it lost, and the repos that
        # finished are not made to repeat themselves for it.
        if walk.abandoned is not None:
            result.abandon(f"{repo.full_name}: {walk.abandoned}")
        elif walk.newest is not None:
            result.watermarks[key] = walk.newest.isoformat()
        walked.append(f"{repo.full_name}: {len(walk.snapshots)}")

    result.detail = "; ".join(walked)
    return result


@dataclass(slots=True)
class _Walk:
    """What one connection walk read, and whether it read all of it."""

    snapshots: list[ItemSnapshot] = field(default_factory=list)
    newest: datetime | None = None
    #: Why the walk gave up, or None when it ran to the end of what it wanted.
    abandoned: str | None = None


async def _walk_connection(
    client: GitHubClient,
    query: str,
    *,
    owner: str,
    name: str,
    connection: str,
    states: Sequence[str],
    watermark: datetime | None,
) -> _Walk:
    """Page one repository's connection until the watermark or the end.

    Every way out other than "the watermark stopped it" and "there is no next
    page" is an abandoned walk, named as such. Reaching the end of the pages
    GitHub will give and going quiet is how a whole range disappears without
    anybody noticing.
    """
    cursor: str | None = None
    walk = _Walk()
    pages = 0

    while True:
        pages += 1
        data = await client.graphql(
            query,
            {
                "owner": owner,
                "name": name,
                "states": list(states),
                "cursor": cursor,
            },
        )
        repository = data.get("repository")
        if not isinstance(repository, Mapping):
            raise GitHubError(f"{owner}/{name} is not visible to this token")
        raw = repository.get(connection)
        if not isinstance(raw, Mapping):
            walk.abandoned = f"page {pages} carried no {connection} connection"
            return walk

        stop = False
        for node in raw.get("nodes") or []:
            snapshot = parse_item_node(node if isinstance(node, Mapping) else None)
            if snapshot is None:
                continue
            if walk.newest is None and snapshot.updated_at is not None:
                walk.newest = snapshot.updated_at
            # Strictly older, never equal: GitHub timestamps are whole seconds,
            # so an item sharing the watermark's second may be one this walk has
            # never seen. Re-reading the boundary item costs nothing — its
            # natural keys dedupe — while skipping it loses it for good.
            if (
                watermark is not None
                and snapshot.updated_at is not None
                and snapshot.updated_at < watermark
            ):
                stop = True
                break
            walk.snapshots.append(snapshot)

        page_info = raw.get("pageInfo")
        page_info = page_info if isinstance(page_info, Mapping) else {}
        if stop or not page_info.get("hasNextPage"):
            return walk
        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            walk.abandoned = f"page {pages} promised a next page but named no cursor"
            return walk
        if pages >= _BULK_MAX_PAGES:
            walk.abandoned = (
                f"stopped after {_BULK_MAX_PAGES} pages with more to read"
            )
            return walk
        cursor = next_cursor


# --- search sources ----------------------------------------------------------


async def assigned_source(client: GitHubClient) -> SourceResult:
    return await _search_source(client, SOURCE_ASSIGNED, SEARCH_ASSIGNED)


async def review_requested_source(client: GitHubClient) -> SourceResult:
    result = await _search_source(
        client, SOURCE_REVIEW_REQUESTED, SEARCH_REVIEW_REQUESTED
    )
    for trigger in result.triggers:
        trigger.review_requested_to_me = True
    return result


async def _search_source(client: GitHubClient, name: str, query: str) -> SourceResult:
    """Search is additive only.

    It lags real activity by tens of seconds and it never proves the absence of
    anything, so a missing result retires nothing: it only ever adds items to
    the refresh.

    Search holds no watermark, so an abandoned walk costs nothing but the items
    it never named. It is still reported: going quiet about a page that never
    arrived is how a whole set of review requests disappears unnoticed.
    """
    result = SourceResult(name=name)
    cursor: str | None = None
    issue_count = 0
    pages = 0

    while pages * _SEARCH_PAGE_SIZE < SEARCH_RESULT_CAP:
        pages += 1
        data = await client.graphql(SEARCH_ISSUES, {"q": query, "cursor": cursor})
        search = data.get("search")
        if not isinstance(search, Mapping):
            result.abandon(f"page {pages} carried no search results")
            break
        raw_count = search.get("issueCount")
        if isinstance(raw_count, int):
            issue_count = raw_count
        for node in search.get("nodes") or []:
            snapshot = parse_item_node(node if isinstance(node, Mapping) else None)
            if snapshot is None:
                continue
            result.triggers.append(
                Trigger(
                    identity=snapshot.identity,
                    sources={name},
                    node_id=snapshot.node_id,
                    item_type=snapshot.item_type,
                )
            )
        page_info = search.get("pageInfo")
        page_info = page_info if isinstance(page_info, Mapping) else {}
        if not page_info.get("hasNextPage"):
            break
        next_cursor = page_info.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            result.abandon(f"page {pages} promised a next page but named no cursor")
            break
        cursor = next_cursor

    if issue_count > SEARCH_RESULT_CAP:
        result.warnings.append(
            f"{name}: search matched {issue_count} items but GitHub returns at "
            f"most {SEARCH_RESULT_CAP}; some were not seen"
        )
    result.detail = f"{len(result.triggers)} of {issue_count} matches"
    return result


# --- tracked items no other source covers ------------------------------------


def tracked_source(service: Service) -> SourceResult:
    """Every tracked, still-open GitHub item.

    Local only: this reads the event log and contacts nothing. It exists because
    notifications only arrive for threads I am subscribed to, so an item I added
    by hand in a repo I have no involvement with would otherwise never see its
    own merge. Overlap with the other sources costs nothing — triggers merge by
    item, and each item is fetched once.
    """
    result = SourceResult(name=SOURCE_TRACKED)
    for projection in service.projections():
        identity = projection.identity
        if identity.owner is None or identity.number is None:
            continue
        if not projection.is_open:
            continue
        result.triggers.append(
            Trigger(
                identity=identity,
                sources={SOURCE_TRACKED},
                item_type=identity.item_type or projection.observed_item_type,
            )
        )
    result.detail = f"{len(result.triggers)} tracked open items"
    return result
