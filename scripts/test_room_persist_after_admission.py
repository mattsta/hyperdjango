# hyper-test: unit
"""A room stores a message only after admitting it, and publishes only what it stored.

What was wrong: websocket_chat saved each chat line (``ChatMessage(...).save()``)
and THEN handed it to ``Room.send_message``, which could refuse it — the
room's rate limit, membership, the message type. A refused message was in the
room's stored history while no member had seen it; and with the order the
other way, a line whose save failed would have been seen and never stored.

What the fix is: ``Room.send_message(..., persist=)``. Every admission check
runs first, then ``persist`` stores the message, and only then is it added to
the room's history and published. The service hands its row-writing to it.

What this proves: an admitted message is persisted once, appended to the
history and published; a message past the room's rate limit, from a
non-member, or of a refused type is never persisted; a ``persist`` that raises
propagates, and the message is neither in the history nor published.

Peak RSS: about 80 MB.
"""

import asyncio
from dataclasses import dataclass, field

from hyperdjango.channels import InMemoryChannelLayer, Message
from hyperdjango.realtime import Room, RoomConfig, RoomMessage
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True)
class _Store:
    saved: list[str] = field(default_factory=list)
    fail: bool = False

    async def persist(self, msg: RoomMessage) -> None:
        if self.fail:
            raise RuntimeError("the database is down")
        self.saved.append(msg.content)


@dataclass(slots=True)
class _Seen:
    contents: list[object] = field(default_factory=list)

    def __call__(self, msg: Message) -> None:
        data = msg.data
        if isinstance(data, dict) and data.get("type") == "message":
            self.contents.append(data["content"])


async def _refused(room: Room, user_id: str, content: str, store: _Store, **kw) -> str:
    try:
        await room.send_message(user_id, content, persist=store.persist, **kw)
    except (PermissionError, ValueError) as exc:
        return type(exc).__name__
    return ""


async def run() -> None:
    layer = InMemoryChannelLayer()
    room = Room("general", layer, RoomConfig(rate_limit=2, require_auth=False))
    seen = _Seen()
    room.channel.subscribe(seen)
    store = _Store()
    await room.join("1", "alice")

    await room.send_message("1", "hello", persist=store.persist)
    check("an admitted message is persisted once", store.saved == ["hello"])
    check(
        "…in the history and published",
        [m.content for m in room.get_history()] == ["hello"]
        and seen.contents == ["hello"],
        f"{room.get_history()} {seen.contents}",
    )

    await room.send_message("1", "second", persist=store.persist)
    refused = await _refused(room, "1", "third", store)
    check(
        "a message past the room's rate limit is refused and never persisted",
        refused == "PermissionError" and store.saved == ["hello", "second"],
        f"{refused} {store.saved}",
    )
    refused = await _refused(room, "2", "stranger", store)
    check(
        "a non-member's message is never persisted",
        refused == "PermissionError" and "stranger" not in store.saved,
    )
    refused = await _refused(room, "1", "pic", store, message_type="hologram")
    check(
        "a refused type is never persisted",
        refused == "ValueError" and "pic" not in store.saved,
    )

    other = Room("other", layer, RoomConfig(rate_limit=10, require_auth=False))
    other_seen = _Seen()
    other.channel.subscribe(other_seen)
    await other.join("1", "alice")
    failing = _Store(fail=True)
    raised = ""
    try:
        await other.send_message("1", "lost", persist=failing.persist)
    except RuntimeError as exc:
        raised = str(exc)
    check(
        "a persist that raises propagates",
        raised == "the database is down",
        raised,
    )
    check(
        "…and the message is neither in the history nor published",
        other.get_history() == [] and other_seen.contents == [],
        f"{other.get_history()} {other_seen.contents}",
    )


def main() -> int:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
