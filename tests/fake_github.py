"""A GitHub that lives entirely in a dictionary.

Injected at the transport seam, so no test in this suite opens a socket. The
fake dispatches on the query text because the real queries are constants, and
recording every call is what lets a test assert that a watermark stopped a page
walk early.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from oss_dashboard.github.client import NotFound, RestResponse

VIEWER = "connorf"

RATE_LIMIT = {"remaining": 4990, "limit": 5000, "resetAt": None, "cost": 1}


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
        #: How many timeline entries one `nodes(ids:)` query answers in full
        #: before GitHub starts leaving them out. None turns the modelling off,
        #: which is what almost every test wants. See `_degraded`.
        self.timeline_budget: int | None = None
        #: (owner, name, number) -> item node
        self.by_number: dict[tuple[str, str, int], Mapping[str, Any]] = {}
        #: (owner, name), lowercased -> repository node, or None for the null
        #: field GitHub can return instead of an error. A key that is not here
        #: at all raises `NotFound`, which is what the real transport does with
        #: GitHub's typed `NOT_FOUND`.
        self.repositories: dict[tuple[str, str], Mapping[str, Any] | None] = {}
        #: (owner, name) -> how a bulk walk of it fails. "null" answers with a
        #: null repository field; "not_found" raises the way the real transport
        #: does with GitHub's typed `NOT_FOUND`. A renamed, deleted or newly
        #: private repository is one of these two.
        self.unreadable_repos: dict[tuple[str, str], str] = {}

        #: Anything in here raises instead of answering: "notifications",
        #: "pulls", "issues", "search", "nodes", "resolve", and
        #: "timeline_page" — the paged continuation of one item's timeline,
        #: which fails after a first page has already been read.
        self.fail: set[str] = set()

        self.graphql_calls: list[tuple[str, Mapping[str, Any]]] = []
        self.rest_calls: list[tuple[str, Mapping[str, Any] | None]] = []
        self.closed = False

    # -- transport protocol ---------------------------------------------------

    async def graphql(
        self, query: str, variables: Mapping[str, Any]
    ) -> dict[str, Any]:
        self.graphql_calls.append((query, dict(variables)))
        data: dict[str, Any] = {"rateLimit": dict(RATE_LIMIT)}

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
        if "nodes(ids:" in query:
            self._maybe_fail("nodes")
            if variables.get("cursor"):
                self._maybe_fail("timeline_page")
            # One timeline query asks for one type, and `since` is a real filter
            # on the connection. A fake that ignores either hides the bugs that
            # live in exactly those two places.
            wanted = "PullRequest" if "... on PullRequest" in query else "Issue"
            since = _timestamp(variables.get("since"))
            data["nodes"] = self._timeline_nodes(variables["ids"], wanted, since)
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
            response_headers = {"X-RateLimit-Remaining": "4990", "X-RateLimit-Limit": "5000"}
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

    # -- internals ------------------------------------------------------------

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
        self, ids: list[str], wanted: str, since: datetime | None
    ) -> list[Mapping[str, Any] | None]:
        """One `nodes(ids:)` answer, spending the query's timeline budget.

        The budget is shared by the whole query, so how much of one item's
        timeline comes back depends on what is batched alongside it. That is
        what makes the real thing so hard to see: the same item read alone is
        complete, and read in a big batch is quietly not.
        """
        out: list[Mapping[str, Any] | None] = []
        spent = 0
        for node_id in ids:
            node = _as_timeline_node(self.nodes.get(node_id), wanted, since)
            entries = _timeline_entries(node)
            if self.timeline_budget is not None and spent >= self.timeline_budget:
                node = _degraded(node)
            spent += len(entries)
            out.append(node)
        return out

    @staticmethod
    def _page(
        pages: dict[tuple[str, str], list[Mapping[str, Any]]],
        variables: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        key = (variables["owner"], variables["name"])
        available = pages.get(key, [])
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
    node: Mapping[str, Any] | None, wanted: str, since: datetime | None
) -> Mapping[str, Any] | None:
    """One node as the timeline query for `wanted` would return it.

    A query spelling out `... on PullRequest` gets nothing but `__typename` for
    an issue, and vice versa — the fragment simply does not match. `since`
    filters the timeline connection, which is what a watermark relies on and
    what an item's unread tail hides behind.
    """
    if node is None:
        return None
    if node.get("__typename") != wanted:
        return {"__typename": node.get("__typename")}
    timeline = node.get("timelineItems")
    if since is None or not isinstance(timeline, Mapping):
        return node
    kept = [
        entry
        for entry in timeline.get("nodes") or []
        if isinstance(entry, Mapping)
        and (_entry_at(entry) is None or _entry_at(entry) >= since)
    ]
    return {**node, "timelineItems": {**timeline, "nodes": kept}}


#: Timeline entry types a budget-exhausted answer still carries. GitHub's
#: cheaper timeline keeps comments, reviews and commits and drops the issue
#: events — assignments, mentions, force pushes, review requests — wherever they
#: sit, which is why what comes back interleaves with what does not.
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
    """One node as a query that ran out of budget answers it.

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
        "createdAt": created_at,
        "updatedAt": updated_at,
        "closedAt": closed_at,
        "mergedAt": merged_at,
        "author": (
            {"__typename": author_type, "login": author} if author else None
        ),
        "repository": repository(owner, name),
        "assignees": {"nodes": [{"login": login} for login in assignees]},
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
