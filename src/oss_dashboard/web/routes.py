"""HTTP routes.

Pages are server-rendered. Actions are POSTs that return 204: the row the
action changed comes back over SSE, from the same partial the page used, so
nothing here has to reload.

Item ids carry `/` and `#`, so they travel in the form body or the query string
rather than in the path.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.datastructures import FormData, QueryParams
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..bus import Message
from ..config import (
    DEFAULT_LOG_CLUSTER_WINDOW,
    DEFAULT_PRIORITY_SCHEME,
    Config,
    ConfigError,
    PriorityLevel,
    Theme,
    is_colour,
)
from ..events import RepoKind, utcnow
from ..logbook import build_feed
from ..routing import GitHubRef, RoutingError, RoutingErrorCode, TodoText, route
from ..runs import (
    RunKind,
    RunOutcome,
    RunRecord,
    RunReport,
    RunStart,
    SuppliesRunReport,
    begin_run,
    finish_run,
)
from ..service import TOPIC_REFRESH, Service
from ..snooze import (
    DEFAULT_WAKE_TIME,
    NamedDayPreset,
    OffsetPreset,
    OffsetUnit,
    SnoozePreset,
    Weekday,
    parse_time_of_day,
    resolve_explicit,
)
from .sse import events_endpoint
from .urlstate import View, parse_view

__all__ = ["build_routes"]

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

#: The event log can change between one page load and the next click of Back,
#: so a bfcache or history snapshot of the list is never safe to reuse.
NO_STORE_HEADERS = {"Cache-Control": "no-store"}

#: Entries per page of the Log feed. Older ones are one link away.
LOG_PAGE_SIZE = 50


# --- shared helpers -----------------------------------------------------------


def _service(request: Request) -> Service:
    return request.app.state.service


def _config(request: Request) -> Config:
    return request.app.state.service.config


def _templates(request: Request):
    return request.app.state.templates


def _theme_attr(config: Config) -> str | None:
    """`light` / `dark` for an explicit choice, nothing for follow-system."""
    try:
        theme = config.theme
    except ConfigError:
        theme = Theme.SYSTEM
    return None if theme is Theme.SYSTEM else theme.value


def _repositories(config: Config):
    try:
        return config.repositories
    except ConfigError:
        return ()


def _priorities(config: Config):
    """The configured levels, or the shipped ones when the file cannot be read.

    A page that cannot render its priority pills is no way to reach the settings
    screen that would fix the file.
    """
    try:
        return config.priority_scheme
    except ConfigError:
        return DEFAULT_PRIORITY_SCHEME


def _cluster_window(config: Config):
    try:
        return config.log_cluster_window
    except ConfigError:
        return DEFAULT_LOG_CLUSTER_WINDOW


def _item_id(request: Request, form: FormData | None = None) -> str:
    if form is not None and form.get("item_id"):
        return str(form["item_id"])
    return request.query_params.get("id", "")


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


#: What the add-repository picker starts on, and falls back to when the value
#: carried back is missing or is one of the derived kinds nobody may choose.
DEFAULT_ADD_KIND = RepoKind.EXCLUSIVE


def _add_kind(raw: str) -> RepoKind:
    try:
        kind = RepoKind(raw)
    except ValueError:
        return DEFAULT_ADD_KIND
    return kind if kind in (RepoKind.EXCLUSIVE, RepoKind.SHARED) else DEFAULT_ADD_KIND


# --- pages --------------------------------------------------------------------


def _list_context(request: Request, view: View) -> dict[str, object]:
    """Everything the list fragment renders from. Reads the log and nothing else."""
    service = _service(request)
    config = service.config
    now = service.now()
    matched = service.filter_items(service.projections(now), view.filters, now)
    ordered = service.sort_items(matched, view.sort, descending=view.descending)
    return {
        "view": view,
        "groups": service.group_items(ordered, view.group),
        "now": now,
        "presets": service.snooze_presets,
        "priorities": _priorities(config),
    }


async def index(request: Request) -> Response:
    service = _service(request)
    config = service.config
    view = parse_view(request.query_params)

    return _templates(request).TemplateResponse(
        request,
        "index.html",
        {
            "nav": "dashboard",
            "repositories": _repositories(config),
            "theme_attr": _theme_attr(config),
            "refresh_available": request.app.state.refresh_fn is not None,
            "add_error": request.query_params.get("add_error"),
            "add_note": request.query_params.get("add_note"),
            "add_text": request.query_params.get("add_text", ""),
            **_list_context(request, view),
        },
        headers=NO_STORE_HEADERS,
    )


async def list_fragment(request: Request) -> Response:
    """The list on its own, for the page to swap in when the stream reopens.

    An `EventSource` that reconnects has no way to replay what it missed while
    it was down, so the page re-reads the same fragment it was rendered with.
    """
    return _templates(request).TemplateResponse(
        request,
        "partials/list.html",
        _list_context(request, parse_view(request.query_params)),
        headers=NO_STORE_HEADERS,
    )


async def settings_page(request: Request) -> Response:
    service = _service(request)
    config = service.config
    try:
        theme = config.theme
    except ConfigError:
        theme = Theme.SYSTEM
    try:
        wake_time = config.default_wake_time
    except ConfigError:
        wake_time = DEFAULT_WAKE_TIME
    return _templates(request).TemplateResponse(
        request,
        "settings.html",
        {
            "nav": "settings",
            "refresh_available": request.app.state.refresh_fn is not None,
            "theme": theme,
            "cluster_window_minutes": int(
                _cluster_window(config).total_seconds() // 60
            ),
            "theme_attr": _theme_attr(config),
            "repositories": _repositories(config),
            "presets": service.snooze_presets,
            "priorities": _priorities(config),
            "bot_logins_text": ", ".join(_priorities(config).bot_logins),
            "default_wake_time": wake_time,
            "weekdays": list(Weekday),
            "config_path": config.path or "(unsaved)",
            "problems": config.validate(),
            "error": request.query_params.get("error"),
            "repo_error": request.query_params.get("repo_error"),
            "repo_warning": request.query_params.get("repo_warning"),
            "add_name": request.query_params.get("add_name", ""),
            "add_kind": _add_kind(request.query_params.get("add_kind", "")),
            "add_default": request.query_params.get("add_default") == "1",
        },
        headers=NO_STORE_HEADERS,
    )


# --- the log ------------------------------------------------------------------


def _log_offset(request: Request) -> int:
    try:
        return max(0, int(request.query_params.get("offset", "0")))
    except ValueError:
        return 0


def _log_feed(service: Service, offset: int, projections):
    """Build one page of the feed. Reads the log and nothing else.

    Nothing on this page contacts GitHub: every run is already recorded, and
    every cluster is derived from events that are already written.
    """
    return build_feed(
        service.store,
        service.config,
        window=_cluster_window(service.config),
        projections=projections,
        offset=offset,
        limit=LOG_PAGE_SIZE,
    )


def _log_context(request: Request) -> dict[str, object]:
    service = _service(request)
    offset = _log_offset(request)
    now = service.now()
    # Every item as it stands now. A run entry describes an item as that run
    # left it, so its links need this to point at where the item is today.
    projections = {
        projection.item_id: projection for projection in service.projections(now)
    }
    return {
        "page": _log_feed(service, offset, projections),
        "current": projections,
        "offset": offset,
        "priorities": _priorities(service.config),
    }


async def log_page(request: Request) -> Response:
    service = _service(request)
    return _templates(request).TemplateResponse(
        request,
        "log.html",
        {
            "nav": "log",
            "theme_attr": _theme_attr(service.config),
            "refresh_available": request.app.state.refresh_fn is not None,
            **_log_context(request),
        },
        headers=NO_STORE_HEADERS,
    )


async def log_feed(request: Request) -> Response:
    """The feed on its own, for the page to swap in when a run finishes.

    The same fragment the page rendered, so a run that has just landed reads
    exactly as it will after a reload.
    """
    return _templates(request).TemplateResponse(
        request,
        "partials/log_feed.html",
        _log_context(request),
        headers=NO_STORE_HEADERS,
    )


# --- the add field ------------------------------------------------------------


def _resolve_payload(result) -> dict[str, object]:
    match result:
        case GitHubRef():
            return {"kind": "github", "display": str(result)}
        case TodoText(text=text):
            return {"kind": "todo", "display": text}
        case RoutingError(code=code, message=message, candidates=candidates):
            if code is RoutingErrorCode.EMPTY_INPUT:
                return {"kind": "empty"}
            return {
                "kind": "error",
                "code": code.value,
                "message": message,
                "candidates": list(candidates),
            }
    return {"kind": "empty"}


async def api_resolve(request: Request) -> Response:
    """What the add field would do with this input. Pure; adds nothing."""
    result = route(request.query_params.get("q", ""), _config(request))
    return JSONResponse(_resolve_payload(result), headers=NO_STORE_HEADERS)


def _record_run(service: Service, start: RunStart, result: object) -> RunRecord:
    """Write the one row for a finished fetch, whatever it came back with.

    A fetch is injected, so what it hands back is read through the one protocol
    and nothing else; a result that answers nothing is still a run that
    happened, and is recorded as one. The record it returns is how this layer
    then learns whether the fetch succeeded — again through the protocol, never
    off attributes the injected result is not promised to have.
    """
    report = (
        result.run_report()
        if isinstance(result, SuppliesRunReport)
        else RunReport(RunOutcome())
    )
    return finish_run(
        service.store,
        start,
        viewer=report.viewer,
        outcome=report.outcome,
        started_at=report.started_at,
        finished_at=report.finished_at,
    )


def _record_failed_run(service: Service, start: RunStart, message: str) -> RunRecord:
    """A fetch that fell over outside itself is still a run, and says so.

    The collector still holds whatever it had already written, so a run that
    died part way is recorded with the events it did append and renders them.
    """
    return finish_run(service.store, start, outcome=RunOutcome(error=message))


async def _fetch_added(request: Request, ref: GitHubRef) -> str | None:
    """Fetch the one item just added, and say what went wrong if it did not.

    The add has already happened and is not undone by anything here: a failed
    fetch leaves the item tracked, to fill in on the next refresh.

    This contacts GitHub, so it is a run and is recorded as one. The run is
    opened here, after the add: `tool.item_added` is my action, not the fetch's.
    The fetch is handed the run's collector, so the events it writes are the
    ones the Log page shows against it.
    """
    fetch_item_fn = request.app.state.fetch_item_fn
    if fetch_item_fn is None:
        return None
    service = _service(request)
    start = begin_run(service.store, RunKind.ITEM_FETCH)
    try:
        outcome = await fetch_item_fn(ref, start.collector)
    except Exception as exc:  # noqa: BLE001 - the add stands whatever this does
        logger.exception("fetching the added item failed")
        message = f"{type(exc).__name__}: {exc}"
        _record_failed_run(service, start, message)
        return f"added; fetch failed: {message}"
    # Read through the run record, which came through the protocol: a result
    # that answers only `run_report` must not be able to fail this route.
    record = _record_run(service, start, outcome)
    if record.ok:
        return None
    return f"added; fetch failed: {record.outcome.error}"


#: Said when the add worked but the new row cannot appear where I am standing.
HIDDEN_BY_FILTERS = "added; not shown by the current filters"


def _hidden_by_filters(request: Request, item_id: str) -> bool:
    """Whether the item just added falls outside the view the post came from.

    Nothing else would say so: the row arrives over SSE, and a row that does not
    match this page is simply never sent.
    """
    service = _service(request)
    projection = service.projection(item_id)
    if projection is None:
        return False
    view = parse_view(QueryParams(urlencode(_referer_pairs(request))))
    return not service.matches(projection, view.filters)


async def add_item(request: Request) -> Response:
    service = _service(request)
    form = await request.form()
    text = str(form.get("text", ""))
    result = route(text, service.config)
    payload = _resolve_payload(result)
    fetch_error: str | None = None

    match result:
        case GitHubRef():
            # The add first, and on its own: it can never be lost to a fetch.
            added = service.add_github_item(result)
            fetch_error = await _fetch_added(request, result)
        case TodoText(text=todo):
            added = service.add_manual_item(todo)
        case _:
            if _wants_json(request):
                return JSONResponse(payload, status_code=400)
            # Without JavaScript the field is a plain form post, so the error
            # rides back on the URL and the template puts it under the field:
            # input that took the GitHub branch and did not resolve is an error,
            # never a silent downgrade to a TODO. An empty field is not one.
            feedback = (
                [("add_error", str(payload["message"])), ("add_text", text)]
                if payload.get("kind") == "error"
                else []
            )
            return RedirectResponse(_back(request, feedback), status_code=303)

    note = (
        HIDDEN_BY_FILTERS
        if fetch_error is None and _hidden_by_filters(request, added.item_id)
        else None
    )

    # The item is on the list either way, so this is a success carrying a
    # complaint: the field says the fetch fell short, and does not hold the
    # text back for a retry that would add the item a second time.
    if _wants_json(request):
        if fetch_error is not None:
            payload["add_error"] = fetch_error
        if note is not None:
            payload["add_note"] = note
        return JSONResponse(payload)
    feedback = [
        (name, value)
        for name, value in (("add_error", fetch_error), ("add_note", note))
        if value is not None
    ]
    return RedirectResponse(_back(request, feedback), status_code=303)


#: Carried back to the add field after a post; never part of a view.
ADD_FEEDBACK_PARAMS = ("add_error", "add_note", "add_text")


def _referer_pairs(request: Request) -> list[tuple[str, str]]:
    """The view the post came from, read off the referer with feedback stripped.

    The add form posts to `/add` with no query string of its own, so this is the
    only place the filters I was looking at can be recovered.
    """
    referer = request.headers.get("referer", "")
    return [
        pair
        for pair in parse_qsl(urlsplit(referer).query)
        if pair[0] not in ADD_FEEDBACK_PARAMS
    ]


def _back(request: Request, extra: Sequence[tuple[str, str]] = ()) -> str:
    """The list page the post came from, filters and all. The path is always the list."""
    query = urlencode([*_referer_pairs(request), *extra])
    return f"/?{query}" if query else "/"


# --- row actions --------------------------------------------------------------


async def item_done(request: Request) -> Response:
    form = await request.form()
    try:
        _service(request).mark_done(_item_id(request, form))
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


async def item_reactivate(request: Request) -> Response:
    form = await request.form()
    try:
        _service(request).make_active(_item_id(request, form))
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


async def item_priority(request: Request) -> Response:
    """Move an item to a level, named by identifier.

    Only a configured level may be chosen: the log accepts any identifier, but
    an unconfigured one would put the item somewhere nothing can reach.
    """
    service = _service(request)
    form = await request.form()
    priority = str(form.get("priority", "")).strip()
    levels = _priorities(service.config).levels
    if not any(level.id == priority for level in levels):
        return JSONResponse({"error": "unknown priority"}, status_code=400)
    try:
        service.set_priority(_item_id(request, form), priority)
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


class _PickError(Exception):
    """A time menu that named nothing usable. Carries what to answer with."""

    def response(self) -> Response:
        return JSONResponse({"error": str(self)}, status_code=400)


def _picked_wake(
    form: FormData, service: Service, noun: str
) -> tuple[datetime | None, SnoozePreset | None]:
    """The instant a time menu picked: an explicit date and time, or a preset.

    Exactly one of the pair comes back. The preset is resolved by the caller, at
    click time, so editing the list never moves anything already scheduled.
    """
    raw_at = str(form.get("at", "")).strip()
    if raw_at:
        try:
            wake_at = resolve_explicit(datetime.fromisoformat(raw_at))
        except ValueError as exc:
            raise _PickError(str(exc)) from exc
        if wake_at <= service.now():
            raise _PickError(f"the {noun} must be in the future")
        return wake_at, None

    raw_preset = form.get("preset")
    if raw_preset is None:
        raise _PickError(f"no {noun} given")
    presets = service.snooze_presets
    try:
        index = int(str(raw_preset))
    except ValueError as exc:
        raise _PickError("no such preset") from exc
    if not 0 <= index < len(presets):
        raise _PickError("no such preset")
    return None, presets[index]


async def item_snooze(request: Request) -> Response:
    """Snooze by preset index, or to an explicitly picked local date and time."""
    service = _service(request)
    form = await request.form()
    item_id = _item_id(request, form)
    try:
        wake_at, preset = _picked_wake(form, service, "wake time")
        if wake_at is not None:
            service.snooze(item_id, wake_at)
        else:
            service.snooze_with_preset(item_id, preset)
    except _PickError as exc:
        return exc.response()
    except KeyError:
        return Response(status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    request.app.state.snooze_poke.set()
    return Response(status_code=204)


async def item_remind(request: Request) -> Response:
    """Schedule a return, by preset index or an explicitly picked date and time.

    `also_snooze` applies both: quiet until the instant, a guaranteed return at it.
    """
    service = _service(request)
    form = await request.form()
    item_id = _item_id(request, form)
    also_snooze = bool(str(form.get("also_snooze", "")).strip())
    try:
        wake_at, preset = _picked_wake(form, service, "reminder time")
        if wake_at is not None:
            service.set_reminder(item_id, wake_at, also_snooze=also_snooze)
        else:
            service.set_reminder_with_preset(
                item_id, preset, also_snooze=also_snooze
            )
    except _PickError as exc:
        return exc.response()
    except KeyError:
        return Response(status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    # A reminder nearer than the pending wake is missed unless the timer re-arms.
    request.app.state.snooze_poke.set()
    return Response(status_code=204)


async def item_cancel_reminder(request: Request) -> Response:
    form = await request.form()
    try:
        _service(request).cancel_reminder(_item_id(request, form))
    except KeyError:
        return Response(status_code=404)
    request.app.state.snooze_poke.set()
    return Response(status_code=204)


async def item_history(request: Request) -> Response:
    service = _service(request)
    item_id = _item_id(request)
    projection = service.projection(item_id)
    if projection is None:
        return Response(status_code=404)
    return _templates(request).TemplateResponse(
        request,
        "partials/history_modal.html",
        {
            "item": projection,
            "events": service.history(item_id),
            "now": service.now(),
            "priorities": _priorities(service.config),
        },
        headers=NO_STORE_HEADERS,
    )


async def item_modal(request: Request) -> Response:
    service = _service(request)
    projection = service.projection(_item_id(request))
    if projection is None:
        return Response(status_code=404)
    return _templates(request).TemplateResponse(
        request,
        "partials/item_modal.html",
        {
            "item": projection,
            "now": service.now(),
            "presets": service.snooze_presets,
            "priorities": _priorities(service.config),
        },
        headers=NO_STORE_HEADERS,
    )


# --- refresh ------------------------------------------------------------------


async def start_refresh(request: Request) -> Response:
    """Kick a refresh and return at once. Progress arrives over SSE."""
    refresh_fn = request.app.state.refresh_fn
    if refresh_fn is None:
        return JSONResponse(
            {"status": "unavailable", "detail": "refresh is not wired up"},
            status_code=503,
        )
    running = request.app.state.refresh_task
    if running is not None and not running.done():
        return JSONResponse(
            {"status": "already_running", "detail": "a refresh is already running"},
            status_code=409,
        )
    request.app.state.refresh_task = asyncio.create_task(
        _run_refresh(request.app, refresh_fn), name="refresh"
    )
    return JSONResponse({"status": "started"})


async def _run_refresh(app, refresh_fn) -> None:
    """Run the refresh and record it, whatever it did.

    The run is opened here and its collector handed to the refresh, so the row
    names the events this refresh wrote and no others — not an action I took
    while it ran, not a timer that fired underneath it, and not a single-item
    fetch running beside it. A refresh that raised outside itself is recorded
    with its error and with whatever it had already written: a gap in the Log
    would be indistinguishable from a refresh nobody pressed.

    A cancelled refresh is the one that writes no row. It is what shutdown does,
    and the store is going away with it.
    """
    service = app.state.service
    start = begin_run(service.store, RunKind.REFRESH)
    try:
        result = await refresh_fn(start.collector)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("refresh failed")
        message = f"{type(exc).__name__}: {exc}"
        _record_failed_run(service, start, message)
        bus = service.bus
        if bus is not None:
            bus.publish(
                Message(
                    topic=TOPIC_REFRESH,
                    payload={
                        "type": "refresh_error",
                        "source": None,
                        "detail": message,
                        "count": None,
                        "rate_limit": None,
                        "at": utcnow().isoformat(),
                    },
                )
            )
        return
    _record_run(service, start, result)


# --- settings -----------------------------------------------------------------


def _settings_redirect(
    error: str | None = None,
    add_kind: RepoKind | None = None,
    *,
    repo_error: str | None = None,
    repo_warning: str | None = None,
    add_name: str | None = None,
    add_default: bool = False,
) -> Response:
    pairs = [
        (name, value)
        for name, value in (
            ("error", error),
            ("repo_error", repo_error),
            ("repo_warning", repo_warning),
            ("add_name", add_name),
            ("add_kind", add_kind.value if add_kind else None),
            ("add_default", "1" if add_default else None),
        )
        if value
    ]
    query = urlencode(pairs)
    target = f"/settings?{query}" if query else "/settings"
    return RedirectResponse(target, status_code=303)


def _persist(request: Request) -> str | None:
    """Write the document back and re-read it into the service.

    The same path a hand edit takes: tomlkit writes the document it parsed, so
    comments and unknown keys survive.

    A write that failed drops the edited document and re-reads the file, so the
    running app can never serve a setting the file does not hold.
    """
    config = _config(request)
    try:
        config.save()
    except (ConfigError, OSError) as exc:
        _discard_edit(request, config)
        return str(exc)
    _service(request).reload_config(config)
    return None


def _discard_edit(request: Request, edited: Config) -> None:
    if edited.path is None:
        return
    try:
        _service(request).reload_config(Config.load(edited.path))
    except ConfigError:
        logger.exception("could not re-read the configuration after a failed write")


async def set_theme(request: Request) -> Response:
    form = await request.form()
    try:
        _config(request).set_theme(str(form.get("theme", "")))
    except ValueError:
        return _settings_redirect("unknown theme")
    return _settings_redirect(_persist(request))


async def set_log_settings(request: Request) -> Response:
    """Set how close two of my actions must be to read as one Log entry."""
    form = await request.form()
    try:
        _config(request).set_log_cluster_window(
            int(str(form.get("cluster_window_minutes", "")).strip() or 0)
        )
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


def _split_full_name(raw: str) -> tuple[str, str] | None:
    owner, _, name = raw.strip().partition("/")
    if not owner or not name or "/" in name:
        return None
    return owner, name


async def _check_repository(request: Request, owner: str, name: str):
    """Ask the injected checker whether the repository is there.

    Returns `(owner, name, warning)` to add with, or None to reject the add.
    Nothing wired up — tests, an offline build — behaves like an unreachable
    check that accepts, without the warning noise.
    """
    check_repo_fn = request.app.state.check_repo_fn
    if check_repo_fn is None:
        return owner, name, None
    try:
        result = await check_repo_fn(owner, name)
    except Exception as exc:  # noqa: BLE001 - a checker that fell over says nothing
        logger.exception("the repository check failed")
        return owner, name, _unverified(owner, name, f"{type(exc).__name__}: {exc}")
    if result.not_found:
        return None
    if result.unreachable:
        # GitHub not answering is no evidence the repository is missing.
        return owner, name, _unverified(owner, name, result.error)
    spelled = _split_full_name(result.name_with_owner or "")
    return (*(spelled or (owner, name)), None)


def _unverified(owner: str, name: str, detail: str | None) -> str:
    return f"could not verify {owner}/{name}: {detail or 'unknown error'} — added unverified"


async def add_repository(request: Request) -> Response:
    """Add one repository, and hand the kind back to the form that chose it.

    The picker rides on the redirect rather than in the browser: adding a run
    of exclusive repos should not mean re-picking the kind every time.

    The existence check runs first, so a repository GitHub has never heard of
    never reaches the file. It is one targeted query and the only thing this
    route contacts.
    """
    form = await request.form()
    kind = _add_kind(str(form.get("kind", "")))
    typed = str(form.get("full_name", ""))
    make_default = bool(form.get("make_default"))

    def reject(message: str) -> Response:
        return _settings_redirect(
            add_kind=kind,
            repo_error=message,
            add_name=typed.strip(),
            add_default=make_default,
        )

    parts = _split_full_name(typed)
    if parts is None:
        return reject("a repository is owner/name")

    checked = await _check_repository(request, *parts)
    if checked is None:
        return reject(f"{parts[0]}/{parts[1]} not found on GitHub")
    owner, name, warning = checked

    try:
        _config(request).add_repository(owner, name, kind, make_default=make_default)
    except (ConfigError, ValueError) as exc:
        return reject(str(exc))
    return _settings_redirect(_persist(request), kind, repo_warning=warning)


async def _repository_route(request: Request, apply) -> Response:
    """The shape the per-row repository forms share: read owner/name, apply, redirect.

    `add_kind` rides the round trip because the page this redirects to includes
    the add form; dropping it would silently reset a picker I had set.
    """
    form = await request.form()
    add_kind = _add_kind(str(form.get("add_kind", "")))
    parts = _split_full_name(str(form.get("full_name", "")))
    if parts is None:
        return _settings_redirect("a repository is owner/name", add_kind)
    try:
        apply(_config(request), form, *parts)
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc), add_kind)
    return _settings_redirect(_persist(request), add_kind)


async def remove_repository(request: Request) -> Response:
    return await _repository_route(
        request,
        lambda config, form, owner, name: config.remove_repository(owner, name),
    )


async def set_repository_kind(request: Request) -> Response:
    return await _repository_route(
        request,
        lambda config, form, owner, name: config.set_repository_kind(
            owner, name, str(form.get("kind", ""))
        ),
    )


async def set_default_repository(request: Request) -> Response:
    return await _repository_route(
        request,
        lambda config, form, owner, name: config.set_default_repository(owner, name),
    )


def _preset_from_form(form: FormData, index: int) -> SnoozePreset | None:
    label = str(form.get(f"p{index}_label", "")).strip()
    if not label or form.get(f"p{index}_remove"):
        return None
    kind = str(form.get(f"p{index}_kind", "offset"))
    if kind == "offset":
        return OffsetPreset(
            label=label,
            amount=int(str(form.get(f"p{index}_amount", "1")) or 1),
            unit=OffsetUnit(str(form.get(f"p{index}_unit", "days"))),
        )
    raw_time = str(form.get(f"p{index}_time", "")).strip()
    return NamedDayPreset(
        label=label,
        weekday=Weekday.parse(str(form.get(f"p{index}_weekday", "monday"))),
        at_time=parse_time_of_day(raw_time) if raw_time else None,
    )


async def save_snooze_settings(request: Request) -> Response:
    """Rewrite the preset list from the editor: add, remove, rename, reorder."""
    form = await request.form()
    config = _config(request)
    try:
        count = int(str(form.get("count", "0")))
        rows: list[tuple[int, int, SnoozePreset]] = []
        for index in range(count):
            preset = _preset_from_form(form, index)
            if preset is None:
                continue
            order = int(str(form.get(f"p{index}_order", index + 1)) or index + 1)
            rows.append((order, index, preset))
        rows.sort(key=lambda row: (row[0], row[1]))
        config.set_snooze_presets([row[2] for row in rows])
        wake_time = str(form.get("default_wake_time", "")).strip()
        if wake_time:
            config.set_default_wake_time(wake_time)
    except (ValueError, KeyError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


# --- priority levels ----------------------------------------------------------


def _colour(raw: object, fallback: str) -> str:
    """The colour a form field carried, or the one already stored.

    A colour input hands back `#rrggbb`; a hand-written `var(--fgColor-accent)`
    comes back from a text input exactly as it went in, so an untouched value
    round-trips. Anything that is not a colour at all is refused and the stored
    value stands: this ends up in a `style` attribute, and a value carrying `;`
    or `url(` would be writing CSS rather than naming a colour.
    """
    text = str(raw or "").strip()
    if not text:
        return fallback
    return text if is_colour(text) else fallback


async def save_priority_levels(request: Request) -> Response:
    """Rewrite the level table: rename, recolour, and set the default and bot levels.

    Identifiers are carried in hidden fields and never rewritten, which is what
    makes a rename instant everywhere — every event naming the level keeps
    naming it. Order and membership are not touched here; the up/down, add and
    remove controls own those.
    """
    form = await request.form()
    config = _config(request)
    try:
        levels = _priorities(config).levels
        rewritten: list[PriorityLevel] = []
        for level in levels:
            name = str(form.get(f"name_{level.id}", "")).strip()
            rewritten.append(
                PriorityLevel(
                    id=level.id,
                    name=name or level.name,
                    color=_colour(form.get(f"color_{level.id}"), level.color),
                )
            )
        config.set_priority_levels(rewritten)

        default = str(form.get("default", "")).strip()
        if default:
            config.set_default_priority(default)
        config.set_bot_priority(str(form.get("bot", "")).strip() or None)
        config.set_bot_logins(
            part.strip()
            for part in str(form.get("bot_logins", "")).replace("\n", ",").split(",")
        )
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def add_priority_level(request: Request) -> Response:
    """Append a level. Its identifier is derived from the name, once."""
    form = await request.form()
    name = str(form.get("name", "")).strip()
    if not name:
        return _settings_redirect("a priority level needs a name")
    try:
        _config(request).add_priority_level(
            name,
            _colour(form.get("color"), DEFAULT_PRIORITY_SCHEME.levels[0].color),
        )
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def move_priority_level(request: Request) -> Response:
    """Shift one level one place up or down. The order is the sort order."""
    form = await request.form()
    level_id = str(form.get("id", "")).strip()
    offset = -1 if str(form.get("direction", "")).strip() == "up" else 1
    try:
        _config(request).move_priority_level(level_id, offset)
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


async def confirm_remove_priority_level(request: Request) -> Response:
    """The are-you-sure, naming the level, what points at it, and what follows.

    Counted from the log, not guessed: removing a level is safe — nothing is
    rewritten and those items read as the default — but how many there are is
    the thing worth knowing before pressing it.

    Everything named here is the configuration *after* the removal. Removing the
    default hands the flag on, and removing the bot level leaves no bot level;
    naming the level being deleted as where the items will land, or saying
    nothing about either flag, would be telling me the opposite of what happens.
    """
    service = _service(request)
    level_id = request.query_params.get("id", "").strip()
    scheme = _priorities(service.config)
    level = next((lvl for lvl in scheme.levels if lvl.id == level_id), None)
    if level is None:
        return Response(status_code=404)
    affected = sum(
        1 for projection in service.projections() if projection.priority == level_id
    )
    remaining = [lvl for lvl in scheme.levels if lvl.id != level_id]
    removing_default = scheme.default.id == level_id
    next_default = remaining[0] if removing_default and remaining else scheme.default
    return _templates(request).TemplateResponse(
        request,
        "partials/priority_remove_modal.html",
        {
            "level": level,
            "affected": affected,
            # Where the items actually land, which is never the level going away.
            "default_level": next_default if remaining else None,
            "removing_default": removing_default,
            "removing_bot": scheme.bot is not None and scheme.bot.id == level_id,
            "is_last": not remaining,
        },
        headers=NO_STORE_HEADERS,
    )


async def remove_priority_level(request: Request) -> Response:
    form = await request.form()
    try:
        _config(request).remove_priority_level(str(form.get("id", "")).strip())
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc))
    return _settings_redirect(_persist(request))


# --- table --------------------------------------------------------------------


def build_routes() -> list:
    return [
        Route("/", index),
        Route("/list", list_fragment),
        Route("/log", log_page),
        Route("/log/feed", log_feed),
        Route("/settings", settings_page),
        Route("/events", events_endpoint),
        Route("/api/resolve", api_resolve),
        Route("/add", add_item, methods=["POST"]),
        Route("/items/history", item_history),
        Route("/items/modal", item_modal),
        Route("/items/done", item_done, methods=["POST"]),
        Route("/items/reactivate", item_reactivate, methods=["POST"]),
        Route("/items/priority", item_priority, methods=["POST"]),
        Route("/items/snooze", item_snooze, methods=["POST"]),
        Route("/items/remind", item_remind, methods=["POST"]),
        Route("/items/remind/cancel", item_cancel_reminder, methods=["POST"]),
        Route("/refresh", start_refresh, methods=["POST"]),
        Route("/settings/theme", set_theme, methods=["POST"]),
        Route("/settings/repositories/add", add_repository, methods=["POST"]),
        Route("/settings/repositories/remove", remove_repository, methods=["POST"]),
        Route("/settings/repositories/kind", set_repository_kind, methods=["POST"]),
        Route(
            "/settings/repositories/default", set_default_repository, methods=["POST"]
        ),
        Route("/settings/snooze", save_snooze_settings, methods=["POST"]),
        Route("/settings/log", set_log_settings, methods=["POST"]),
        Route("/settings/priorities", save_priority_levels, methods=["POST"]),
        Route("/settings/priorities/add", add_priority_level, methods=["POST"]),
        Route("/settings/priorities/move", move_priority_level, methods=["POST"]),
        Route("/settings/priorities/confirm-remove", confirm_remove_priority_level),
        Route("/settings/priorities/remove", remove_priority_level, methods=["POST"]),
        Mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]
