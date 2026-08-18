"""The existence check behind adding a repository.

Driven through the fake transport, so nothing here opens a socket.
"""

from __future__ import annotations

import asyncio

import fake_github as fake
import pytest

from oss_dashboard.github.client import GitHubClient
from oss_dashboard.github.repo_check import RepoCheck, check_repository

WGPU = ("gfx-rs", "wgpu")


@pytest.fixture
def transport() -> fake.FakeTransport:
    built = fake.FakeTransport()
    built.repositories[WGPU] = {
        "id": "R_wgpu",
        "nameWithOwner": "gfx-rs/wgpu",
        "isArchived": False,
    }
    return built


def check(transport: fake.FakeTransport, owner: str, name: str):
    return asyncio.run(check_repository(owner, name, GitHubClient(transport)))


def test_a_repository_that_is_there_comes_back_as_github_spells_it(
    transport: fake.FakeTransport,
) -> None:
    result = check(transport, "GFX-RS", "WGPU")

    assert result.outcome is RepoCheck.EXISTS
    assert result.exists
    assert result.name_with_owner == "gfx-rs/wgpu"
    assert result.is_archived is False
    assert result.error is None


def test_an_archived_repository_still_exists(transport: fake.FakeTransport) -> None:
    transport.repositories[WGPU] = {
        "id": "R_wgpu",
        "nameWithOwner": "gfx-rs/wgpu",
        "isArchived": True,
    }
    result = check(transport, *WGPU)

    assert result.exists
    assert result.is_archived is True


def test_a_repository_github_has_never_heard_of_is_not_found(
    transport: fake.FakeTransport,
) -> None:
    result = check(transport, "gfx-rs", "no-such-repo")

    assert result.outcome is RepoCheck.NOT_FOUND
    assert result.not_found
    assert result.name_with_owner is None
    assert result.error is None


def test_a_null_repository_without_an_error_is_the_same_answer(
    transport: fake.FakeTransport,
) -> None:
    transport.repositories[("gfx-rs", "ghost")] = None
    result = check(transport, "gfx-rs", "ghost")

    assert result.outcome is RepoCheck.NOT_FOUND


def test_a_github_that_cannot_be_asked_is_not_an_answer(
    transport: fake.FakeTransport,
) -> None:
    transport.fail = {"repository"}
    result = check(transport, *WGPU)

    assert result.outcome is RepoCheck.UNREACHABLE
    assert result.unreachable
    assert result.error
    assert not result.exists and not result.not_found


def test_the_check_costs_exactly_one_query(transport: fake.FakeTransport) -> None:
    """A single deliberate action makes the small query it needs and no other:
    no scope check, no viewer lookup, no issues, no pull requests."""
    check(transport, *WGPU)

    assert len(transport.graphql_calls) == 1
    assert not transport.rest_calls
    query, variables = transport.graphql_calls[0]
    assert query.lstrip().startswith("query")
    assert variables == {"owner": "gfx-rs", "name": "wgpu"}


def test_an_injected_client_is_left_open(transport: fake.FakeTransport) -> None:
    """The caller that lent the client is the one that closes it."""
    client = GitHubClient(transport)
    asyncio.run(check_repository(*WGPU, client))

    assert transport.closed is False
