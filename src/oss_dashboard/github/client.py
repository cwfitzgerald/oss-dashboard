"""Read-only GitHub access.

Every request the application makes goes through `GitHubClient`, which exists
for three reasons: it caps concurrency, it remembers the most recent rate-limit
reading so progress messages can carry it, and it is the one place that refuses
anything but `GET`. This tool never writes to GitHub, and the refusal is here so
that staying read-only does not depend on every caller remembering.

Nothing in this module fetches on construction. A `GitHubClient` is inert until
a refresh or the doctor calls it.

The transport is an injectable seam: `GitHubKitTransport` is the real one, and
tests supply a fake so no test touches the network.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import cache
from types import TracebackType
from typing import Any, Protocol, Self

from .queries import VIEWER

__all__ = [
    "MAX_CONCURRENCY",
    "GitHubClient",
    "GitHubError",
    "GitHubKitTransport",
    "NotFound",
    "RateLimit",
    "RestResponse",
    "Transport",
    "WriteAttempted",
    "describe_error",
    "open_client",
]

#: Secondary limits allow 100 concurrent requests; six keeps well clear while
#: still fanning every source out at once.
MAX_CONCURRENCY = 6


class GitHubError(Exception):
    """A GitHub request failed in a way the caller has to handle."""


class WriteAttempted(GitHubError):
    """Something tried to send a mutating request. This tool never writes."""


class NotFound(GitHubError):
    """GitHub answered, and its answer was that the thing does not exist.

    Told apart from every other failure here because the two mean opposite
    things to a caller: a repository GitHub has never heard of is an answer, and
    a repository it could not be asked about is not. A private repository this
    token cannot see is indistinguishable from a missing one, and arrives here.
    """


@dataclass(frozen=True, slots=True)
class RateLimit:
    remaining: int
    limit: int
    #: When the budget goes back to `limit`. None where GitHub did not say.
    reset_at: datetime | None = None

    def as_payload(self) -> dict[str, Any]:
        """The shape refresh progress messages carry."""
        return {
            "remaining": self.remaining,
            "limit": self.limit,
            "reset_at": self.reset_at.isoformat() if self.reset_at else None,
        }


@dataclass(frozen=True, slots=True)
class RestResponse:
    status_code: int
    headers: Mapping[str, str]
    #: Parsed JSON, or None for a body-less response such as a 304.
    body: Any = None

    @property
    def not_modified(self) -> bool:
        return self.status_code == 304

    def header(self, name: str) -> str | None:
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return None


class Transport(Protocol):
    """The seam between this package and whatever actually speaks HTTP."""

    async def graphql(
        self, query: str, variables: Mapping[str, Any]
    ) -> dict[str, Any]: ...

    async def rest(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> RestResponse: ...

    async def aclose(self) -> None: ...


def describe_error(exc: BaseException) -> str:
    """An exception in the most useful words it has.

    `repr` first: githubkit's transport errors keep their detail on the instance
    and stringify to nothing at all. Some of them build that `repr` from
    attributes that are not always set, so both forms are treated as things that
    can fail — an error message is not worth raising a second error over.
    """
    for describe in (repr, str):
        try:
            text = describe(exc)
        except Exception:  # noqa: BLE001 - a failed description masks nothing
            continue
        if text:
            return text
    return type(exc).__name__


@cache
def _transport_errors() -> tuple[type[BaseException], ...]:
    """Everything the underlying library can throw, as one catchable tuple.

    githubkit wraps a refused connection or a timeout in `RequestError`, which
    derives from `GitHubException` and *not* from `OSError`. Catching only the
    obvious things therefore misses the one case that matters most — the
    network being down — and lets a traceback out where a `GitHubError` was
    promised. httpx's own errors are included for anything raised outside that
    wrapper.
    """
    from githubkit.exception import GitHubException

    errors: list[type[BaseException]] = [GitHubException, OSError]
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx ships with githubkit
        pass
    else:
        errors.append(httpx.HTTPError)
    return tuple(errors)


def _only_not_found(exc: BaseException) -> bool:
    """Whether every GraphQL error on this failure is a `NOT_FOUND`.

    A GraphQL query for something that is not there is not a transport failure:
    GitHub answers with a null field and a typed error, and githubkit turns that
    into an exception like any other. Read duck-typed, because the shape of that
    exception belongs to the library and only this class knows the library.

    Every error has to be a `NOT_FOUND` for this to be an answer. A `NOT_FOUND`
    next to anything else is a query that half worked, which is not the same as
    GitHub saying no.
    """
    errors = getattr(getattr(exc, "response", None), "errors", None)
    if not errors:
        return False
    for error in errors:
        kind = getattr(error, "type", None)
        if kind is None and isinstance(error, Mapping):
            kind = error.get("type")
        if kind != "NOT_FOUND":
            return False
    return True


class GitHubKitTransport:
    """githubkit, with its response cache off.

    `http_cache=True` (the default) rewrites a 304 into a synthetic 200 from its
    own store, which would hide exactly the signal the conditional-request
    economy depends on.
    """

    def __init__(self, token: str, *, github: Any | None = None) -> None:
        if github is not None:
            self._github = github
        else:
            from githubkit import GitHub

            self._github = GitHub(token, http_cache=False)

    async def graphql(
        self, query: str, variables: Mapping[str, Any]
    ) -> dict[str, Any]:
        try:
            data = await self._github.async_graphql(query, dict(variables))
        except _transport_errors() as exc:
            message = f"GraphQL request failed: {describe_error(exc)}"
            if _only_not_found(exc):
                raise NotFound(message) from exc
            raise GitHubError(message) from exc
        return dict(data or {})

    async def rest(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> RestResponse:
        if method.upper() != "GET":
            raise WriteAttempted(f"refusing to send {method.upper()} {url}")

        try:
            response = await self._github.arequest(
                "GET",
                url,
                params=dict(params) if params else None,
                headers=dict(headers) if headers else None,
            )
        except _transport_errors() as exc:
            raise GitHubError(f"GET {url} failed: {describe_error(exc)}") from exc

        body: Any = None
        # A 304 carries an empty body; `parsed_data` on it raises.
        if response.status_code != 304 and response.content:
            try:
                body = response.json()
            except ValueError:  # pragma: no cover - non-JSON body
                body = None
        return RestResponse(
            status_code=response.status_code,
            headers=dict(response.headers),
            body=body,
        )

    async def aclose(self) -> None:
        closer = getattr(self._github, "__aexit__", None)
        if closer is not None:
            await closer(None, None, None)


class GitHubClient:
    """Concurrency-capped, read-only, rate-limit-aware access to GitHub."""

    def __init__(
        self, transport: Transport, *, concurrency: int = MAX_CONCURRENCY
    ) -> None:
        self._transport = transport
        self._semaphore = asyncio.Semaphore(concurrency)
        self._graphql_rate_limit: RateLimit | None = None
        self._rest_rate_limit: RateLimit | None = None

    # -- rate limit -----------------------------------------------------------

    @property
    def rate_limit(self) -> RateLimit | None:
        """The most recent reading, GraphQL preferred since most calls are."""
        return self._graphql_rate_limit or self._rest_rate_limit

    def rate_limit_payload(self) -> dict[str, Any] | None:
        current = self.rate_limit
        return current.as_payload() if current is not None else None

    # -- requests -------------------------------------------------------------

    async def graphql(
        self, query: str, variables: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Send one GraphQL query. Anything but a query is refused.

        REST is held to `GET` a layer down; this is the same rule for the other
        half of the API, since a mutation is an ordinary POST that no method
        check would catch.
        """
        if not query.lstrip().startswith("query"):
            raise WriteAttempted(
                "refusing to send a GraphQL document that is not a query"
            )
        async with self._semaphore:
            data = await self._transport.graphql(query, dict(variables or {}))
        self._capture_graphql_rate_limit(data)
        return data

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> RestResponse:
        async with self._semaphore:
            response = await self._transport.rest(
                "GET", url, params=params, headers=headers
            )
        self._capture_rest_rate_limit(response)
        return response

    async def viewer_login(self) -> str:
        """The login of whoever this token belongs to. One call per refresh."""
        data = await self.graphql(VIEWER)
        viewer = data.get("viewer") or {}
        login = viewer.get("login")
        if not isinstance(login, str) or not login:
            raise GitHubError("GraphQL did not return a viewer login")
        return login

    # -- lifecycle ------------------------------------------------------------

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    # -- internals ------------------------------------------------------------

    def _capture_graphql_rate_limit(self, data: Mapping[str, Any]) -> None:
        raw = data.get("rateLimit")
        if not isinstance(raw, Mapping):
            return
        try:
            self._graphql_rate_limit = RateLimit(
                remaining=int(raw["remaining"]),
                limit=int(raw["limit"]),
                reset_at=_reset_from_iso(raw.get("resetAt")),
            )
        except (KeyError, TypeError, ValueError):  # pragma: no cover - defensive
            return

    def _capture_rest_rate_limit(self, response: RestResponse) -> None:
        remaining = response.header("X-RateLimit-Remaining")
        limit = response.header("X-RateLimit-Limit")
        if remaining is None or limit is None:
            return
        try:
            self._rest_rate_limit = RateLimit(
                remaining=int(remaining),
                limit=int(limit),
                reset_at=_reset_from_epoch(response.header("X-RateLimit-Reset")),
            )
        except ValueError:  # pragma: no cover - defensive
            return


def _reset_from_iso(raw: object) -> datetime | None:
    """GraphQL `resetAt`. A reading without one is still a reading."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _reset_from_epoch(raw: str | None) -> datetime | None:
    """The REST header, which is whole seconds since the epoch."""
    if raw is None:
        return None
    try:
        return datetime.fromtimestamp(int(raw), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def open_client(token: str, *, concurrency: int = MAX_CONCURRENCY) -> GitHubClient:
    """Build a client over the real transport. Contacts nothing by itself."""
    return GitHubClient(GitHubKitTransport(token), concurrency=concurrency)
