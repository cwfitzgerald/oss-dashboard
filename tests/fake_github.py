"""A GitHub that lives entirely in a dictionary.

Injected at the transport seam, so no test in this suite opens a socket. The
fake dispatches on the query text because the real queries are constants, and
recording every call is what lets a test assert that a watermark stopped a page
walk early.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from oss_dashboard.github import insights_queries, queries
from oss_dashboard.github.client import NotFound, RestResponse

VIEWER = "connorf"

#: The `__typename` of the entries each insights document filters down to. The
#: fake serves one timeline per pull request through several documents, so it has
#: to filter it the way GitHub's `itemTypes` does.
_TYPENAMES = {
    "HEAD_REF_FORCE_PUSHED_EVENT": "HeadRefForcePushedEvent",
    "READY_FOR_REVIEW_EVENT": "ReadyForReviewEvent",
    "CONVERT_TO_DRAFT_EVENT": "ConvertToDraftEvent",
    "CLOSED_EVENT": "ClosedEvent",
    "MERGED_EVENT": "MergedEvent",
    "REOPENED_EVENT": "ReopenedEvent",
    "ASSIGNED_EVENT": "AssignedEvent",
    "UNASSIGNED_EVENT": "UnassignedEvent",
}

_FORCE_PUSH_TYPES = frozenset(
    _TYPENAMES[kind] for kind in insights_queries.FORCE_PUSH_ITEM_TYPES
)
_STATE_TYPES = frozenset(
    _TYPENAMES[kind] for kind in insights_queries.STATE_ITEM_TYPES
)

#: When the fake says the budget comes back. A fixed instant, so a test can
#: assert on what a fetch stored without a clock of its own.
RATE_LIMIT_RESET_AT = "2026-03-10T13:00:00Z"

RATE_LIMIT = {
    "remaining": 4990,
    "limit": 5000,
    "resetAt": RATE_LIMIT_RESET_AT,
    "cost": 1,
}


class FakeError(Exception):
    """Raised by the fake when a test asked a call to fail."""


class FakeTransport:
    """Serves recorded shapes. Every attribute is meant to be set by a test."""

    def __init__(self) -> None:
        self.viewer = VIEWER
        self.scopes: str | None = "notifications, repo"
        self.notifications: list[Mapping[str, Any]] = []
        self.notifications_status = 200
        self.notifications_etag = '"abc"'
        #: Page number that comes back as something other than a list of
        #: threads, which is how a walk gets abandoned part way.
        self.notifications_bad_page: int | None = None
        self.rate_limit_body: Mapping[str, Any] = {
            "resources": {
                "core": {"remaining": 4990, "limit": 5000, "reset": 1_800_000_000},
                "graphql": {"remaining": 4990, "limit": 5000, "reset": 1_800_000_000},
            }
        }
        #: (owner, name) -> list of pages, each `{"nodes": [...], "pageInfo": {...}}`
        self.repo_pulls: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        self.repo_issues: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        #: search query text -> `{"issueCount": n, "nodes": [...]}`
        self.searches: dict[str, Mapping[str, Any]] = {}
        #: node id -> item node, with `timelineItems` already attached
        self.nodes: dict[str, Mapping[str, Any]] = {}
        #: (owner, name, number) -> item node
        self.by_number: dict[tuple[str, str, int], Mapping[str, Any]] = {}
        #: (owner, name), lowercased -> repository node, or None for the null
        #: field GitHub can return instead of an error. A key that is not here
        #: at all raises `NotFound`, which is what the real transport does with
        #: GitHub's typed `NOT_FOUND`.
        self.repositories: dict[tuple[str, str], Mapping[str, Any] | None] = {}
        #: Insights: (owner, name) -> list of pull-request list pages, each
        #: `{"nodes": [...], "pageInfo": {...}}`. Kept apart from `repo_pulls`
        #: because the two queries select different fields of the same thing.
        self.insight_pulls: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        #: Insights: (owner, name, number) -> list of timeline pages, each
        #: `{"nodes": [...], "pageInfo": {...}}`. A key that is not here answers
        #: with a null `pullRequest`. This is the whole timeline; the narrow
        #: documents are served by filtering it, the way `itemTypes` does.
        self.insight_timelines: dict[
            tuple[str, str, int], list[Mapping[str, Any]]
        ] = {}
        #: Insights: (owner, name, number) -> force-push pages, overriding what
        #: `insight_timelines` would be filtered down to. Set one to page a pull
        #: request's force pushes explicitly, or to name no cursor.
        self.insight_force_pushes: dict[
            tuple[str, str, int], list[Mapping[str, Any]]
        ] = {}
        #: Insights: the same, for a repair's state events.
        self.insight_states: dict[
            tuple[str, str, int], list[Mapping[str, Any]]
        ] = {}
        #: Insights: (owner, name) -> the `totalCount` the list connection
        #: answers with. Unset means the pull requests registered above, counted,
        #: which is what GitHub would say about the same repository.
        self.insight_pr_totals: dict[tuple[str, str], int] = {}
        #: Insights: review node id -> list of thread-comment pages, each
        #: `{"nodes": [...], "pageInfo": {...}}`. Only the pages past the first
        #: are ever asked for; a key that is not here answers with a null node.
        self.review_comments: dict[str, list[Mapping[str, Any]]] = {}
        #: Insights: (owner, name) -> `viewerPermission`.
        self.viewer_permissions: dict[tuple[str, str], str | None] = {}
        #: Insights: (owner, name) -> login -> collaborator permission.
        self.collaborators: dict[tuple[str, str], Mapping[str, str]] = {}
        #: (owner, name) -> how a bulk walk of it fails. "null" answers with a
        #: null repository field; "not_found" raises the way the real transport
        #: does with GitHub's typed `NOT_FOUND`. A renamed, deleted or newly
        #: private repository is one of these two.
        self.unreadable_repos: dict[tuple[str, str], str] = {}

        #: Anything in here raises instead of answering: "notifications",
        #: "pulls", "issues", "search", "nodes", "resolve",
        #: "timeline_page" — the paged continuation of one item's timeline,
        #: which fails after a first page has already been read — and
        #: "force_pushes" plus "force_push_page" for the companion half of a
        #: pull request's read and its own continuation. The insights
        #: queries add "insight_pulls", "insight_timeline_batch",
        #: "insight_timeline" — the single pull request the batch falls back to —
        #: "insight_force_pushes", "insight_states", "review_comments" and
        #: "collaborators".
        self.fail: set[str] = set()

        #: GraphQL points left, as the answers report them. Every call spends
        #: `rate_limit_cost` of them, because the real thing falls as a press
        #: spends it and a rate-limit floor tested against a constant reading
        #: would never be reached.
        self.rate_limit_remaining = int(RATE_LIMIT["remaining"])
        self.rate_limit_limit = int(RATE_LIMIT["limit"])
        self.rate_limit_cost = 1
        #: What every answer says about when the budget comes back. None is the
        #: reading GitHub can also give, which a fetch has to survive.
        self.rate_limit_reset_at: str | None = RATE_LIMIT_RESET_AT
        #: Event-loop turns every GraphQL call waits before it answers. One is
        #: enough to let a wave of concurrent requests all reach their dispatch
        #: check before any of them answers, which is what makes in-flight
        #: accounting visible to a test. Zero answers without yielding.
        self.graphql_turns = 0

        self.graphql_calls: list[tuple[str, Mapping[str, Any]]] = []
        self.rest_calls: list[tuple[str, Mapping[str, Any] | None]] = []
        self.closed = False

    # -- transport protocol ---------------------------------------------------

    async def graphql(
        self, query: str, variables: Mapping[str, Any]
    ) -> dict[str, Any]:
        self.graphql_calls.append((query, dict(variables)))
        for _ in range(self.graphql_turns):
            await asyncio.sleep(0)
        data: dict[str, Any] = {"rateLimit": self._spend(query)}

        operation = _operation(query)
        if operation.startswith("Insights"):
            data.update(self._insights(operation, query, variables))
            return data

        # Matched in full: `requestedReviewer {` ends in "viewer {" too.
        if "viewer { login }" in query:
            data["viewer"] = {"login": self.viewer}
            return data
        if "nameWithOwner" in query:
            self._maybe_fail("repository")
            key = (variables["owner"].lower(), variables["name"].lower())
            if key not in self.repositories:
                raise NotFound(f"no such repository: {key[0]}/{key[1]}")
            data["repository"] = self.repositories[key]
            return data
        if "issueOrPullRequest" in query:
            self._maybe_fail("resolve")
            key = (variables["owner"], variables["name"], variables["number"])
            data["repository"] = {"issueOrPullRequest": self.by_number.get(key)}
            return data
        if "nodes(ids:" in query and _force_push_only(query):
            # The companion document: force pushes, by themselves, for the same
            # ids and window the main half was asked for.
            self._maybe_fail("force_pushes")
            if variables.get("cursor"):
                self._maybe_fail("force_push_page")
            data["nodes"] = self._force_push_nodes(
                variables["ids"], _timestamp(variables.get("since")), variables
            )
            return data
        if "nodes(ids:" in query:
            self._maybe_fail("nodes")
            if variables.get("cursor"):
                self._maybe_fail("timeline_page")
            # One timeline query asks for one item type, for its own set of
            # timeline types, and `since` is a real filter on the connection. A
            # fake that ignores any of the three hides the bugs that live in
            # exactly those places.
            wanted = "PullRequest" if "... on PullRequest" in query else "Issue"
            since = _timestamp(variables.get("since"))
            data["nodes"] = self._timeline_nodes(
                variables["ids"],
                wanted,
                since,
                force_pushes=_asks_force_pushes(query),
                degrades=_drops_state_events(query, variables["ids"]),
            )
            return data
        if "search(query:" in query:
            self._maybe_fail("search")
            found = self.searches.get(variables["q"], {"issueCount": 0, "nodes": []})
            data["search"] = {
                "issueCount": found.get("issueCount", 0),
                "nodes": found.get("nodes", []),
                "pageInfo": found.get("pageInfo", {"hasNextPage": False}),
            }
            return data
        if "pullRequests(" in query:
            self._maybe_fail("pulls")
            if self._unreadable(variables):
                return {**data, "repository": None}
            data["repository"] = {
                "pullRequests": self._page(self.repo_pulls, variables)
            }
            return data
        if "issues(" in query:
            self._maybe_fail("issues")
            if self._unreadable(variables):
                return {**data, "repository": None}
            data["repository"] = {"issues": self._page(self.repo_issues, variables)}
            return data
        raise AssertionError(f"the fake does not know this query:\n{query}")

    async def rest(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> RestResponse:
        assert method == "GET", "this tool never writes to GitHub"
        self.rest_calls.append((url, dict(params) if params else None))

        if url == "/user":
            response_headers = {
                "X-RateLimit-Remaining": "4990",
                "X-RateLimit-Limit": "5000",
                "X-RateLimit-Reset": "1773147600",
            }
            if self.scopes is not None:
                response_headers["X-OAuth-Scopes"] = self.scopes
            return RestResponse(200, response_headers, {"login": self.viewer})

        if url == "/rate_limit":
            return RestResponse(200, {}, dict(self.rate_limit_body))

        if url == "/notifications":
            self._maybe_fail("notifications")
            if self.notifications_status == 304:
                return RestResponse(304, {"ETag": self.notifications_etag}, None)
            page = int((params or {}).get("page", 1))
            if page == self.notifications_bad_page:
                return RestResponse(
                    200, {"ETag": self.notifications_etag}, {"message": "Server Error"}
                )
            per_page = int((params or {}).get("per_page", 50))
            start = (page - 1) * per_page
            body = list(self.notifications)[start : start + per_page]
            return RestResponse(200, {"ETag": self.notifications_etag}, body)

        raise AssertionError(f"the fake does not know this endpoint: {url}")

    async def aclose(self) -> None:
        self.closed = True

    # -- insights -------------------------------------------------------------

    def _insights(
        self, operation: str, query: str, variables: Mapping[str, Any]
    ) -> dict[str, Any]:
        """One insights document's answer, dispatched on its operation name.

        Four of these documents select the same timeline connection under
        different `itemTypes`, so a name is the only honest way to tell them
        apart — and the split the fetch depends on is worth asserting here too.
        """
        match operation:
            case "InsightsPullRequestPage":
                self._maybe_fail("insight_pulls")
                if self._unreadable(variables):
                    return {"repository": None}
                key = (variables["owner"], variables["name"])
                pulls = dict(self._page(self.insight_pulls, variables))
                pulls.setdefault("totalCount", self._insight_total(key))
                return {
                    "repository": {
                        "viewerPermission": self.viewer_permissions.get(key, "READ"),
                        "pullRequests": pulls,
                    }
                }
            case "InsightsTimeline":
                self._maybe_fail("insight_timeline")
                key = (variables["owner"], variables["name"], variables["number"])
                pages = self.insight_timelines.get(key)
                if pages is None:
                    return {"repository": {"pullRequest": None}}
                return {
                    "repository": {
                        "pullRequest": {
                            "timelineItems": _pick_page(pages, variables)
                        }
                    }
                }
            case "InsightsTimelineBatch":
                self._maybe_fail("insight_timeline_batch")
                # The whole point of the split: this document must never ask.
                assert "HEAD_REF_FORCE_PUSHED_EVENT" not in query
                return {"nodes": self._insight_timeline_nodes(variables["ids"])}
            case "InsightsForcePushBatch":
                self._maybe_fail("insight_force_pushes")
                return {
                    "nodes": self._filtered_nodes(
                        variables["ids"],
                        _FORCE_PUSH_TYPES,
                        insights_queries.FORCE_PUSH_PAGE_SIZE,
                        self.insight_force_pushes,
                    )
                }
            case "InsightsForcePushPage":
                self._maybe_fail("insight_force_pushes")
                return {
                    "repository": {
                        "pullRequest": self._filtered_page(
                            variables,
                            _FORCE_PUSH_TYPES,
                            insights_queries.FORCE_PUSH_PAGE_SIZE,
                            self.insight_force_pushes,
                        )
                    }
                }
            case "InsightsStateBatch":
                self._maybe_fail("insight_states")
                return {
                    "nodes": self._filtered_nodes(
                        variables["ids"],
                        _STATE_TYPES,
                        insights_queries.STATE_PAGE_SIZE,
                        self.insight_states,
                    )
                }
            case "InsightsStatePage":
                self._maybe_fail("insight_states")
                return {
                    "repository": {
                        "pullRequest": self._filtered_page(
                            variables,
                            _STATE_TYPES,
                            insights_queries.STATE_PAGE_SIZE,
                            self.insight_states,
                        )
                    }
                }
            case "InsightsReviewComments":
                self._maybe_fail("review_comments")
                pages = self.review_comments.get(str(variables["id"]))
                if pages is None:
                    return {"node": None}
                return {"node": {"comments": _pick_page(pages, variables)}}
            case "InsightsCollaborator":
                self._maybe_fail("collaborators")
                key = (variables["owner"], variables["name"])
                permission = self.collaborators.get(key, {}).get(variables["login"])
                edges = (
                    []
                    if permission is None
                    else [
                        {
                            "permission": permission,
                            "node": {"login": variables["login"]},
                        }
                    ]
                )
                return {"repository": {"collaborators": {"edges": edges}}}
        raise AssertionError(f"the fake does not know this operation: {operation}")

    def _filtered_pages(
        self,
        key: tuple[str, str, int],
        wanted: frozenset[str],
        size: int,
        override: dict[tuple[str, str, int], list[Mapping[str, Any]]],
    ) -> list[Mapping[str, Any]] | None:
        """One pull request's timeline as one narrow document sees it.

        Registered pages win; otherwise the whole timeline is filtered to
        `wanted` and cut into pages of `size`, which is what `itemTypes` plus
        `first:` do to the same connection.
        """
        pages = override.get(key)
        if pages is not None:
            return pages
        registered = self.insight_timelines.get(key)
        if registered is None:
            return None
        entries = [
            entry
            for page in registered
            for entry in page.get("nodes") or []
            if isinstance(entry, Mapping) and entry.get("__typename") in wanted
        ]
        if not entries:
            return [{"nodes": []}]
        return [
            {"nodes": entries[start : start + size]}
            for start in range(0, len(entries), size)
        ]

    def _filtered_nodes(
        self,
        ids: list[str],
        wanted: frozenset[str],
        size: int,
        override: dict[tuple[str, str, int], list[Mapping[str, Any]]],
    ) -> list[Mapping[str, Any] | None]:
        """One narrow `nodes(ids:)` answer: first page per node, no cursor."""
        out: list[Mapping[str, Any] | None] = []
        for node_id in ids:
            key = self._insight_key(node_id)
            pages = (
                self._filtered_pages(key, wanted, size, override)
                if key is not None
                else None
            )
            if pages is None:
                out.append(None)
                continue
            out.append(
                {
                    "__typename": "PullRequest",
                    "number": key[2],
                    "timelineItems": _pick_page(pages, {}),
                }
            )
        return out

    def _filtered_page(
        self,
        variables: Mapping[str, Any],
        wanted: frozenset[str],
        size: int,
        override: dict[tuple[str, str, int], list[Mapping[str, Any]]],
    ) -> Mapping[str, Any] | None:
        """One narrow single-pull-request page, the cursor's one."""
        key = (variables["owner"], variables["name"], variables["number"])
        pages = self._filtered_pages(key, wanted, size, override)
        if pages is None:
            return None
        return {"timelineItems": _pick_page(pages, variables)}

    # -- internals ------------------------------------------------------------

    def _spend(self, query: str) -> dict[str, Any]:
        """The reading one answer carries, poorer than the one before it.

        Only the fields the query selected: GraphQL answers what it was asked
        for, so a fragment that forgot `resetAt` must not get one anyway.
        """
        self.rate_limit_remaining = max(
            0, self.rate_limit_remaining - self.rate_limit_cost
        )
        reading = {
            "remaining": self.rate_limit_remaining,
            "limit": self.rate_limit_limit,
            "cost": self.rate_limit_cost,
        }
        if "resetAt" in query:
            reading["resetAt"] = self.rate_limit_reset_at
        return reading

    def _maybe_fail(self, name: str) -> None:
        if name in self.fail:
            raise FakeError(f"{name} is set to fail")

    def _unreadable(self, variables: Mapping[str, Any]) -> bool:
        """Whether this repository answers a bulk walk at all."""
        how = self.unreadable_repos.get((variables["owner"], variables["name"]))
        if how is None:
            return False
        if how == "not_found":
            raise NotFound(
                f"no such repository: {variables['owner']}/{variables['name']}"
            )
        return True

    def _timeline_nodes(
        self,
        ids: list[str],
        wanted: str,
        since: datetime | None,
        *,
        force_pushes: bool,
        degrades: bool,
    ) -> list[Mapping[str, Any] | None]:
        """One `nodes(ids:)` answer, dropped entries and all.

        `degrades` applies to the whole answer, because the document is what
        provokes it. That is what makes the real thing so hard to see: the same
        item read alone is complete, and read alongside others is quietly not.
        """
        out: list[Mapping[str, Any] | None] = []
        for node_id in ids:
            node = _as_timeline_node(
                self.nodes.get(node_id), wanted, since, force_pushes=force_pushes
            )
            out.append(_degraded(node) if degrades else node)
        return out

    def _force_push_nodes(
        self,
        ids: list[str],
        since: datetime | None,
        variables: Mapping[str, Any],
    ) -> list[Mapping[str, Any] | None]:
        """One companion answer: the force pushes of each id, paged.

        Served out of the same registered timeline as the main half, filtered the
        way `itemTypes` filters it and cut into pages of `queries.FORCE_PUSH_PAGE_SIZE`.
        A narrow document is not affected by the co-selection drop, so nothing
        here goes missing.
        """
        out: list[Mapping[str, Any] | None] = []
        for node_id in ids:
            node = self.nodes.get(node_id)
            if node is None or node.get("__typename") != "PullRequest":
                out.append(None)
                continue
            entries = [
                entry
                for entry in _timeline_entries(node)
                if entry.get("__typename") == "HeadRefForcePushedEvent"
                and (
                    since is None
                    or _entry_at(entry) is None
                    or _entry_at(entry) >= since
                )
            ]
            pages = [
                {"nodes": entries[start : start + queries.FORCE_PUSH_PAGE_SIZE]}
                for start in range(0, len(entries), queries.FORCE_PUSH_PAGE_SIZE)
            ] or [{"nodes": []}]
            out.append(
                {
                    "__typename": "PullRequest",
                    "id": node_id,
                    "timelineItems": _pick_page(pages, variables),
                }
            )
        return out

    def _insight_timeline_nodes(
        self, ids: list[str]
    ) -> list[Mapping[str, Any] | None]:
        """One insights `nodes(ids:)` answer: the main half of each timeline.

        Only the first page of each: the batched query carries no cursor. Force
        pushes are absent because the document does not ask for them, which is
        what makes it answer whole.
        """
        out: list[Mapping[str, Any] | None] = []
        for node_id in ids:
            key = self._insight_key(node_id)
            pages = self.insight_timelines.get(key) if key is not None else None
            if pages is None:
                # An id GitHub no longer resolves, which is what a pull request
                # that was transferred or deleted looks like here.
                out.append(None)
                continue
            page = dict(_pick_page(pages, {}))
            page["nodes"] = [
                entry
                for entry in page.get("nodes") or []
                if not isinstance(entry, Mapping)
                or entry.get("__typename") not in _FORCE_PUSH_TYPES
            ]
            out.append(
                {
                    "__typename": "PullRequest",
                    "number": key[2],
                    "timelineItems": page,
                }
            )
        return out

    def _insight_total(self, key: tuple[str, str]) -> int:
        override = self.insight_pr_totals.get(key)
        if override is not None:
            return override
        return sum(
            len(page.get("nodes") or []) for page in self.insight_pulls.get(key, [])
        )

    def _insight_key(self, node_id: str) -> tuple[str, str, int] | None:
        """Which pull request a node id names, per the pages registered for it."""
        for (owner, name), pages in self.insight_pulls.items():
            for page in pages:
                for node in page.get("nodes") or []:
                    if isinstance(node, Mapping) and node.get("id") == node_id:
                        return (owner, name, int(node["number"]))
        # A repair reads ids out of the store, so its pull requests need never
        # have been on a list page this fake served.
        for key in (
            *self.insight_timelines,
            *self.insight_force_pushes,
            *self.insight_states,
        ):
            if node_id == f"PR_{key[0]}_{key[1]}_{key[2]}":
                return key
        return None

    @staticmethod
    def _page(
        pages: dict[tuple[str, str], list[Mapping[str, Any]]],
        variables: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        key = (variables["owner"], variables["name"])
        return _pick_page(pages.get(key, []), variables)


def _operation(query: str) -> str:
    """The name a document gives its operation, or the empty string."""
    text = query.lstrip()
    if not text.startswith("query"):
        return ""
    return text[len("query") :].lstrip().split("(")[0].split("{")[0].strip()


def _pick_page(
    available: list[Mapping[str, Any]], variables: Mapping[str, Any]
) -> Mapping[str, Any]:
    """The page a `c{n}` cursor names, with the `pageInfo` it implies."""
    cursor = variables.get("cursor")
    index = 0 if cursor is None else int(str(cursor).removeprefix("c"))
    if index >= len(available):
        return {"nodes": [], "pageInfo": {"hasNextPage": False}}
    page = dict(available[index])
    page.setdefault(
        "pageInfo",
        {
            "hasNextPage": index + 1 < len(available),
            "endCursor": f"c{index + 1}",
        },
    )
    return page


# --- timeline query semantics ------------------------------------------------


def _timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    text = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _entry_at(entry: Mapping[str, Any]) -> datetime | None:
    """When a timeline entry happened, however that entry spells it."""
    commit = entry.get("commit")
    raw = entry.get("createdAt")
    if raw is None and isinstance(commit, Mapping):
        raw = commit.get("committedDate")
    return _timestamp(raw)


def _as_timeline_node(
    node: Mapping[str, Any] | None,
    wanted: str,
    since: datetime | None,
    *,
    force_pushes: bool,
) -> Mapping[str, Any] | None:
    """One node as the timeline query for `wanted` would return it.

    A query spelling out `... on PullRequest` gets nothing but `__typename` for
    an issue, and vice versa — the fragment simply does not match. `since`
    filters the timeline connection, which is what a watermark relies on and
    what an item's unread tail hides behind. `itemTypes` decides the rest, and
    force pushes are the one type the two pull-request documents disagree on:
    only the document that asks for them carries them.
    """
    if node is None:
        return None
    if node.get("__typename") != wanted:
        return {"__typename": node.get("__typename")}
    timeline = node.get("timelineItems")
    if not isinstance(timeline, Mapping):
        return node
    kept = [
        entry
        for entry in timeline.get("nodes") or []
        if isinstance(entry, Mapping)
        and (since is None or _entry_at(entry) is None or _entry_at(entry) >= since)
        and (force_pushes or entry.get("__typename") != "HeadRefForcePushedEvent")
    ]
    return {**node, "timelineItems": {**timeline, "nodes": kept}}


def _asks_force_pushes(query: str) -> bool:
    return "HEAD_REF_FORCE_PUSHED_EVENT" in query


def _force_push_only(query: str) -> bool:
    """Whether force pushes are all this document asks the connection for."""
    wanted = ", ".join(queries.FORCE_PUSH_ITEM_TYPES)
    return f"itemTypes: [{wanted}]" in query


def _drops_state_events(query: str, ids: list[str]) -> bool:
    """Whether GitHub answers this document short and says nothing about it.

    Measured against the live API: it is the co-selection that costs. A
    `nodes(ids:)` document asking for force pushes alongside other types, across
    more than one node, loses event types throughout; the same document given
    one id comes back whole. A force-push-only document is not affected at any
    arity, which is why it is answered by its own branch above and never reaches
    this — splitting the two apart is what the pair fetch is for.
    """
    return len(ids) > 1 and _asks_force_pushes(query)


#: Timeline entry types a degraded answer still carries. GitHub's cheaper
#: timeline keeps comments, reviews and commits and drops the issue events —
#: assignments, mentions, force pushes, review requests, merges, closes and
#: reopens — wherever they sit, which is why what comes back interleaves with
#: what does not.
_SURVIVES_DEGRADATION = frozenset(
    {"IssueComment", "PullRequestReview", "PullRequestCommit"}
)


def _timeline_entries(node: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    if node is None:
        return []
    timeline = node.get("timelineItems")
    if not isinstance(timeline, Mapping):
        return []
    return [entry for entry in timeline.get("nodes") or [] if isinstance(entry, Mapping)]


def _degraded(node: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """One node as a document that provoked the drop answers it.

    Modelled on what the live API does, which is the whole point of having it
    here: entries go missing from the middle of the timeline, `hasNextPage`
    still says false, and nothing in the response admits to any of it. Code that
    trusts the answer reads a timeline with holes in it and cannot tell.
    """
    if node is None:
        return None
    timeline = node.get("timelineItems")
    if not isinstance(timeline, Mapping):
        return node
    kept = [
        entry
        for entry in _timeline_entries(node)
        if entry.get("__typename") in _SURVIVES_DEGRADATION
    ]
    return {
        **node,
        "timelineItems": {
            "nodes": kept,
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        },
    }


# --- node builders -----------------------------------------------------------


def repository(owner: str = "connorf", name: str = "solo") -> dict[str, Any]:
    return {"name": name, "owner": {"login": owner}}


def pull_request(
    number: int = 1,
    *,
    node_id: str | None = None,
    owner: str = "connorf",
    name: str = "solo",
    title: str = "A pull request",
    author: str = "someone",
    #: `Bot` is how GitHub marks an app account. Anything else is a person, and
    #: is what a bot running as a plain user account looks like here too.
    author_type: str = "User",
    created_at: str = "2026-03-01T09:00:00Z",
    updated_at: str = "2026-03-01T12:00:00Z",
    closed_at: str | None = None,
    merged_at: str | None = None,
    state: str = "OPEN",
    assignees: tuple[str, ...] = (),
    requested_users: tuple[str, ...] = (),
    requested_teams: tuple[str, ...] = (),
    #: GitHub's own enum: `APPROVED`, `CHANGES_REQUESTED`, `REVIEW_REQUIRED`, or
    #: null when nobody has been asked.
    review_decision: str | None = None,
    is_draft: bool = False,
    timeline: tuple[Mapping[str, Any], ...] | None = None,
    has_next_page: bool = False,
    end_cursor: str | None = None,
) -> dict[str, Any]:
    node: dict[str, Any] = {
        "__typename": "PullRequest",
        "id": node_id or f"PR_{owner}_{name}_{number}",
        "number": number,
        "title": title,
        "url": f"https://github.com/{owner}/{name}/pull/{number}",
        "state": state,
        "isDraft": is_draft,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "closedAt": closed_at,
        "mergedAt": merged_at,
        "author": (
            {"__typename": author_type, "login": author} if author else None
        ),
        "repository": repository(owner, name),
        "assignees": {"nodes": [{"login": login} for login in assignees]},
        "reviewDecision": review_decision,
        "reviewRequests": {
            "nodes": [
                {"requestedReviewer": {"__typename": "User", "login": login}}
                for login in requested_users
            ]
            + [
                {"requestedReviewer": {"__typename": "Team", "combinedSlug": slug}}
                for slug in requested_teams
            ]
        },
    }
    if timeline is not None:
        node["timelineItems"] = {
            "nodes": list(timeline),
            "pageInfo": {"hasNextPage": has_next_page, "endCursor": end_cursor},
        }
    return node


def issue(
    number: int = 1,
    *,
    node_id: str | None = None,
    owner: str = "connorf",
    name: str = "solo",
    title: str = "An issue",
    author: str = "someone",
    created_at: str = "2026-03-01T09:00:00Z",
    updated_at: str = "2026-03-01T12:00:00Z",
    closed_at: str | None = None,
    state: str = "OPEN",
    assignees: tuple[str, ...] = (),
    timeline: tuple[Mapping[str, Any], ...] | None = None,
) -> dict[str, Any]:
    node: dict[str, Any] = {
        "__typename": "Issue",
        "id": node_id or f"I_{owner}_{name}_{number}",
        "number": number,
        "title": title,
        "url": f"https://github.com/{owner}/{name}/issues/{number}",
        "state": state,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "closedAt": closed_at,
        "author": {"login": author} if author else None,
        "repository": repository(owner, name),
        "assignees": {"nodes": [{"login": login} for login in assignees]},
    }
    if timeline is not None:
        node["timelineItems"] = {
            "nodes": list(timeline),
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        }
    return node


def notification(
    *,
    thread_id: str = "1",
    reason: str = "subscribed",
    subject_type: str = "PullRequest",
    owner: str = "connorf",
    name: str = "solo",
    number: int = 1,
    updated_at: str = "2026-03-01T12:00:00Z",
) -> dict[str, Any]:
    plural = "pulls" if subject_type == "PullRequest" else "issues"
    return {
        "id": thread_id,
        "reason": reason,
        "updated_at": updated_at,
        "subject": {
            "type": subject_type,
            "title": "whatever",
            "url": f"https://api.github.com/repos/{owner}/{name}/{plural}/{number}",
        },
        "repository": {"full_name": f"{owner}/{name}"},
    }


# --- timeline item builders --------------------------------------------------


def comment(
    node_id: str = "IC_1", *, author: str = "someone", at: str = "2026-03-01T10:00:00Z"
) -> dict[str, Any]:
    return {
        "__typename": "IssueComment",
        "id": node_id,
        "createdAt": at,
        "author": {"login": author},
    }


def review(
    node_id: str = "PRR_1",
    *,
    author: str = "someone",
    at: str = "2026-03-01T10:00:00Z",
    submitted: str | None = "2026-03-01T10:00:00Z",
    state: str = "COMMENTED",
) -> dict[str, Any]:
    return {
        "__typename": "PullRequestReview",
        "id": node_id,
        "createdAt": at,
        "submittedAt": submitted,
        "state": state,
        "author": {"login": author},
    }


def pushed(
    node_id: str = "PRC_1",
    *,
    author: str | None = "someone",
    committer: str | None = None,
    at: str = "2026-03-01T10:00:00Z",
) -> dict[str, Any]:
    """One commit. `author` and `committer` are the logins GitHub linked, if
    any; an address it does not recognise arrives as a null `user`."""
    return {
        "__typename": "PullRequestCommit",
        "id": node_id,
        "commit": {
            "oid": "deadbeef",
            "committedDate": at,
            "author": {"user": {"login": author} if author else None},
            "committer": {"user": {"login": committer} if committer else None},
        },
    }


def force_pushed(
    node_id: str = "HRFP_1",
    *,
    actor: str = "someone",
    at: str = "2026-03-01T10:00:00Z",
) -> dict[str, Any]:
    """A force push. An issue event, so a degraded answer drops it."""
    return {
        "__typename": "HeadRefForcePushedEvent",
        "id": node_id,
        "createdAt": at,
        "actor": {"login": actor},
    }


def review_requested(
    node_id: str = "RRE_1",
    *,
    actor: str = "someone",
    at: str = "2026-03-01T10:00:00Z",
    user: str | None = None,
    team: str | None = None,
    removed: bool = False,
) -> dict[str, Any]:
    if user is not None:
        reviewer: Mapping[str, Any] | None = {"__typename": "User", "login": user}
    elif team is not None:
        reviewer = {"__typename": "Team", "combinedSlug": team}
    else:
        reviewer = None
    return {
        "__typename": (
            "ReviewRequestRemovedEvent" if removed else "ReviewRequestedEvent"
        ),
        "id": node_id,
        "createdAt": at,
        "actor": {"login": actor},
        "requestedReviewer": reviewer,
    }


def assigned(
    node_id: str = "AE_1",
    *,
    actor: str = "someone",
    assignee: str = VIEWER,
    at: str = "2026-03-01T10:00:00Z",
    removed: bool = False,
) -> dict[str, Any]:
    return {
        "__typename": "UnassignedEvent" if removed else "AssignedEvent",
        "id": node_id,
        "createdAt": at,
        "actor": {"login": actor},
        "assignee": {"__typename": "User", "login": assignee},
    }


def mentioned(
    node_id: str = "ME_1", *, who: str = VIEWER, at: str = "2026-03-01T10:00:00Z"
) -> dict[str, Any]:
    return {
        "__typename": "MentionedEvent",
        "id": node_id,
        "createdAt": at,
        "actor": {"login": who},
    }


def closed(
    node_id: str = "CE_1",
    *,
    actor: str = "someone",
    at: str = "2026-03-02T10:00:00Z",
    merged: bool = False,
) -> dict[str, Any]:
    return {
        "__typename": "MergedEvent" if merged else "ClosedEvent",
        "id": node_id,
        "createdAt": at,
        "actor": {"login": actor},
    }


# --- insights nodes ----------------------------------------------------------
# The insights queries select different fields of the same objects — an
# association on everything with an author, a draft flag, no repository — so
# their nodes are built here rather than bent out of the dashboard's.


def insight_pull_request(
    number: int = 1,
    *,
    node_id: str | None = None,
    owner: str = "connorf",
    name: str = "solo",
    title: str = "A pull request",
    author: str = "someone",
    association: str = "CONTRIBUTOR",
    state: str = "OPEN",
    is_draft: bool = False,
    created_at: str = "2026-03-01T09:00:00Z",
    updated_at: str = "2026-03-01T12:00:00Z",
    closed_at: str | None = None,
    merged_at: str | None = None,
    assignees: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "number": number,
        "id": node_id or f"PR_{owner}_{name}_{number}",
        "title": title,
        "author": {"login": author} if author else None,
        "authorAssociation": association,
        "state": state,
        "isDraft": is_draft,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "closedAt": closed_at,
        "mergedAt": merged_at,
        "assignees": {"nodes": [{"login": login} for login in assignees]},
    }


def insight_comment(
    node_id: str = "IC_1",
    *,
    author: str = "someone",
    association: str = "CONTRIBUTOR",
    at: str = "2026-03-01T10:00:00Z",
) -> dict[str, Any]:
    return {
        "__typename": "IssueComment",
        "id": node_id,
        "createdAt": at,
        "author": {"login": author} if author else None,
        "authorAssociation": association,
    }


def review_comment(
    node_id: str = "PRRC_1",
    *,
    author: str = "someone",
    association: str = "MEMBER",
    at: str = "2026-03-01T10:05:00Z",
) -> dict[str, Any]:
    """One review-thread comment, as it hangs off its review."""
    return {
        "id": node_id,
        "createdAt": at,
        "author": {"login": author} if author else None,
        "authorAssociation": association,
    }


def insight_review(
    node_id: str = "PRR_1",
    *,
    author: str = "someone",
    association: str = "MEMBER",
    submitted: str | None = "2026-03-01T10:00:00Z",
    state: str = "COMMENTED",
    comments: tuple[Mapping[str, Any], ...] = (),
    more_comments: str | None = None,
) -> dict[str, Any]:
    """One review. `more_comments` is the cursor to the rest of its replies."""
    return {
        "__typename": "PullRequestReview",
        "id": node_id,
        "submittedAt": submitted,
        "state": state,
        "author": {"login": author} if author else None,
        "authorAssociation": association,
        "comments": {
            "nodes": list(comments),
            "pageInfo": {
                "hasNextPage": more_comments is not None,
                "endCursor": more_comments,
            },
        },
    }


def ready_for_review(
    node_id: str = "RFR_1",
    *,
    actor: str = "someone",
    at: str = "2026-03-01T11:00:00Z",
) -> dict[str, Any]:
    return {
        "__typename": "ReadyForReviewEvent",
        "id": node_id,
        "createdAt": at,
        "actor": {"login": actor},
    }


def convert_to_draft(
    node_id: str = "CTD_1",
    *,
    actor: str = "someone",
    at: str = "2026-03-01T11:30:00Z",
) -> dict[str, Any]:
    return {
        "__typename": "ConvertToDraftEvent",
        "id": node_id,
        "createdAt": at,
        "actor": {"login": actor},
    }


def reopened(
    node_id: str = "RE_1",
    *,
    actor: str = "someone",
    at: str = "2026-03-03T10:00:00Z",
) -> dict[str, Any]:
    return {
        "__typename": "ReopenedEvent",
        "id": node_id,
        "createdAt": at,
        "actor": {"login": actor},
    }
