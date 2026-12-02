"""A database session's flash messages are rows of their own table.

# hyper-test: db_isolated

What was wrong. The database session store kept a session's pending flash
messages as a list inside ``hyper_sessions.data`` and merged a request's
change into it in SQL: the stored list unpacked with ``jsonb_array_elements``,
spent ids dropped by ``->> 'id'``, the key cut out with ``- '_messages'`` and
the result glued back with ``||``. The list was a fact the database decided on
— which messages are pending, which go — held inside the session's opaque
document, where nothing about it was typed or indexable.

What the platform does now. ``hyper_session_flash`` (``HyperSessionFlash``)
holds one row per pending message: its id, level and text as columns, a
``seq`` ordering them, the session as a foreign key that cascades. A write
inserts the added rows and deletes the spent and the oldest past
``FLASH_MAX_PENDING``; a read returns the rows under ``FLASH_KEY`` in order;
``data`` is the application's session data alone, written whole. The
in-memory store keeps the list in the session it holds, as before.

What this proves, against this file's own schema: the table's columns, its
UNLOGGED persistence, its ordering index and its cascading foreign key, as
the catalog reports them; a session created with messages stores them as rows
and never in ``data``, and no write puts them back there; messages added by
concurrent writes of one session all survive; a spent message is gone and a
concurrent write carrying a stale copy of the list does not bring it back; a
message added and spent by one request is never stored; the bound keeps the
newest, in order, whether one write or many overflow it; a deleted session,
a user's sessions ended, and an expired session swept by the retention
sweeper each take their messages with them; the in-memory store keeps
messages in the session it holds and merges a change as it did.

Peak RSS from the run JSON: 137 MB (the interpreter and the native module; a
few dozen rows).

Run: uv run hyper-test session_flash_rows
"""

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.auth.db_sessions import (
    DatabaseSessionStore,
    HyperSession,
    HyperSessionFlash,
    ensure_session_tables,
)
from hyperdjango.auth.sessions import InMemorySessionStore
from hyperdjango.database import Database, set_db
from hyperdjango.flash import FLASH_KEY, FLASH_MAX_PENDING, FlashChange, FlashMessage
from hyperdjango.retention import expire
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.types import SessionData

DB_URL = isolated_database_url()


def _msg(name: str, level: int = 25) -> FlashMessage:
    return {"id": name, "level": level, "text": f"text {name}"}


def _added(*names: str) -> FlashChange:
    return FlashChange(added=[_msg(n) for n in names], spent=[])


async def _pending(store: DatabaseSessionStore, sid: str) -> list[str]:
    data = await store.get(sid)
    return [] if data is None else [str(m["id"]) for m in data.get(FLASH_KEY, [])]


async def _stored_data(sid: str) -> SessionData:
    row = await HyperSession.objects.filter(session_id=sid).first()
    return {} if row is None else row.data


async def _rows(sid: str) -> int:
    return await HyperSessionFlash.objects.filter(session_id=sid).count()


async def test_table_shape(db: Database) -> None:
    print("\n=== the flash table, as the catalog has it ===")
    columns = await db.query(
        "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'hyper_session_flash' "
        "ORDER BY column_name"
    )
    shape = {c["column_name"]: (c["data_type"], c["is_nullable"]) for c in columns}
    check(
        "one typed column per message field, none nullable",
        shape.get("seq") == ("bigint", "NO")
        and shape.get("session_id") == ("text", "NO")
        and shape.get("message_id", ("",))[0] in ("character varying", "text")
        and shape.get("message_id", ("", ""))[1] == "NO"
        and shape.get("level") == ("integer", "NO")
        and shape.get("text") == ("text", "NO"),
        shape,
    )
    persistence = await db.query_val(
        "SELECT relpersistence FROM pg_class "
        "WHERE oid = to_regclass('hyper_session_flash')"
    )
    check("the table is UNLOGGED, like hyper_sessions", persistence == "u", persistence)
    fk = await db.query_one(
        "SELECT confrelid::regclass::text AS target, confdeltype FROM pg_constraint "
        "WHERE conrelid = to_regclass('hyper_session_flash') AND contype = 'f'"
    )
    check(
        "the session is a foreign key to hyper_sessions, ON DELETE CASCADE",
        fk is not None
        and fk["target"] == "hyper_sessions"
        and fk["confdeltype"] == "c",
        fk,
    )
    index = await db.query_val(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() "
        "AND indexname = 'idx_hyper_session_flash_order'"
    )
    check(
        "a session's messages are read in order from (session_id, seq)",
        index is not None and "(session_id, seq)" in index,
        index,
    )


async def test_rows_not_data(store: DatabaseSessionStore) -> None:
    print("\n=== messages are rows; data is the application's alone ===")
    sid = await store.create({"cart": 1, FLASH_KEY: [_msg("a"), _msg("b")]})
    stored = await _stored_data(sid)
    check(
        "a session created with messages stores them as rows, not in data",
        await _rows(sid) == 2 and FLASH_KEY not in stored and stored == {"cart": 1},
        stored,
    )
    data = await store.get(sid)
    check(
        "the read carries them under FLASH_KEY, oldest first, as the messages",
        data is not None
        and data[FLASH_KEY] == [_msg("a"), _msg("b")]
        and data["cart"] == 1,
        data,
    )
    # A whole-session write hands the store its copy of the list; it is not
    # written into data, and the rows are not replaced by it.
    await store.update(sid, {"cart": 2, FLASH_KEY: [_msg("zz")]}, _added("c"))
    stored = await _stored_data(sid)
    check(
        "a write keeps data free of the list and applies only the change",
        stored == {"cart": 2} and await _pending(store, sid) == ["a", "b", "c"],
        (stored, await _pending(store, sid)),
    )
    await store.update(sid, {"cart": 3})
    check(
        "a write that changed no message leaves the rows as they are",
        await _pending(store, sid) == ["a", "b", "c"],
    )
    await store.update(
        sid, {"cart": 3}, FlashChange(added=[_msg("x")], spent=["x", "a"])
    )
    check(
        "a message added and spent by one request is never stored",
        await _pending(store, sid) == ["b", "c"],
        await _pending(store, sid),
    )
    sid_plain = await store.create({"cart": 9})
    check(
        "a session with no messages has no FLASH_KEY and no rows",
        FLASH_KEY not in (await store.get(sid_plain) or {"x": 1})
        and await _rows(sid_plain) == 0,
    )


async def test_concurrent_adds(store: DatabaseSessionStore) -> None:
    print("\n=== concurrent writes of one session each keep their messages ===")
    sid = await store.create({"n": 0})
    names = [f"c{i}" for i in range(12)]
    await asyncio.gather(*(store.update(sid, {"n": 1}, _added(n)) for n in names))
    pending = await _pending(store, sid)
    check(
        "every concurrently added message survives",
        sorted(pending) == sorted(names),
        pending,
    )
    pair = await store.create({"n": 0})
    await asyncio.gather(
        store.update(pair, {"n": 1}, _added("left")),
        store.update(pair, {"n": 2}, _added("right")),
    )
    check(
        "two requests' adds both land, in either finishing order",
        sorted(await _pending(store, pair)) == ["left", "right"],
        await _pending(store, pair),
    )


async def test_spent_stays_spent(store: DatabaseSessionStore) -> None:
    print("\n=== a spent message is not brought back ===")
    sid = await store.create({FLASH_KEY: [_msg("a")]})
    loaded = await store.get(sid)
    stale = dict(loaded or {})
    # Request 1 shows A and spends it; request 2, which loaded the session
    # with A pending, adds B and writes its stale copy of the whole session.
    await asyncio.gather(
        store.update(sid, dict(stale), FlashChange(added=[], spent=["a"])),
        store.update(sid, dict(stale), _added("b")),
    )
    check(
        "A is gone and B is kept, whichever write lands last",
        await _pending(store, sid) == ["b"],
        await _pending(store, sid),
    )
    await store.update(sid, dict(stale))
    check(
        "a later write carrying A in its copy of the list does not revive it",
        await _pending(store, sid) == ["b"] and await _rows(sid) == 1,
        await _pending(store, sid),
    )


async def test_bound_keeps_newest(store: DatabaseSessionStore) -> None:
    print("\n=== the bound keeps the newest pending messages ===")
    sid = await store.create({})
    flood = [f"m{i}" for i in range(FLASH_MAX_PENDING + 5)]
    await store.update(sid, {}, _added(*flood))
    check(
        "one write past the bound keeps its newest FLASH_MAX_PENDING, in order",
        await _pending(store, sid) == flood[-FLASH_MAX_PENDING:],
        (await _pending(store, sid))[:2],
    )
    for name in ("n0", "n1", "n2"):
        await store.update(sid, {}, _added(name))
    pending = await _pending(store, sid)
    check(
        "later writes push the oldest out, the newest kept in order",
        len(pending) == FLASH_MAX_PENDING
        and pending[-3:] == ["n0", "n1", "n2"]
        and pending[0] == flood[8],
        (len(pending), pending[:1], pending[-3:]),
    )
    check(
        "the table holds no row past the bound",
        await _rows(sid) == FLASH_MAX_PENDING,
        await _rows(sid),
    )
    born = await store.create({FLASH_KEY: [_msg(n) for n in flood]})
    check(
        "a session created past the bound keeps its newest",
        await _pending(store, born) == flood[-FLASH_MAX_PENDING:],
    )


async def test_rows_go_with_their_session(
    store: DatabaseSessionStore, db: Database
) -> None:
    print("\n=== a session's messages go with it ===")
    sid = await store.create({FLASH_KEY: [_msg("a"), _msg("b")]})
    await store.delete(sid)
    check("a deleted session's messages are gone", await _rows(sid) == 0)

    owned = await store.create({"id": 4242, FLASH_KEY: [_msg("o")]})
    await store.invalidate_for_user(4242)
    check("ending a user's sessions ends their messages", await _rows(owned) == 0)

    aged = await store.create({FLASH_KEY: [_msg("e")]})
    await HyperSession.objects.filter(session_id=aged).update(
        expires_at=datetime.now(UTC) - timedelta(seconds=30)
    )
    removed = await expire(HyperSession, db=db)
    check(
        "the retention sweep's expired session takes its messages",
        removed >= 1 and await _rows(aged) == 0,
        (removed, await _rows(aged)),
    )
    later = await store.create({FLASH_KEY: [_msg("r")]})
    await HyperSession.objects.filter(session_id=later).update(
        expires_at=datetime.now(UTC) - timedelta(seconds=30)
    )
    check(
        "an expired session read is refused and goes, messages and all",
        await store.get(later) is None and await _rows(later) == 0,
    )


def test_in_memory_store() -> None:
    print("\n=== the in-memory store keeps messages in its session ===")
    store = InMemorySessionStore()
    sid = store.create({FLASH_KEY: [_msg("a")]})
    store.update(sid, {"k": 1, FLASH_KEY: []}, _added("b"))
    data = store.get(sid) or {}
    check(
        "the list lives in the session data, the change merged into it",
        [m["id"] for m in data.get(FLASH_KEY, [])] == ["a", "b"] and data["k"] == 1,
        data,
    )
    store.update(sid, dict(data), FlashChange(added=[], spent=["a", "b"]))
    check(
        "a list spent to empty leaves no key",
        FLASH_KEY not in (store.get(sid) or {FLASH_KEY: 1}),
    )
    store.update(sid, {}, _added(*(f"m{i}" for i in range(FLASH_MAX_PENDING + 3))))
    kept = [m["id"] for m in (store.get(sid) or {}).get(FLASH_KEY, [])]
    check(
        "the bound keeps the newest, in order",
        len(kept) == FLASH_MAX_PENDING and kept[-1] == f"m{FLASH_MAX_PENDING + 2}",
        kept[:2],
    )


async def run() -> bool:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await ensure_session_tables(db=db, drop=True)
        store = DatabaseSessionStore()
        await test_table_shape(db)
        await test_rows_not_data(store)
        await test_concurrent_adds(store)
        await test_spent_stays_spent(store)
        await test_bound_keeps_newest(store)
        await test_rows_go_with_their_session(store, db)
        test_in_memory_store()
    finally:
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
