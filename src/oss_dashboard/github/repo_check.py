"""The existence check behind adding a repository.

Adding a repository asks GitHub one question — is this repo there? — and asks
nothing else. No issues, no pull requests, no import: the exclusive backfill is
the next refresh's job, and this is a single deliberate action making the one
small query it needs.

Three answers, because the caller does three different things with them. GitHub
saying no is grounds to reject the add. GitHub not answering at all is not: the
add stands with a warning, because a repository is not missing just because the
network is. And a repository that is there comes back with the name GitHub
spells it with, so what gets stored is `gfx-rs/wgpu` however it was typed.

Nothing here raises. Like `fetch_item`, every failure a caller can be expected
to meet comes back as a result.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from .auth import resolve_token
from .client import MAX_CONCURRENCY, GitHubClient, NotFound, describe_error, open_client
from .queries import REPOSITORY_EXISTS

__all__ = ["RepoCheck", "RepoCheckResult", "check_repository"]


class RepoCheck(Enum):
    """What GitHub said about a repository."""

    #: GitHub answered, and the repository is there.
    EXISTS = "exists"
    #: GitHub answered, and it has no such repository — or none this token can
    #: see, which from here is the same answer.
    NOT_FOUND = "not_found"
    #: GitHub did not answer: no token, no network, an error. Says nothing
    #: about whether the repository exists.
    UNREACHABLE = "unreachable"


@dataclass(frozen=True, slots=True)
class RepoCheckResult:
    """What one existence check found."""

    outcome: RepoCheck
    owner: str
    name: str
    #: `owner/name` as GitHub spells it. Only set when the repository is there.
    name_with_owner: str | None = None
    is_archived: bool = False
    #: Why GitHub could not be asked. Only set when the outcome is UNREACHABLE.
    error: str | None = None

    @property
    def exists(self) -> bool:
        return self.outcome is RepoCheck.EXISTS

    @property
    def not_found(self) -> bool:
        return self.outcome is RepoCheck.NOT_FOUND

    @property
    def unreachable(self) -> bool:
        return self.outcome is RepoCheck.UNREACHABLE


async def check_repository(
    owner: str,
    name: str,
    github: GitHubClient | None = None,
    *,
    concurrency: int = MAX_CONCURRENCY,
) -> RepoCheckResult:
    """Ask GitHub whether one repository exists. One query, and only a query.

    Pass `github` to reuse a client (and to test without a network); leave it
    out and one is built from a freshly resolved token and closed on the way
    out. The token is never cached between calls.

    Unlike a refresh this does not check the token's scopes: that costs a second
    request, and a token too narrow to read a public repository fails this one
    query on its own, as UNREACHABLE.
    """
    owns_client = github is None
    try:
        client = github if github is not None else open_client(
            resolve_token(), concurrency=concurrency
        )
    except Exception as exc:  # noqa: BLE001 - returned as a result, never raised
        return _unreachable(owner, name, exc)

    try:
        data = await client.graphql(REPOSITORY_EXISTS, {"owner": owner, "name": name})
    except NotFound:
        return RepoCheckResult(RepoCheck.NOT_FOUND, owner, name)
    except Exception as exc:  # noqa: BLE001 - returned as a result, never raised
        return _unreachable(owner, name, exc)
    finally:
        if owns_client:
            await client.aclose()

    repository = data.get("repository")
    if not isinstance(repository, Mapping) or not repository.get("id"):
        # A null field without an error is the same answer said differently.
        return RepoCheckResult(RepoCheck.NOT_FOUND, owner, name)

    spelled = repository.get("nameWithOwner")
    return RepoCheckResult(
        RepoCheck.EXISTS,
        owner,
        name,
        name_with_owner=spelled if isinstance(spelled, str) and spelled else None,
        is_archived=bool(repository.get("isArchived")),
    )


def _unreachable(owner: str, name: str, exc: BaseException) -> RepoCheckResult:
    return RepoCheckResult(
        RepoCheck.UNREACHABLE, owner, name, error=describe_error(exc)
    )
