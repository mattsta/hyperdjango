"""websocket_chat's room list reads each room's message count from the room.

What was wrong. ``GET /api/rooms/`` loaded the rooms and then ran one
``COUNT(*)`` over the messages per room: a statement per room on every call,
growing with the number of rooms, each scanning that room's messages.

What the service does now. ``ChatRoom.message_count`` is declared as a
``Meta.counters`` count on ``ChatMessage``: the trigger ``hyper setup``
installs moves it in the statement that inserts or deletes a message, whoever
writes it, and the room list reads the column.

What this proves, on the service's own seeded database: with eight rooms and
messages written and deleted through the ORM, the handler issues exactly one
statement, and every room's ``message_count`` is the number of messages the
room holds (a COUNT outside the handler); ``counter_drift`` finds nothing.

# hyper-test: db_isolated
"""

import asyncio
import json
import os
from dataclasses import dataclass

from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)

os.environ["DATABASE_URL"] = isolated_database_url()

from hyperdjango.auth.user import User  # noqa: E402 — after DATABASE_URL
from hyperdjango.counters import counter_drift  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from services.websocket_chat.app import (  # noqa: E402
    ChatMessage,
    ChatRoom,
    api_list_rooms,
)

EXTRA_ROOMS = 5


@dataclass(slots=True)
class _Counter:
    """Counts the statements issued through ``db`` while installed."""

    count: int = 0

    def __call__(self, execute, sql, params):
        self.count += 1
        return execute(sql, params)


async def run() -> None:
    hyper_setup(
        "services.websocket_chat.app:app", seed="services.websocket_chat.seed:run"
    )
    db = get_db()
    await db.connect()
    try:
        author = await User.objects.filter(username="alice").first()
        for i in range(EXTRA_ROOMS):
            room = ChatRoom(name=f"extra-{i}", created_by=author.id)
            await room.save()
            for n in range(i + 1):
                await ChatMessage(
                    room_id=room.id,
                    user_id=author.id,
                    username=author.username,
                    content=f"message {n}",
                ).save()
        doomed = await ChatMessage.objects.filter(content="message 0").first()
        await doomed.delete()

        rooms = await ChatRoom.objects.order_by("id").all()
        expected = {
            r.id: await ChatMessage.objects.filter(room_id=r.id).count() for r in rooms
        }
        check("the fixture has eight rooms", len(rooms) == 8, len(rooms))

        counter = _Counter()
        with db.execute_wrapper(counter):
            response = await api_list_rooms(None)
        listed = {r["id"]: r["message_count"] for r in json.loads(response.body)}
        check("the room list is one statement", counter.count == 1, counter.count)
        check(
            "every room's message_count is the messages it holds",
            listed == expected,
            (listed, expected),
        )
        check(
            "the counter holds no drift",
            await counter_drift(ChatRoom) == [],
        )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
