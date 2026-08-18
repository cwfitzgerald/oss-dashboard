from __future__ import annotations

import asyncio
from pathlib import Path

import fake_github as fake

from oss_dashboard.github.client import GitHubClient
from oss_dashboard.github.doctor import (
    CHECK_API,
    CHECK_CONFIG,
    CHECK_DATABASE,
    CHECK_TOKEN,
    CheckStatus,
    format_report,
    run_doctor,
)
from oss_dashboard.store import Store


def doctor(transport: fake.FakeTransport, tmp_path: Path, **kwargs):
    return asyncio.run(
        run_doctor(
            client=GitHubClient(transport),
            config_file=kwargs.get("config_file", tmp_path / "config.toml"),
            db_file=kwargs.get("db_file", tmp_path / "data.db"),
        )
    )


def test_a_healthy_setup_passes_every_check(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        'schema_version = 1\n[ui]\ntheme = "dark"\n', encoding="utf-8"
    )
    Store(tmp_path / "data.db").close()

    report = doctor(fake.FakeTransport(), tmp_path)

    assert report.ok
    assert report.status is CheckStatus.OK
    assert {check.name for check in report.checks} == {
        CHECK_TOKEN,
        CHECK_CONFIG,
        CHECK_DATABASE,
        CHECK_API,
    }
    api = report.check(CHECK_API)
    assert api is not None
    assert any("graphql" in detail for detail in api.details)


def test_a_token_without_the_notifications_scope_fails(tmp_path: Path) -> None:
    transport = fake.FakeTransport()
    transport.scopes = "repo, gist, read:org"

    report = doctor(transport, tmp_path)

    token = report.check(CHECK_TOKEN)
    assert token is not None
    assert token.status is CheckStatus.FAIL
    assert "notifications" in token.summary
    assert not report.ok


def test_a_fine_grained_token_is_named_as_the_problem(tmp_path: Path) -> None:
    transport = fake.FakeTransport()
    transport.scopes = None  # no X-OAuth-Scopes header at all

    report = doctor(transport, tmp_path)

    token = report.check(CHECK_TOKEN)
    assert token is not None
    assert token.status is CheckStatus.FAIL
    assert "fine-grained" in token.summary


def test_the_login_is_reported(tmp_path: Path) -> None:
    report = doctor(fake.FakeTransport(), tmp_path)
    token = report.check(CHECK_TOKEN)
    assert token is not None
    assert fake.VIEWER in token.summary


def test_an_unparsable_config_fails(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("this is not = = toml", encoding="utf-8")
    report = doctor(fake.FakeTransport(), tmp_path)
    config = report.check(CHECK_CONFIG)
    assert config is not None and config.status is CheckStatus.FAIL


def test_a_config_from_the_future_fails(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("schema_version = 99\n", encoding="utf-8")
    report = doctor(fake.FakeTransport(), tmp_path)
    config = report.check(CHECK_CONFIG)
    assert config is not None and config.status is CheckStatus.FAIL


def test_a_missing_database_is_a_warning_not_a_failure(tmp_path: Path) -> None:
    report = doctor(fake.FakeTransport(), tmp_path)
    database = report.check(CHECK_DATABASE)
    assert database is not None
    assert database.status is CheckStatus.WARN
    assert report.ok


def test_an_unmigrated_database_fails(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "data.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    connection.commit()
    connection.close()

    report = doctor(fake.FakeTransport(), tmp_path)

    database = report.check(CHECK_DATABASE)
    assert database is not None
    assert database.status is CheckStatus.FAIL
    assert "0001_initial" in database.details


def test_an_unreachable_api_fails(tmp_path: Path) -> None:
    class Broken(fake.FakeTransport):
        async def rest(self, method, url, **kwargs):
            if url == "/rate_limit":
                raise OSError("no route to host")
            return await super().rest(method, url, **kwargs)

    report = doctor(Broken(), tmp_path)
    api = report.check(CHECK_API)
    assert api is not None and api.status is CheckStatus.FAIL


def test_a_library_transport_error_fails_the_checks_cleanly(tmp_path: Path) -> None:
    """githubkit wraps a refused connection in `RequestError`, which is not an
    `OSError`. Unmapped, it comes out of the doctor as a traceback instead of a
    failed check."""
    import httpx
    from githubkit.exception import RequestError

    from oss_dashboard.github.client import GitHubKitTransport

    class Unreachable:
        async def arequest(self, *args, **kwargs):
            raise RequestError(httpx.ConnectError("no route to host"))

        async def async_graphql(self, *args, **kwargs):
            raise RequestError(httpx.ConnectError("no route to host"))

    report = asyncio.run(
        run_doctor(
            client=GitHubClient(GitHubKitTransport("unused", github=Unreachable())),
            config_file=tmp_path / "config.toml",
            db_file=tmp_path / "data.db",
        )
    )

    api = report.check(CHECK_API)
    assert api is not None and api.status is CheckStatus.FAIL
    assert "ConnectError" in api.summary  # `repr`, because `str` says nothing
    token = report.check(CHECK_TOKEN)
    assert token is not None and token.status is CheckStatus.FAIL


def test_the_report_formats_as_plain_text(tmp_path: Path) -> None:
    text = format_report(doctor(fake.FakeTransport(), tmp_path))
    assert CHECK_TOKEN in text
    assert text.splitlines()[-1] in ("all checks passed", "one or more checks failed")
