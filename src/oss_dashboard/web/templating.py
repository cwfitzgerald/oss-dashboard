"""The Jinja environment: one place where templates learn what they may call.

Templates get formatting helpers and the domain enums, and nothing that can
write. Every mutation goes through a route.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlencode

from markupsafe import Markup
from starlette.templating import Jinja2Templates

from ..events import (
    PRIORITY_ORDER,
    AttentionReason,
    ItemState,
    ItemType,
    Priority,
    RepoKind,
)
from ..evaluate import REASON_ORDER, Projection
from ..service import (
    EXTERNAL_REPOSITORY_BUCKET,
    TODO_REPOSITORY_BUCKET,
    WAITING_THRESHOLDS,
    GroupKey,
    SnoozeFilter,
    SortKey,
)
from . import display, urlstate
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


def build_templates() -> Jinja2Templates:
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    env = templates.env
    env.trim_blocks = True
    env.lstrip_blocks = True
    env.globals.update(
        # formatting
        icon=_icon,
        format_waiting=display.format_waiting,
        waiting_tier=display.waiting_tier,
        format_when=display.format_when,
        local_form_value=display.local_form_value,
        reason_label=display.reason_label,
        reason_class=display.reason_class,
        priority_label=display.priority_label,
        priority_class=display.priority_class,
        icon_for=display.icon_for,
        item_reference=display.item_reference,
        item_title=display.item_title,
        item_href=display.item_href,
        group_descriptor=display.group_descriptor,
        sort_key_string=display.sort_key_string,
        sort_descending=display.sort_descending,
        history_line=display.history_line,
        state_label=display.state_label,
        repo_kind_label=display.repo_kind_label,
        # url state
        toggle_query=urlstate.toggle_query,
        set_query=urlstate.set_query,
        view_query=urlstate.view_query,
        hidden_inputs=_hidden_inputs,
        urlencode=urlencode,
        # domain vocabulary
        Priority=Priority,
        ItemState=ItemState,
        ItemType=ItemType,
        RepoKind=RepoKind,
        AttentionReason=AttentionReason,
        SnoozeFilter=SnoozeFilter,
        SortKey=SortKey,
        GroupKey=GroupKey,
        REASON_ORDER=REASON_ORDER,
        PRIORITY_ORDER=PRIORITY_ORDER,
        PRIORITY_CHOICES=display.PRIORITY_CHOICES,
        WAITING_THRESHOLDS=WAITING_THRESHOLDS,
        EXTERNAL_REPOSITORY_BUCKET=EXTERNAL_REPOSITORY_BUCKET,
        TODO_REPOSITORY_BUCKET=TODO_REPOSITORY_BUCKET,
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
) -> str:
    """Render one row outside a request, for the SSE stream."""
    return templates.get_template(ROW_TEMPLATE).render(
        item=projection, view=view, now=now, presets=presets
    )
