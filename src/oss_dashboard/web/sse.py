"""The one SSE stream. Everything the page updates itself with comes down it.

Each connection carries the filters that were in the URL when it opened, so the
server can say whether a changed item still belongs on that page. Every message
means "re-render this item"; nothing is ever an increment.

A message dropped by an overrun queue is the exception: the one that says a row
no longer matches has no later message to correct it, so the row would sit there
until a reload. A connection that has lost anything gets a `stale` event instead,
and the page reloads itself.

An erase sends the same event, for the same reason: no per-row message can carry
a page from what it is showing to a store with nothing in it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from sse_starlette.sse import EventSourceResponse
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

from ..bus import Bus, Subscription
from ..evaluate import Projection
from ..service import TOPIC_ITEM, TOPIC_REFRESH, TOPIC_STALE, Service
from . import display
from .templating import render_row
from .urlstate import View, parse_view

__all__ = ["event_stream", "events_endpoint", "item_message", "open_stream"]

logger = logging.getLogger(__name__)

#: Seconds between keep-alive comments.
PING_SECONDS = 15


def item_message(
    templates, service: Service, projection: Projection, view: View, now
) -> dict[str, Any]:
    """The `item` event's payload for one projection under one connection's view.

    `match` false means the row no longer belongs on that page; the browser
    removes it. There is no separate delete event, because an item is never
    deleted — it only stops matching.
    """
    matched = service.matches(projection, view.filters, now)
    payload: dict[str, Any] = {
        "item_id": projection.item_id,
        "match": matched,
    }
    if matched:
        priorities = service.priorities
        group = display.group_descriptor(projection, view.group, priorities)
        payload["html"] = render_row(
            templates,
            projection,
            view,
            now,
            presets=service.snooze_presets,
            priorities=priorities,
            wait_tiers=service.wait_tiers,
        )
        payload["group"] = {
            "key": group.key,
            "label": group.label,
            "sort": group.sort,
        }
        payload["sort"] = display.sort_key_string(projection, view.sort, priorities)
    return payload


async def event_stream(
    templates, service: Service, subscription: Subscription, view: View
) -> AsyncIterator[dict[str, str]]:
    """Turn one subscription into the frames of one connection's event stream."""
    try:
        async for message in subscription:
            if subscription.take_dropped():
                # Something this connection needed to hear was thrown away.
                # There is no way to say which row, so the page starts over.
                yield {"event": "stale", "data": "{}"}
            if message.topic == TOPIC_ITEM:
                payload = item_message(
                    templates, service, message.payload, view, service.now()
                )
                yield {"event": "item", "data": json.dumps(payload)}
            elif message.topic == TOPIC_REFRESH:
                yield {
                    "event": "refresh",
                    "data": json.dumps(message.payload, default=str),
                }
            elif message.topic == TOPIC_STALE:
                yield {"event": "stale", "data": "{}"}
    finally:
        # Without this a reload leaks a subscription per connection and the
        # bus fans out to queues nobody drains.
        subscription.close()


async def open_stream(
    templates, service: Service, bus: Bus, view: View
) -> AsyncIterator[dict[str, str]]:
    """Subscribe when the response starts reading, not when the route returns.

    A response nobody ever iterates — a client that aborts during the handshake —
    would otherwise leave a subscription attached to the bus for good.
    """
    subscription = bus.subscribe([TOPIC_ITEM, TOPIC_REFRESH, TOPIC_STALE])
    stream = event_stream(templates, service, subscription, view)
    try:
        async for frame in stream:
            yield frame
    finally:
        await stream.aclose()


async def events_endpoint(request: Request) -> Response:
    service: Service = request.app.state.service
    templates = request.app.state.templates
    bus = service.bus
    if bus is None:
        return PlainTextResponse("no event bus is attached", status_code=503)

    return EventSourceResponse(
        open_stream(templates, service, bus, parse_view(request.query_params)),
        ping=PING_SECONDS,
        shutdown_event=getattr(request.app.state, "shutdown_event", None),
    )
