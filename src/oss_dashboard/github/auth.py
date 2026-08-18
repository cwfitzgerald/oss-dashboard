"""Token acquisition and scope inspection.

The token is read from the environment or from `gh`, held in memory for the life
of one refresh or doctor run, and never written anywhere: not to the config
file, not to the database, not to the event log, not to a log line. Nothing here
caches it across invocations — it is requeried each time.

`gh` routes between accounts by working directory, so the subprocess runs with
an explicit `cwd` of the project root rather than inheriting whatever the server
process happened to start in.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ..config import project_root

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .client import GitHubClient

__all__ = [
    "REQUIRED_SCOPES",
    "TOKEN_ENV_VARS",
    "TokenError",
    "TokenScopes",
    "fetch_token_scopes",
    "resolve_token",
    "scope_failure_message",
]

#: Checked in order; the first non-empty value wins.
TOKEN_ENV_VARS: tuple[str, ...] = ("GH_TOKEN", "GITHUB_TOKEN")

#: A token without this cannot read notifications, and the design document makes
#: that a hard error rather than a silently skipped source.
REQUIRED_SCOPES: frozenset[str] = frozenset({"notifications"})

_GH_COMMAND: tuple[str, ...] = ("gh", "auth", "token", "--hostname", "github.com")


class TokenError(Exception):
    """No usable token, or one whose scopes are not enough."""


def resolve_token(
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | str | None = None,
    runner: object | None = None,
) -> str:
    """Return a GitHub token, or raise `TokenError`.

    `runner` is the `subprocess.run` callable, injectable so tests never spawn
    `gh`.
    """
    environment = os.environ if env is None else env
    for name in TOKEN_ENV_VARS:
        raw = (environment.get(name) or "").strip()
        if raw:
            return raw
    return _token_from_gh(Path(cwd) if cwd is not None else project_root(), runner)


def _token_from_gh(cwd: Path, runner: object | None) -> str:
    run = runner if runner is not None else subprocess.run
    try:
        completed = run(  # type: ignore[operator]
            list(_GH_COMMAND), capture_output=True, text=True, cwd=str(cwd)
        )
    except FileNotFoundError as exc:
        raise TokenError(
            "no token in GH_TOKEN or GITHUB_TOKEN and `gh` is not installed"
        ) from exc
    except OSError as exc:  # pragma: no cover - environment specific
        raise TokenError(f"could not run `gh auth token`: {exc}") from exc

    if completed.returncode != 0:
        # stderr only, never stdout: a failing `gh` can still have printed a
        # token, and this message is shown in the UI and written to the log.
        detail = (completed.stderr or "").strip()
        if "no oauth token" in detail.lower():
            raise TokenError(
                "`gh` has no token for github.com; run `gh auth login`"
            )
        raise TokenError(
            f"`gh auth token` failed: {detail}"
            if detail
            else f"`gh auth token` failed with exit code {completed.returncode}"
        )

    token = (completed.stdout or "").strip()
    if not token:
        raise TokenError("`gh auth token` returned nothing")
    return token


@dataclass(frozen=True, slots=True)
class TokenScopes:
    """What `GET /user` said about the token presenting the request."""

    login: str | None
    scopes: tuple[str, ...]
    #: True when the response carried no `X-OAuth-Scopes` header at all, which
    #: is how a fine-grained personal access token presents.
    fine_grained: bool

    @property
    def missing(self) -> tuple[str, ...]:
        held = {scope.lower() for scope in self.scopes}
        return tuple(sorted(REQUIRED_SCOPES - held))

    @property
    def sufficient(self) -> bool:
        return not self.fine_grained and not self.missing


async def fetch_token_scopes(client: GitHubClient) -> TokenScopes:
    """One `GET /user`, read for the login and the `X-OAuth-Scopes` header."""
    response = await client.get("/user")
    header = None
    for name, value in response.headers.items():
        if name.lower() == "x-oauth-scopes":
            header = value
            break
    scopes = (
        tuple(part.strip() for part in header.split(",") if part.strip())
        if header is not None
        else ()
    )
    body = response.body if isinstance(response.body, dict) else {}
    login = body.get("login")
    return TokenScopes(
        login=str(login) if isinstance(login, str) else None,
        scopes=scopes,
        fine_grained=header is None,
    )


def scope_failure_message(scopes: TokenScopes) -> str:
    """Why this token cannot be used, in the words the doctor and refresh use."""
    if scopes.fine_grained:
        return (
            "fine-grained token cannot access notifications; use a classic token "
            "with the `notifications` scope"
        )
    return (
        "token is missing the "
        + ", ".join(f"`{name}`" for name in scopes.missing)
        + " scope; the default `gh` token does not have it"
    )
