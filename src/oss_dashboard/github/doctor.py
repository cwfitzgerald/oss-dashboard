"""The doctor check.

Four checks, in the order the design document lists them: the token and its
scopes, the configuration file, the database, and API reachability with the
rate-limit headroom. It returns structured results and formats them separately,
so nothing here decides how or whether to print.

Along with a refresh, this is the only thing in the application allowed to
contact GitHub.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

from ..config import Config, ConfigError, SCHEMA_VERSION, config_path, database_path
from ..store import MIGRATIONS
from .auth import TokenError, fetch_token_scopes, resolve_token, scope_failure_message
from .client import GitHubClient, GitHubError, open_client

__all__ = [
    "CHECK_API",
    "CHECK_CONFIG",
    "CHECK_DATABASE",
    "CHECK_TOKEN",
    "CheckResult",
    "CheckStatus",
    "DoctorReport",
    "format_report",
    "run_doctor",
]

CHECK_TOKEN = "token"
CHECK_CONFIG = "config"
CHECK_DATABASE = "database"
CHECK_API = "api"


class CheckStatus(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    status: CheckStatus
    summary: str
    details: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status is not CheckStatus.FAIL


@dataclass(frozen=True, slots=True)
class DoctorReport:
    checks: tuple[CheckResult, ...]

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    @property
    def status(self) -> CheckStatus:
        if any(check.status is CheckStatus.FAIL for check in self.checks):
            return CheckStatus.FAIL
        if any(check.status is CheckStatus.WARN for check in self.checks):
            return CheckStatus.WARN
        return CheckStatus.OK

    def check(self, name: str) -> CheckResult | None:
        for result in self.checks:
            if result.name == name:
                return result
        return None


async def run_doctor(
    *,
    client: GitHubClient | None = None,
    env: Mapping[str, str] | None = None,
    config_file: Path | str | None = None,
    db_file: Path | str | None = None,
) -> DoctorReport:
    """Run every check and report. Never raises for a failing check."""
    token_check, live_client, owns_client = await _check_token(client, env)
    try:
        checks = [
            token_check,
            _check_config(Path(config_file) if config_file else config_path()),
            _check_database(Path(db_file) if db_file else database_path()),
            await _check_api(live_client),
        ]
    finally:
        # A check raising is a bug, not a diagnosis, but it must not also leak
        # the session it was using.
        if owns_client and live_client is not None:
            await live_client.aclose()
    return DoctorReport(checks=tuple(checks))


# --- checks ------------------------------------------------------------------


async def _check_token(
    client: GitHubClient | None, env: Mapping[str, str] | None
) -> tuple[CheckResult, GitHubClient | None, bool]:
    owns_client = client is None
    if client is None:
        try:
            token = resolve_token(env=env)
        except TokenError as exc:
            return (
                CheckResult(CHECK_TOKEN, CheckStatus.FAIL, str(exc)),
                None,
                False,
            )
        client = open_client(token)

    try:
        scopes = await fetch_token_scopes(client)
    except (GitHubError, OSError) as exc:
        return (
            CheckResult(
                CHECK_TOKEN,
                CheckStatus.FAIL,
                f"could not check the token: {exc}",
            ),
            client,
            owns_client,
        )

    details: list[str] = []
    if scopes.login:
        details.append(f"signed in as {scopes.login}")
    if scopes.scopes:
        details.append("scopes: " + ", ".join(scopes.scopes))

    if not scopes.sufficient:
        return (
            CheckResult(
                CHECK_TOKEN,
                CheckStatus.FAIL,
                scope_failure_message(scopes),
                tuple(details),
            ),
            client,
            owns_client,
        )
    return (
        CheckResult(
            CHECK_TOKEN,
            CheckStatus.OK,
            "token present with the `notifications` scope"
            + (f", as {scopes.login}" if scopes.login else ""),
            tuple(details),
        ),
        client,
        owns_client,
    )


def _check_config(path: Path) -> CheckResult:
    if not path.is_file():
        return CheckResult(
            CHECK_CONFIG,
            CheckStatus.WARN,
            f"{path} does not exist yet; defaults are in use",
        )
    try:
        config = Config.load(path)
        version = config.schema_version
        problems = config.validate()
    except ConfigError as exc:
        return CheckResult(CHECK_CONFIG, CheckStatus.FAIL, str(exc))

    if version > SCHEMA_VERSION:
        return CheckResult(
            CHECK_CONFIG,
            CheckStatus.FAIL,
            f"config schema version {version} is newer than this build "
            f"understands ({SCHEMA_VERSION})",
        )
    if problems:
        return CheckResult(
            CHECK_CONFIG,
            CheckStatus.FAIL,
            f"{path} has {len(problems)} problem(s)",
            tuple(problems),
        )
    return CheckResult(
        CHECK_CONFIG,
        CheckStatus.OK,
        f"{path} parses, schema version {version}",
    )


def _check_database(path: Path) -> CheckResult:
    """Read the migration ledger without applying anything.

    Opening a `Store` would apply the migrations as a side effect, which would
    make this check incapable of ever failing.
    """
    if not path.is_file():
        return CheckResult(
            CHECK_DATABASE,
            CheckStatus.WARN,
            f"{path} does not exist yet; it is created on first run",
        )
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        return CheckResult(CHECK_DATABASE, CheckStatus.FAIL, f"{path}: {exc}")
    try:
        rows = connection.execute("SELECT name FROM migrations").fetchall()
    except sqlite3.Error as exc:
        return CheckResult(
            CHECK_DATABASE, CheckStatus.FAIL, f"{path}: no migration ledger ({exc})"
        )
    finally:
        connection.close()

    applied = {row[0] for row in rows}
    pending = [migration.name for migration in MIGRATIONS if migration.name not in applied]
    if pending:
        return CheckResult(
            CHECK_DATABASE,
            CheckStatus.FAIL,
            f"{len(pending)} migration(s) not applied",
            tuple(pending),
        )
    return CheckResult(
        CHECK_DATABASE,
        CheckStatus.OK,
        f"{path} readable, {len(applied)} migration(s) applied",
    )


async def _check_api(client: GitHubClient | None) -> CheckResult:
    if client is None:
        return CheckResult(
            CHECK_API,
            CheckStatus.WARN,
            "not checked: no usable token",
        )
    try:
        response = await client.get("/rate_limit")
    except (GitHubError, OSError) as exc:
        return CheckResult(CHECK_API, CheckStatus.FAIL, f"API unreachable: {exc}")

    body = response.body if isinstance(response.body, Mapping) else {}
    resources = body.get("resources")
    resources = resources if isinstance(resources, Mapping) else {}
    details = [
        line
        for name in ("core", "graphql")
        if (line := _rate_limit_line(name, resources.get(name))) is not None
    ]
    if not details:
        return CheckResult(
            CHECK_API,
            CheckStatus.WARN,
            "API reachable but returned no rate-limit figures",
        )
    return CheckResult(CHECK_API, CheckStatus.OK, "API reachable", tuple(details))


def _rate_limit_line(name: str, raw: object) -> str | None:
    if not isinstance(raw, Mapping):
        return None
    remaining = raw.get("remaining")
    limit = raw.get("limit")
    if not isinstance(remaining, int) or not isinstance(limit, int):
        return None
    line = f"{name}: {remaining}/{limit} remaining"
    reset = raw.get("reset")
    if isinstance(reset, int):
        moment = datetime.fromtimestamp(reset, tz=timezone.utc)
        line += f", resets {moment.isoformat()}"
    return line


# --- formatting --------------------------------------------------------------

_MARKS = {
    CheckStatus.OK: "ok  ",
    CheckStatus.WARN: "warn",
    CheckStatus.FAIL: "FAIL",
}


def format_report(report: DoctorReport) -> str:
    """Plain text, one block per check. Printing is somebody else's decision."""
    lines: list[str] = []
    for check in report.checks:
        lines.append(f"[{_MARKS[check.status]}] {check.name}: {check.summary}")
        lines.extend(f"           {detail}" for detail in check.details)
    lines.append("")
    lines.append("all checks passed" if report.ok else "one or more checks failed")
    return "\n".join(lines)
