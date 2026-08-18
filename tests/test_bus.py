from __future__ import annotations

import asyncio

from oss_dashboard.bus import Bus, Message


def test_publish_fans_out_to_every_subscriber() -> None:
    async def scenario() -> None:
        bus = Bus()
        first = bus.subscribe()
        second = bus.subscribe()
        bus.publish(Message("item", {"id": 1}))

        assert (await anext(aiter(first))).payload == {"id": 1}
        assert (await anext(aiter(second))).payload == {"id": 1}

    asyncio.run(scenario())


def test_publish_never_blocks_without_a_consumer() -> None:
    async def scenario() -> None:
        bus = Bus(maxsize=4)
        subscription = bus.subscribe()
        for index in range(20):
            bus.publish(Message("item", index))
        assert subscription.dropped == 16
        first = await anext(aiter(subscription))
        assert first.payload == 16  # oldest dropped, newest kept

    asyncio.run(scenario())


def test_topic_filtering() -> None:
    async def scenario() -> None:
        bus = Bus()
        items = bus.subscribe(["item"])
        bus.publish(Message("refresh", "ignored"))
        bus.publish(Message("item", "kept"))
        assert (await anext(aiter(items))).payload == "kept"

    asyncio.run(scenario())


def test_a_closed_subscription_ends_its_iterator_and_detaches() -> None:
    async def scenario() -> None:
        bus = Bus()
        subscription = bus.subscribe()
        assert bus.subscriber_count == 1
        subscription.close()
        assert bus.subscriber_count == 0

        received = [message async for message in subscription]
        assert received == []
        bus.publish(Message("item", "after close"))  # must not raise

    asyncio.run(scenario())


def test_dropping_one_subscriber_does_not_affect_the_others() -> None:
    async def scenario() -> None:
        bus = Bus()
        kept = bus.subscribe()
        dropped = bus.subscribe()
        dropped.close()
        bus.publish(Message("item", "hello"))
        assert (await anext(aiter(kept))).payload == "hello"

    asyncio.run(scenario())


def test_close_ends_every_subscription() -> None:
    async def scenario() -> None:
        bus = Bus()
        subscriptions = [bus.subscribe() for _ in range(3)]
        bus.close()
        assert bus.subscriber_count == 0
        for subscription in subscriptions:
            assert [m async for m in subscription] == []

    asyncio.run(scenario())


def test_context_manager_closes_on_exit() -> None:
    async def scenario() -> None:
        bus = Bus()
        async with bus.subscribe() as subscription:
            bus.publish(Message("item", 1))
            assert (await anext(aiter(subscription))).payload == 1
        assert bus.subscriber_count == 0

    asyncio.run(scenario())
