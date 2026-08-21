"""The entry point: flag handling, first-run setup, and no fetching on boot."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from conftest import at

from oss_dashboard import main as entry
from oss_dashboard.config import (
    CONFIG_FILENAME,
    DATABASE_FILENAME,
    DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR,
    SCHEMA_VERSION,
    Config,
    ConfigError,
)
from oss_dashboard.events import (
    EventKind,
    ItemIdentity,
    ItemState,
    ItemType,
    RepoKind,
    github_event,
)
from oss_dashboard.github.doctor import CheckResult, CheckStatus, DoctorReport
from oss_dashboard.routing import GitHubRef
from oss_dashboard.service import Service
from oss_dashboard.store import Store


def _report(status: CheckStatus) -> DoctorReport:
    return DoctorReport(checks=(CheckResult("token", status, "checked"),))


@pytest.fixture
def data_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the entry point at a throwaway data directory."""
    directory = tmp_path / "data"
    monkeypatch.setattr(entry, "data_dir", lambda: directory)
    return directory


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list:
    """Stand in for `uvicorn.run`, collecting the apps it was handed."""
    apps: list = []

    def fake_run(app, **kwargs: object) -> None:
        apps.append((app, kwargs))

    monkeypatch.setattr(entry.uvicorn, "run", fake_run)
    return apps


@pytest.fixture(autouse=True)
def no_refresh(monkeypatch: pytest.MonkeyPatch) -> list:
    """Fail loudly if anything reaches the GitHub layer."""
    calls: list = []

    async def fake_refresh(service, github=None, **kwargs: object) -> None:
        calls.append(service)

    monkeypatch.setattr(entry, "run_refresh", fake_refresh)
    return calls


# --- doctor ------------------------------------------------------------------


def test_doctor_exits_nonzero_when_a_check_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def fake_doctor(**kwargs: object) -> DoctorReport:
        return _report(CheckStatus.FAIL)

    monkeypatch.setattr(entry, "run_doctor", fake_doctor)

    assert entry.main(["--doctor"]) == 1
    assert "one or more checks failed" in capsys.readouterr().out


def test_doctor_exits_zero_and_starts_no_server(
    monkeypatch: pytest.MonkeyPatch, served: list
) -> None:
    async def fake_doctor(**kwargs: object) -> DoctorReport:
        return _report(CheckStatus.OK)

    monkeypatch.setattr(entry, "run_doctor", fake_doctor)

    assert entry.main(["--doctor"]) == 0
    assert served == []


# --- server ------------------------------------------------------------------


def test_normal_path_builds_the_app_and_fetches_nothing(
    data_home: Path, served: list, no_refresh: list
) -> None:
    assert entry.main([]) == 0

    (app, kwargs) = served[0]
    assert app.state.service is not None
    assert app.state.refresh_fn is not None
    assert kwargs["port"] == app.state.service.config.port
    assert no_refresh == []  # nothing fetched on the way up
    assert (data_home / DATABASE_FILENAME).is_file()


def test_first_run_writes_a_default_config_file(data_home: Path, served: list) -> None:
    path = data_home / CONFIG_FILENAME
    assert not path.exists()

    assert entry.main([]) == 0

    assert path.is_file()
    assert Config.load(path).schema_version == SCHEMA_VERSION


def test_hand_edited_config_is_not_rewritten(data_home: Path, served: list) -> None:
    data_home.mkdir(parents=True)
    path = data_home / CONFIG_FILENAME
    text = f"schema_version = {SCHEMA_VERSION}\n\n# mine\n[server]\nport = 9999\n"
    path.write_text(text, encoding="utf-8")

    assert entry.main([]) == 0

    assert path.read_text(encoding="utf-8") == text
    assert served[0][1]["port"] == 9999


def test_a_config_with_no_default_repository_is_repaired_and_boots(
    data_home: Path, served: list, capsys: pytest.CaptureFixture[str]
) -> None:
    """The settings screen is where this gets fixed, so refusing to boot over it
    puts the repair behind the thing that is broken."""
    data_home.mkdir(parents=True)
    path = data_home / CONFIG_FILENAME
    path.write_text(
        f"schema_version = {SCHEMA_VERSION}\n\n"
        "# mine\n"
        '[[repositories]]\nowner = "gfx-rs"\nname = "wgpu"\nkind = "shared"\n\n'
        '[[repositories]]\nowner = "connorf"\nname = "solo"\nkind = "exclusive"\n',
        encoding="utf-8",
    )

    assert entry.main([]) == 0
    assert served  # it booted

    written = Config.load(path)
    assert written.default_repository is not None
    assert written.default_repository.full_name == "gfx-rs/wgpu"
    assert written.validate() == []
    assert "# mine" in path.read_text(encoding="utf-8")
    assert "default" in capsys.readouterr().out


def _hand_written(path: Path, priorities: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"schema_version = {SCHEMA_VERSION}\n\n# mine\n[priorities]\n{priorities}",
        encoding="utf-8",
    )


def test_a_default_naming_a_level_that_is_gone_warns_and_boots(
    data_home: Path, served: list, capsys: pytest.CaptureFixture[str]
) -> None:
    """The accessor already stands a missing default up against the first level,
    so the tool works; refusing would put the settings screen that fixes it
    behind the very thing that is broken."""
    path = data_home / CONFIG_FILENAME
    _hand_written(
        path,
        'default = "urgent"\nbot = ""\nbot_logins = []\n\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Triage"\n'
        'color = "#0969da"\n',
    )

    assert entry.main([]) == 0
    assert served  # it booted

    out = capsys.readouterr().out
    assert "urgent" in out
    # The settings screen lists it too, so it is not only a line in a terminal.
    assert any("urgent" in problem for problem in Config.load(path).validate())


def test_a_bot_level_naming_a_level_that_is_gone_warns_and_boots(
    data_home: Path, served: list, capsys: pytest.CaptureFixture[str]
) -> None:
    path = data_home / CONFIG_FILENAME
    _hand_written(
        path,
        'default = "triage"\nbot = "robots"\nbot_logins = []\n\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Triage"\n'
        'color = "#0969da"\n',
    )

    assert entry.main([]) == 0
    assert served
    assert "robots" in capsys.readouterr().out
    assert "# mine" in path.read_text(encoding="utf-8")


def test_a_level_listed_twice_still_refuses_to_boot(
    data_home: Path, served: list, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the two pointers are warnings. Malformed structure still exits."""
    path = data_home / CONFIG_FILENAME
    _hand_written(
        path,
        'default = "triage"\n\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Triage"\n'
        'color = "#0969da"\n\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Again"\n'
        'color = "#0969da"\n',
    )

    assert entry.main([]) == entry.EXIT_UNUSABLE
    assert served == []
    assert "listed twice" in capsys.readouterr().err


def test_unparseable_config_exits_with_advice_not_a_traceback(
    data_home: Path, served: list, capsys: pytest.CaptureFixture[str]
) -> None:
    data_home.mkdir(parents=True)
    (data_home / CONFIG_FILENAME).write_text("this is not = = toml\n", encoding="utf-8")

    assert entry.main([]) == entry.EXIT_UNUSABLE
    assert served == []
    assert "--doctor" in capsys.readouterr().err


def test_config_from_the_future_exits_with_advice(
    data_home: Path, served: list, capsys: pytest.CaptureFixture[str]
) -> None:
    data_home.mkdir(parents=True)
    (data_home / CONFIG_FILENAME).write_text(
        f"schema_version = {SCHEMA_VERSION + 1}\n", encoding="utf-8"
    )

    assert entry.main([]) == entry.EXIT_UNUSABLE
    assert served == []
    err = capsys.readouterr().err
    assert "newer than this build" in err
    assert "--doctor" in err


def test_a_malformed_repositories_list_exits_with_advice_not_a_traceback(
    data_home: Path, served: list, capsys: pytest.CaptureFixture[str]
) -> None:
    """A hand-written `repositories = ["gfx-rs/wgpu"]` (strings, not tables) must
    exit cleanly through the ConfigError path, not raise AttributeError."""
    data_home.mkdir(parents=True)
    (data_home / CONFIG_FILENAME).write_text(
        f'schema_version = {SCHEMA_VERSION}\nrepositories = ["gfx-rs/wgpu"]\n',
        encoding="utf-8",
    )

    assert entry.main([]) == entry.EXIT_UNUSABLE
    assert served == []
    err = capsys.readouterr().err
    assert "configuration" in err
    assert "--doctor" in err


def test_refresh_fn_is_the_only_route_to_a_refresh(
    data_home: Path, served: list, no_refresh: list
) -> None:
    assert entry.main([]) == 0
    app = served[0][0]
    asyncio.run(app.state.refresh_fn())
    assert no_refresh == [app.state.service]


def test_fetch_item_fn_is_the_only_route_to_a_single_item_fetch(
    data_home: Path, served: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list = []

    async def fake_fetch_item(service, ref, github=None, **kwargs: object):
        fetched.append(ref)
        return None

    monkeypatch.setattr(entry, "fetch_item", fake_fetch_item)

    assert entry.main([]) == 0
    app = served[0][0]
    assert fetched == []  # nothing fetched on the way up

    ref = GitHubRef("gfx-rs", "wgpu", 7412)
    asyncio.run(app.state.fetch_item_fn(ref))
    assert fetched == [ref]


def test_insights_refresh_fn_passes_the_configured_rate_limit_floor(
    data_home: Path, served: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read at press time, so a settings change holds without a restart."""
    floors: list = []

    async def fake_refresh_repository(store, owner, name, **kwargs: object):
        floors.append(kwargs["rate_limit_floor"])
        return None

    monkeypatch.setattr(entry, "refresh_repository", fake_refresh_repository)
    monkeypatch.setattr(entry, "_stored_assignees", lambda store, repo: ())

    data_home.mkdir(parents=True)
    path = data_home / CONFIG_FILENAME
    path.write_text(
        f"schema_version = {SCHEMA_VERSION}\n\n[insights]\nrate_limit_floor = 250\n",
        encoding="utf-8",
    )

    assert entry.main([]) == 0
    app = served[0][0]
    assert floors == []  # nothing fetched on the way up

    asyncio.run(app.state.insights_refresh_fn("gfx-rs", "wgpu"))
    assert floors == [250]

    app.state.service.config.set_insights_rate_limit_floor(400)
    asyncio.run(app.state.insights_refresh_fn("gfx-rs", "wgpu"))
    assert floors == [250, 400]


def test_insights_refresh_fn_presses_with_the_default_on_an_unreadable_floor(
    data_home: Path, served: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value edited in by hand must not leave the button spinning."""
    floors: list = []

    async def fake_refresh_repository(store, owner, name, **kwargs: object):
        floors.append(kwargs["rate_limit_floor"])
        return None

    monkeypatch.setattr(entry, "refresh_repository", fake_refresh_repository)
    monkeypatch.setattr(entry, "_stored_assignees", lambda store, repo: ())

    data_home.mkdir(parents=True)
    path = data_home / CONFIG_FILENAME
    path.write_text(
        f"schema_version = {SCHEMA_VERSION}\n\n[insights]\nrate_limit_floor = 250\n",
        encoding="utf-8",
    )

    assert entry.main([]) == 0
    app = served[0][0]

    # Unreadable only once the server is up, which is what a hand edit to the
    # file does: startup validation is behind us and the press is the first
    # thing to read the value.
    def unreadable(self: Config) -> int:
        raise ConfigError("insights.rate_limit_floor: got 'lots'")

    monkeypatch.setattr(Config, "insights_rate_limit_floor", property(unreadable))

    asyncio.run(app.state.insights_refresh_fn("gfx-rs", "wgpu"))
    assert floors == [DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR]


# --- startup reconciliation ---------------------------------------------------


def _solo_config(kind: RepoKind, path: Path) -> Config:
    config = Config.defaults()
    config.add_repository("connorf", "solo", kind, make_default=True)
    config.save(path)
    return config


def _recorded_kinds(path: Path, item_id: str) -> list[str]:
    with Store(path) as store:
        return [
            str(event.payload["kind"])
            for event in store.events_for(item_id)
            if event.kind is EventKind.REPO_KIND_CHANGED
        ]


def test_startup_records_a_repository_kind_changed_by_hand(
    data_home: Path, served: list, no_refresh: list
) -> None:
    data_home.mkdir(parents=True, exist_ok=True)
    db = data_home / DATABASE_FILENAME
    shared = _solo_config(RepoKind.SHARED, data_home / CONFIG_FILENAME)

    identity = ItemIdentity.for_github("connorf", "solo", 1, ItemType.ISSUE)
    with Store(db) as store:
        service = Service(store, shared, clock=lambda: at(days=30))
        settled = service.record_observed(
            identity,
            [
                github_event(
                    identity,
                    EventKind.ITEM_CREATED,
                    at(hours=0),
                    "node-1",
                    actor="alice",
                )
            ],
            now=at(hours=1),
        )
        assert settled.state is ItemState.DONE
        service.reconcile_repo_kinds(now=at(hours=2))

    _solo_config(RepoKind.EXCLUSIVE, data_home / CONFIG_FILENAME)

    assert entry.main([]) == 0
    assert no_refresh == []
    assert served
    assert _recorded_kinds(db, identity.item_id) == ["exclusive"]

    # A second boot finds nothing changed and writes nothing.
    assert entry.main([]) == 0
    assert _recorded_kinds(db, identity.item_id) == ["exclusive"]
