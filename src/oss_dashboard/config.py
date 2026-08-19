"""Format-preserving TOML configuration.

Everything the settings screen writes goes through this module, which is also
what a hand edit goes through: the file is parsed with tomlkit and written back
as the same document, so comments, key order and formatting survive a round
trip. Unknown keys are left untouched. Missing keys fall back to defaults.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import time
from enum import StrEnum
from pathlib import Path
from typing import Any, Self

import tomlkit
from tomlkit import TOMLDocument

from .events import RepoKind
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
    "DEFAULT_PORT",
    "SCHEMA_VERSION",
    "Config",
    "ConfigError",
    "RepositoryConfig",
    "Theme",
    "config_path",
    "data_dir",
    "database_path",
    "project_root",
]

SCHEMA_VERSION = 1
CONFIG_FILENAME = "config.toml"
DATABASE_FILENAME = "data.db"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8112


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


# --- configuration -----------------------------------------------------------


class Config:
    """Typed view over a tomlkit document, with defaults for anything absent.

    Mutating accessors write into the document and leave everything else — keys
    this version does not know about, comments, whitespace — exactly as found.
    `save()` writes the document back.
    """

    def __init__(self, document: TOMLDocument, path: Path | None = None) -> None:
        self._doc = document
        self._path = path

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
        version onto a file that carried none. There is only one schema version
        today, so this is the hook and nothing more; a newer version than this
        build understands is a hard error rather than a silent downgrade.
        """
        current = self.schema_version
        if current > SCHEMA_VERSION:
            raise ConfigError(
                f"config schema version {current} is newer than this build "
                f"understands ({SCHEMA_VERSION})"
            )
        if current == SCHEMA_VERSION:
            return False
        self._doc["schema_version"] = SCHEMA_VERSION
        return True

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

    # -- repositories ---------------------------------------------------------

    @property
    def repositories(self) -> tuple[RepositoryConfig, ...]:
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
        return tuple(out)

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

    def validate(self, *, raise_on_error: bool = False) -> list[str]:
        """Return every problem with the document, as human-readable strings."""
        problems: list[str] = []
        checks: Iterable[tuple[str, Callable[[], object]]] = (
            ("schema_version", lambda: self.schema_version),
            ("server", lambda: (self.host, self.port)),
            ("ui.theme", lambda: self.theme),
            ("snooze.default_wake_time", lambda: self.default_wake_time),
            ("snooze.presets", lambda: self.snooze_presets),
            ("repositories", lambda: self.repositories),
        )
        for label, probe in checks:
            try:
                probe()
            except (ConfigError, ValueError, TypeError, AttributeError) as exc:
                problems.append(f"{label}: {exc}")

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
