"""WebSocket chat seed data.

Accounts are platform users created through ``PermissionChecker`` — the same
verbs registration uses, so the configured password policy judges every seeded
password too. Passwords come from ``HYPER_ADMIN_PASSWORD`` / ``seed_password()``
(generated and logged when unset); none is written here.

    admin  superuser + ``staff`` role (``ensure_admin_user``): may remove messages;
           creator of the starter rooms
    alice  a plain member
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.websocket_chat.app import ChatMessage, ChatRoom

ROOMS = [
    ("general", "General discussion — say hello!"),
    ("random", "Off-topic chat, memes, and fun"),
    ("tech", "Programming, tools, and technology"),
]


async def run(db=None) -> None:
    """Seed the chat database (idempotent: a seeded database is left alone)."""
    if db is None:
        db = get_db()
    checker = PermissionChecker(db)
    await checker.ensure_tables()
    admin = await checker.ensure_admin_user()
    if not await User.objects.filter(username="alice").exists():
        await checker.create_user("alice", seed_password("alice"))

    if await ChatRoom.objects.exists():
        logger.info("  websocket_chat: already seeded")
        return
    rooms: dict[str, ChatRoom] = {}
    for name, description in ROOMS:
        room = ChatRoom(name=name, description=description, created_by=admin.id)
        await room.save()
        rooms[name] = room
    await ChatMessage(
        room_id=rooms["general"].id,
        user_id=admin.id,
        username=admin.username,
        content=(
            "Welcome to HyperChat! This is a demo of HyperDjango WebSocket + Channels."
        ),
    ).save()
    logger.success(
        "  websocket_chat seeded: admin, alice, {n} rooms, 1 welcome message",
        n=len(ROOMS),
    )
