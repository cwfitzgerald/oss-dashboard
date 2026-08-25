"""The Starlette application factory.

`refresh_fn`, `fetch_item_fn`, `check_repo_fn` and `insights_refresh_fn` are
injected: this package knows how to start a refresh, how to fetch the item
someone just added, how to ask whether a repository exists, and how to press one
repository's insights refresh — and nothing about GitHub. With no `refresh_fn`
the button says so rather than pretending; with no `fetch_item_fn` an added item
is tracked and fills in on the next refresh; with no `check_repo_fn` a repository
is added unchecked; with no `insights_refresh_fn` the Insights page reads what is
stored and cannot fetch.

`insights_refresh_fn` takes an owner and a name and reports itself over the bus.
It writes no run record: an insights press is not on the Log.

The first two are handed the run's `RunCollector` and return whatever their
fetch has to say about itself. The routes read that through
`runs.SuppliesRunReport` and store one run record; a result that answers nothing
is still recorded, because the fetch still happened. The collector goes the
other way: the routes open the run, so they own the list of events it wrote.

The only background work is the local timer, which drives snooze wakes and
reminders. Both are evaluated against the clock and touch no network.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import anyio
from starlette.applications import Starlette

from ..insights.derivation import Derivations
from ..routing import GitHubRef
from ..runs import RunCollector
from ..service import Service
from .routes import build_routes
from .templating import build_templates

__all__ = ["create_app"]

logger = logging.getLogger(__name__)

#: Never sleep for less than this, so a clock that has just crossed a wake time
#: cannot spin the timer.
_MIN_SLEEP = 0.05


def create_app(
    service: Service,
    refresh_fn: Callable[[RunCollector], Awaitable[Any]] | None = None,
    fetch_item_fn: Callable[[GitHubRef, RunCollector], Awaitable[Any]] | None = None,
    check_repo_fn: Callable[[str, str], Awaitable[Any]] | None = None,
    insights_refresh_fn: Callable[[str, str], Awaitable[Any]] | None = None,
) -> Starlette:
    """Build the app around an already-constructed `Service`."""

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        app.state.shutdown_event = anyio.Event()
        timer = asyncio.create_task(_snooze_timer(app), name="snooze-timer")
        try:
            yield
        finally:
            app.state.shutdown_event.set()
            timer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await timer
            task = getattr(app.state, "refresh_task", None)
            if task is not None and not task.done():
                task.cancel()
            press = getattr(app.state, "insights_task", None)
            if press is not None and not press.done():
                press.cancel()
            pending = [work for work in (task, press) if work is not None]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if service.bus is not None:
                service.bus.close()

    app = Starlette(routes=build_routes(), lifespan=lifespan)
    app.state.service = service
    app.state.refresh_fn = refresh_fn
    app.state.fetch_item_fn = fetch_item_fn
    app.state.check_repo_fn = check_repo_fn
    app.state.insights_refresh_fn = insights_refresh_fn
    app.state.templates = build_templates()
    # What the Insights read path holds between renders. In memory only, keyed by
    # the insights store's write counter, so a press retires it as it writes.
    app.state.insights_derivations = Derivations()
    app.state.shutdown_event = None
    app.state.refresh_task = None
    app.state.insights_task = None
    # Created eagerly: routes poke it, and a test may drive the app without
    # running the lifespan.
    app.state.snooze_poke = asyncio.Event()
    return app


async def _snooze_timer(app: Starlette) -> None:
    """Sleep until the next wake, fire what is due, re-arm.

    Both timers, one pass. Re-armed early whenever a route writes a snooze or a
    reminder, so a wake sooner than the one currently pending is not missed.
    """
    service: Service = app.state.service
    poke: asyncio.Event = app.state.snooze_poke
    while True:
        try:
            _, next_wake = service.run_timers()
        except Exception:  # pragma: no cover - a bad row must not kill the timer
            logger.exception("snooze wake failed")
            next_wake = None

        poke.clear()
        if next_wake is None:
            await poke.wait()
            continue
        delay = max(_MIN_SLEEP, (next_wake - service.now()).total_seconds())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(poke.wait(), timeout=delay)
