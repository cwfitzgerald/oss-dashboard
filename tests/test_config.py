from __future__ import annotations

from datetime import time, timedelta
from pathlib import Path

import pytest

from oss_dashboard.config import (
    DEFAULT_DASHBOARD_TIERS,
    DEFAULT_HOST,
    DEFAULT_INSIGHTS_EXCLUDED_AUTHORS,
    DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR,
    DEFAULT_LOG_CLUSTER_WINDOW,
    DEFAULT_PORT,
    DEFAULT_INSIGHTS_TIERS,
    DEFAULT_PRIORITY_LEVELS,
    SCHEMA_VERSION,
    Config,
    ConfigError,
    PriorityLevel,
    Theme,
    WaitTier,
    colour_or,
    config_path,
    data_dir,
    database_path,
    is_colour,
    is_hex_colour,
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


def test_the_cached_views_follow_every_write() -> None:
    """The scheme and the repository list are read once per item on a page, so
    both are cached. Every write has to be visible at once."""
    config = Config.defaults()
    assert config.priority_scheme.default_id == "triage"
    assert config.repositories == ()

    config.set_default_priority("high")
    assert config.priority_scheme.default_id == "high"

    config.add_priority_level("Robots", "#8250df", level_id="robots")
    config.set_bot_priority("robots")
    assert config.priority_scheme.bot_id == "robots"

    config.set_bot_logins(["dependabot"])
    assert config.priority_scheme.bot_logins == ("dependabot",)

    config.add_repository("gfx-rs", "wgpu", RepoKind.SHARED)
    assert [r.full_name for r in config.repositories] == ["gfx-rs/wgpu"]

    config.remove_repository("gfx-rs", "wgpu")
    assert config.repositories == ()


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


# --- priority levels ----------------------------------------------------------


def test_the_shipped_levels_are_the_identifiers_already_in_the_log() -> None:
    """The four values `tool.priority_changed` has always stored. Shipping them
    as the default identifiers is what makes an existing log need no migration."""
    config = Config.defaults()
    assert [level.id for level in config.priority_levels] == [
        "triage",
        "high",
        "medium",
        "low",
    ]
    assert [level.name for level in config.priority_levels] == [
        "Triage",
        "High",
        "Medium",
        "Low",
    ]
    assert config.default_priority_id == "triage"
    assert config.bot_priority_id is None
    assert config.validate() == []


def test_a_level_carries_one_colour_and_no_light_dark_pair() -> None:
    """The pill is mixed from it against the theme, so there is nothing to
    store twice."""
    written = Config.defaults().dumps()
    assert "color = " in written
    assert "fg = " not in written
    assert "bg = " not in written
    for level in DEFAULT_PRIORITY_LEVELS:
        assert is_colour(level.color)


def test_custom_levels_round_trip_through_the_file(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(HAND_WRITTEN, encoding="utf-8")
    config = Config.load(path)
    config.migrate()
    config.set_priority_levels(
        [
            PriorityLevel("now", "Right now", "#cf222e"),
            PriorityLevel("later", "Later", "var(--fgColor-muted)"),
        ]
    )
    config.set_default_priority("later")
    config.set_bot_priority("later")
    config.set_bot_logins(["@dependabot", "renovate"])
    config.save()

    reloaded = Config.load(path)
    assert [(lvl.id, lvl.name, lvl.color) for lvl in reloaded.priority_levels] == [
        ("now", "Right now", "#cf222e"),
        ("later", "Later", "var(--fgColor-muted)"),
    ]
    assert reloaded.default_priority_id == "later"
    assert reloaded.bot_priority_id == "later"
    assert reloaded.bot_logins == ("dependabot", "renovate")
    assert reloaded.validate() == []
    # The hand-written parts of the file are still there.
    written = path.read_text(encoding="utf-8")
    assert "# My settings. Please keep my notes." in written
    assert "[experimental]" in written


def test_an_unknown_identifier_resolves_to_the_default_level() -> None:
    """A level I removed leaves its identifier in the log forever. It reads as
    the default — name, colours, and where it sorts — and nothing is rewritten."""
    config = Config.defaults()
    config.set_default_priority("high")
    scheme = config.priority_scheme
    assert scheme.level("no-such-level").id == "high"
    assert scheme.label("no-such-level") == "High"
    assert scheme.rank("no-such-level") == scheme.rank("high")


def test_renaming_a_level_keeps_its_identifier() -> None:
    config = Config.defaults()
    levels = list(config.priority_levels)
    levels[0] = PriorityLevel("triage", "Inbox", levels[0].color)
    config.set_priority_levels(levels)
    assert config.priority_scheme.label("triage") == "Inbox"
    assert config.default_priority_id == "triage"


def test_a_new_level_gets_a_slug_that_does_not_collide() -> None:
    config = Config.defaults()
    first = config.add_priority_level("Needs Release", "#8250df")
    second = config.add_priority_level("needs release", "#8250df")
    assert first.id == "needs-release"
    assert second.id == "needs-release-2"


def test_moving_a_level_changes_the_configured_order() -> None:
    config = Config.defaults()
    config.move_priority_level("low", -1)
    assert [level.id for level in config.priority_levels] == [
        "triage",
        "high",
        "low",
        "medium",
    ]
    # Clamped at the ends rather than wrapping around.
    config.move_priority_level("triage", -1)
    assert config.priority_levels[0].id == "triage"


def test_removing_a_level_reassigns_the_default_and_clears_the_bot() -> None:
    config = Config.defaults()
    config.set_default_priority("low")
    config.set_bot_priority("low")
    config.remove_priority_level("low")
    assert [level.id for level in config.priority_levels] == [
        "triage",
        "high",
        "medium",
    ]
    assert config.default_priority_id == "triage"
    assert config.bot_priority_id is None
    assert config.validate() == []


def test_the_last_level_cannot_be_removed() -> None:
    config = Config.defaults()
    config.set_priority_levels([PriorityLevel("only", "Only", "#000")])
    with pytest.raises(ConfigError, match="last priority level"):
        config.remove_priority_level("only")


def test_a_malformed_level_entry_raises_configerror_not_attributeerror() -> None:
    config = Config.from_string('[priorities]\nlevels = ["triage"]\n')
    with pytest.raises(ConfigError, match="table"):
        config.priority_levels
    assert any("table" in problem for problem in config.validate())


def test_missing_priority_keys_fall_back_to_the_shipped_defaults() -> None:
    config = Config.from_string("schema_version = 2\n[ui]\ntheme = \"dark\"\n")
    assert config.priority_levels == DEFAULT_PRIORITY_LEVELS
    assert config.default_priority_id == "triage"
    assert config.bot_logins == ()


def test_validate_reports_a_default_naming_no_configured_level() -> None:
    config = Config.from_string(
        '[priorities]\ndefault = "urgent"\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Triage"\n'
    )
    assert any("default 'urgent'" in problem for problem in config.validate())
    # It still resolves, so the settings screen that would fix it still renders.
    assert config.default_priority_id == "triage"


def test_validate_reports_a_bot_level_naming_no_configured_level() -> None:
    config = Config.from_string(
        '[priorities]\nbot = "robots"\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Triage"\n'
    )
    assert any("bot level 'robots'" in problem for problem in config.validate())
    assert config.bot_priority_id is None


def test_migrating_a_v1_file_writes_the_priorities_section() -> None:
    """Nothing in the log needs rewriting for it — the shipped identifiers are
    the ones already stored — so the migration only makes the section visible."""
    config = Config.from_string("schema_version = 1\n# keep me\n")
    assert config.migrate() is True
    written = config.dumps()
    assert "[priorities]" in written
    assert "# keep me" in written
    assert Config.from_string(written).priority_levels == DEFAULT_PRIORITY_LEVELS


def test_snooze_presets_can_be_rewritten(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config = Config.defaults(path)
    config.set_snooze_presets(DEFAULT_SNOOZE_PRESETS[:2])
    config.save()
    assert Config.load(path).snooze_presets == DEFAULT_SNOOZE_PRESETS[:2]


# --- the log cluster window ---------------------------------------------------


def test_the_cluster_window_defaults_to_ten_minutes() -> None:
    assert Config.from_string("").log_cluster_window == DEFAULT_LOG_CLUSTER_WINDOW
    assert Config.defaults().log_cluster_window == DEFAULT_LOG_CLUSTER_WINDOW


def test_the_cluster_window_round_trips_through_the_file(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config = Config.defaults(path)
    config.set_log_cluster_window(25)
    config.save()

    assert Config.load(path).log_cluster_window == timedelta(minutes=25)
    assert "cluster_window_minutes = 25" in path.read_text(encoding="utf-8")


def test_a_hand_written_cluster_window_is_read_as_it_stands() -> None:
    config = Config.from_string("[log]\ncluster_window_minutes = 3\n")
    assert config.log_cluster_window == timedelta(minutes=3)
    assert config.validate() == []


def test_a_zero_cluster_window_is_allowed() -> None:
    """Every action stands alone, which is a thing you might want."""
    assert Config.from_string(
        "[log]\ncluster_window_minutes = 0\n"
    ).log_cluster_window == timedelta(0)


def test_an_unusable_cluster_window_is_reported() -> None:
    for text in ('[log]\ncluster_window_minutes = "soon"\n', "[log]\ncluster_window_minutes = -5\n"):
        config = Config.from_string(text)
        with pytest.raises(ConfigError):
            config.log_cluster_window
        assert any("cluster_window" in problem for problem in config.validate())


# --- the insights rate-limit floor --------------------------------------------


def test_the_rate_limit_floor_defaults_to_a_thousand_points() -> None:
    assert (
        Config.from_string("").insights_rate_limit_floor
        == DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR
    )
    assert (
        Config.defaults().insights_rate_limit_floor
        == DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR
    )


def test_the_rate_limit_floor_round_trips_through_the_file(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config = Config.defaults(path)
    config.set_insights_rate_limit_floor(250)
    config.save()

    assert Config.load(path).insights_rate_limit_floor == 250
    assert "rate_limit_floor = 250" in path.read_text(encoding="utf-8")


def test_a_hand_written_rate_limit_floor_is_read_as_it_stands() -> None:
    config = Config.from_string("[insights]\nrate_limit_floor = 5000\n")
    assert config.insights_rate_limit_floor == 5000
    assert config.validate() == []


def test_a_hand_written_comment_survives_a_rate_limit_floor_write(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        f"schema_version = {SCHEMA_VERSION}\n\n"
        "# mine, by hand\n[insights]\nrate_limit_floor = 400\n",
        encoding="utf-8",
    )
    config = Config.load(path)
    config.set_insights_rate_limit_floor(600)
    config.save()

    written = path.read_text(encoding="utf-8")
    assert "# mine, by hand" in written
    assert "rate_limit_floor = 600" in written


# --- the insights excluded authors --------------------------------------------


def test_the_excluded_authors_default_to_mergify() -> None:
    assert DEFAULT_INSIGHTS_EXCLUDED_AUTHORS == ("mergify",)
    assert Config.defaults().insights_excluded_authors == ("mergify",)


def test_a_file_without_the_key_excludes_the_shipped_list() -> None:
    config = Config.from_string("[insights]\nrate_limit_floor = 400\n")
    assert config.insights_excluded_authors == ("mergify",)


def test_an_empty_excluded_list_excludes_nothing() -> None:
    config = Config.from_string("[insights]\nexcluded_authors = []\n")
    assert config.insights_excluded_authors == ()
    assert config.validate() == []


def test_the_excluded_authors_round_trip_through_the_file(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    config = Config.defaults(path)
    config.set_insights_excluded_authors(["mergify", "@queue-bot", "Mergify", " "])
    config.save()

    assert Config.load(path).insights_excluded_authors == ("mergify", "queue-bot")


def test_an_excluded_authors_value_that_is_not_a_list_is_a_problem() -> None:
    config = Config.from_string('[insights]\nexcluded_authors = "mergify"\n')
    with pytest.raises(ConfigError):
        config.insights_excluded_authors
    assert any(
        problem.startswith("insights.excluded_authors")
        for problem in config.validate()
    )


def test_a_zero_rate_limit_floor_is_allowed() -> None:
    """The press spends the whole limit, which is a thing you might want."""
    assert Config.from_string(
        "[insights]\nrate_limit_floor = 0\n"
    ).insights_rate_limit_floor == 0


def test_an_unusable_rate_limit_floor_is_reported() -> None:
    for text in (
        '[insights]\nrate_limit_floor = "lots"\n',
        "[insights]\nrate_limit_floor = -5\n",
        "[insights]\nrate_limit_floor = 1.5\n",
    ):
        config = Config.from_string(text)
        with pytest.raises(ConfigError):
            config.insights_rate_limit_floor
        assert any("rate_limit_floor" in problem for problem in config.validate())


def test_a_negative_rate_limit_floor_cannot_be_written() -> None:
    config = Config.defaults()
    with pytest.raises(ConfigError):
        config.set_insights_rate_limit_floor(-1)
    assert config.insights_rate_limit_floor == DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR


def test_migrating_a_v2_file_writes_the_log_section() -> None:
    config = Config.from_string("schema_version = 2\n# keep me\n")
    assert config.migrate() is True
    written = config.dumps()
    assert "[log]" in written
    assert "# keep me" in written
    assert Config.from_string(written).log_cluster_window == DEFAULT_LOG_CLUSTER_WINDOW


V3_LEVELS = """\
schema_version = 3
# keep me

[priorities]
default = "triage"

[[priorities.levels]]
id = "triage"
name = "Triage"
fg = "#0969da"
bg = "#ddf4ff"

[[priorities.levels]]
id = "high"
name = "High"
fg = "#ff00ff"
bg = "#ffebe9"

[[priorities.levels]]
id = "low"
name = "Low"
fg = "var(--fgColor-accent)"
bg = "#eff2f5"
"""


def test_migrating_a_v3_file_folds_the_colour_pair_into_one_colour() -> None:
    """`fg` carried the hue, so it is what the level keeps; `bg` was a
    light-theme value the pill now derives, so it goes. Every shape a file can
    hold survives verbatim: the shipped hex, one edited by hand, and a token."""
    config = Config.from_string(V3_LEVELS)
    assert config.migrate() is True

    written = config.dumps()
    assert "fg = " not in written
    assert "bg = " not in written
    assert "# keep me" in written

    reloaded = Config.from_string(written)
    assert [(level.id, level.color) for level in reloaded.priority_levels] == [
        ("triage", "#0969da"),
        ("high", "#ff00ff"),
        ("low", "var(--fgColor-accent)"),
    ]
    assert reloaded.schema_version == SCHEMA_VERSION
    assert reloaded.validate() == []


def test_folding_the_colours_leaves_a_file_already_on_one_colour_alone() -> None:
    """A level written by this version has no pair to fold."""
    config = Config.from_string(
        "schema_version = 3\n[priorities]\n"
        '[[priorities.levels]]\nid = "triage"\nname = "Triage"\ncolor = "#0969da"\n'
    )
    assert config.migrate() is True
    assert config.priority_levels[0].color == "#0969da"
    assert config.migrate() is False


# --- colours -----------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "#fff",
        "#0969da",
        "#0969daff",
        "rgb(9, 105, 218)",
        "rgba(9 105 218 / 40%)",
        "hsl(212deg 92% 45%)",
        "var(--fgColor-accent)",
        "rebeccapurple",
        "transparent",
    ],
)
def test_a_colour_is_accepted_in_every_form_the_file_may_hold(value: str) -> None:
    assert is_colour(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "red;position:fixed;inset:0",
        "url(https://example.invalid/beacon.png)",
        "red}body{display:none",
        "#0969da;",
        "expression(alert(1))",
    ],
)
def test_a_value_that_would_be_writing_css_is_not_a_colour(value: str) -> None:
    """This ends up inside a `style` attribute, so it is refused, not escaped."""
    assert not is_colour(value)
    assert colour_or(value, "#0969da") == "#0969da"


def test_only_a_plain_hex_colour_fits_a_colour_input() -> None:
    assert is_hex_colour("#0969da")
    assert is_hex_colour("#fff")
    assert not is_hex_colour("var(--fgColor-accent)")
    assert not is_hex_colour("#0969daff")


# --- the two pointers a hand edit can leave dangling --------------------------


def test_a_default_or_bot_naming_a_missing_level_is_reported_apart() -> None:
    """Warnings, not refusals: both accessors already stand in gracefully."""
    config = Config.from_string(
        '[priorities]\ndefault = "urgent"\nbot = "robots"\n\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Triage"\n'
    )
    warnings = config.priority_pointer_problems()

    assert len(warnings) == 2
    assert any("urgent" in problem for problem in warnings)
    assert any("robots" in problem for problem in warnings)
    # Exactly the same strings the full report carries, so a caller can subtract
    # one from the other and be left with the failures that are real.
    assert set(warnings) <= set(config.validate())
    assert config.default_priority_id == "triage"
    assert config.bot_priority_id is None


def test_a_level_listed_twice_is_not_one_of_those_warnings() -> None:
    config = Config.from_string(
        '[priorities]\ndefault = "triage"\n\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Triage"\n\n'
        '[[priorities.levels]]\nid = "triage"\nname = "Again"\n'
    )

    assert config.priority_pointer_problems() == []
    assert any("listed twice" in problem for problem in config.validate())


# --- wait clock tiers ---------------------------------------------------------


def test_the_shipped_tiers_are_the_two_each_clock_has_always_drawn() -> None:
    config = Config.defaults()

    assert [tier.threshold for tier in config.wait_tiers] == [
        timedelta(days=3),
        timedelta(days=7),
    ]
    assert [tier.threshold for tier in config.insights_wait_tiers] == [
        timedelta(days=3),
        timedelta(days=21),
    ]


def test_a_file_that_says_nothing_gets_the_shipped_tiers() -> None:
    """An absent list and an empty one are different answers: nothing said means
    the shipped tiers, and `[]` means a clock that is never coloured."""
    silent = Config.from_string("schema_version = 5\n")
    assert silent.wait_tiers == DEFAULT_DASHBOARD_TIERS
    assert silent.insights_wait_tiers == DEFAULT_INSIGHTS_TIERS

    empty = Config.from_string("[wait_tiers]\ndashboard = []\n")
    assert empty.wait_tiers == ()
    assert empty.insights_wait_tiers == DEFAULT_INSIGHTS_TIERS


def test_tiers_read_lowest_first_however_the_file_lists_them() -> None:
    config = Config.from_string(
        "[[wait_tiers.dashboard]]\nthreshold = \"2w\"\ncolor = \"#cf222e\"\n\n"
        "[[wait_tiers.dashboard]]\nthreshold = \"12h\"\ncolor = \"#9a6700\"\n"
    )

    assert [tier.threshold for tier in config.wait_tiers] == [
        timedelta(hours=12),
        timedelta(weeks=2),
    ]


def test_a_threshold_that_is_not_a_length_names_its_section() -> None:
    config = Config.from_string(
        '[[wait_tiers.insights]]\nthreshold = "soon"\ncolor = "#cf222e"\n'
    )

    with pytest.raises(ConfigError) as caught:
        config.insights_wait_tiers
    assert "wait_tiers.insights" in str(caught.value)
    assert any("wait_tiers.insights" in problem for problem in config.validate())


def test_two_tiers_at_one_length_cannot_be_written() -> None:
    """A clock can only take one colour there, so the pair has no meaning."""
    config = Config.defaults()

    with pytest.raises(ConfigError) as caught:
        config.set_wait_tiers(
            [WaitTier(timedelta(days=3), "#9a6700"), WaitTier(timedelta(days=3), "#cf222e")]
        )
    assert "3d" in str(caught.value)


def test_two_tiers_at_one_length_in_a_hand_edit_are_reported() -> None:
    config = Config.from_string(
        '[[wait_tiers.dashboard]]\nthreshold = "3d"\ncolor = "#9a6700"\n\n'
        '[[wait_tiers.dashboard]]\nthreshold = "3d"\ncolor = "#cf222e"\n'
    )

    assert any("two tiers at 3d" in problem for problem in config.validate())


def test_writing_tiers_keeps_the_file_and_stores_them_in_order(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(HAND_WRITTEN, encoding="utf-8")
    config = Config.load(path)

    config.set_wait_tiers(
        [WaitTier(timedelta(weeks=2), "#cf222e"), WaitTier(timedelta(hours=36), "#9a6700")]
    )
    config.save()

    written = path.read_text(encoding="utf-8")
    assert "# My settings. Please keep my notes." in written
    assert [tier.threshold for tier in Config.load(path).wait_tiers] == [
        timedelta(hours=36),
        timedelta(weeks=2),
    ]


def test_migrating_writes_the_tiers_out_for_a_hand_editor_to_find() -> None:
    config = Config.from_string("schema_version = 4\n")

    assert config.migrate() is True
    assert config.schema_version == SCHEMA_VERSION
    assert "[[wait_tiers.dashboard]]" in config.dumps()
    assert config.wait_tiers == DEFAULT_DASHBOARD_TIERS


def test_migrating_leaves_tiers_a_file_already_holds() -> None:
    config = Config.from_string(
        'schema_version = 1\n\n'
        '[[wait_tiers.dashboard]]\nthreshold = "2d"\ncolor = "#cf222e"\n'
    )

    config.migrate()

    assert config.wait_tiers == (WaitTier(timedelta(days=2), "#cf222e"),)
