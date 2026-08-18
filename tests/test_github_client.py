from __future__ import annotations

import asyncio

import fake_github as fake
import httpx
import pytest
from githubkit.exception import GraphQLFailed, RequestError

from oss_dashboard.github.client import (
    GitHubClient,
    GitHubError,
    GitHubKitTransport,
    WriteAttempted,
)
from oss_dashboard.github.queries import VIEWER


class Unreachable:
    """A githubkit stand-in for a machine with no route to GitHub."""

    def __init__(self, exc: BaseException | None = None) -> None:
        self._exc = exc or RequestError(httpx.ConnectError("no route to host"))

    async def arequest(self, *args, **kwargs):
        raise self._exc

    async def async_graphql(self, *args, **kwargs):
        raise self._exc


def transport(github: object) -> GitHubKitTransport:
    return GitHubKitTransport("unused", github=github)


# --- read-only ---------------------------------------------------------------


def test_a_graphql_document_that_is_not_a_query_is_refused() -> None:
    client = GitHubClient(fake.FakeTransport())
    for document in (
        "mutation { addComment(input: {}) { clientMutationId } }",
        "  \n  mutation Foo { x }",
        "subscription { x }",
        "{ viewer { login } }",
    ):
        with pytest.raises(WriteAttempted):
            asyncio.run(client.graphql(document))


def test_the_queries_this_tool_sends_all_pass_the_guard() -> None:
    fake_transport = fake.FakeTransport()
    client = GitHubClient(fake_transport)
    assert asyncio.run(client.viewer_login()) == fake.VIEWER
    assert VIEWER.lstrip().startswith("query")


def test_the_transport_refuses_any_method_but_get() -> None:
    with pytest.raises(WriteAttempted):
        asyncio.run(transport(object()).rest("POST", "/notifications"))


# --- transport errors --------------------------------------------------------


def test_a_request_error_becomes_a_github_error_on_rest() -> None:
    """`RequestError` derives from githubkit's own base, not from `OSError`, so
    callers that catch the obvious things never see it coming."""
    with pytest.raises(GitHubError) as raised:
        asyncio.run(transport(Unreachable()).rest("GET", "/user"))
    assert "ConnectError" in str(raised.value)  # `repr`; its `str` is empty
    assert isinstance(raised.value.__cause__, RequestError)


def test_a_request_error_becomes_a_github_error_on_graphql() -> None:
    with pytest.raises(GitHubError) as raised:
        asyncio.run(transport(Unreachable()).graphql("query { viewer { login } }", {}))
    assert "ConnectError" in str(raised.value)


def test_a_timeout_becomes_a_github_error() -> None:
    from githubkit.exception import RequestTimeout

    timed_out = httpx.ReadTimeout(
        "timed out", request=httpx.Request("GET", "https://api.github.com/user")
    )
    with pytest.raises(GitHubError) as raised:
        asyncio.run(transport(Unreachable(RequestTimeout(timed_out))).rest("GET", "/user"))
    assert "api.github.com" in str(raised.value)


def test_a_graphql_failure_still_becomes_a_github_error() -> None:
    class Response:
        errors = ({"message": "nope"},)

    broken = Unreachable(GraphQLFailed(response=Response()))
    with pytest.raises(GitHubError) as raised:
        asyncio.run(transport(broken).graphql("query { viewer { login } }", {}))
    assert "nope" in str(raised.value)


def test_an_exception_that_cannot_describe_itself_is_still_reported() -> None:
    """githubkit builds some of its `repr`s from attributes that may not be
    set. Formatting the message must not raise a second, different error."""

    class Speechless(RequestError):
        def __init__(self) -> None:
            pass

        def __repr__(self) -> str:
            raise RuntimeError("no request to talk about")

    with pytest.raises(GitHubError) as raised:
        asyncio.run(transport(Unreachable(Speechless())).rest("GET", "/user"))
    assert "Speechless" in str(raised.value)


def test_a_bare_socket_error_becomes_a_github_error() -> None:
    with pytest.raises(GitHubError):
        asyncio.run(transport(Unreachable(OSError("broken pipe"))).rest("GET", "/user"))
