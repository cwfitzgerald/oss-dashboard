"""Console entry point: the server, and the doctor flag.

There are no subcommands. Starting the server contacts nothing — the refresh
button, the fetch of a single item I just added, the check that a repository I
just added exists, and the doctor check are the only things in this application
that reach GitHub, and none of them runs from here on boot.

The `Store` is built on this thread, which is also the thread `uvicorn.run`
gives the event loop, so the single SQLite connection is only ever touched from
the loop that owns it.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from .bus import Bus
from .config import (
    CONFIG_FILENAME,
    DATABASE_FILENAME,
    Config,
    ConfigError,
    data_dir,
)
from .github.doctor import format_report, run_doctor
from .github.fetch_item import ItemFetchResult, fetch_item
from .github.refresh import RefreshResult, run_refresh
from .github.repo_check import RepoCheckResult, check_repository
from .routing import GitHubRef
from .runs import RunCollector
from .service import Service
from .store import Store, StoreError
from .web import create_app

__all__ = ["build_parser", "main"]

#: Configuration and storage problems exit with this; a failing doctor exits 1.
EXIT_UNUSABLE = 2

_ADVICE = "Run `oss-dashboard --doctor` for the full picture."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="oss-dashboard",
        description=(
            "Auto-populating todo list for OSS maintainership responsibilities."
        ),
    )
    parser.add_argument(
        "--doctor",
        action="store_true",
        help="run the environment checks and exit; this contacts GitHub once",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.doctor:
        return _doctor()
    return _serve()


# --- doctor ------------------------------------------------------------------


def _doctor() -> int:
    """Report on the environment and exit. Writes nothing, starts no server."""
    report = asyncio.run(run_doctor())
    print(format_report(report))
    return 0 if report.ok else 1


# --- server ------------------------------------------------------------------


def _serve() -> int:
    directory = data_dir()
    directory.mkdir(parents=True, exist_ok=True)

    try:
        config = _load_config(directory / CONFIG_FILENAME)
    except ConfigError as exc:
        return _unusable(f"configuration: {exc}")

    try:
        store = Store(directory / DATABASE_FILENAME)
    except StoreError as exc:
        return _unusable(f"database: {exc}")

    service = Service(store, config, Bus())
    _reconcile(service)

    async def refresh_fn(collector: RunCollector | None = None) -> RefreshResult:
        """The one caller of `run_refresh`, reached only by the refresh button.

        The result is handed straight back, because the web layer records the
        run from it. The collector comes the other way: the web layer opened the
        run, so it owns the list of events this refresh writes.
        """
        return await run_refresh(service, collector=collector)

    async def fetch_item_fn(
        ref: GitHubRef, collector: RunCollector | None = None
    ) -> ItemFetchResult:
        """The one caller of `fetch_item`, reached only by adding an item."""
        return await fetch_item(service, ref, collector=collector)

    async def check_repo_fn(owner: str, name: str) -> RepoCheckResult:
        """The one caller of `check_repository`, reached only by adding a repo."""
        return await check_repository(owner, name)

    app = create_app(service, refresh_fn, fetch_item_fn, check_repo_fn)

    print(f"oss-dashboard: http://{config.host}:{config.port}/  (data in {directory})")
    try:
        uvicorn.run(app, host=config.host, port=config.port, log_level="info")
    finally:
        store.close()
    return 0


def _reconcile(service: Service) -> None:
    """Record repository kinds that moved while the server was not running.

    Reads the configuration and the log; contacts nothing, so it does not make
    startup a fetch. A repo made exclusive by hand in the TOML would otherwise
    leave the items already tracked in it settled and unswept.
    """
    changed = service.reconcile_repo_kinds()
    if changed:
        print(f"oss-dashboard: repository kinds changed; {len(changed)} items updated")


def _load_config(path: Path) -> Config:
    """Load, migrate and validate; write the file on first run.

    The file is the hand-editable surface for everything on the settings screen,
    so a first run leaves the defaults on disk to edit rather than an absence.
    """
    first_run = not path.is_file()
    config = Config.load(path)
    migrated = config.migrate()
    promoted = _promote_default_repository(config)
    _check(config)
    if first_run or migrated or promoted:
        config.save(path)
    return config


def _check(config: Config) -> None:
    """Refuse to boot over a broken file, but warn over a merely stale pointer.

    `priorities.default` and `priorities.bot` naming a level that is not there
    is the stale case: both accessors already stand in gracefully, so the tool
    works, and refusing would put the settings screen that fixes it behind the
    thing that is broken — the same reasoning as `_promote_default_repository`.
    The warning is printed here and stands on the settings screen, which lists
    every problem the file has. Everything else still refuses.
    """
    warnings = config.priority_pointer_problems()
    problems = [problem for problem in config.validate() if problem not in warnings]
    if problems:
        raise ConfigError("; ".join(problems))
    for warning in warnings:
        print(f"oss-dashboard: {warning}")


def _promote_default_repository(config: Config) -> bool:
    """Give the default flag to the first repository when nothing holds it.

    A hand-edited file can list repositories with none marked default. Refusing
    to boot over that puts the settings screen — the one place to fix it —
    behind the very thing that is broken, so it is repaired and announced
    instead. Every other validation failure still refuses.
    """
    try:
        repositories = config.repositories
    except ConfigError:
        return False  # `validate` is what reports this
    if not repositories or config.default_repository is not None:
        return False
    first = repositories[0]
    config.set_default_repository(first.owner, first.name)
    print(
        f"oss-dashboard: no repository was marked default; "
        f"{first.full_name} is now the default"
    )
    return True


def _unusable(message: str) -> int:
    print(f"oss-dashboard: {message}", file=sys.stderr)
    print(_ADVICE, file=sys.stderr)
    return EXIT_UNUSABLE


if __name__ == "__main__":
    sys.exit(main())
