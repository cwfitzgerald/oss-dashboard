"""The single-item fetch behind the add field.

Adding a GitHub item by reference or URL fetches that one item straight away, so
the row arrives with its real title, type and evaluated state instead of a bare
number. It is user-initiated, like the refresh button, and it runs once per add:
nothing here is on a timer and nothing calls it in the background.

It reuses the refresh's per-item machinery rather than repeating it — the same
resolve, the same timeline walk, the same translation, the same recording — so
an item fetched this way is indistinguishable in the log from one a refresh saw.
Only the fan-out is missing: no source runs, and no notification, search or
per-repo watermark moves. The single exception is one scoped search, asked only
when the item's state shows a review request routed through a team: without a
source to say the request is mine, that question has no other answer, and a
request nobody attributes is one this tool never shows.

Nothing here raises for a failure the caller can be expected to meet. A number
that does not exist, an unreachable API and a missing token all come back as
`ItemFetchResult(ok=False)`, because the add itself has already happened and
must stand whatever this does.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from ..events import ItemIdentity, ItemType
from ..routing import GitHubRef
from ..runs import RunCollector, RunOutcome, RunReport
from ..service import Service
from .client import MAX_CONCURRENCY, GitHubClient, describe_error
from .fetch_state import FetchState, confirmed_item_type, item_node_id_key
from .queries import SEARCH_REVIEW_REQUESTED_IN_REPO
from .refresh import (
    FetchedItem,
    fetch_batch,
    open_session,
    record_item,
    remember_rate_limit,
    resolve_trigger,
)
from .sources import Trigger

__all__ = ["ItemFetchResult", "fetch_item"]


@dataclass(frozen=True, slots=True)
class ItemFetchResult:
    """What one single-item fetch did.

    `ok` is false whenever the item was not read in full, which includes a
    timeline the walk gave up on part way. What was read is still recorded; the
    item's watermark is what does not move, so the next refresh reads the range
    again.
    """

    ok: bool
    item_id: str
    error: str | None = None

    def run_report(self) -> RunReport:
        """This fetch, in the shape the durable run record stores.

        A single-item fetch is a run like any other — it contacted GitHub —
        so it is recorded like one, naming the one item it went for.
        """
        return RunReport(
            outcome=RunOutcome(
                items_seen=1,
                items_recorded=1 if self.ok else 0,
                item_id=self.item_id,
                error=self.error,
            )
        )


async def fetch_item(
    service: Service,
    ref: GitHubRef,
    github: GitHubClient | None = None,
    *,
    concurrency: int = MAX_CONCURRENCY,
    collector: RunCollector | None = None,
) -> ItemFetchResult:
    """Fetch one GitHub item's state and timeline and record what came back.

    Pass `github` to reuse a client (and to test without a network); leave it
    out and one is built from a freshly resolved token and closed on the way
    out. The token is never cached between calls.
    """
    identity = ItemIdentity.for_github(ref.owner, ref.name, ref.number, ref.item_type)
    item_id = identity.item_id

    try:
        client, owns_client, viewer = await open_session(github, concurrency)
    except Exception as exc:  # noqa: BLE001 - returned as a result, never raised
        return ItemFetchResult(ok=False, item_id=item_id, error=describe_error(exc))

    error: str | None
    try:
        error = await _fetch_one(
            service,
            client,
            FetchState(service.store),
            Trigger(identity=identity, item_type=ref.item_type),
            viewer,
            collector,
        )
    except Exception as exc:  # noqa: BLE001 - returned as a result, never raised
        error = describe_error(exc)
    finally:
        remember_rate_limit(service, client)
        if owns_client:
            await client.aclose()

    return ItemFetchResult(ok=error is None, item_id=item_id, error=error)


async def _fetch_one(
    service: Service,
    client: GitHubClient,
    fetch_state: FetchState,
    trigger: Trigger,
    viewer: str,
    collector: RunCollector | None = None,
) -> str | None:
    """Resolve, fetch and record one item. Returns why it fell short, or None.

    The node id is looked up unless one is already cached *and* GitHub has said
    what the item is. The reference the add field parsed is not that: an
    `/issues/12` URL is what GitHub redirects a pull request to, so its type is
    a claim, and asking the union type again costs one query against fetching
    the wrong shape entirely.

    `since` comes from the item's own watermark, so first contact reads the
    whole history.
    """
    cached = fetch_state.get(item_node_id_key(trigger.item_id))
    confirmed = confirmed_item_type(fetch_state, trigger.item_id)
    if cached and confirmed is not None:
        trigger.node_id = cached
        trigger.item_type = confirmed
        trigger.identity = replace(trigger.identity, item_type=confirmed)
    else:
        snapshot = await resolve_trigger(client, trigger)
        if snapshot is None:
            return "no such issue or pull request"
        trigger.node_id = snapshot.node_id
        trigger.item_type = snapshot.item_type
        trigger.identity = snapshot.identity

    item_type = trigger.item_type
    if item_type not in (ItemType.PR, ItemType.ISSUE):
        return "GitHub did not say whether this is an issue or a pull request"

    fetched = await fetch_batch(client, [trigger], item_type, fetch_state)
    if not fetched.items:
        return "GitHub did not return the item"

    entry = fetched.items[0]
    await _attribute_team_request(client, entry, viewer)
    record_item(service, fetch_state, entry, viewer, collector=collector)
    return entry.abandoned


async def _attribute_team_request(
    client: GitHubClient, entry: FetchedItem, viewer: str
) -> None:
    """Decide whether a request naming a team is one aimed at me.

    No source runs here, so nothing else in this fetch can say that a review is
    wanted from me, and the timeline never names which team is mine. One scoped
    search closes that gap: `review-requested:@me` is resolved by GitHub against
    my team memberships, so the item appearing in it is the evidence the
    timeline cannot give.

    Only asked when the item's own state shows a team request and no request
    naming me, which is the only case the answer can change. A search that fails
    or finds nothing leaves the request unattributed; the item's watermark then
    stops short of it, so the next refresh reads it again with notifications and
    the full search behind it.
    """
    snapshot = entry.snapshot
    if not snapshot.requested_teams or snapshot.review_requested_of(viewer):
        return
    query = (
        f"review-requested:@me repo:{snapshot.owner}/{snapshot.repo} "
        "is:pr sort:updated-desc"
    )
    try:
        data = await client.graphql(SEARCH_REVIEW_REQUESTED_IN_REPO, {"q": query})
    except Exception:  # noqa: BLE001 - corroboration that fails decides nothing
        return
    search = data.get("search")
    if not isinstance(search, Mapping):
        return
    for node in search.get("nodes") or []:
        if isinstance(node, Mapping) and node.get("id") == snapshot.node_id:
            entry.trigger.review_requested_to_me = True
            return
