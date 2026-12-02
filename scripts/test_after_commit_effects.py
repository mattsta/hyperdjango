"""Every announcement of a write waits for the write to be visible.

# hyper-test: db_isolated

What was wrong
--------------
A side effect that announces a write — a signal, a background task, a channel
publish or NOTIFY, a file delete, a session invalidation, a cache store — ran
at the moment the code reached it. Inside a transaction that is before COMMIT,
so a receiver, a worker, a subscriber or another request acted on rows no
other connection could read yet, and kept acting on them after a rollback
erased them. Each subsystem that noticed had grown its own deferral
(``invalidate_or_defer``, the orgs pending-effects batch, the timeline's
announce closure, metering's commit hook); everything else fired inline:

* ``post_save``/``post_delete`` were dispatched inside the caller's
  transaction, so every receiver ran before COMMIT and survived a rollback;
* ``.delay()`` put the task on the queue at once — a worker could run it
  against the old rows, or run it for a write that then rolled back;
* ``Channel.publish`` delivered locally and sent its NOTIFY on the layer's own
  connection, never part of the caller's transaction; LiveQuery the same;
* ``delete_uploaded_file`` deleted the file before the row, so a rollback left
  the row pointing at nothing, and ``save_uploaded_file`` left an orphan file
  behind a row that never landed;
* ``@cached`` stored a result computed inside an open transaction, publishing
  its uncommitted writes to every other request;
* ``db.on_commit()`` with no transaction open queued the callback on the
  thread's list, where the next UNRELATED transaction committed or dropped it;
* the admin's password hook read ``values.get("id")``, which the edit form
  never carries, so a changed password ended no session and recorded nothing
  — and it ran before the save's transaction opened;
* expired ``hyper_cache`` and ``hyper_rate_limits`` rows had no caller of
  ``cleanup()`` at all, and the limiter's retention was the largest window the
  CALLING process had seen, so a process that had not served the daily rule
  reaped another's daily buckets.

What this proves
----------------
One primitive, ``Database.defer_effect`` (with ``on_rollback`` for
compensations), and every effect class routed through it. For each class the
checks read outcomes — what a receiver saw, whether a task ran and in which
order relative to the COMMIT, which messages a subscriber got, which files
exist, a session's presence, which rows a table holds:

* the effect does not happen while the transaction is open, happens after
  COMMIT, never happens after ROLLBACK, is dropped with a rolled-back
  SAVEPOINT while the enclosing transaction's effect survives, and happens at
  once when no transaction is open;
* the primitive does this on both transaction paths (thread-local and the
  multiplexed task-scoped one);
* ``on_commit`` outside a transaction runs now and refuses an async callback
  by name;
* a new file is deleted on rollback and kept on commit; a deleted file
  survives a rollback;
* ``.delay(after_commit=False)`` still enqueues at once;
* the admin's post-write step ends the edited user's sessions after COMMIT,
  by the row's id, and not on rollback;
* the cache and limiter reap their expired rows from their own write path,
  and the limiter keeps a row for the window that counted it whatever the
  reaping process has seen;
* a limiter table built in the shape it had before ``expires_at`` existed is
  brought forward by ``ensure_table`` through the schema repairer, keeps its
  rows, and admits again.

Run:  uv run hyper-test after_commit_effects

Measured peak RSS: 151 MB (run JSON ``peak_rss_mb``).
"""

import asyncio
import contextlib
from dataclasses import dataclass

from hyperdjango import database as dbmod
from hyperdjango.admin import HyperAdmin
from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.cache import LocMemCache, cached
from hyperdjango.channels import InMemoryChannelLayer, Message
from hyperdjango.database import Database, mark_loop_multiplexing, set_db
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    FileField,
    Model,
    create_table_for_model,
    delete_uploaded_file,
    save_uploaded_file,
)
from hyperdjango.query_cache_versions import DatabaseCacheEntry
from hyperdjango.ratelimit import DatabaseRateLimitBackend
from hyperdjango.realtime import LiveQuery, ModelChange
from hyperdjango.signals import Signal, post_delete, post_save
from hyperdjango.storage import MemoryStorage
from hyperdjango.tasks import TaskQueue, TaskState, task
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
AC_STORAGE = MemoryStorage()


class AcRow(TimestampMixin, Model):
    class Meta:
        table = "ac_effect_rows"

    id: int = Field(primary_key=True, auto=True)
    v: int = 0


class AcDoc(TimestampMixin, Model):
    class Meta:
        table = "ac_effect_docs"
        file_storage = AC_STORAGE

    id: int = Field(primary_key=True, auto=True)
    document: str = FileField(upload_to="docs/")


class Abort(Exception):
    """Raised to roll a block back."""


def _append(seen: list[str], name: str):
    def _cb() -> None:
        seen.append(name)

    return _cb


# ── The primitive ───────────────────────────────────────────────────────────


async def _primitive(db: Database, label: str) -> None:
    seen: list[str] = []

    async def async_effect() -> None:
        seen.append("async-now")

    await db.defer_effect(_append(seen, "sync-now"))
    await db.defer_effect(async_effect)
    await db.defer_effect(lambda: async_effect())
    check(
        f"{label}: defer_effect with no transaction runs at once, sync, async "
        "and a lambda returning a coroutine alike",
        seen == ["sync-now", "async-now", "async-now"],
        repr(seen),
    )

    seen.clear()
    async with db.transaction():
        await db.defer_effect(_append(seen, "outer"))
        await db.defer_effect(async_effect)
        with contextlib.suppress(Abort):
            async with db.transaction():
                await db.defer_effect(_append(seen, "rolled-back-savepoint"))
                raise Abort
        async with db.transaction():
            await db.defer_effect(_append(seen, "released-savepoint"))
        check(
            f"{label}: nothing deferred runs while the transaction is open",
            seen == [],
            repr(seen),
        )
    check(
        f"{label}: after COMMIT the effects run in order, without the rolled-"
        "back savepoint's",
        seen == ["outer", "async-now", "released-savepoint"],
        repr(seen),
    )

    seen.clear()
    with contextlib.suppress(Abort):
        async with db.transaction():
            await db.defer_effect(_append(seen, "never"))
            raise Abort
    check(f"{label}: a ROLLBACK drops every effect", seen == [], repr(seen))

    undone: list[str] = []

    async def undo_async() -> None:
        undone.append("async-undo")

    with contextlib.suppress(Abort):
        async with db.transaction():
            db.on_rollback(_append(undone, "first"))
            db.on_rollback(undo_async)
            raise Abort
    check(
        f"{label}: on_rollback compensations run after a ROLLBACK, most recent first",
        undone == ["async-undo", "first"],
        repr(undone),
    )

    undone.clear()
    async with db.transaction():
        db.on_rollback(_append(undone, "outer-kept"))
        with contextlib.suppress(Abort):
            async with db.transaction():
                db.on_rollback(_append(undone, "savepoint-undone"))
                raise Abort
        check(
            f"{label}: a rolled-back SAVEPOINT runs only its own compensations",
            undone == ["savepoint-undone"],
            repr(undone),
        )
    check(
        f"{label}: a COMMIT discards the compensations it did not need",
        undone == ["savepoint-undone"],
        repr(undone),
    )

    undone.clear()
    db.on_rollback(_append(undone, "outside"))
    async with db.transaction():
        pass
    with contextlib.suppress(Abort):
        async with db.transaction():
            raise Abort
    check(
        f"{label}: on_rollback outside a transaction registers nothing",
        undone == [],
        repr(undone),
    )


async def _on_commit_outside_a_transaction(db: Database) -> None:
    seen: list[str] = []
    db.on_commit(_append(seen, "now"))
    check(
        "on_commit with no transaction open runs the callback now",
        seen == ["now"],
        repr(seen),
    )
    async with db.transaction():
        db.on_commit(_append(seen, "committed"))
    check(
        "and nothing it registered earlier resurfaces at an unrelated COMMIT",
        seen == ["now", "committed"],
        repr(seen),
    )

    async def async_cb() -> None:
        seen.append("async")

    refused = ""
    try:
        db.on_commit(async_cb)
    except TypeError as exc:
        refused = str(exc)
    check(
        "an async callback with no transaction open is refused by name",
        "defer_effect" in refused and "async" not in seen,
        refused,
    )


# ── Signals ─────────────────────────────────────────────────────────────────


async def _signals(db: Database, label: str) -> None:
    seen: list[tuple[str, int, bool]] = []

    async def on_save(sender, **kwargs) -> None:
        if sender is AcRow:
            seen.append(("save", kwargs["instance"].v, kwargs["created"]))

    def on_delete(sender, **kwargs) -> None:
        if sender is AcRow:
            seen.append(("delete", kwargs["instance"].v, False))

    post_save.connect(on_save, dispatch_uid="ac_effects_save")
    post_delete.connect(on_delete, dispatch_uid="ac_effects_delete")
    try:
        await AcRow(v=1).save(db=db)
        check(
            f"{label}: post_save outside a transaction reaches receivers at once",
            seen == [("save", 1, True)],
            repr(seen),
        )

        seen.clear()
        async with db.transaction():
            kept = await AcRow(v=2).save(db=db)
            with contextlib.suppress(Abort):
                async with db.transaction():
                    await AcRow(v=3).save(db=db)
                    raise Abort
            await kept.delete(db=db)
            check(
                f"{label}: no receiver runs while the saving transaction is open",
                seen == [],
                repr(seen),
            )
        check(
            f"{label}: after COMMIT receivers hear the committed save and "
            "delete, not the rolled-back savepoint's save",
            seen == [("save", 2, True), ("delete", 2, False)],
            repr(seen),
        )

        seen.clear()
        with contextlib.suppress(Abort):
            async with db.transaction():
                await AcRow(v=4).save(db=db)
                raise Abort
        check(
            f"{label}: a save that rolls back is never announced",
            seen == [],
            repr(seen),
        )

        custom = Signal(name="ac_custom")
        heard: list[int] = []
        custom.connect(lambda sender, n: heard.append(n), dispatch_uid="ac_custom")
        async with db.transaction():
            await custom.send_after_commit(None, db=db, n=5)
            check(
                f"{label}: send_after_commit waits for COMMIT",
                heard == [],
                repr(heard),
            )
        check(f"{label}: and is heard after it", heard == [5], repr(heard))
    finally:
        post_save.disconnect(dispatch_uid="ac_effects_save")
        post_delete.disconnect(dispatch_uid="ac_effects_delete")


# ── Background tasks ────────────────────────────────────────────────────────


async def _delay(db: Database) -> None:
    queue = TaskQueue(workers=1)
    events: list[str] = []
    record = task(queue=queue)(lambda name: events.append(name))
    try:
        async with db.transaction():
            # Registered first, so it runs first at COMMIT: anything the task
            # appends before it proves the task ran before the transaction
            # committed.
            db.on_commit(_append(events, "committed"))
            handle = record.delay("task")
            check(
                "delay inside a transaction: the handle reads PENDING",
                handle.state() == TaskState.QUEUED,
                repr(handle.state()),
            )
        handle.result(timeout=30)
        check(
            "delay inside a transaction runs only after COMMIT",
            events == ["committed", "task"],
            repr(events),
        )

        events.clear()
        with contextlib.suppress(Abort):
            async with db.transaction():
                dropped = record.delay("rolled-back")
                raise Abort
        check(
            "a rollback cancels the deferred task's handle",
            dropped.state() == TaskState.CANCELLED,
            repr(dropped.state()),
        )
        async with db.transaction():
            with contextlib.suppress(Abort):
                async with db.transaction():
                    in_savepoint = record.delay("savepoint")
                    raise Abort
            kept = record.delay("kept")
        kept.result(timeout=30)
        check(
            "a rolled-back savepoint cancels only its own task, and neither "
            "cancelled task ever ran",
            in_savepoint.state() == TaskState.CANCELLED and events == ["kept"],
            f"{in_savepoint.state()!r} {events!r}",
        )

        events.clear()
        async with db.transaction():
            now = record.delay("opted-out", after_commit=False)
            now.result(timeout=30)
            check(
                "after_commit=False enqueues at once, inside the transaction",
                events == ["opted-out"],
                repr(events),
            )

        events.clear()
        record.delay("outside").result(timeout=30)
        check(
            "delay with no transaction open enqueues at once",
            events == ["outside"],
            repr(events),
        )
    finally:
        queue.stop(drain=True)


# ── Channels / NOTIFY / LiveQuery ──────────────────────────────────────────


@dataclass
class _RecordingLayer(InMemoryChannelLayer):
    """Records what the layer propagates — the step a PgChannelLayer turns
    into a NOTIFY on its own connection."""

    propagated: list[str] | None = None

    async def _propagate(self, msg: Message):
        if self.propagated is not None:
            self.propagated.append(str(msg.data))


async def _channels(db: Database) -> None:
    layer = _RecordingLayer(propagated=[])
    channel = layer.channel("ac-effects")
    delivered: list[str] = []
    channel.subscribe(lambda msg: delivered.append(str(msg.data)))

    async with db.transaction():
        await channel.publish("committed", db=db)
        with contextlib.suppress(Abort):
            async with db.transaction():
                await channel.publish("savepoint", db=db)
                raise Abort
        check(
            "a publish inside a transaction neither delivers nor propagates "
            "(NOTIFY) before COMMIT",
            delivered == [] and layer.propagated == [],
            f"{delivered!r} {layer.propagated!r}",
        )
    check(
        "after COMMIT the committed publish is delivered and propagated, the "
        "rolled-back savepoint's is not",
        delivered == ["committed"] and layer.propagated == ["committed"],
        f"{delivered!r} {layer.propagated!r}",
    )

    delivered.clear()
    with contextlib.suppress(Abort):
        async with db.transaction():
            await channel.publish("rolled-back", db=db)
            raise Abort
    await channel.publish("outside", db=db)
    check(
        "a rolled-back publish is never sent; one outside a transaction is "
        "sent at once",
        delivered == ["outside"],
        repr(delivered),
    )

    live = LiveQuery(layer)
    changes: list[str] = []

    @live.on_change("AcRow")
    def _on_change(change: ModelChange) -> None:
        changes.append(f"{change.action}:{change.pk}")

    async with db.transaction():
        await live.notify_create("AcRow", 1, {"v": 1}, db=db)
        check(
            "LiveQuery handlers do not hear a change before COMMIT",
            changes == [],
            repr(changes),
        )
    with contextlib.suppress(Abort):
        async with db.transaction():
            await live.notify_delete("AcRow", 2, db=db)
            raise Abort
    check(
        "LiveQuery hears the committed change and never the rolled-back one",
        changes == ["create:1"],
        repr(changes),
    )


# ── Files ───────────────────────────────────────────────────────────────────


async def _files(db: Database) -> None:
    storage = AC_STORAGE

    with contextlib.suppress(Abort):
        async with db.transaction():
            doc = AcDoc()
            orphan = await save_uploaded_file(
                doc, "document", b"x", "a.txt", storage, db=db
            )
            raise Abort
    check(
        "a file saved inside a transaction that rolls back is deleted",
        not await storage.exists(orphan),
        orphan,
    )

    async with db.transaction():
        doc = AcDoc()
        kept = await save_uploaded_file(doc, "document", b"y", "b.txt", storage, db=db)
        with contextlib.suppress(Abort):
            async with db.transaction():
                inner = AcDoc()
                undone = await save_uploaded_file(
                    inner, "document", b"z", "c.txt", storage, db=db
                )
                raise Abort
    check(
        "a committed transaction keeps its file; a rolled-back savepoint's "
        "file is deleted",
        await storage.exists(kept) and not await storage.exists(undone),
        f"{kept} {undone}",
    )

    with contextlib.suppress(Abort):
        async with db.transaction():
            await delete_uploaded_file(doc, "document", storage, db=db)
            check(
                "a file deleted inside a transaction is still there before COMMIT",
                await storage.exists(kept) and doc.document == "",
                kept,
            )
            raise Abort
    check(
        "and a rollback keeps it, since the row still referencing it is back",
        await storage.exists(kept),
        kept,
    )

    doc.document = kept
    async with db.transaction():
        await delete_uploaded_file(doc, "document", storage, db=db)
    check("a committed delete removes the file", not await storage.exists(kept), kept)

    doc.document = await save_uploaded_file(doc, "document", b"w", "d.txt", storage)
    path = doc.document
    await delete_uploaded_file(doc, "document", storage)
    check(
        "outside a transaction the delete happens at once",
        not await storage.exists(path),
        path,
    )


# ── Sessions: the admin's post-write step ───────────────────────────────────


async def _admin_user_write(db: Database) -> None:
    admin = HyperAdmin(HyperApp(), prefix="/ac-admin", require_auth=False)
    admin.register_auth_models()
    config = admin._models["users"]
    hash_hook = config.save_hooks[0]
    store = admin._get_session_store()
    # The change is written to a real row: the user row's change writer
    # hands the new password to change_password, which ends nothing for a
    # row that is not there.
    await create_table_for_model(User, db=db, drop=True)
    user = User(username="ac-admin-user", email="ac@example.test")
    user.set_password("ac-first-harbour-31")
    await user.save(db=db)

    session_id = store.create({"id": user.id, "username": "ac"})
    # The edit form never carries the row id: the hook sees exactly this.
    edited = await hash_hook({"_new_password": "a-new-secret"}, True)
    check(
        "the password hook alone ends no session (it cannot know whose)",
        store.get(session_id) is not None,
    )

    with contextlib.suppress(Abort):
        async with db.transaction():
            await config.authority_writer.change(None, user.id, dict(edited), None)
            raise Abort
    check(
        "a password change whose save rolls back ends no session",
        store.get(session_id) is not None,
    )

    async with db.transaction():
        await config.authority_writer.change(None, user.id, dict(edited), None)
        check(
            "a committed password change ends no session before COMMIT",
            store.get(session_id) is not None,
        )
    check(
        "after COMMIT the edited user's session is ended, by the row's id",
        store.get(session_id) is None,
    )


# ── Caches ──────────────────────────────────────────────────────────────────


async def _cached_in_a_transaction(db: Database) -> None:
    calls: list[int] = []

    @cached(ttl=60, cache=LocMemCache(), key_prefix="ac_effects")
    async def compute(n: int) -> int:
        calls.append(n)
        return n * 2

    async with db.transaction():
        first = await compute(1)
        second = await compute(1)
    check(
        "@cached inside a transaction returns the result but stores nothing",
        (first, second) == (2, 2) and calls == [1, 1],
        repr(calls),
    )
    await compute(1)
    await compute(1)
    check(
        "outside a transaction the result is stored and the second call hits",
        calls == [1, 1, 1],
        repr(calls),
    )


async def _reaping(db: Database) -> None:
    cache = DatabaseCache(db, default_ttl=60, reap_interval_seconds=1e-9)
    await create_table_for_model(DatabaseCacheEntry, db=db)
    await db.execute("DELETE FROM hyper_cache")
    await cache.set("ac-stale", 1, ttl=-60)
    await cache.set("ac-fresh", 2)
    keys = [r["key"] for r in await db.query("SELECT key FROM hyper_cache")]
    check(
        "the database cache deletes expired rows from its own write path",
        len(keys) == 1 and keys[0].endswith("ac-fresh"),
        repr(keys),
    )

    await DatabaseRateLimitBackend(db).ensure_table()
    await db.execute("DELETE FROM hyper_rate_limits")
    # A daily bucket opened two hours ago, counted until tomorrow, and a
    # bucket whose window has passed.
    await db.execute(
        "INSERT INTO hyper_rate_limits (key, window_start, count, expires_at) "
        "VALUES ('ac-daily', NOW() - INTERVAL '2 hours', 5, "
        "NOW() + INTERVAL '22 hours'), "
        "('ac-stale', NOW() - INTERVAL '2 hours', 1, NOW() - INTERVAL '1 hour')"
    )
    # This backend has only ever served a one-minute window, far shorter than
    # the daily one. (Not one second: that bucket expires at the next
    # wall-clock second, and a reap landing past it removes it correctly.)
    short_lived = DatabaseRateLimitBackend(db, reap_interval_seconds=1e-9)
    allowed, _remaining, _reset = await short_lived.check_and_increment(
        "ac-short", 10, 60
    )
    keys = sorted(r["key"] for r in await db.query("SELECT key FROM hyper_rate_limits"))
    check(
        "the limiter reaps from its admission path: the passed bucket goes, "
        "the daily bucket a process that never served the daily rule sees "
        "stays, and so does the row just counted",
        allowed and keys == ["ac-daily", "ac-short"],
        repr(keys),
    )


_OLD_LIMITER_SHAPE = (
    'CREATE UNLOGGED TABLE "hyper_rate_limits" ('
    '"created_at" TIMESTAMPTZ DEFAULT now(), '
    '"updated_at" TIMESTAMPTZ DEFAULT now(), '
    '"key" TEXT, "window_start" TIMESTAMPTZ, '
    '"count" INTEGER NOT NULL DEFAULT 1, '
    'PRIMARY KEY ("key", "window_start"))'
)


async def _limiter_table_from_before_expires_at(db: Database) -> None:
    await db.execute("DROP TABLE IF EXISTS hyper_rate_limits")
    await db.execute(_OLD_LIMITER_SHAPE)
    await db.execute(
        'CREATE INDEX idx_ratelimits_window_start ON "hyper_rate_limits" ("window_start")'
    )
    await db.execute(
        "INSERT INTO hyper_rate_limits (key, window_start, count) "
        "VALUES ('ac-old', date_trunc('second', NOW()), 3)"
    )
    backend = DatabaseRateLimitBackend(db)
    await backend.ensure_table()
    columns = {
        r["name"]
        for r in await db.query(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'hyper_rate_limits'"
        )
    }
    check(
        "ensure_table repairs a limiter table from before expires_at",
        "expires_at" in columns,
        repr(sorted(columns)),
    )
    old_count = await db.query_val(
        "SELECT count FROM hyper_rate_limits WHERE key = 'ac-old'"
    )
    check("and keeps the rows it held", old_count == 3, repr(old_count))
    allowed, remaining, _reset = await backend.check_and_increment("ac-old", 10, 60)
    check(
        "and the limiter admits against it, counting the old row",
        allowed and remaining == 6,
        f"{allowed} {remaining}",
    )


# ── Driver ──────────────────────────────────────────────────────────────────


async def _multiplexed(db: Database) -> None:
    loop = asyncio.get_running_loop()
    # dynamic-attr: reading the framework's multiplexing marker, whose name lives in a module constant, off the running loop object
    already = getattr(loop, dbmod._MULTIPLEXING_LOOP_ATTR, False)
    mark_loop_multiplexing(loop)
    try:
        await _primitive(db, "multiplexed")
        await _signals(db, "multiplexed")
    finally:
        if not already:
            # dynamic-attr: clearing the same marker by its constant name
            setattr(loop, dbmod._MULTIPLEXING_LOOP_ATTR, False)


async def main() -> bool:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(AcRow, db=db, drop=True)
        await _primitive(db, "thread-local")
        await _on_commit_outside_a_transaction(db)
        await _signals(db, "thread-local")
        await _multiplexed(db)
        await _delay(db)
        await _channels(db)
        await _files(db)
        await _admin_user_write(db)
        await _cached_in_a_transaction(db)
        await _reaping(db)
        await _limiter_table_from_before_expires_at(db)
    finally:
        set_db(None)
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
