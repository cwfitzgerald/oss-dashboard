from __future__ import annotations

from datetime import time
from pathlib import Path

import pytest

from oss_dashboard.config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    SCHEMA_VERSION,
    Config,
    ConfigError,
    Theme,
    config_path,
    data_dir,
    database_path,
)
from oss_dashboard.events import RepoKind
from oss_dashboard.snooze import DEFAULT_SNOOZE_PRESETS

HAND_WRITTEN = """\
# My settings. Please keep my notes.
schema_version = 1
some_future_key = "keep me"

[server]
host = "127.0.0.1"  # loopback only
port = 8112

[experimental]
# a whole table this build knows nothing about
enabled = true

[[repositories]]
owner = "gfx-rs"
name = "wgpu"
kind = "exclusive"
default = true
"""


def test_paths_are_repo_local() -> None:
    root = data_dir().parent
    assert data_dir() == root / "data"
    assert config_path() == root / "data" / "config.toml"
    assert database_path() == root / "data" / "data.db"


def test_defaults_when_the_file_is_absent(tmp_path: Path) -> None:
    config = Config.load(tmp_path / "config.toml")
    assert config.schema_version == SCHEMA_VERSION
    assert (config.host, config.port) == (DEFAULT_HOST, DEFAULT_PORT)
    assert config.theme is Theme.SYSTEM
    assert config.default_wake_time == time(9, 0)
    assert config.snooze_presets == DEFAULT_SNOOZE_PRESETS
    assert config.repositories == ()
    assert config.default_repository is None
    assert config.validate() == []


def test_missing_keys_fall_back_to_defaults() -> None:
    config = Config.from_string('schema_version = 1\n[server]\nport = 9000\n')
    assert config.port == 9000
    assert config.host == DEFAULT_HOST
    assert config.theme is Theme.SYSTEM
    assert config.default_wake_time == time(9, 0)
    assert config.snooze_presets == DEFAULT_SNOOZE_PRESETS


def test_comments_and_unknown_keys_survive_a_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(HAND_WRITTEN, encoding="utf-8")

    config = Config.load(path)
    config.set_theme(Theme.DARK)
    config.add_repository("gfx-rs", "naga", RepoKind.SHARED)
    config.set_default_wake_time("08:30")
    config.save()

    written = path.read_text(encoding="utf-8")
    assert "# My settings. Please keep my notes." in written
    assert "# loopback only" in written
    assert "# a whole table this build knows nothing about" in written
    assert 'some_future_key = "keep me"' in written
    assert "[experimental]" in written

    reloaded = Config.load(path)
    assert reloaded.theme is Theme.DARK
    assert reloaded.default_wake_time == time(8, 30)
    assert [r.full_name for r in reloaded.repositories] == [
        "gfx-rs/wgpu",
        "gfx-rs/naga",
    ]
    assert reloaded.document["some_future_key"] == "keep me"
    assert reloaded.document["experimental"]["enabled"] is True


def test_a_ui_write_does_not_reformat_an_untouched_file(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(HAND_WRITTEN, encoding="utf-8")
    config = Config.load(path)
    config.save()
    assert path.read_text(encoding="utf-8") == HAND_WRITTEN


def test_repository_kinds_and_the_default_flag(tmp_path: Path) -> None:
    config = Config.defaults(tmp_path / "config.toml")
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED, make_default=True)
    config.add_repository("connorf", "solo", RepoKind.EXCLUSIVE)

    assert config.default_repository is not None
    assert config.default_repository.full_name == "gfx-rs/wgpu"
    assert config.repo_kind_for("connorf", "solo") is RepoKind.EXCLUSIVE
    assert config.repo_kind_for("someone", "else") is RepoKind.EXTERNAL
    assert config.repo_kind_for(None, None) is RepoKind.TODO

    config.set_default_repository("connorf", "solo")
    assert config.default_repository is not None
    assert config.default_repository.full_name == "connorf/solo"
    assert config.validate() == []

    config.set_repository_kind("gfx-rs", "wgpu", RepoKind.EXCLUSIVE)
    assert config.repo_kind_for("gfx-rs", "wgpu") is RepoKind.EXCLUSIVE


def test_external_and_na_are_never_configurable() -> None:
    config = Config.from_string(
        '[[repositories]]\nowner = "a"\nname = "b"\nkind = "external"\n'
    )
    problems = config.validate()
    assert any("external" in p for p in problems)


def test_validate_reports_a_hand_written_file_with_no_default() -> None:
    """Nothing added through the accessors can reach this state; a file edited
    by hand can, and a bare `#2345` then resolves against nothing."""
    config = Config.from_string(
        '[[repositories]]\nowner = "a"\nname = "b"\nkind = "shared"\n'
    )
    assert any("no default repository" in p for p in config.validate())


def test_validate_reports_a_duplicate_default() -> None:
    config = Config.from_string(
        '[[repositories]]\nowner = "a"\nname = "b"\nkind = "shared"\ndefault = true\n'
        '[[repositories]]\nowner = "c"\nname = "d"\nkind = "shared"\ndefault = true\n'
    )
    assert any("more than one default" in p for p in config.validate())


def test_removing_the_default_repository_promotes_another(tmp_path: Path) -> None:
    config = Config.defaults(tmp_path / "config.toml")
    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED, make_default=True)
    config.add_repository("connorf", "solo", RepoKind.EXCLUSIVE)

    config.remove_repository("gfx-rs", "wgpu")
    assert config.default_repository is not None
    assert config.default_repository.full_name == "connorf/solo"
    assert config.validate() == []

    # The last one out leaves nothing to be the default, which is not a problem.
    config.remove_repository("connorf", "solo")
    assert config.repositories == ()
    assert config.default_repository is None
    assert config.validate() == []


def test_a_malformed_repository_entry_raises_configerror_not_attributeerror() -> None:
    """A hand-written `repositories = ["gfx-rs/wgpu"]` is a string, not a table;
    `.repositories` must report that as a ConfigError, not blow up on `.get`."""
    config = Config.from_string('repositories = ["gfx-rs/wgpu"]\n')
    with pytest.raises(ConfigError, match="table"):
        config.repositories


def test_validate_reports_a_malformed_repository_entry() -> None:
    config = Config.from_string('repositories = ["gfx-rs/wgpu"]\n')
    problems = config.validate()
    assert any("table" in p for p in problems)
    # No AttributeError should ever escape validate().
    with pytest.raises(ConfigError):
        config.validate(raise_on_error=True)


def test_a_malformed_snooze_preset_entry_raises_configerror() -> None:
    """`presets = [123]` cannot become a mapping; must surface as ConfigError."""
    config = Config.from_string("[snooze]\npresets = [123]\n")
    with pytest.raises(ConfigError):
        config.snooze_presets


def test_validate_reports_a_missing_default() -> None:
    config = Config.from_string(
        '[[repositories]]\nowner = "a"\nname = "b"\nkind = "shared"\n'
    )
    assert any("no default repository" in p for p in config.validate())


def test_migrate_is_a_no_op_at_the_current_version(tmp_path: Path) -> None:
    config = Config.defaults(tmp_path / "config.toml")
    assert config.migrate() is False
    assert config.schema_version == SCHEMA_VERSION


def test_migrate_lifts_an_older_document() -> None:
    config = Config.from_string("schema_version = 0\n")
    assert config.migrate() is True
    assert config.schema_version == SCHEMA_VERSION


def test_a_file_declaring_no_version_is_stamped_by_the_migration() -> None:
    """A hand-written file is the one most likely to need migrating later."""
    config = Config.from_string('# mine, by hand\n[ui]\ntheme = "dark"\n')
    assert config.schema_version == 0

    assert config.migrate() is True
    assert config.schema_version == SCHEMA_VERSION

    written = config.dumps()
    assert f"schema_version = {SCHEMA_VERSION}" in written
    assert "# mine, by hand" in written
    assert Config.from_string(written).theme is Theme.DARK


def test_a_newer_schema_version_is_a_hard_error() -> None:
    config = Config.from_string(f"schema_version = {SCHEMA_VERSION + 1}\n")
    with pytest.raises(ConfigError, match="newer"):
        config.migrate()


def test_snooze_presets_can_be_rewritten(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config = Config.defaults(path)
    config.set_snooze_presets(DEFAULT_SNOOZE_PRESETS[:2])
    config.save()
    assert Config.load(path).snooze_presets == DEFAULT_SNOOZE_PRESETS[:2]
