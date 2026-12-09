"""MessageBus subscription bookkeeping.

``unsubscribe`` used to remove only the ``_subscribers`` entry. The agent's
queue stayed in ``_agent_queues`` — still fed by every later targeted publish,
never drained once the agent stopped calling ``receive`` — and the emptied
topic stayed in ``_subscribers``. A connector or sub-agent reconnecting under a
fresh id therefore leaked one queue per identity for the life of the process.
"""

import asyncio

from kairos.core.message_bus import Message, MessageBus


def test_unsubscribe_releases_the_agent_queue():
    bus = MessageBus()
    bus.subscribe("a1", "t1")
    assert "a1" in bus._agent_queues

    bus.unsubscribe("a1", "t1")

    assert "a1" not in bus._agent_queues, "queue must not outlive the last subscription"
    assert "t1" not in bus._subscribers, "an emptied topic must not stay registered"


def test_unsubscribe_keeps_state_while_other_topics_remain():
    bus = MessageBus()
    bus.subscribe("a1", "t1")
    bus.subscribe("a1", "t2")

    bus.unsubscribe("a1", "t1")

    assert "a1" in bus._agent_queues
    assert "a1" in bus._subscribers.get("t2", {})


def test_unsubscribe_is_idempotent_and_tolerates_unknown_ids():
    bus = MessageBus()
    bus.subscribe("a1", "t1")

    bus.unsubscribe("a1", "t1")
    bus.unsubscribe("a1", "t1")       # twice
    bus.unsubscribe("ghost", "nope")  # never subscribed

    assert bus._subscribers == {}
    assert bus._agent_queues == {}


def test_a_targeted_message_after_unsubscribe_is_not_queued():
    async def main():
        bus = MessageBus()
        bus.subscribe("a1", "t1")
        bus.unsubscribe("a1", "t1")
        await bus.publish(Message(sender="x", receiver="a1", topic="t1",
                                  content="hi"))
        return await bus.receive("a1", timeout=0.05)

    assert asyncio.run(main()) is None
