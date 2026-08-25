"""The Jinja environment: one place where templates learn what they may call.

Templates get formatting helpers and the domain enums, and nothing that can
write. Every mutation goes through a route.
"""

from __future__ import annotations

from pathlib import Path

from markupsafe import Markup
from starlette.requests import Request
from starlette.templating import Jinja2Templates

from ..config import (
    DEFAULT_DASHBOARD_TIERS,
    DEFAULT_PRIORITY_SCHEME,
    is_hex_colour,
)
from ..events import (
    ItemState,
    ItemType,
    RepoKind,
    ReviewDecision,
)
from ..evaluate import REASON_ORDER, Projection
from ..github.fetch_state import FetchState, held_search_backfills
from ..github.sources import SEARCH_SOURCES
from ..insights.engine import PERCENTILES, Side
from ..insights.models import PrState, Rule
from ..lengths import LENGTH_PATTERN, length_text
from ..logbook import ClusterClass
from ..service import (
    EXTERNAL_REPOSITORY_BUCKET,
    TODO_REPOSITORY_BUCKET,
    GroupKey,
    ReminderFilter,
    SnoozeFilter,
    SortKey,
)
from ..storage import NO_REPOSITORY_LABEL, format_size
from . import display, insights_urlstate, urlstate
from .insights_urlstate import InsightsView
from .urlstate import View

__all__ = ["TEMPLATES_DIR", "build_templates", "render_row"]

TEMPLATES_DIR = Path(__file__).parent / "templates"


def _icon(name: str, css: str = "") -> Markup:
    paths = display.ICONS.get(name, display.ICONS["unknown"])
    classes = " ".join(part for part in ("icon", css) if part)
    return Markup(
        f'<svg class="{classes}" viewBox="0 0 16 16" aria-hidden="true">{paths}</svg>'
    )


def _hidden_inputs(view: View, exclude: tuple[str, ...] = ()) -> Markup:
    """The current view as hidden form fields, so a GET form keeps the rest."""
    out = []
    for name, value in urlstate.view_to_params(view):
        if name in exclude:
            continue
        out.append(
            Markup('<input type="hidden" name="{}" value="{}">').format(name, value)
        )
    return Markup("").join(out)


def _insights_hidden_inputs(
    view: InsightsView, exclude: tuple[str, ...] = ()
) -> Markup:
    """The insights view as hidden form fields, so its GET form keeps the rest."""
    out = []
    for name, value in insights_urlstate.insights_to_params(view):
        if name in exclude:
            continue
        out.append(
            Markup('<input type="hidden" name="{}" value="{}">').format(name, value)
        )
    return Markup("").join(out)


def _shared_chrome(request: Request) -> dict[str, object]:
    """What the top bar needs, on every page, without any page passing it.

    The stored rate-limit reading is one of those things: it has to be on the
    page as it loads and not only while a stream is running. So is a search
    that is reading older matches, because that one is a state the whole app is
    in. Both are local `SELECT`s; nothing here contacts GitHub.
    """
    service = getattr(request.app.state, "service", None)
    if service is None:
        return {}
    observation = service.store.rate_limit_observation()
    return {
        "rate_limit": observation,
        "rate_limit_text": display.rate_limit_label(observation, service.now()),
        "search_backfill_note": display.search_backfill_note(
            held_search_backfills(FetchState(service.store), SEARCH_SOURCES)
        ),
    }


def build_templates() -> Jinja2Templates:
    templates = Jinja2Templates(
        directory=str(TEMPLATES_DIR), context_processors=[_shared_chrome]
    )
    env = templates.env
    env.trim_blocks = True
    env.lstrip_blocks = True
    env.globals.update(
        # formatting
        icon=_icon,
        format_size=format_size,
        format_waiting=display.format_waiting,
        wait_style=display.wait_style,
        format_when=display.format_when,
        format_stamp=display.format_stamp,
        local_form_value=display.local_form_value,
        reason_label=display.reason_label,
        reason_class=display.reason_class,
        reminder_filter_label=display.reminder_filter_label,
        priority_style=display.priority_style,
        is_hex_colour=is_hex_colour,
        collapse_key=display.collapse_key,
        icon_for=display.icon_for,
        item_reference=display.item_reference,
        item_repository_filter=display.item_repository_filter,
        item_title=display.item_title,
        item_href=display.item_href,
        item_anchor=display.item_anchor,
        item_list_href=display.item_list_href,
        item_type_label=display.item_type_label,
        group_descriptor=display.group_descriptor,
        sort_key_string=display.sort_key_string,
        sort_descending=display.sort_descending,
        history_line=display.history_line,
        repo_kind_label=display.repo_kind_label,
        # the log page
        day_label=display.day_label,
        run_label=display.run_label,
        run_headline=display.run_headline,
        run_foot=display.run_foot,
        source_line=display.source_line,
        source_class=display.source_class,
        change_group_title=display.change_group_title,
        change_detail=display.change_detail,
        change_detail_class=display.change_detail_class,
        cluster_title=display.cluster_title,
        cluster_when=display.cluster_when,
        cluster_summary=display.cluster_summary,
        cluster_verb=display.cluster_verb,
        # the insights page
        format_days=display.format_days,
        insights_state_label=display.insights_state_label,
        insights_states_label=display.insights_states_label,
        insights_wait_style=display.insights_wait_style,
        legend_name=display.legend_name,
        utc_date=display.utc_date,
        utc_stamp=display.utc_stamp,
        total_days=display.total_days,
        write_class=display.write_class,
        avatar_url=display.avatar_url,
        length_text=length_text,
        LENGTH_PATTERN=LENGTH_PATTERN,
        # url state
        toggle_query=urlstate.toggle_query,
        set_query=urlstate.set_query,
        clear_query=urlstate.clear_query,
        hidden_inputs=_hidden_inputs,
        insights_set_query=insights_urlstate.insights_set_query,
        insights_toggle_query=insights_urlstate.insights_toggle_query,
        insights_shortcut_query=insights_urlstate.insights_shortcut_query,
        insights_shortcut_active=insights_urlstate.insights_shortcut_active,
        insights_hidden_inputs=_insights_hidden_inputs,
        # domain vocabulary
        ItemState=ItemState,
        ItemType=ItemType,
        RepoKind=RepoKind,
        ReviewDecision=ReviewDecision,
        ReminderFilter=ReminderFilter,
        SnoozeFilter=SnoozeFilter,
        SortKey=SortKey,
        GroupKey=GroupKey,
        ClusterClass=ClusterClass,
        Rule=Rule,
        Side=Side,
        PrState=PrState,
        StateFilter=insights_urlstate.StateFilter,
        WriteFilter=insights_urlstate.WriteFilter,
        InsightsSort=insights_urlstate.InsightsSort,
        ChartScale=insights_urlstate.ChartScale,
        UNASSIGNED=insights_urlstate.UNASSIGNED,
        PERCENTILES=PERCENTILES,
        INSIGHTS_STATES=insights_urlstate.INSIGHTS_STATES,
        INSIGHTS_RANGE_WINDOWS=insights_urlstate.INSIGHTS_RANGE_WINDOWS,
        REASON_ORDER=REASON_ORDER,
        EXTERNAL_REPOSITORY_BUCKET=EXTERNAL_REPOSITORY_BUCKET,
        TODO_REPOSITORY_BUCKET=TODO_REPOSITORY_BUCKET,
        NO_REPOSITORY_LABEL=NO_REPOSITORY_LABEL,
    )
    return templates


#: The one row fragment. The list page and the SSE stream must render the same
#: markup, or a live update would not match the row it replaces.
ROW_TEMPLATE = "partials/row.html"


def render_row(
    templates: Jinja2Templates,
    projection: Projection,
    view: View,
    now,
    presets=(),
    priorities=DEFAULT_PRIORITY_SCHEME,
    wait_tiers=DEFAULT_DASHBOARD_TIERS,
) -> str:
    """Render one row outside a request, for the SSE stream."""
    return templates.get_template(ROW_TEMPLATE).render(
        item=projection,
        view=view,
        now=now,
        presets=presets,
        priorities=priorities,
        wait_tiers=wait_tiers,
    )
