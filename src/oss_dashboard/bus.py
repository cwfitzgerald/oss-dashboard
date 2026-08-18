"""In-process asyncio pub/sub.

Fan-out to every subscriber, non-blocking for the publisher, and safe against a
subscriber that goes away mid-stream. Later used to carry item updates and
refresh progress to SSE connections; there is no SSE code here.

A slow subscriber loses its oldest messages rather than stalling the publisher.
Each subscription counts what it lost, because a drop is not free: the message
that would have taken a row off a filtered page is gone for good, so a consumer
that has dropped anything has to say so rather than pretend it is current.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self

__all__ = ["Bus", "Message", "Subscription"]

DEFAULT_QUEUE_SIZE = 256


@dataclass(frozen=True, slots=True)
class Message:
    """One published message. `topic` is what subscribers filter on."""

    topic: str
    payload: Any = None
    meta: dict[str, Any] = field(default_factory=dict)


class Subscription:
    """An async iterator over the messages published since subscribing."""

    def __init__(
        self,
        bus: Bus,
        topics: frozenset[str] | None,
        maxsize: int,
    ) -> None:
        self._bus = bus
        self._topics = topics
        self._queue: asyncio.Queue[Message | None] = asyncio.Queue(maxsize=maxsize)
        self._closed = False
        self.dropped = 0

    @property
    def topics(self) -> frozenset[str] | None:
        """Topics this subscription wants, or None for everything."""
        return self._topics

    @property
    def closed(self) -> bool:
        return self._closed

    def take_dropped(self) -> int:
        """How many messages were dropped since the last call, and reset.

        A dropped message is a row this subscriber will never hear about again,
        including one that said "this item no longer belongs on your page". The
        consumer uses this to tell the browser its view is stale.
        """
        count = self.dropped
        self.dropped = 0
        return count

    def wants(self, message: Message) -> bool:
        return self._topics is None or message.topic in self._topics

    def _offer(self, message: Message) -> None:
        if self._closed:
            return
        try:
            self._queue.put_nowait(message)
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:  # pragma: no cover - race with the consumer
                pass
            self.dropped += 1
            try:
                self._queue.put_nowait(message)
            except asyncio.QueueFull:  # pragma: no cover
                pass

    def close(self) -> None:
        """Detach from the bus and end the iterator. Idempotent."""
        if self._closed:
            return
        self._closed = True
        self._bus._detach(self)
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:  # pragma: no cover
            pass

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Message:
        while True:
            message = await self._queue.get()
            if message is None:
                raise StopAsyncIteration
            return message

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class Bus:
    """Fan-out publisher. Publishing never awaits and never blocks."""

    def __init__(self, maxsize: int = DEFAULT_QUEUE_SIZE) -> None:
        self._maxsize = maxsize
        self._subscribers: list[Subscription] = []

    def subscribe(self, topics: Collection[str] | None = None) -> Subscription:
        """Subscribe to `topics`, or to everything when `topics` is None."""
        subscription = Subscription(
            self, frozenset(topics) if topics is not None else None, self._maxsize
        )
        self._subscribers.append(subscription)
        return subscription

    def publish(self, message: Message) -> None:
        for subscription in list(self._subscribers):
            if subscription.closed:
                self._detach(subscription)
                continue
            if subscription.wants(message):
                subscription._offer(message)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def close(self) -> None:
        """End every subscription."""
        for subscription in list(self._subscribers):
            subscription.close()

    def _detach(self, subscription: Subscription) -> None:
        try:
            self._subscribers.remove(subscription)
        except ValueError:
            pass
