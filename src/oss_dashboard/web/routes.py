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

from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..bus import Message
from ..config import Config, ConfigError, Theme
from ..events import Priority, RepoKind, utcnow
from ..routing import GitHubRef, RoutingError, RoutingErrorCode, TodoText, route
from ..service import TOPIC_REFRESH, Service
from ..snooze import (
    DEFAULT_SNOOZE_PRESETS,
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
from .urlstate import parse_view

__all__ = ["build_routes"]

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

#: The event log can change between one page load and the next click of Back,
#: so a bfcache or history snapshot of the list is never safe to reuse.
NO_STORE_HEADERS = {"Cache-Control": "no-store"}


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


def _presets(config: Config) -> tuple[SnoozePreset, ...]:
    try:
        return config.snooze_presets
    except ConfigError:
        return DEFAULT_SNOOZE_PRESETS


def _repositories(config: Config):
    try:
        return config.repositories
    except ConfigError:
        return ()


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


async def index(request: Request) -> Response:
    service = _service(request)
    config = service.config
    view = parse_view(request.query_params)
    now = service.now()

    matched = service.filter_items(service.projections(now), view.filters, now)
    ordered = service.sort_items(
        matched, view.sort, descending=view.descending, now=now
    )
    groups = service.group_items(ordered, view.group)

    return _templates(request).TemplateResponse(
        request,
        "index.html",
        {
            "view": view,
            "groups": groups,
            "now": now,
            "presets": _presets(config),
            "repositories": _repositories(config),
            "theme_attr": _theme_attr(config),
            "refresh_available": request.app.state.refresh_fn is not None,
            "add_error": request.query_params.get("add_error"),
            "add_text": request.query_params.get("add_text", ""),
        },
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
            "theme": theme,
            "theme_attr": _theme_attr(config),
            "repositories": _repositories(config),
            "presets": _presets(config),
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
    return JSONResponse(_resolve_payload(result))


async def _fetch_added(request: Request, ref: GitHubRef) -> str | None:
    """Fetch the one item just added, and say what went wrong if it did not.

    The add has already happened and is not undone by anything here: a failed
    fetch leaves the item tracked, to fill in on the next refresh.
    """
    fetch_item_fn = request.app.state.fetch_item_fn
    if fetch_item_fn is None:
        return None
    try:
        outcome = await fetch_item_fn(ref)
    except Exception as exc:  # noqa: BLE001 - the add stands whatever this does
        logger.exception("fetching the added item failed")
        return f"added; fetch failed: {type(exc).__name__}: {exc}"
    if outcome is None or outcome.ok:
        return None
    return f"added; fetch failed: {outcome.error}"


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
            service.add_github_item(result)
            fetch_error = await _fetch_added(request, result)
        case TodoText(text=todo):
            service.add_manual_item(todo)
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

    # The item is on the list either way, so this is a success carrying a
    # complaint: the field says the fetch fell short, and does not hold the
    # text back for a retry that would add the item a second time.
    if _wants_json(request):
        if fetch_error is not None:
            payload["add_error"] = fetch_error
        return JSONResponse(payload)
    feedback = [("add_error", fetch_error)] if fetch_error is not None else []
    return RedirectResponse(_back(request, feedback), status_code=303)


#: Carried back to the add field after a failed post; never part of a view.
ADD_FEEDBACK_PARAMS = ("add_error", "add_text")


def _back(request: Request, extra: Sequence[tuple[str, str]] = ()) -> str:
    """The list page the post came from, filters and all.

    The form posts to `/add` with no query string of its own, so the view is
    read off the referer. Only its query survives; the path is always the list.
    """
    referer = request.headers.get("referer", "")
    pairs = [
        pair
        for pair in parse_qsl(urlsplit(referer).query)
        if pair[0] not in ADD_FEEDBACK_PARAMS
    ]
    pairs.extend(extra)
    query = urlencode(pairs)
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
    form = await request.form()
    try:
        priority = Priority(str(form.get("priority", "")))
    except ValueError:
        return JSONResponse({"error": "unknown priority"}, status_code=400)
    try:
        _service(request).set_priority(_item_id(request, form), priority)
    except KeyError:
        return Response(status_code=404)
    return Response(status_code=204)


async def item_snooze(request: Request) -> Response:
    """Snooze by preset index, or to an explicitly picked local date and time.

    The preset is resolved here, at click time, against the configured list.
    """
    service = _service(request)
    form = await request.form()
    item_id = _item_id(request, form)
    raw_preset = form.get("preset")
    raw_at = str(form.get("at", "")).strip()

    try:
        if raw_at:
            wake_at = resolve_explicit(datetime.fromisoformat(raw_at))
            if wake_at <= service.now():
                return JSONResponse(
                    {"error": "the wake time must be in the future"}, status_code=400
                )
            service.snooze(item_id, wake_at)
        elif raw_preset is not None:
            presets = _presets(service.config)
            index = int(str(raw_preset))
            if not 0 <= index < len(presets):
                return JSONResponse({"error": "no such preset"}, status_code=400)
            service.snooze_with_preset(item_id, presets[index])
        else:
            return JSONResponse({"error": "no wake time given"}, status_code=400)
    except KeyError:
        return Response(status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    request.app.state.snooze_poke.set()
    return Response(status_code=204)


async def item_remind(request: Request) -> Response:
    """Schedule a return, by preset index or an explicitly picked date and time.

    `also_snooze` applies both: quiet until the instant, a guaranteed return at
    it. The preset is resolved here, at click time, as a snooze's is.
    """
    service = _service(request)
    form = await request.form()
    item_id = _item_id(request, form)
    raw_preset = form.get("preset")
    raw_at = str(form.get("at", "")).strip()
    also_snooze = bool(str(form.get("also_snooze", "")).strip())

    try:
        if raw_at:
            wake_at = resolve_explicit(datetime.fromisoformat(raw_at))
            if wake_at <= service.now():
                return JSONResponse(
                    {"error": "the reminder time must be in the future"},
                    status_code=400,
                )
            service.set_reminder(item_id, wake_at, also_snooze=also_snooze)
        elif raw_preset is not None:
            presets = _presets(service.config)
            index = int(str(raw_preset))
            if not 0 <= index < len(presets):
                return JSONResponse({"error": "no such preset"}, status_code=400)
            service.set_reminder_with_preset(
                item_id, presets[index], also_snooze=also_snooze
            )
        else:
            return JSONResponse({"error": "no reminder time given"}, status_code=400)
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
        {"item": projection, "events": service.history(item_id), "now": service.now()},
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
            "presets": _presets(service.config),
        },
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
    try:
        await refresh_fn()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("refresh failed")
        bus = app.state.service.bus
        if bus is not None:
            bus.publish(
                Message(
                    topic=TOPIC_REFRESH,
                    payload={
                        "type": "refresh_error",
                        "source": None,
                        "detail": f"{type(exc).__name__}: {exc}",
                        "count": None,
                        "rate_limit": None,
                        "at": utcnow().isoformat(),
                    },
                )
            )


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
    """
    config = _config(request)
    try:
        config.save()
    except ConfigError as exc:
        return str(exc)
    _service(request).reload_config(config)
    return None


async def set_theme(request: Request) -> Response:
    form = await request.form()
    try:
        _config(request).set_theme(str(form.get("theme", "")))
    except ValueError:
        return _settings_redirect("unknown theme")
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
    parts = _split_full_name(typed)
    if parts is None:
        return _settings_redirect(
            add_kind=kind,
            repo_error="a repository is owner/name",
            add_name=typed.strip(),
            add_default=make_default,
        )

    checked = await _check_repository(request, *parts)
    if checked is None:
        return _settings_redirect(
            add_kind=kind,
            repo_error=f"{parts[0]}/{parts[1]} not found on GitHub",
            add_name=typed.strip(),
            add_default=make_default,
        )
    owner, name, warning = checked

    try:
        _config(request).add_repository(owner, name, kind, make_default=make_default)
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(
            add_kind=kind,
            repo_error=str(exc),
            add_name=typed.strip(),
            add_default=make_default,
        )
    return _settings_redirect(
        _persist(request), kind, repo_warning=warning
    )


async def remove_repository(request: Request) -> Response:
    form = await request.form()
    add_kind = _add_kind(str(form.get("add_kind", "")))
    parts = _split_full_name(str(form.get("full_name", "")))
    if parts is None:
        return _settings_redirect("a repository is owner/name", add_kind)
    try:
        _config(request).remove_repository(*parts)
    except ConfigError as exc:
        return _settings_redirect(str(exc), add_kind)
    return _settings_redirect(_persist(request), add_kind)


async def set_repository_kind(request: Request) -> Response:
    """Change one repository's kind, carrying the add form's picker back.

    The page rendered from this redirect includes the add form, so a kind change
    that dropped `add_kind` would silently reset a picker I had set — the row
    form carries the current value so the round trip leaves it where it was.
    """
    form = await request.form()
    add_kind = _add_kind(str(form.get("add_kind", "")))
    parts = _split_full_name(str(form.get("full_name", "")))
    if parts is None:
        return _settings_redirect("a repository is owner/name", add_kind)
    try:
        _config(request).set_repository_kind(*parts, str(form.get("kind", "")))
    except (ConfigError, ValueError) as exc:
        return _settings_redirect(str(exc), add_kind)
    return _settings_redirect(_persist(request), add_kind)


async def set_default_repository(request: Request) -> Response:
    form = await request.form()
    add_kind = _add_kind(str(form.get("add_kind", "")))
    parts = _split_full_name(str(form.get("full_name", "")))
    if parts is None:
        return _settings_redirect("a repository is owner/name", add_kind)
    try:
        _config(request).set_default_repository(*parts)
    except ConfigError as exc:
        return _settings_redirect(str(exc), add_kind)
    return _settings_redirect(_persist(request), add_kind)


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


# --- table --------------------------------------------------------------------


def build_routes() -> list:
    return [
        Route("/", index),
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
        Mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]
