"""Routing for the single add-item field.

A pure function of the input string and the configured repository list, so the
field can show what it resolved to before you commit, and re-resolve when that
list changes.

Failures are values, not exceptions: the field renders them live, and input that
took the GitHub branch but does not resolve is an error rather than a silent
downgrade to a TODO.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from .config import Config, RepositoryConfig
from .events import ItemType

__all__ = [
    "GITHUB_URL_INTEGRATION",
    "URL_INTEGRATIONS",
    "GitHubRef",
    "RouteResult",
    "RoutingError",
    "RoutingErrorCode",
    "TodoText",
    "UrlIntegration",
    "route",
]


class RoutingErrorCode(StrEnum):
    EMPTY_INPUT = "empty_input"
    NO_DEFAULT_REPOSITORY = "no_default_repository"
    NO_MATCHING_REPOSITORY = "no_matching_repository"
    #: The token's best matches tie across several configured repositories.
    AMBIGUOUS_PREFIX = "ambiguous_prefix"
    MALFORMED_REFERENCE = "malformed_reference"
    UNKNOWN_URL = "unknown_url"


@dataclass(frozen=True, slots=True)
class GitHubRef:
    """A resolved GitHub item reference."""

    owner: str
    name: str
    number: int
    item_type: ItemType | None = None

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    def __str__(self) -> str:
        return f"{self.full_name}#{self.number}"


@dataclass(frozen=True, slots=True)
class TodoText:
    """A plain TODO, stored verbatim."""

    text: str


@dataclass(frozen=True, slots=True)
class RoutingError:
    """A routing failure, surfaced in the field."""

    code: RoutingErrorCode
    message: str
    candidates: tuple[str, ...] = ()


RouteResult = GitHubRef | TodoText | RoutingError


# --- URL integration table ---------------------------------------------------


@dataclass(frozen=True, slots=True)
class UrlIntegration:
    """One entry in the URL routing table.

    GitHub is the only one today; the table exists so others can be added
    without changing the input field.
    """

    name: str
    hosts: frozenset[str]
    resolve: Callable[[str], RouteResult]


_GITHUB_PATH = re.compile(
    r"^/(?P<owner>[^/\s]+)/(?P<name>[^/\s]+)/(?P<kind>issues|pull)/(?P<number>\d+)"
)


def _resolve_github_url(url: str) -> RouteResult:
    parts = urlsplit(url)
    match = _GITHUB_PATH.match(parts.path)
    if match is None:
        return RoutingError(
            RoutingErrorCode.UNKNOWN_URL,
            f"{url!r} is a github.com URL but not an issue or pull request",
        )
    return GitHubRef(
        owner=match["owner"].lower(),
        name=match["name"].lower(),
        number=int(match["number"]),
        item_type=ItemType.ISSUE if match["kind"] == "issues" else ItemType.PR,
    )


GITHUB_URL_INTEGRATION = UrlIntegration(
    name="github",
    hosts=frozenset({"github.com", "www.github.com"}),
    resolve=_resolve_github_url,
)

#: The routing table. Append to it to add an integration.
URL_INTEGRATIONS: list[UrlIntegration] = [GITHUB_URL_INTEGRATION]


# --- routing -----------------------------------------------------------------

_URL_PREFIX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def route(text: str, config: Config) -> RouteResult:
    """Route one line of input.

    Shapes, in order:

    - a URL, dispatched to the integration that claims its host;
    - a single whitespace-free token containing a `#`, a GitHub reference;
    - anything else, a plain TODO stored verbatim. Multiple tokens are a TODO
      even if one of them contains a `#`.
    """
    stripped = text.strip()
    if not stripped:
        return RoutingError(RoutingErrorCode.EMPTY_INPUT, "nothing to add")

    if _URL_PREFIX.match(stripped) and not _has_whitespace(stripped):
        return _route_url(stripped)

    if not _has_whitespace(stripped) and "#" in stripped:
        return _route_github_token(stripped, config)

    return TodoText(stripped)


def _has_whitespace(text: str) -> bool:
    return any(char.isspace() for char in text)


def _route_url(url: str) -> RouteResult:
    host = (urlsplit(url).hostname or "").lower()
    for integration in URL_INTEGRATIONS:
        if host in integration.hosts:
            return integration.resolve(url)
    return RoutingError(
        RoutingErrorCode.UNKNOWN_URL,
        f"no integration claims {host or url!r}",
    )


def _route_github_token(token: str, config: Config) -> RouteResult:
    prefix, _, number_text = token.partition("#")
    if not number_text.isdigit():
        return RoutingError(
            RoutingErrorCode.MALFORMED_REFERENCE,
            f"{token!r} is not a GitHub reference; expected a number after '#'",
        )
    number = int(number_text)

    if not prefix:
        default = config.default_repository
        if default is None:
            return RoutingError(
                RoutingErrorCode.NO_DEFAULT_REPOSITORY,
                f"#{number} needs a default repository; none is configured",
            )
        return GitHubRef(default.owner.lower(), default.name.lower(), number)

    if "/" in prefix:
        owner, _, name = prefix.partition("/")
        if not owner or not name or "/" in name:
            return RoutingError(
                RoutingErrorCode.MALFORMED_REFERENCE,
                f"{prefix!r} is not an owner/name reference",
            )
        return GitHubRef(owner.lower(), name.lower(), number)

    matches = _closest_matches(prefix, config)
    if not matches:
        return RoutingError(
            RoutingErrorCode.NO_MATCHING_REPOSITORY,
            f"no configured repository matches {prefix!r}",
        )
    if len(matches) > 1:
        names = tuple(repo.full_name for repo in matches)
        return RoutingError(
            RoutingErrorCode.AMBIGUOUS_PREFIX,
            f"{prefix!r} matches {len(names)} repositories equally: {', '.join(names)}",
            candidates=names,
        )
    found = matches[0]
    return GitHubRef(found.owner.lower(), found.name.lower(), number)


# --- closest match -----------------------------------------------------------

#: Match tiers, best first. A token that reaches a better tier on any repository
#: never loses to one that only reaches a worse tier.
_EXACT_NAME = 0
_NAME_PREFIX = 1
_PATH_SUBSEQUENCE = 2


def _closest_matches(token: str, config: Config) -> list[RepositoryConfig]:
    """The configured repositories `token` matches best, case-insensitively.

    Matched against the configured list only, so an unconfigured repository is
    reached by its exact `owner/name` and never by a token. One winner is the
    answer; several sharing the top score is the ambiguity the field reports.
    """
    needle = token.lower()
    scored = [
        (score, repo)
        for repo in config.repositories
        if (score := _score(needle, repo)) is not None
    ]
    if not scored:
        return []
    best = min(score for score, _ in scored)
    return [repo for score, repo in scored if score == best]


def _score(token: str, repo: RepositoryConfig) -> tuple[int, int] | None:
    """How well `token` matches one repository; lower is better, None is no match.

    The tier decides first, then the number of characters the token left
    unmatched in whatever it matched against.
    """
    name = repo.name.lower()
    if name == token:
        return (_EXACT_NAME, 0)
    if name.startswith(token):
        return (_NAME_PREFIX, len(name) - len(token))
    path = repo.full_name.lower()
    if _is_subsequence(token, path):
        return (_PATH_SUBSEQUENCE, len(path) - len(token))
    return None


def _is_subsequence(needle: str, haystack: str) -> bool:
    """Whether every character of `needle` appears in `haystack`, in order."""
    remaining = iter(haystack)
    return all(char in remaining for char in needle)
