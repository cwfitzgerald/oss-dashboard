"""GitHub integration: the refresh, the single-item fetch, the doctor.

Importing this package contacts nothing. Four entry points reach the network —
`run_refresh`, `fetch_item`, `check_repository` and `run_doctor` — and all of
them only when called, each one behind something I pressed or typed.

This layer never writes to GitHub. `GitHubClient` refuses any method but `GET`,
no mutation is ever sent, and notifications are read without being marked read.
"""

from __future__ import annotations

from .auth import REQUIRED_SCOPES, TokenError, TokenScopes, resolve_token
from .client import (
    MAX_CONCURRENCY,
    GitHubClient,
    GitHubError,
    GitHubKitTransport,
    NotFound,
    RateLimit,
    RestResponse,
    Transport,
    WriteAttempted,
    open_client,
)
from .doctor import (
    CheckResult,
    CheckStatus,
    DoctorReport,
    format_report,
    run_doctor,
)
from .fetch_item import ItemFetchResult, fetch_item
from .fetch_state import FetchState
from .refresh import RefreshResult, SourceOutcome, run_refresh
from .repo_check import RepoCheck, RepoCheckResult, check_repository
from .sources import SOURCE_NAMES

__all__ = [
    "MAX_CONCURRENCY",
    "REQUIRED_SCOPES",
    "SOURCE_NAMES",
    "CheckResult",
    "CheckStatus",
    "DoctorReport",
    "FetchState",
    "GitHubClient",
    "GitHubError",
    "GitHubKitTransport",
    "ItemFetchResult",
    "NotFound",
    "RateLimit",
    "RefreshResult",
    "RepoCheck",
    "RepoCheckResult",
    "RestResponse",
    "SourceOutcome",
    "TokenError",
    "TokenScopes",
    "Transport",
    "WriteAttempted",
    "check_repository",
    "fetch_item",
    "format_report",
    "open_client",
    "resolve_token",
    "run_doctor",
    "run_refresh",
]
