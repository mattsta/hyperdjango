"""A save writes what this caller changed; a state change happens only from the state it expects.

What was wrong: ``Model.save()`` on a loaded instance wrote EVERY writable
column and ignored the row count. Two requests that loaded the same row and
edited different columns lost one edit — the second save wrote the first
one's columns back as they were read. ``PermissionChecker.authenticate`` did
exactly that on every login: it read the user, spent the argon2 time, and
saved the whole row, so an owner's password reset and deactivation committed
during that window were reverted (old hash back, ``is_active`` true again).
Saving a row that had been deleted matched nothing, "succeeded", and fired
``post_save``; ``delete()`` fired ``post_delete`` for rows that did not exist.
``QuerySet.delete()`` on a soft-delete model physically removed the rows. A
stale ``VersionedMixin`` copy appended a new version built from old values,
discarding the edit that made the version it had read obsolete.
``update_or_create`` read, applied defaults and saved the whole row with no
lock. One password-reset token could be spent twice concurrently.
``TimelineManager.end_status`` re-ended an event another writer had already
replaced and reported True while the new status stayed active.

The fix: a loaded instance keeps the record it was hydrated from (by
reference — one dictionary store per row) and ``save()`` writes only the
columns whose value differs from it, or exactly ``update_fields``; an UPDATE
that matches no row raises ``StaleObjectError``; ``delete()`` reports the rows
it removed and signals only for those. ``QuerySet.transition(expect=, set=)``
is ``UPDATE … WHERE <filters> AND <expected state> RETURNING *`` — ``None``
means another writer got there first. Soft deletes, versioned saves, the
login's rehash, the reset's consume-once and the timeline end are all
expressed as that shape.

What this proves, against real tables in this file's own schema, with real
concurrent transactions where a race is the point: both of two different-
column edits survive; an in-place mutated JSON column is still written;
``update_fields`` writes only what it names (and ``updated_at``); saving a
deleted row raises and signals nothing; one of many concurrent transitions
wins; a transition that matches several rows changes none; a soft-delete
queryset delete soft-deletes and keeps the first ``deleted_at``; a stale
versioned save is refused and the newer version is untouched; concurrent
``update_or_create`` calls both land; a login racing a reset + deactivation
leaves the reset hash and the deactivation in place, including when the login
wanted to rehash; a reset token confirmed twice at once succeeds once; an
``end_status`` that lost its event to ``add_event`` returns False and leaves
both events as the winner wrote them.

Peak RSS from the run JSON: 161 MB (the interpreter, the native module and
fourteen short-lived racer threads; the file writes a few dozen rows).

Run: uv run hyper-test dirty_save
"""

# hyper-test: db_isolated

import asyncio
import contextvars
import gc
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from unittest.mock import patch

import hyperdjango.auth.password_change as password_change_module
import hyperdjango.auth.permissions as permissions_module
from hyperdjango.auth.password_reset import (
    confirm_password_reset,
    get_token_generator,
)
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin, VersionedMixin
from hyperdjango.models import (
    Field,
    Model,
    StaleObjectError,
    create_table_for_model,
    transition,
)
from hyperdjango.signals import post_delete, post_save
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import (
    StatusEvent,
    TimelineManager,
    register_timeline_entity,
)

DB_URL = isolated_database_url()
SECRET = "dirty-save-detector-secret-0123456789abcdefghijklmnop"
RACERS = 8


class DsRow(TimestampMixin, Model):
    class Meta:
        table = "ds_rows"

    id: int = Field(primary_key=True, auto=True)
    # Unique: update_or_create looks rows up by it, and a lookup no unique
    # key covers is refused as race-unsafe.
    a: str = Field(default="", unique=True)
    b: str = Field(default="")
    state: str = Field(default="pending")
    doc: dict[str, int] = Field(default_factory=dict)


class DsSoft(SoftDeleteMixin, TimestampMixin, Model):
    class Meta:
        table = "ds_soft"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


class DsVer(VersionedMixin, TimestampMixin, Model):
    class Meta:
        table = "ds_ver"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")
    body: str = Field(default="")


def run_in_threads(jobs: list[Callable[[], Awaitable[object]]]) -> list[object]:
    """Each job on its own thread and event loop, in an empty context; returns
    each result or the exception it raised."""
    out: list[object] = [None] * len(jobs)
    # Every racer holds its event loop open until all racers are done with the
    # database. Closing a loop asks for every thread's tasks, which on this
    # interpreter stops the world — and a racer blocked inside the native
    # driver on a row lock keeps its thread state attached, so the stop never
    # completes (a driver defect reported separately). The collector is off
    # for the race for the same reason.
    done = threading.Barrier(len(jobs), timeout=60)

    async def held(job: Callable[[], Awaitable[object]]) -> object:
        try:
            return await job()
        finally:
            done.wait()

    def worker(i: int) -> None:
        try:
            out[i] = asyncio.run(held(jobs[i]))
        # blind-except: the test records what each racer raised and asserts on it
        except BaseException as exc:
            out[i] = exc

    threads = [
        threading.Thread(target=worker, args=(i,), context=contextvars.Context())
        for i in range(len(jobs))
    ]
    gc.disable()
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
    finally:
        gc.enable()
    return out


@dataclass(slots=True)
class SignalLog:
    """Counts post_save / post_delete for one model class."""

    model: type
    saves: int = 0
    deletes: int = 0

    async def on_save(self, sender, **kwargs) -> None:
        if sender is self.model:
            self.saves += 1

    async def on_delete(self, sender, **kwargs) -> None:
        if sender is self.model:
            self.deletes += 1


async def test_dirty_columns(db: Database) -> None:
    row = DsRow(a="a0", b="b0")
    await row.save()
    c1 = await DsRow.objects.get(id=row.id)
    c2 = await DsRow.objects.get(id=row.id)
    c1.a = "a1"
    await c1.save()
    c2.b = "b1"
    await c2.save()
    got = await db.query_one("SELECT a, b FROM ds_rows WHERE id = $1", row.id)
    check(
        "two copies editing different columns both survive",
        got["a"] == "a1" and got["b"] == "b1",
        f"row={got}",
    )

    # A dict column mutated in place is the same object it was loaded with;
    # it must still be written.
    c3 = await DsRow.objects.get(id=row.id)
    c3.doc["k"] = 7
    await c3.save()
    doc = await db.query_val("SELECT doc FROM ds_rows WHERE id = $1", row.id)
    check("an in-place mutated JSON column is written", doc == {"k": 7}, f"doc={doc}")

    # update_fields writes exactly what it names (plus updated_at).
    c4 = await DsRow.objects.get(id=row.id)
    c5 = await DsRow.objects.get(id=row.id)
    c5.b = "b2"
    await c5.save()
    c4.a = "a2"
    c4.b = "stale-b"
    before = c4.updated_at
    await c4.save(update_fields=["a"])
    got = await db.query_one(
        "SELECT a, b, updated_at FROM ds_rows WHERE id = $1", row.id
    )
    check(
        "update_fields writes only the named column and moves updated_at",
        got["a"] == "a2" and got["b"] == "b2" and got["updated_at"] != before,
        f"row={got}",
    )

    # Saving a row deleted since it was read raises and signals nothing.
    log = SignalLog(DsRow)
    post_save.connect(log.on_save)
    post_delete.connect(log.on_delete)
    try:
        gone = await DsRow.objects.get(id=row.id)
        await db.execute("DELETE FROM ds_rows WHERE id = $1", row.id)
        gone.a = "ghost"
        raised = False
        try:
            await gone.save()
        except StaleObjectError:
            raised = True
        check("saving a deleted row raises StaleObjectError", raised)
        check("saving a deleted row fires no post_save", log.saves == 0, f"{log.saves}")
        removed = await gone.delete()
        check(
            "deleting a missing row reports 0 and fires no post_delete",
            removed == 0 and log.deletes == 0,
            f"removed={removed} post_delete={log.deletes}",
        )
        count = await db.query_val("SELECT count(*) FROM ds_rows WHERE id = $1", row.id)
        check("the stale save did not resurrect the row", count == 0, f"{count}")
    finally:
        post_save.disconnect(log.on_save)
        post_delete.disconnect(log.on_delete)


async def test_transition(db: Database) -> None:
    row = DsRow(a="t")
    await row.save()
    own_rows = [DsRow(a=f"warm{i}") for i in range(RACERS)]
    for own in own_rows:
        await own.save()
    start = threading.Barrier(RACERS, timeout=60)

    def racer(own: DsRow):
        async def job():
            # Each racer first runs the whole transition path — a win and a
            # loss — on a row of its own, so every first-use step (compiled
            # statement, pinned template, class caches) is done before any
            # racer waits on another's row lock; see run_in_threads.
            await transition(
                DsRow.objects.filter(id=own.id),
                expect={"state": "pending"},
                set={"state": "done"},
            )
            await transition(
                DsRow.objects.filter(id=own.id),
                expect={"state": "pending"},
                set={"state": "done"},
            )
            start.wait()
            return await transition(
                DsRow.objects.filter(id=row.id),
                expect={"state": "pending"},
                set={"state": "done"},
            )

        return job

    out = run_in_threads([racer(own) for own in own_rows])
    winners = [o for o in out if isinstance(o, DsRow)]
    losers = [o for o in out if o is None]
    check(
        "exactly one concurrent transition wins, the rest see None",
        len(winners) == 1 and len(losers) == RACERS - 1,
        f"results={[type(o).__name__ for o in out]}",
    )
    check(
        "the winner gets the row as it now stands",
        len(winners) == 1 and winners[0].state == "done" and winners[0].id == row.id,
    )

    # A transition whose filters match several rows changes none of them.
    await DsRow(a="m1").save()
    await DsRow(a="m2").save()
    refused = False
    try:
        await DsRow.objects.filter(a__in=["m1", "m2"]).transition(
            expect={"state": "pending"}, set={"state": "done"}
        )
    except DsRow.MultipleObjectsReturned:
        refused = True
    states = await db.query(
        "SELECT state FROM ds_rows WHERE a IN ('m1', 'm2') ORDER BY a"
    )
    check(
        "a transition matching several rows is refused and rolled back",
        refused and [r["state"] for r in states] == ["pending", "pending"],
        f"refused={refused} states={states}",
    )


async def test_update_or_create_concurrent(db: Database) -> None:
    await DsRow(a="uoc", b="").save()

    for i in range(2):
        await DsRow(a=f"uoc-warm{i}").save()
    start = threading.Barrier(2, timeout=60)
    warm = iter(range(2))

    def job(defaults: dict[str, str]):
        own = f"uoc-warm{next(warm)}"

        async def run():
            # The same path on a row of its own first, for the reason the
            # transition race gives.
            await DsRow.objects.update_or_create(a=own, defaults=defaults)
            start.wait()
            obj, created = await DsRow.objects.update_or_create(
                a="uoc", defaults=defaults
            )
            return created

        return run

    out = run_in_threads([job({"b": "from-b"}), job({"state": "from-state"})])
    got = await db.query_one("SELECT b, state FROM ds_rows WHERE a = 'uoc'")
    check(
        "concurrent update_or_create calls on different columns both land",
        got["b"] == "from-b" and got["state"] == "from-state",
        f"row={got} results={out}",
    )


async def test_soft_delete(db: Database) -> None:
    await DsSoft(name="x").save()
    await DsSoft(name="y").save()
    moved = await DsSoft.objects.filter(name="x").delete()
    rows = await db.query(
        "SELECT name, is_deleted, deleted_at FROM ds_soft ORDER BY name"
    )
    check(
        "QuerySet.delete() on a soft-delete model soft-deletes",
        moved == 1
        and len(rows) == 2
        and rows[0]["is_deleted"] is True
        and rows[1]["is_deleted"] is False,
        f"moved={moved} rows={rows}",
    )
    first_deleted_at = rows[0]["deleted_at"]
    again = await DsSoft.objects.with_deleted().filter(name="x").delete()
    later = await db.query_val("SELECT deleted_at FROM ds_soft WHERE name = 'x'")
    check(
        "deleting an already-deleted row changes nothing",
        again == 0 and later == first_deleted_at,
        f"again={again} deleted_at {first_deleted_at} -> {later}",
    )

    log = SignalLog(DsSoft)
    post_delete.connect(log.on_delete)
    try:
        y = await DsSoft.objects.get(name="y")
        stale = await DsSoft.objects.get(name="y")
        first = await y.delete()
        second = await stale.delete()
        check(
            "an instance soft delete moves the row once; the stale copy moves nothing",
            first == 1 and second == 0 and log.deletes == 1,
            f"first={first} second={second} post_delete={log.deletes}",
        )
    finally:
        post_delete.disconnect(log.on_delete)

    restored = await y.restore()
    live = await DsSoft.objects.filter(name="y").count()
    check("restore brings the row back", restored == 1 and live == 1)
    hard = await DsSoft.objects.with_deleted().hard_delete()
    left = await db.query_val("SELECT count(*) FROM ds_soft")
    check("hard_delete() removes the rows", hard == 2 and left == 0, f"{hard} {left}")


async def test_versioned(db: Database) -> None:
    v = DsVer(title="t", body="v1")
    await v.save()
    a = await DsVer.objects.get(entity_id=v.entity_id)
    b = await DsVer.objects.get(entity_id=v.entity_id)
    a.title = "A-edit"
    await a.save()
    b.body = "B-edit"
    refused = False
    try:
        await b.save()
    except StaleObjectError:
        refused = True
    cur = await DsVer.objects.get(entity_id=v.entity_id)
    versions = await db.query_val(
        "SELECT count(*) FROM ds_ver WHERE entity_id = $1", v.entity_id
    )
    check(
        "a stale versioned save is refused and the newer version stands",
        refused and cur.title == "A-edit" and cur.body == "v1" and versions == 2,
        f"refused={refused} current=v{cur.version} {cur.title!r}/{cur.body!r} rows={versions}",
    )
    cur.body = "C-edit"
    await cur.save()
    latest = await DsVer.objects.get(entity_id=v.entity_id)
    check(
        "a save from the current version appends the next one",
        latest.version == 3 and latest.title == "A-edit" and latest.body == "C-edit",
        f"v{latest.version} {latest.title!r}/{latest.body!r}",
    )


async def test_authenticate_race(db: Database, pc: PermissionChecker) -> None:
    for rehash in (False, True):
        name = f"racer{int(rehash)}"
        await pc.create_user(name, "Old-Leaked-Pass-11-kiwi")
        reset_at = threading.Barrier(2, timeout=20)
        resume = threading.Barrier(2, timeout=20)

        def gated(_hash: str, _rehash: bool = rehash) -> bool:
            reset_at.wait()
            resume.wait()
            return _rehash

        async def admin(_name: str = name) -> str:
            await asyncio.to_thread(reset_at.wait)
            await db.execute(
                "UPDATE hyper_users SET password_hash = 'reset-by-owner', "
                "is_active = false WHERE username = $1",
                _name,
            )
            await asyncio.to_thread(resume.wait)
            return "reset"

        async def login(_name: str = name):
            return await PermissionChecker(db).authenticate(
                _name, "Old-Leaked-Pass-11-kiwi"
            )

        with patch.object(permissions_module, "needs_rehash", gated):
            out = run_in_threads([login, admin])
        after = await db.query_one(
            "SELECT password_hash, is_active, last_login FROM hyper_users "
            "WHERE username = $1",
            name,
        )
        check(
            f"a login racing a reset + deactivation leaves both in place (rehash={rehash})",
            after["password_hash"] == "reset-by-owner" and after["is_active"] is False,
            f"login={out[0]!r:.80} row={after}",
        )
        check(
            f"the login still records last_login (rehash={rehash})",
            after["last_login"] is not None,
        )


async def test_reset_token_once(db: Database, pc: PermissionChecker) -> None:
    user = await pc.create_user(
        "resetter", "Initial-Pass-77-zebra", email="r@example.test"
    )
    token = get_token_generator(SECRET).make_token(user)
    both = threading.Barrier(2, timeout=20)
    # The seam both confirmations pass after each has read the row and checked
    # the token, and before the write conditional on the hash it read: the
    # reset hands the new password to change_password, which judges it here.
    original = password_change_module.choose_password

    def gated(password: str, subject=None):
        both.wait()
        return original(password, subject)

    def confirm(new_password: str):
        async def run():
            # confirm_password_reset reads the process Database through
            # get_db(); a racer thread starts in an empty context.
            set_db(db)
            return await confirm_password_reset(
                user.id, token, new_password, secret_key=SECRET
            )

        return run

    with patch.object(password_change_module, "choose_password", gated):
        out = run_in_threads(
            [confirm("Victim-Choice-41-orbit"), confirm("Attacker-Choice-52-comet")]
        )
    successes = [o for o in out if isinstance(o, tuple) and o[0]]
    check(
        "one reset token confirmed twice at once succeeds once",
        len(successes) == 1,
        f"results={out}",
    )


# The entity type the timeline race below writes, declared as every timeline
# entity type must be before its events are written.
register_timeline_entity("user", {"mod": ["banned", "muted"]})


class PausingTimeline(TimelineManager):
    """Lets another writer replace the event between end_status's read and its write."""

    def __init__(self) -> None:
        self.intervened = False

    async def _current_status_unlocked(
        self, entity_type, entity_id, category, at=None, db=None
    ):
        record = await super()._current_status_unlocked(
            entity_type, entity_id, category, at=at, db=db
        )
        if not self.intervened and record is not None:
            self.intervened = True
            await TimelineManager().add_event(entity_type, entity_id, category, "muted")
        return record


async def test_timeline_end_race(db: Database) -> None:
    await create_table_for_model(StatusEvent, db=db, drop=True)
    plain = TimelineManager()
    await plain.add_event("user", 2, "mod", "banned")
    ended = await PausingTimeline().end_status("user", 2, "mod", end_reason="appeal")
    rows = await db.query(
        "SELECT status, ended_at, end_reason FROM hyper_status_events "
        "WHERE entity_type = 'user' AND entity_id = 2 ORDER BY id"
    )
    check(
        "end_status that lost its event to add_event returns False",
        ended is False,
        f"ended={ended}",
    )
    check(
        "the replaced event keeps the end add_event gave it; the new one stays active",
        len(rows) == 2
        and rows[0]["ended_at"] is not None
        and rows[0]["end_reason"] != "appeal"
        and rows[1]["status"] == "muted"
        and rows[1]["ended_at"] is None,
        f"rows={rows}",
    )


async def run() -> bool:
    # Each racer thread keeps the connection it used for the life of the
    # process (thread-owned slots), and this file starts 14 of them.
    db = Database(DB_URL, max_size=RACERS + 24)
    await db.connect()
    set_db(db)
    try:
        for model in (DsRow, DsSoft, DsVer):
            await create_table_for_model(model, db=db, drop=True)
        await test_dirty_columns(db)
        await test_transition(db)
        await test_update_or_create_concurrent(db)
        await test_soft_delete(db)
        await test_versioned(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        pc = PermissionChecker(db)
        await test_authenticate_race(db, pc)
        await test_reset_token_once(db, pc)
        await test_timeline_end_race(db)
    finally:
        for table in ("ds_rows", "ds_soft", "ds_ver", "hyper_status_events"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await drop_rbac_tables(db)
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
