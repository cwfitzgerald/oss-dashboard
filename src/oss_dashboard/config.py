"""Format-preserving TOML configuration.

Everything the settings screen writes goes through this module, which is also
what a hand edit goes through: the file is parsed with tomlkit and written back
as the same document, so comments, key order and formatting survive a round
trip. Unknown keys are left untouched. Missing keys fall back to defaults.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import time, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Self

import tomlkit
from tomlkit import TOMLDocument

from .events import RepoKind
from .lengths import length_text, parse_length
from .snooze import (
    DEFAULT_SNOOZE_PRESETS,
    DEFAULT_WAKE_TIME,
    SnoozePreset,
    parse_preset,
    parse_time_of_day,
    preset_to_dict,
)

__all__ = [
    "CONFIG_FILENAME",
    "DATABASE_FILENAME",
    "DEFAULT_HOST",
    "DEFAULT_DASHBOARD_TIERS",
    "DEFAULT_INSIGHTS_EXCLUDED_AUTHORS",
    "DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR",
    "DEFAULT_INSIGHTS_TIERS",
    "DEFAULT_LOG_CLUSTER_WINDOW",
    "DEFAULT_PORT",
    "DEFAULT_PRIORITY_ID",
    "DEFAULT_PRIORITY_LEVELS",
    "DEFAULT_PRIORITY_SCHEME",
    "NEUTRAL_BACKGROUND",
    "NEUTRAL_FOREGROUND",
    "SCHEMA_VERSION",
    "Config",
    "ConfigError",
    "PriorityLevel",
    "PriorityScheme",
    "RepositoryConfig",
    "Theme",
    "WaitTier",
    "colour_or",
    "config_path",
    "data_dir",
    "database_path",
    "is_colour",
    "is_hex_colour",
    "project_root",
    "slug_for_level",
]

SCHEMA_VERSION = 5
CONFIG_FILENAME = "config.toml"
DATABASE_FILENAME = "data.db"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8112

#: How close together two of my actions have to be for the Log page to show them
#: as one entry. Ten minutes, as shipped.
DEFAULT_LOG_CLUSTER_WINDOW = timedelta(minutes=10)

#: The remaining rate-limit points an insights press stops at, as shipped.
DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR = 1000

#: The authors whose pull requests Insights excludes, as shipped. Mergify's merge
#: queue opens a draft PR to test each merge and closes it within the hour.
DEFAULT_INSIGHTS_EXCLUDED_AUTHORS: tuple[str, ...] = ("mergify",)


class ConfigError(Exception):
    """The configuration file cannot be used as it stands."""


class Theme(StrEnum):
    LIGHT = "light"
    DARK = "dark"
    SYSTEM = "system"


# --- repo-local paths --------------------------------------------------------


def project_root() -> Path:
    """The repository root: the nearest ancestor holding a `pyproject.toml`."""
    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return here.parents[2]


def data_dir() -> Path:
    """`./data/` beneath the project root. All mutable state lives here."""
    return project_root() / "data"


def config_path() -> Path:
    return data_dir() / CONFIG_FILENAME


def database_path() -> Path:
    return data_dir() / DATABASE_FILENAME


# --- repositories ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RepositoryConfig:
    owner: str
    name: str
    kind: RepoKind
    is_default: bool = False

    def __post_init__(self) -> None:
        if self.kind not in (RepoKind.EXCLUSIVE, RepoKind.SHARED):
            raise ValueError(
                "configured repositories are exclusive or shared; "
                "external and TODO are derived"
            )

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    def matches(self, owner: str, name: str) -> bool:
        return self.owner.lower() == owner.lower() and self.name.lower() == name.lower()


# --- priority levels ---------------------------------------------------------


#: Colour forms this tool will put in a `style` attribute. Anything else is
#: refused rather than escaped: a pill colour goes into CSS, where a value
#: carrying `;`, `{`, `}` or `url(` stops being a colour and starts being a
#: stylesheet — one that can lay itself over the page or fetch something.
_HEX_COLOUR = re.compile(r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
_FUNCTION_COLOUR = re.compile(r"(?:rgb|rgba|hsl|hsla)\(\s*[0-9A-Za-z.,%/ +-]*\)")
_VAR_COLOUR = re.compile(r"var\(\s*--[A-Za-z0-9_-]+\s*\)")
_KEYWORD_COLOUR = re.compile(r"[A-Za-z]+")

_COLOUR_FORMS = (_HEX_COLOUR, _FUNCTION_COLOUR, _VAR_COLOUR, _KEYWORD_COLOUR)

#: Neutral tokens, for a stored colour that fails the check. Never a refusal to
#: render: the level still has to draw, and the settings screen is where the
#: value gets corrected. Both follow the theme, like everything derived from a
#: colour that passes.
NEUTRAL_FOREGROUND = "var(--muted)"
NEUTRAL_BACKGROUND = "var(--subtle)"


def is_hex_colour(value: str) -> bool:
    """Whether a colour input can hold this value without destroying it.

    A `<input type="color">` only speaks `#rrggbb`; handed anything else it
    shows black and posts black back. The settings screen asks this before
    choosing which control to draw.
    """
    text = str(value or "").strip()
    return bool(re.fullmatch(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", text))


def is_colour(value: str) -> bool:
    """Whether a value is a colour this tool will write into a style attribute."""
    text = str(value or "").strip()
    if not text or len(text) > 64:
        return False
    return any(form.fullmatch(text) for form in _COLOUR_FORMS)


def colour_or(value: object, fallback: str) -> str:
    """The value if it is a colour, and the fallback if it is not."""
    text = str(value or "").strip()
    return text if is_colour(text) else fallback


@dataclass(frozen=True, slots=True)
class PriorityLevel:
    """One configured level. `id` is what the log stores and never changes.

    `color` is the one colour the pill is drawn from: its dot, its text and its
    background are all mixed from it against the theme, so a level needs no
    light and dark pair.
    """

    id: str
    name: str
    color: str


#: The shipped list, in its shipped order. The identifiers are the four values
#: `tool.priority_changed` and the snooze payloads have always stored, so a log
#: written before levels were configurable resolves against this with no
#: migration of the event log at all.
#:
#: The colours are Primer mid-tones — blue, red, orange, grey — which are the
#: ones that stay legible after the mix in both themes.
DEFAULT_PRIORITY_LEVELS: tuple[PriorityLevel, ...] = (
    PriorityLevel("triage", "Triage", "#0969da"),
    PriorityLevel("high", "High", "#cf222e"),
    PriorityLevel("medium", "Medium", "#bc4c00"),
    PriorityLevel("low", "Low", "#6e7781"),
)

DEFAULT_PRIORITY_ID = "triage"


def slug_for_level(name: str, taken: Iterable[str] = ()) -> str:
    """A stable identifier derived from a display name, unique against `taken`.

    Only ever run when a level is added: a rename keeps the identifier it was
    given, which is what makes renaming instant everywhere.
    """
    cleaned = "".join(char if char.isalnum() else "-" for char in name.lower())
    base = "-".join(part for part in cleaned.split("-") if part) or "level"
    existing = {value.lower() for value in taken}
    if base not in existing:
        return base
    for suffix in range(2, 1000):
        candidate = f"{base}-{suffix}"
        if candidate not in existing:
            return candidate
    raise ConfigError(f"cannot derive a free identifier for {name!r}")


@dataclass(frozen=True, slots=True)
class PriorityScheme:
    """The configured levels, plus every question asked of them at display time.

    The fold never sees this. It exists because a projection carries an
    identifier and nothing else: what that identifier is called, what colour it
    draws in, and where it sorts are all questions for the configuration as it
    stands right now. An identifier no level claims any more — a level I removed
    — answers every one of them as the default level, which is what makes a
    removal safe without rewriting a single event.
    """

    levels: tuple[PriorityLevel, ...]
    default_id: str
    bot_id: str | None = None
    bot_logins: tuple[str, ...] = ()

    @property
    def default(self) -> PriorityLevel:
        for level in self.levels:
            if level.id == self.default_id:
                return level
        return self.levels[0]

    @property
    def bot(self) -> PriorityLevel | None:
        if self.bot_id is None:
            return None
        for level in self.levels:
            if level.id == self.bot_id:
                return level
        return None

    def level(self, level_id: str | None) -> PriorityLevel:
        """The level an identifier names, or the default when nothing claims it."""
        for level in self.levels:
            if level.id == level_id:
                return level
        return self.default

    def rank(self, level_id: str | None) -> int:
        """Position in the configured order, which is the sort order everywhere."""
        resolved = self.level(level_id)
        for index, level in enumerate(self.levels):
            if level.id == resolved.id:
                return index
        return len(self.levels)

    def label(self, level_id: str | None) -> str:
        return self.level(level_id).name


#: What a projection falls back to when no configuration is to hand.
DEFAULT_PRIORITY_SCHEME = PriorityScheme(
    levels=DEFAULT_PRIORITY_LEVELS, default_id=DEFAULT_PRIORITY_ID
)


def _level_table(level: PriorityLevel) -> Any:
    entry = tomlkit.table()
    entry["id"] = level.id
    entry["name"] = level.name
    entry["color"] = level.color
    return entry


def _levels_aot(levels: Sequence[PriorityLevel]) -> Any:
    aot = tomlkit.aot()
    for level in levels:
        aot.append(_level_table(level))
    return aot


def _default_priorities_table() -> Any:
    table = tomlkit.table()
    table["default"] = DEFAULT_PRIORITY_ID
    table["bot"] = ""
    table["bot_logins"] = tomlkit.array()
    table["levels"] = _levels_aot(DEFAULT_PRIORITY_LEVELS)
    return table


def _default_log_table() -> Any:
    table = tomlkit.table()
    table["cluster_window_minutes"] = int(
        DEFAULT_LOG_CLUSTER_WINDOW.total_seconds() // 60
    )
    return table


def _default_insights_table() -> Any:
    table = tomlkit.table()
    table["rate_limit_floor"] = DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR
    table["excluded_authors"] = tomlkit.array(
        list(DEFAULT_INSIGHTS_EXCLUDED_AUTHORS)
    )
    return table


# --- wait clock tiers --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WaitTier:
    """One step of a wait clock's colouring.

    A clock that has reached `threshold` takes `color`, and the highest tier it
    has reached is the one it takes. Below the lowest it reads muted.
    """

    threshold: timedelta
    color: str


#: The shipped dashboard tiers: the two the clock has always drawn, at the two
#: lengths it has always drawn them. Primer mid-tones, like the priority levels,
#: because those are the ones that survive the mix in both themes.
DEFAULT_DASHBOARD_TIERS: tuple[WaitTier, ...] = (
    WaitTier(timedelta(days=3), "#9a6700"),
    WaitTier(timedelta(weeks=1), "#cf222e"),
)

#: The shipped insights tiers. Longer than the dashboard's, because a project
#: leaving a pull request three weeks is not the same as someone waiting on me
#: for one.
DEFAULT_INSIGHTS_TIERS: tuple[WaitTier, ...] = (
    WaitTier(timedelta(days=3), "#9a6700"),
    WaitTier(timedelta(days=21), "#cf222e"),
)


def _tiers_aot(tiers: Sequence[WaitTier]) -> Any:
    aot = tomlkit.aot()
    for tier in tiers:
        entry = tomlkit.table()
        entry["threshold"] = length_text(tier.threshold)
        entry["color"] = tier.color
        aot.append(entry)
    return aot


def _default_wait_tiers_table() -> Any:
    table = tomlkit.table()
    table["dashboard"] = _tiers_aot(DEFAULT_DASHBOARD_TIERS)
    table["insights"] = _tiers_aot(DEFAULT_INSIGHTS_TIERS)
    return table


# --- configuration -----------------------------------------------------------


class Config:
    """Typed view over a tomlkit document, with defaults for anything absent.

    Mutating accessors write into the document and leave everything else — keys
    this version does not know about, comments, whitespace — exactly as found.
    `save()` writes the document back.

    The two views the projection asks for on every item — the priority scheme and
    the repository list — are cached, because walking the tomlkit document once
    per item dominated a page render. Every path that writes goes through one of
    the three section accessors or `migrate`, and each of those drops the cache.
    """

    def __init__(self, document: TOMLDocument, path: Path | None = None) -> None:
        self._doc = document
        self._path = path
        self._scheme: PriorityScheme | None = None
        self._repositories: tuple[RepositoryConfig, ...] | None = None

    def _invalidate(self) -> None:
        self._scheme = None
        self._repositories = None

    # -- construction ---------------------------------------------------------

    @classmethod
    def load(cls, path: Path | str | None = None) -> Self:
        """Load from `path` (default `./data/config.toml`).

        A missing file yields an all-defaults configuration; it is not written
        to disk until something calls `save()`.
        """
        target = Path(path) if path is not None else config_path()
        if target.is_file():
            try:
                document = tomlkit.parse(target.read_text(encoding="utf-8"))
            except Exception as exc:
                raise ConfigError(f"{target} does not parse as TOML: {exc}") from exc
        else:
            document = cls._default_document()
        return cls(document, target)

    @classmethod
    def defaults(cls, path: Path | str | None = None) -> Self:
        return cls(cls._default_document(), Path(path) if path is not None else None)

    @classmethod
    def from_string(cls, text: str, path: Path | str | None = None) -> Self:
        return cls(
            tomlkit.parse(text), Path(path) if path is not None else None
        )

    @staticmethod
    def _default_document() -> TOMLDocument:
        doc = tomlkit.document()
        doc["schema_version"] = SCHEMA_VERSION
        server = tomlkit.table()
        server["host"] = DEFAULT_HOST
        server["port"] = DEFAULT_PORT
        doc["server"] = server
        ui = tomlkit.table()
        ui["theme"] = Theme.SYSTEM.value
        doc["ui"] = ui
        snooze = tomlkit.table()
        snooze["default_wake_time"] = DEFAULT_WAKE_TIME.strftime("%H:%M")
        presets = tomlkit.aot()
        for preset in DEFAULT_SNOOZE_PRESETS:
            entry = tomlkit.table()
            for key, value in preset_to_dict(preset).items():
                entry[key] = value
            presets.append(entry)
        snooze["presets"] = presets
        doc["snooze"] = snooze
        doc["priorities"] = _default_priorities_table()
        doc["log"] = _default_log_table()
        doc["insights"] = _default_insights_table()
        doc["wait_tiers"] = _default_wait_tiers_table()
        doc.add(tomlkit.nl())
        doc["repositories"] = tomlkit.aot()
        return doc

    # -- raw access -----------------------------------------------------------

    @property
    def document(self) -> TOMLDocument:
        """The underlying tomlkit document. Mutate through the accessors instead."""
        return self._doc

    @property
    def path(self) -> Path | None:
        return self._path

    def dumps(self) -> str:
        return tomlkit.dumps(self._doc)

    def save(self, path: Path | str | None = None) -> Path:
        target = Path(path) if path is not None else self._path
        if target is None:
            raise ConfigError("no path to save configuration to")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.dumps(), encoding="utf-8")
        self._path = target
        return target

    def _table(self, name: str) -> Any:
        self._invalidate()
        existing = self._doc.get(name)
        if existing is None:
            existing = tomlkit.table()
            self._doc.add(tomlkit.nl())
            self._doc[name] = existing
        return existing

    # -- schema ---------------------------------------------------------------

    @property
    def schema_version(self) -> int:
        """The version the document declares, or 0 when it declares none.

        A file written by hand often has no `schema_version`. Reporting the
        current version for it would tell every future migration that the one
        file most likely to need migrating is already up to date.
        """
        raw = self._doc.get("schema_version")
        if raw is None:
            return 0
        try:
            return int(raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError(f"schema_version {raw!r} is not an integer") from exc

    def migrate(self) -> bool:
        """Bring an older document up to `SCHEMA_VERSION`.

        Returns True when the document changed, which includes stamping the
        version onto a file that carried none. A newer version than this build
        understands is a hard error rather than a silent downgrade.

        Version 2 introduced configured priority levels. Version 3 introduced
        the Log page's cluster window. Both only write their section out, to put
        it in front of anyone editing the file by hand. Version 4 folds each
        level's `fg`/`bg` pair into one `color`. Version 5 writes out the wait
        clock tiers, which the two clocks and the two filters read.

        None of them touches the event log: the shipped priority identifiers are
        the ones the log already stores, and the rest is display.
        """
        self._invalidate()
        current = self.schema_version
        if current > SCHEMA_VERSION:
            raise ConfigError(
                f"config schema version {current} is newer than this build "
                f"understands ({SCHEMA_VERSION})"
            )
        if current == SCHEMA_VERSION:
            return False
        if current < 2 and self._doc.get("priorities") is None:
            self._doc["priorities"] = _default_priorities_table()
        if current < 3 and self._doc.get("log") is None:
            self._doc["log"] = _default_log_table()
        if current < 4:
            self._fold_level_colours()
        if current < 5 and self._doc.get("wait_tiers") is None:
            self._doc["wait_tiers"] = _default_wait_tiers_table()
        self._doc["schema_version"] = SCHEMA_VERSION
        return True

    def _fold_level_colours(self) -> None:
        """Make `fg` the level's one `color` and drop `bg`.

        The old pair was a light-theme pair used in both themes; the pill now
        mixes one colour against the theme instead. The foreground is the half
        that carried the hue, so it is the half that is kept, verbatim — a
        hand-written `var(--fgColor-accent)` stays what it was.
        """
        levels = (self._doc.get("priorities") or {}).get("levels") or []
        for entry in levels:
            try:
                keys = set(entry.keys())
            except AttributeError:
                continue  # `priority_levels` reports a malformed entry
            if "color" not in keys and "fg" in keys:
                entry["color"] = str(entry["fg"]).strip()
            for dropped in ("fg", "bg"):
                if dropped in entry:
                    del entry[dropped]

    # -- server ---------------------------------------------------------------

    @property
    def host(self) -> str:
        return str(self._doc.get("server", {}).get("host", DEFAULT_HOST))

    @property
    def port(self) -> int:
        return int(self._doc.get("server", {}).get("port", DEFAULT_PORT))

    def set_server(self, host: str | None = None, port: int | None = None) -> None:
        server = self._table("server")
        if host is not None:
            server["host"] = host
        if port is not None:
            server["port"] = int(port)

    # -- ui -------------------------------------------------------------------

    @property
    def theme(self) -> Theme:
        raw = str(self._doc.get("ui", {}).get("theme", Theme.SYSTEM.value))
        try:
            return Theme(raw.strip().lower())
        except ValueError as exc:
            raise ConfigError(f"unknown theme {raw!r}") from exc

    def set_theme(self, theme: Theme | str) -> None:
        self._table("ui")["theme"] = Theme(theme).value

    # -- snooze ---------------------------------------------------------------

    @property
    def default_wake_time(self) -> time:
        raw = self._doc.get("snooze", {}).get("default_wake_time")
        if raw in (None, ""):
            return DEFAULT_WAKE_TIME
        try:
            return parse_time_of_day(raw)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc

    def set_default_wake_time(self, value: time | str) -> None:
        parsed = value if isinstance(value, time) else parse_time_of_day(value)
        self._table("snooze")["default_wake_time"] = parsed.strftime("%H:%M")

    @property
    def snooze_presets(self) -> tuple[SnoozePreset, ...]:
        snooze = self._doc.get("snooze")
        if snooze is None or "presets" not in snooze:
            return DEFAULT_SNOOZE_PRESETS
        try:
            return tuple(parse_preset(dict(raw)) for raw in snooze["presets"])
        except (ValueError, TypeError) as exc:
            raise ConfigError(str(exc)) from exc

    def set_snooze_presets(self, presets: Sequence[SnoozePreset]) -> None:
        aot = tomlkit.aot()
        for preset in presets:
            entry = tomlkit.table()
            for key, value in preset_to_dict(preset).items():
                entry[key] = value
            aot.append(entry)
        self._table("snooze")["presets"] = aot

    # -- log ------------------------------------------------------------------

    @property
    def log_cluster_window(self) -> timedelta:
        """How close two of my actions must be to read as one Log entry.

        Zero is a legal answer and means every action stands alone. A negative
        or unreadable one is not, because the walk it drives would never group
        anything and the file would be silently doing nothing.
        """
        raw = self._doc.get("log", {}).get("cluster_window_minutes")
        if raw in (None, ""):
            return DEFAULT_LOG_CLUSTER_WINDOW
        try:
            minutes = int(raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"log.cluster_window_minutes must be a whole number of minutes; "
                f"got {raw!r}"
            ) from exc
        if minutes < 0:
            raise ConfigError("log.cluster_window_minutes cannot be negative")
        return timedelta(minutes=minutes)

    def set_log_cluster_window(self, minutes: int | timedelta) -> None:
        value = (
            int(minutes.total_seconds() // 60)
            if isinstance(minutes, timedelta)
            else int(minutes)
        )
        if value < 0:
            raise ConfigError("log.cluster_window_minutes cannot be negative")
        self._table("log")["cluster_window_minutes"] = value

    # -- insights -------------------------------------------------------------

    @property
    def insights_rate_limit_floor(self) -> int:
        """The remaining rate-limit points an insights press stops at.

        Zero is a legal answer and means the press only stops when the limit is
        spent. A negative or unreadable one is not: it would leave nothing for
        the press to stop against.
        """
        raw = self._doc.get("insights", {}).get("rate_limit_floor")
        if raw in (None, ""):
            return DEFAULT_INSIGHTS_RATE_LIMIT_FLOOR
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ConfigError(
                f"insights.rate_limit_floor must be a whole number of points; "
                f"got {raw!r}"
            )
        if raw < 0:
            raise ConfigError("insights.rate_limit_floor cannot be negative")
        return int(raw)

    def set_insights_rate_limit_floor(self, points: int) -> None:
        value = int(points)
        if value < 0:
            raise ConfigError("insights.rate_limit_floor cannot be negative")
        self._table("insights")["rate_limit_floor"] = value

    @property
    def insights_excluded_authors(self) -> tuple[str, ...]:
        """Logins whose pull requests Insights excludes, in the order written.

        A missing key is the shipped list; an empty list excludes nothing.
        """
        raw = self._doc.get("insights", {}).get("excluded_authors")
        if raw is None:
            return DEFAULT_INSIGHTS_EXCLUDED_AUTHORS
        if isinstance(raw, str) or not isinstance(raw, Iterable):
            raise ConfigError(
                f"insights.excluded_authors must be a list; got {raw!r}"
            )
        return tuple(text for value in raw if (text := str(value).strip()))

    def set_insights_excluded_authors(self, logins: Iterable[str]) -> None:
        """Write the list, each login once, ignoring case."""
        array = tomlkit.array()
        seen: set[str] = set()
        for login in logins:
            text = str(login).strip().lstrip("@")
            if text and text.lower() not in seen:
                seen.add(text.lower())
                array.append(text)
        self._table("insights")["excluded_authors"] = array

    # -- wait clock tiers -----------------------------------------------------

    @property
    def wait_tiers(self) -> tuple[WaitTier, ...]:
        """The dashboard's tiers, lowest threshold first."""
        return self._wait_tiers("dashboard", DEFAULT_DASHBOARD_TIERS)

    @property
    def insights_wait_tiers(self) -> tuple[WaitTier, ...]:
        """The insights list's tiers, lowest threshold first."""
        return self._wait_tiers("insights", DEFAULT_INSIGHTS_TIERS)

    def _wait_tiers(
        self, key: str, fallback: tuple[WaitTier, ...]
    ) -> tuple[WaitTier, ...]:
        """The tiers under `key`, or the shipped ones when the key is absent.

        An absent key and an empty list are different answers: a file that says
        nothing gets the shipped tiers, and a file that says `[]` gets no
        colouring, which is a thing to ask for.
        """
        section = self._doc.get("wait_tiers")
        if section is None or key not in section:
            return fallback
        out: list[WaitTier] = []
        for raw in section[key] or []:
            try:
                threshold = str(raw.get("threshold", "")).strip()
                colour = str(raw.get("color", "")).strip()
            except AttributeError as exc:
                raise ConfigError(
                    f"wait_tiers.{key} entry must be a table with a threshold "
                    f"and a color; got {raw!r}"
                ) from exc
            try:
                delta = parse_length(threshold)
            except ValueError as exc:
                raise ConfigError(f"wait_tiers.{key}: {exc}") from exc
            out.append(WaitTier(threshold=delta, color=colour))
        return tuple(sorted(out, key=lambda tier: tier.threshold))

    def set_wait_tiers(self, tiers: Sequence[WaitTier]) -> None:
        """Rewrite the dashboard's tier list."""
        self._set_wait_tiers("dashboard", tiers)

    def set_insights_wait_tiers(self, tiers: Sequence[WaitTier]) -> None:
        """Rewrite the insights list's tier list."""
        self._set_wait_tiers("insights", tiers)

    def _set_wait_tiers(self, key: str, tiers: Sequence[WaitTier]) -> None:
        ordered = sorted(tiers, key=lambda tier: tier.threshold)
        seen: set[timedelta] = set()
        for tier in ordered:
            if tier.threshold in seen:
                raise ConfigError(
                    f"two tiers at {length_text(tier.threshold)}: a clock can "
                    f"only take one colour there"
                )
            seen.add(tier.threshold)
        self._invalidate()
        section = self._doc.get("wait_tiers")
        if section is None:
            section = tomlkit.table()
            self._doc.add(tomlkit.nl())
            self._doc["wait_tiers"] = section
        section[key] = _tiers_aot(ordered)

    # -- priority levels ------------------------------------------------------

    @property
    def priority_levels(self) -> tuple[PriorityLevel, ...]:
        """The configured levels in their configured order.

        Absent or empty falls back to the shipped list: a file with no levels at
        all would leave nothing for an item to be, and every identifier already
        in the log resolves against the shipped four.
        """
        raw_list = self._doc.get("priorities", {}).get("levels") or []
        out: list[PriorityLevel] = []
        for raw in raw_list:
            try:
                level_id = str(raw.get("id", "")).strip()
                name = str(raw.get("name", "")).strip()
            except AttributeError as exc:
                raise ConfigError(
                    f"priority level entry must be a table with id and name; "
                    f"got {raw!r}"
                ) from exc
            if not level_id:
                raise ConfigError(f"priority level entry needs an id; got {dict(raw)!r}")
            out.append(
                PriorityLevel(
                    id=level_id,
                    name=name or level_id,
                    color=str(
                        raw.get("color", DEFAULT_PRIORITY_LEVELS[0].color)
                    ).strip(),
                )
            )
        return tuple(out) or DEFAULT_PRIORITY_LEVELS

    @property
    def default_priority_id(self) -> str:
        """The level new items enter at and every reset lands on.

        A `default` naming no configured level falls back to the first one:
        `validate` reports it, and meanwhile every item still has somewhere to
        be. Exactly one level is the default, so there is nothing to choose
        between.
        """
        levels = self.priority_levels
        raw = str(self._doc.get("priorities", {}).get("default", "")).strip()
        if any(level.id == raw for level in levels):
            return raw
        return levels[0].id

    @property
    def bot_priority_id(self) -> str | None:
        """The level a bot-authored pull request lands at, or None for no such level."""
        raw = str(self._doc.get("priorities", {}).get("bot", "")).strip()
        if not raw:
            return None
        return raw if any(level.id == raw for level in self.priority_levels) else None

    @property
    def bot_logins(self) -> tuple[str, ...]:
        """Logins to treat as bots on top of the accounts GitHub marks as apps."""
        raw = self._doc.get("priorities", {}).get("bot_logins")
        if raw is None:
            return ()
        if isinstance(raw, str) or not isinstance(raw, Iterable):
            raise ConfigError(f"priorities.bot_logins must be a list; got {raw!r}")
        return tuple(
            text for value in raw if (text := str(value).strip())
        )

    @property
    def priority_scheme(self) -> PriorityScheme:
        """Everything the display and the sort need, resolved once."""
        if self._scheme is None:
            self._scheme = PriorityScheme(
                levels=self.priority_levels,
                default_id=self.default_priority_id,
                bot_id=self.bot_priority_id,
                bot_logins=self.bot_logins,
            )
        return self._scheme

    def _priorities_table(self) -> Any:
        self._invalidate()
        existing = self._doc.get("priorities")
        if existing is None:
            existing = tomlkit.table()
            self._doc.add(tomlkit.nl())
            self._doc["priorities"] = existing
        return existing

    def set_priority_levels(self, levels: Sequence[PriorityLevel]) -> None:
        """Rewrite the level list: reorder, rename, recolour, add, remove.

        The order given is the order stored, which is the sort order everywhere.
        """
        if not levels:
            raise ConfigError("there must be at least one priority level")
        seen: set[str] = set()
        for level in levels:
            if not level.id.strip():
                raise ConfigError("a priority level needs an id")
            if level.id in seen:
                raise ConfigError(f"priority level {level.id} listed twice")
            seen.add(level.id)
        table = self._priorities_table()
        table["levels"] = _levels_aot(levels)
        # A default or bot level the rewrite dropped would otherwise dangle. Both
        # are read raw: the accessors already stand a missing default up against
        # the first level, which would hide exactly the case this repairs.
        if str(table.get("default", "")).strip() not in seen:
            table["default"] = levels[0].id
        if str(table.get("bot", "")).strip() not in seen:
            table["bot"] = ""

    def set_default_priority(self, level_id: str) -> None:
        if not any(level.id == level_id for level in self.priority_levels):
            raise ConfigError(f"{level_id} is not a configured priority level")
        self._priorities_table()["default"] = level_id

    def set_bot_priority(self, level_id: str | None) -> None:
        """Mark one level the bot level, or clear the marking with None."""
        if level_id and not any(
            level.id == level_id for level in self.priority_levels
        ):
            raise ConfigError(f"{level_id} is not a configured priority level")
        self._priorities_table()["bot"] = level_id or ""

    def set_bot_logins(self, logins: Iterable[str]) -> None:
        array = tomlkit.array()
        for login in logins:
            text = str(login).strip().lstrip("@")
            if text:
                array.append(text)
        self._priorities_table()["bot_logins"] = array

    def add_priority_level(
        self, name: str, color: str, *, level_id: str | None = None
    ) -> PriorityLevel:
        """Append a level. Its identifier is derived once and never moves again."""
        levels = self.priority_levels
        resolved = (level_id or "").strip() or slug_for_level(
            name, [level.id for level in levels]
        )
        if any(level.id == resolved for level in levels):
            raise ConfigError(f"priority level {resolved} already exists")
        level = PriorityLevel(id=resolved, name=name.strip() or resolved, color=color)
        self.set_priority_levels([*levels, level])
        return level

    def remove_priority_level(self, level_id: str) -> None:
        """Drop a level from the configuration.

        This removes a *setting*, not data: events naming the level stay in the
        log untouched, and the items pointing at it read as the default from
        here on. The last level cannot go — an item would have nowhere to be —
        and a removed default hands the flag to the first of those left.
        """
        levels = self.priority_levels
        if not any(level.id == level_id for level in levels):
            raise ConfigError(f"{level_id} is not a configured priority level")
        remaining = [level for level in levels if level.id != level_id]
        if not remaining:
            raise ConfigError("the last priority level cannot be removed")
        self.set_priority_levels(remaining)

    def move_priority_level(self, level_id: str, offset: int) -> None:
        """Shift one level up or down the order by `offset` places."""
        levels = list(self.priority_levels)
        index = next(
            (i for i, level in enumerate(levels) if level.id == level_id), None
        )
        if index is None:
            raise ConfigError(f"{level_id} is not a configured priority level")
        target = max(0, min(len(levels) - 1, index + offset))
        if target == index:
            return
        levels.insert(target, levels.pop(index))
        self.set_priority_levels(levels)

    # -- repositories ---------------------------------------------------------

    @property
    def repositories(self) -> tuple[RepositoryConfig, ...]:
        if self._repositories is not None:
            return self._repositories
        raw_list = self._doc.get("repositories") or []
        out: list[RepositoryConfig] = []
        for raw in raw_list:
            try:
                owner = str(raw.get("owner", "")).strip()
                name = str(raw.get("name", "")).strip()
            except AttributeError as exc:
                raise ConfigError(
                    f"repository entry must be a table with owner and name; "
                    f"got {raw!r}"
                ) from exc
            if not owner or not name:
                raise ConfigError(
                    f"repository entry needs owner and name; got {dict(raw)!r}"
                )
            kind_raw = str(raw.get("kind", RepoKind.SHARED.value)).strip().lower()
            try:
                kind = RepoKind(kind_raw)
            except ValueError as exc:
                raise ConfigError(
                    f"unknown repository kind {kind_raw!r} for {owner}/{name}"
                ) from exc
            try:
                out.append(
                    RepositoryConfig(
                        owner=owner,
                        name=name,
                        kind=kind,
                        is_default=bool(raw.get("default", False)),
                    )
                )
            except ValueError as exc:
                raise ConfigError(f"{owner}/{name}: {exc}") from exc
        self._repositories = tuple(out)
        return self._repositories

    @property
    def default_repository(self) -> RepositoryConfig | None:
        """The repo a bare `#2345` resolves against, or None if unset."""
        for repo in self.repositories:
            if repo.is_default:
                return repo
        return None

    def find_repository(self, owner: str, name: str) -> RepositoryConfig | None:
        for repo in self.repositories:
            if repo.matches(owner, name):
                return repo
        return None

    def repo_kind_for(self, owner: str | None, name: str | None) -> RepoKind:
        """Derive the kind of a repository: configured, external, or TODO."""
        if owner is None or name is None:
            return RepoKind.TODO
        found = self.find_repository(owner, name)
        return found.kind if found is not None else RepoKind.EXTERNAL

    def _repositories_aot(self) -> Any:
        self._invalidate()
        existing = self._doc.get("repositories")
        if existing is None:
            existing = tomlkit.aot()
            self._doc.add(tomlkit.nl())
            self._doc["repositories"] = existing
        return existing

    def add_repository(
        self,
        owner: str,
        name: str,
        kind: RepoKind | str = RepoKind.SHARED,
        *,
        make_default: bool = False,
    ) -> RepositoryConfig:
        """Add a repository to the configuration.

        One configured repo is the default, so a repository added while nothing
        holds that flag takes it whatever the caller asked for. Otherwise the
        first repository added from the settings screen would leave a bare
        `#2345` resolving against nothing.
        """
        if self.find_repository(owner, name) is not None:
            raise ConfigError(f"{owner}/{name} is already configured")
        make_default = make_default or self.default_repository is None
        repo = RepositoryConfig(
            owner=owner, name=name, kind=RepoKind(kind), is_default=False
        )
        entry = tomlkit.table()
        entry["owner"] = repo.owner
        entry["name"] = repo.name
        entry["kind"] = repo.kind.value
        self._repositories_aot().append(entry)
        if make_default:
            self.set_default_repository(owner, name)
        return self.find_repository(owner, name) or repo

    def remove_repository(self, owner: str, name: str) -> None:
        """Drop a repository from the configuration.

        This removes a *setting*, not data: tracked items and their events stay
        in the log untouched.

        One configured repo is the default, so removing the default one hands
        that flag to the first of those left rather than leaving a bare `#2345`
        with nothing to resolve against.
        """
        aot = self._repositories_aot()
        for index, raw in enumerate(list(aot)):
            if str(raw.get("owner", "")).lower() == owner.lower() and str(
                raw.get("name", "")
            ).lower() == name.lower():
                del aot[index]
                remaining = self.repositories
                if remaining and self.default_repository is None:
                    self.set_default_repository(remaining[0].owner, remaining[0].name)
                return
        raise ConfigError(f"{owner}/{name} is not configured")

    def set_repository_kind(self, owner: str, name: str, kind: RepoKind | str) -> None:
        resolved = RepoKind(kind)
        if resolved not in (RepoKind.EXCLUSIVE, RepoKind.SHARED):
            raise ConfigError("repository kind must be exclusive or shared")
        for raw in self._repositories_aot():
            if str(raw.get("owner", "")).lower() == owner.lower() and str(
                raw.get("name", "")
            ).lower() == name.lower():
                raw["kind"] = resolved.value
                return
        raise ConfigError(f"{owner}/{name} is not configured")

    def set_default_repository(self, owner: str, name: str) -> None:
        """Mark one configured repository as the default; clear the flag elsewhere."""
        found = False
        for raw in self._repositories_aot():
            is_target = str(raw.get("owner", "")).lower() == owner.lower() and str(
                raw.get("name", "")
            ).lower() == name.lower()
            if is_target:
                raw["default"] = True
                found = True
            elif "default" in raw:
                raw["default"] = False
        if not found:
            raise ConfigError(f"{owner}/{name} is not configured")

    # -- validation -----------------------------------------------------------

    def priority_pointer_problems(self) -> list[str]:
        """`priorities.default` or `priorities.bot` naming a level that is gone.

        Kept apart from the rest of `validate` because these two are warnings,
        not refusals. Both accessors already stand a missing pointer up against
        something usable, the file is meant to be hand-edited, and the settings
        screen — where this gets fixed — is not reachable if the tool will not
        boot. A level list that is malformed, or one naming the same identifier
        twice, is a different thing and stays fatal.
        """
        try:
            levels = self.priority_levels
        except ConfigError:
            return []  # `validate` reports the level list itself
        known = {level.id for level in levels}
        table = self._doc.get("priorities", {})
        out: list[str] = []
        raw_default = str(table.get("default", "")).strip()
        if raw_default and raw_default not in known:
            out.append(
                f"priorities: default {raw_default!r} is not a configured "
                f"level, so {levels[0].id} is standing in"
            )
        raw_bot = str(table.get("bot", "")).strip()
        if raw_bot and raw_bot not in known:
            out.append(
                f"priorities: bot level {raw_bot!r} is not a configured level"
            )
        return out

    def validate(self, *, raise_on_error: bool = False) -> list[str]:
        """Return every problem with the document, as human-readable strings."""
        problems: list[str] = []
        checks: Iterable[tuple[str, Callable[[], object]]] = (
            ("schema_version", lambda: self.schema_version),
            ("server", lambda: (self.host, self.port)),
            ("ui.theme", lambda: self.theme),
            ("snooze.default_wake_time", lambda: self.default_wake_time),
            ("snooze.presets", lambda: self.snooze_presets),
            ("priorities.levels", lambda: self.priority_levels),
            ("priorities.bot_logins", lambda: self.bot_logins),
            ("log.cluster_window_minutes", lambda: self.log_cluster_window),
            ("insights.rate_limit_floor", lambda: self.insights_rate_limit_floor),
            ("insights.excluded_authors", lambda: self.insights_excluded_authors),
            ("wait_tiers.dashboard", lambda: self.wait_tiers),
            ("wait_tiers.insights", lambda: self.insights_wait_tiers),
            ("repositories", lambda: self.repositories),
        )
        for label, probe in checks:
            try:
                probe()
            except (ConfigError, ValueError, TypeError, AttributeError) as exc:
                problems.append(f"{label}: {exc}")

        try:
            seen_levels: set[str] = set()
            for level in self.priority_levels:
                if level.id in seen_levels:
                    problems.append(f"priorities: level {level.id} listed twice")
                seen_levels.add(level.id)
        except ConfigError:
            pass  # already reported above
        problems.extend(self.priority_pointer_problems())

        for label, probe in (
            ("wait_tiers.dashboard", lambda: self.wait_tiers),
            ("wait_tiers.insights", lambda: self.insights_wait_tiers),
        ):
            try:
                seen_thresholds: set[timedelta] = set()
                for tier in probe():
                    if tier.threshold in seen_thresholds:
                        problems.append(
                            f"{label}: two tiers at "
                            f"{length_text(tier.threshold)}"
                        )
                    seen_thresholds.add(tier.threshold)
            except ConfigError:
                pass  # already reported above

        try:
            defaults = [repo for repo in self.repositories if repo.is_default]
            if len(defaults) > 1:
                names = ", ".join(repo.full_name for repo in defaults)
                problems.append(f"repositories: more than one default ({names})")
            elif not defaults and self.repositories:
                problems.append(
                    "repositories: no default repository, so a bare #2345 "
                    "resolves against nothing"
                )
            seen: set[str] = set()
            for repo in self.repositories:
                key = repo.full_name.lower()
                if key in seen:
                    problems.append(f"repositories: {repo.full_name} listed twice")
                seen.add(key)
        except ConfigError:
            pass  # already reported above

        if raise_on_error and problems:
            raise ConfigError("; ".join(problems))
        return problems
