"""Lifetimes are intervals the database keeps apart; a key lock orders their writers.

What was missing: the platform had no way to say "two lifetimes of one thing
never overlap". A status, a subscription period, a trial was a boolean or a
single timestamp, or a row whose "current" was decided by a Python read — two
concurrent writers for a thing with no row yet both read "nothing there" and
both inserted, and nothing below the application noticed. ``SELECT … FOR
UPDATE`` could not help: it locks rows, and there was no row.

The fix, as platform primitives: ``Meta.constraints`` takes an ``Exclude``
(``EXCLUDE USING gist (key WITH =, (tstzrange(...)) WITH &&)``, btree_gist
installed by the model's own DDL and by ``hyper setup``; introspected, diffed
and repaired like a CHECK, the repair refusing loudly and naming the
overlapping rows); ``TsTzRange`` spells the range once for the constraint and
for ``filter()``/``exclude()`` (``contains``/``overlaps``); ``locked_key`` is
a transaction-scoped advisory lock on a name, refused outside a transaction,
whose text key is injective; ``IntervalLedgerMixin`` puts it together —
``[valid_from, valid_until)`` rows with a derived exclusion per key,
``current()``/``history()``, and ``open``/``close``/``replace`` that take the
key lock before they read and end an interval by ``transition()``.

What this proves, against real tables in this file's own schema and with real
concurrent transactions where a race is the point: the DDL carries the
exclusion (and the extension first); a bad declaration fails at class
creation; the database itself refuses an overlapping row from any writer,
accepts a hand-off at one instant, a different key, and a row the condition
excludes; the additive repair refuses to add the constraint over overlapping
rows and names them, then adds it once they are gone, and a second repair
and a migration diff find nothing; ``locked_key`` refuses to run outside a
transaction, keeps ``1`` and ``"1"`` (and ``"a:b"`` vs ``"a","b"``) apart,
admits a shared holder beside another and refuses an exclusive one beside
either, and makes a check-then-insert by eight racers insert once; eight concurrent
``open`` calls leave one interval and seven named refusals, each of which
answers a 409 with the unified error body at the HTTP boundary — its detail
naming the caller's own key and span, never the other row's id or start, and
each counted against its ledger in ``hyperdjango_interval_conflicts_total``; eight concurrent
``close`` calls have one winner whose attribution the row keeps;
``current()`` honours ``[)`` at both bounds and a ``replace`` hands off at
one instant; ``history()`` is newest first; ``open`` demands ``valid_until``.

The collector is off during the racing sections (see ``scripts/_lock_race.py``):
a thread blocked in the driver on a lock keeps its thread state attached.

Peak RSS from the run JSON: 35 MB (the interpreter, the native module and eight
short-lived racer threads; the file writes a few dozen rows).

Run: uv run hyper-test interval_ledger
"""

# hyper-test: db_isolated

import asyncio
import enum
import json
from datetime import UTC, date, datetime, timedelta

from _lock_race import run_threads

from hyperdjango.clock import utc_now
from hyperdjango.constraints import CompiledExclude, ConstraintDefinitionError, Exclude
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.exceptions import exception_to_response
from hyperdjango.expressions import Q
from hyperdjango.extension_ddl import install_extension_ddl
from hyperdjango.intervals import (
    LEDGER_SPAN,
    IntervalConflictError,
    IntervalLedgerMixin,
    _interval_conflicts_total,
)
from hyperdjango.locks import (
    LockOutsideTransactionError,
    advisory_key_sql,
    advisory_key_text,
    locked_key,
)
from hyperdjango.migrations import (
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
    SchemaRepairRefused,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.ranges import TsTzRange
from hyperdjango.telemetry.metrics import enable
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.clock import shifted_wall_clock

DB_URL = isolated_database_url()
RACERS = 8
T0 = datetime(2030, 1, 1, tzinfo=UTC)


class IlPeriod(IntervalLedgerMixin, TimestampMixin, Model):
    class Meta:
        table = "il_periods"

    class LedgerConfig:
        key = ("org_id",)

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    plan: str = Field(default="")


class IlKeyedByOrg(IntervalLedgerMixin, TimestampMixin, Model):
    """A ledger as first shipped: one history per organization."""

    class Meta:
        table = "il_rekeyed"

    class LedgerConfig:
        key = ("org_id",)

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    uid: str = Field(default="")


class IlKeyedByUid(IntervalLedgerMixin, TimestampMixin, Model):
    """The same table after its key changed to one history per ``uid``
    (built at run time against the table ``IlKeyedByOrg`` created)."""

    class Meta:
        table = "il_rekeyed_next"

    class LedgerConfig:
        key = ("uid",)

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    uid: str = Field(default="")


class IlBooking(TimestampMixin, Model):
    """A declared Exclude with a condition: cancelled bookings may overlap."""

    class Meta:
        table = "il_bookings"
        constraints = [
            Exclude(
                "il_bookings_room_free",
                expressions=[
                    ("room", "="),
                    (TsTzRange("starts_at", "ends_at"), "&&"),
                ],
                condition=Q(cancelled=False),
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    room: str = Field()
    starts_at: datetime = Field()
    ends_at: datetime | None = Field(default=None)
    cancelled: bool = Field(default=False)


class IlScope(enum.Enum):
    BIDS = "bids"
    WATCHES = "watches"


class IlScoped(IntervalLedgerMixin, TimestampMixin, Model):
    """A ledger keyed by an enum column (a suspension per organization and
    scope): its key lock names the member by the value the column stores."""

    class Meta:
        table = "il_scoped"

    class LedgerConfig:
        key = ("org_id", "scope")

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    scope: IlScope = Field()


class IlLock(TimestampMixin, Model):
    class Meta:
        table = "il_locks"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()


def test_ddl() -> None:
    ddl = generate_ddl_for_model(IlPeriod)
    create = ddl[1]
    check(
        "a ledger's DDL installs btree_gist before the CREATE TABLE",
        ddl[0] == install_extension_ddl("btree_gist"),
        f"ddl[0]={ddl[0]!r}",
    )
    check(
        "the ledger table carries the derived exclusion over key and range",
        '"il_periods_interval_ledger_' in create
        and 'EXCLUDE USING gist ("org_id" WITH =, (tstzrange("valid_from", '
        'CASE WHEN "valid_until" IS NULL THEN NULL ELSE GREATEST("valid_from", '
        "\"valid_until\") END, '[)')) WITH &&)"
        in create,
        create,
    )
    check(
        "and the ordering CHECK valid_until >= valid_from",
        "interval_ledger_ordered" in create,
        create,
    )
    booking = generate_ddl_for_model(IlBooking)[1]
    check(
        "a declared Exclude with a condition carries WHERE",
        'CONSTRAINT "il_bookings_room_free" EXCLUDE USING gist' in booking
        and 'WHERE ("cancelled" = FALSE)' in booking,
        booking,
    )

    refused: list[str] = []
    try:

        class _BadColumn(TimestampMixin, Model):
            class Meta:
                table = "il_bad"
                constraints = [Exclude("il_bad_x", expressions=[("nope", "=")])]

            id: int = Field(primary_key=True, auto=True)

    except ConstraintDefinitionError as exc:
        refused.append(str(exc))
    try:
        Exclude("il_bad_op", expressions=[("room", "@@")])
    except ConstraintDefinitionError as exc:
        refused.append(str(exc))
    try:

        class _NoKey(IntervalLedgerMixin, TimestampMixin, Model):
            class Meta:
                table = "il_nokey"

            id: int = Field(primary_key=True, auto=True)

    except ValueError as exc:
        refused.append(str(exc))
    check(
        "an unknown column, an unlisted operator and a ledger with no key fail at declaration",
        len(refused) == 3
        and "'nope' is not a column" in refused[0]
        and "'@@'" in refused[1]
        and "no key" in refused[2],
        f"refused={refused}",
    )


async def test_database_refuses_overlap(db: Database) -> None:
    await IlPeriod(org_id=1, valid_from=T0, valid_until=T0 + timedelta(days=10)).save()
    error: BaseException | None = None
    try:
        await IlPeriod(
            org_id=1, valid_from=T0 + timedelta(days=5), valid_until=None
        ).save()
    except IntegrityError as exc:
        error = exc
    rows = await db.query_val("SELECT count(*) FROM il_periods WHERE org_id = 1")
    check(
        "an overlapping interval for one key is refused by the database",
        error is not None and error.sqlstate == "23P01" and rows == 1,
        f"error={error!r} rows={rows}",
    )
    # The same through raw SQL — the constraint is not an ORM courtesy.
    raw_error: BaseException | None = None
    try:
        await db.execute(
            "INSERT INTO il_periods (org_id, valid_from, valid_until, reason) "
            "VALUES (1, $1, NULL, '')",
            T0 + timedelta(days=9),
        )
    except IntegrityError as exc:
        raw_error = exc
    check(
        "a raw INSERT is refused the same way", raw_error is not None, repr(raw_error)
    )

    await IlPeriod(
        org_id=1, valid_from=T0 + timedelta(days=10), valid_until=None
    ).save()
    await IlPeriod(org_id=2, valid_from=T0, valid_until=None).save()
    rows = await db.query_val("SELECT count(*) FROM il_periods")
    check(
        "a hand-off at one instant and another key's interval are accepted",
        rows == 3,
        f"rows={rows}",
    )

    await IlBooking(room="a", starts_at=T0, ends_at=T0 + timedelta(hours=2)).save()
    await IlBooking(
        room="a", starts_at=T0, ends_at=T0 + timedelta(hours=2), cancelled=True
    ).save()
    clash: BaseException | None = None
    try:
        await IlBooking(
            room="a", starts_at=T0 + timedelta(hours=1), ends_at=None
        ).save()
    except IntegrityError as exc:
        clash = exc
    check(
        "the condition scopes the exclusion: a cancelled booking may overlap, a live one may not",
        clash is not None
        and await db.query_val("SELECT count(*) FROM il_bookings") == 2,
        repr(clash),
    )


async def test_repair(db: Database) -> None:
    await create_table_for_model(IlBooking, db=db, drop=True)
    await db.execute('ALTER TABLE il_bookings DROP CONSTRAINT "il_bookings_room_free"')
    first = IlBooking(room="b", starts_at=T0, ends_at=T0 + timedelta(hours=2))
    await first.save()
    second = IlBooking(room="b", starts_at=T0 + timedelta(hours=1), ends_at=None)
    await second.save()

    # Overlapping rows make the missing exclusion an operator's decision: the
    # plan names it as a refusal (with the pair) rather than an addition, and
    # applying the repair refuses by name instead of failing part-way.
    plan = await SchemaRepairer.plan(db, IlBooking)
    refused = [r for r in plan.refusals if r.subject == "il_bookings_room_free"]
    check(
        "the repair plan names the missing exclusion as refused over overlapping rows",
        len(refused) == 1
        and refused[0].rows == 1
        and "il_bookings_room_free" not in plan.check_names,
        f"refusals={plan.refusals} checks={plan.check_names}",
    )
    refusal = ""
    try:
        await SchemaRepairer.repair(db, IlBooking)
    except SchemaRepairRefused as exc:
        refusal = str(exc)
    check(
        "the repair refuses over overlapping rows and names them",
        "il_bookings_room_free" in refusal
        and str(first.id) in refusal
        and str(second.id) in refusal,
        refusal,
    )

    await db.execute("DELETE FROM il_bookings WHERE id = $1", second.id)
    repair = await SchemaRepairer.repair(db, IlBooking)
    again = await SchemaRepairer.repair(db, IlBooking)
    check(
        "once the overlap is gone the repair adds it, and a second repair does nothing",
        repair.added_checks == ("il_bookings_room_free",) and not again.changed,
        f"repair={repair} again={again}",
    )
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"il_bookings", "il_periods"})
    )
    ops = SchemaDiffer.diff(
        [ModelExtractor.extract(IlBooking), ModelExtractor.extract(IlPeriod)], snapshot
    )
    kinds = {c.name: c.type for c in snapshot.tables["il_periods"].constraints}
    check(
        "introspection reads the exclusion back and the diff is empty",
        not ops and "x" in kinds.values(),
        f"ops={[op.description() for op in ops]} kinds={kinds}",
    )


async def test_rekeyed_ledger(db: Database) -> None:
    """A ledger whose key changes on a table that already holds rows: the
    derived exclusion's name is over its body, so the new key is a new
    constraint — the diff drops the old one (its definition kept, so it
    reverses) and adds the new; the additive repair adds the new one only
    when no two rows of its key overlap, and drops the old one only once the
    new one is on."""
    await create_table_for_model(IlKeyedByOrg, db=db, drop=True)
    await db.execute("DROP TABLE IF EXISTS il_rekeyed_next CASCADE")
    await db.execute("ALTER TABLE il_rekeyed RENAME TO il_rekeyed_next")
    # The table stands in for one that kept its name, so its exclusion
    # carries the name that table would have derived for the old key.
    shipped = await db.query_val(
        "SELECT conname FROM pg_constraint WHERE conrelid = "
        "to_regclass('il_rekeyed_next') AND contype = 'x'"
    )
    await db.execute(
        f"ALTER TABLE il_rekeyed_next RENAME CONSTRAINT {shipped} TO "
        f"{shipped.replace('il_rekeyed_', 'il_rekeyed_next_', 1)}"
    )
    # Two organizations' rows share a uid over one span: the new key refuses
    # them; one org's two uids over one span: the old key refused those.
    for org, uid in ((1, "a"), (2, "a")):
        await db.execute(
            "INSERT INTO il_rekeyed_next (org_id, uid, valid_from, created_at, "
            "updated_at) VALUES ($1, $2, $3, now(), now())",
            org,
            uid,
            T0,
        )
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"il_rekeyed_next"})
    )
    live = {c.name for c in snapshot.tables["il_rekeyed_next"].constraints}
    # The exclusion IlKeyedByOrg created (a renamed table keeps its
    # constraints' names), and the one the new key derives.
    (old_name,) = (
        c.name for c in snapshot.tables["il_rekeyed_next"].constraints if c.type == "x"
    )
    (new_name,) = (
        c.name
        for c in ModelExtractor.extract(IlKeyedByUid).checks
        if isinstance(c, CompiledExclude)
    )
    ops = [
        op.description()
        for op in SchemaDiffer.diff([ModelExtractor.extract(IlKeyedByUid)], snapshot)
    ]
    check(
        "a changed ledger key is a new exclusion: the diff drops the old and "
        "adds the new",
        new_name != old_name
        and any(old_name in d for d in ops)
        and any(new_name in d for d in ops),
        f"live={live} old={old_name} new={new_name} ops={ops}",
    )
    refused = ""
    try:
        await SchemaRepairer.repair(db, IlKeyedByUid)
    except SchemaRepairRefused as exc:
        refused = str(exc)
    kept = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"il_rekeyed_next"})
    )
    kept_names = {c.name for c in kept.tables["il_rekeyed_next"].constraints}
    check(
        "the repair refuses the new key over rows it would forbid, naming it, "
        "and the old exclusion stays on — the table is never without one",
        new_name in refused and old_name in kept_names and new_name not in kept_names,
        f"{refused} kept={kept_names}",
    )
    await db.execute("DELETE FROM il_rekeyed_next WHERE org_id = 2")
    repair = await SchemaRepairer.repair(db, IlKeyedByUid)
    after = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"il_rekeyed_next"})
    )
    check(
        "once they are gone the repair adds the new exclusion and drops the "
        "old; the diff is then empty",
        new_name in repair.added_checks
        and old_name in repair.dropped_checks
        and not SchemaDiffer.diff([ModelExtractor.extract(IlKeyedByUid)], after),
        f"repair={repair}",
    )
    await db.execute("DROP TABLE IF EXISTS il_rekeyed_next CASCADE")


async def test_enum_key(db: Database) -> None:
    opened = await IlScoped.open(
        {"org_id": 1, "scope": IlScope.BIDS}, valid_from=T0, valid_until=None, db=db
    )
    other = await IlScoped.open(
        {"org_id": 1, "scope": IlScope.WATCHES}, valid_from=T0, valid_until=None, db=db
    )
    clash = None
    try:
        await IlScoped.open(
            {"org_id": 1, "scope": IlScope.BIDS},
            valid_from=T0 + timedelta(hours=1),
            valid_until=None,
            db=db,
        )
    except IntervalConflictError as exc:
        clash = exc
    closed = await IlScoped.close(
        {"org_id": 1, "scope": IlScope.BIDS},
        at=T0 + timedelta(hours=2),
        by=7,
        reason="lifted",
        db=db,
    )
    check(
        "a ledger keyed by an enum column opens, refuses an overlap of the same "
        "member, keeps another member apart, and closes by the member",
        opened.scope is IlScope.BIDS
        and other.scope is IlScope.WATCHES
        and clash is not None
        and closed is not None
        and closed.ended_by == 7,
        f"{clash!r} {closed!r}",
    )
    check(
        "its key lock names the member by the value the column stores",
        IlScoped._key_values({"org_id": 1, "scope": IlScope.BIDS}) == (1, "bids"),
    )


async def test_locked_key(db: Database) -> None:
    outside = None
    try:
        await locked_key(db, "il", 1)
    except LockOutsideTransactionError as exc:
        outside = exc
    check("locked_key outside a transaction is refused", outside is not None)

    texts = {
        advisory_key_text("il", 1),
        advisory_key_text("il", "1"),
        advisory_key_text("il", "a:b"),
        advisory_key_text("il", "a", "b"),
        advisory_key_text("il:a", "b"),
    }
    bool_refused = False
    try:
        advisory_key_text("il", True)
    except TypeError:
        bool_refused = True
    check(
        "the key text is injective across types and splits; a bool is refused",
        len(texts) == 5 and bool_refused,
        f"texts={texts}",
    )
    datetime_refused = False
    try:
        advisory_key_text("il", T0)
    except TypeError:
        datetime_refused = True
    dated = advisory_key_text("il", date(2026, 12, 25))
    check(
        "a calendar date is a key component (tagged apart from the same text "
        "as a str); a datetime — an instant — is refused",
        dated != advisory_key_text("il", "2026-12-25")
        and dated == advisory_key_text("il", date(2026, 12, 25))
        and datetime_refused,
        dated,
    )

    async with db.transaction():
        stamped = await locked_key(db, "il", "reentrant")
        again = await locked_key(db, "il", "reentrant")
    check(
        "the lock is re-entrant in one transaction and returns the database clock",
        isinstance(stamped, datetime)
        and stamped.tzinfo is not None
        and again >= stamped,
        f"stamped={stamped} again={again}",
    )

    # Shared mode: a second connection may take the key shared while the first
    # holds it shared, never exclusively; once the holder's transaction ends
    # the key is free. Read with the try-variants, so the check is a
    # condition, not a wait.
    other = Database(DB_URL, max_size=1)
    await other.connect()
    text = advisory_key_text("il-shared", "period")

    async def taken(exclusive: bool) -> bool:
        fn = (
            "pg_try_advisory_xact_lock"
            if exclusive
            else ("pg_try_advisory_xact_lock_shared")
        )
        async with other.transaction():
            return await other.query_val(f"SELECT {fn}({advisory_key_sql('$1')})", text)

    try:
        async with db.transaction():
            await locked_key(db, "il-shared", "period", shared=True)
            shared_beside = await taken(exclusive=False)
            exclusive_beside = await taken(exclusive=True)
        exclusive_after = await taken(exclusive=True)
        async with db.transaction():
            await locked_key(db, "il-shared", "period")
            shared_beside_exclusive = await taken(exclusive=False)
    finally:
        await other.disconnect()
    check(
        "a key held shared admits another shared holder and refuses an "
        "exclusive one; an exclusive holder refuses a shared one; the key is "
        "free once the holder's transaction ends",
        shared_beside is True
        and exclusive_beside is False
        and exclusive_after is True
        and shared_beside_exclusive is False,
        f"shared beside shared {shared_beside}, exclusive beside shared "
        f"{exclusive_beside}, exclusive after {exclusive_after}, shared beside "
        f"exclusive {shared_beside_exclusive}",
    )

    def racer(i: int):
        async def run() -> bool:
            async with db.transaction():
                await locked_key(db, "il-insert-once", "shared")
                present = await IlLock.objects.filter(name="shared").exists()
                if present:
                    return False
                await IlLock(name="shared").save()
                return True

        return run

    out = run_threads([racer(i) for i in range(RACERS)])
    rows = await db.query_val("SELECT count(*) FROM il_locks WHERE name = 'shared'")
    check(
        f"{RACERS} check-then-insert racers under one key insert once",
        rows == 1 and sum(1 for o in out if o is True) == 1,
        f"rows={rows} out={out}",
    )


async def test_ledger_concurrency(db: Database) -> None:
    enable()
    conflicts_before = _interval_conflicts_total.value(("il_periods",)) or 0

    def opener(i: int):
        async def run():
            return await IlPeriod.open({"org_id": 100}, valid_until=None, plan=f"p{i}")

        return run

    out = run_threads([opener(i) for i in range(RACERS)])
    opened = [o for o in out if isinstance(o, IlPeriod)]
    refused = [o for o in out if isinstance(o, IntervalConflictError)]
    rows = await db.query_val("SELECT count(*) FROM il_periods WHERE org_id = 100")
    check(
        f"{RACERS} concurrent opens of one key leave one interval",
        rows == 1 and len(opened) == 1 and len(refused) == RACERS - 1,
        f"rows={rows} out={out}",
    )
    check(
        "each refusal carries the interval in the way, for the server",
        all(r.existing.id == opened[0].id for r in refused),
        f"refused={refused}",
    )
    if refused:
        response = exception_to_response(refused[0])
        body = json.loads(response.body)
        check(
            "a refusal reaching the boundary is a 409 with the unified body",
            response.status == 409
            and body == {"detail": str(refused[0]), "status": 409},
            f"status={response.status} body={body}",
        )
        existing = refused[0].existing
        check(
            "the 409 detail names the caller's key and span, never the other "
            "row's id or when it started",
            "org_id" in body["detail"]
            and f"id {existing.id}" not in body["detail"]
            and existing.valid_from.isoformat() not in body["detail"],
            body["detail"],
        )
    check(
        "each refusal is counted against its ledger",
        (_interval_conflicts_total.value(("il_periods",)) or 0) - conflicts_before
        == RACERS - 1,
    )

    def closer(i: int):
        async def run():
            return await IlPeriod.close({"org_id": 100}, by=i, reason=f"r{i}")

        return run

    out = run_threads([closer(i) for i in range(RACERS)])
    won = [o for o in out if isinstance(o, IlPeriod)]
    row = await db.query_one(
        "SELECT valid_until, ended_at, ended_by, reason FROM il_periods WHERE org_id = 100"
    )
    check(
        f"{RACERS} concurrent closes have one winner; the rest are told nothing was open",
        len(won) == 1 and sum(1 for o in out if o is None) == RACERS - 1,
        f"out={out}",
    )
    check(
        "the row keeps the winner's end, attribution and reason",
        row["ended_by"] == won[0].ended_by
        and row["reason"] == f"r{won[0].ended_by}"
        and row["valid_until"] == won[0].valid_until
        and row["ended_at"] is not None,
        f"row={row} won={won}",
    )
    current = await IlPeriod.objects.filter(org_id=100).current().first()
    check("after the close nothing is current", current is None, repr(current))

    missing = None
    try:
        await IlPeriod.open({"org_id": 101})  # type: ignore[call-arg]
    except TypeError as exc:
        missing = exc
    check("open demands valid_until: nothing is open by accident", missing is not None)


async def test_current_and_history(db: Database) -> None:
    t1 = T0 + timedelta(days=30)
    first = await IlPeriod.open(
        {"org_id": 200}, valid_from=T0, valid_until=None, plan="trial"
    )
    second = await IlPeriod.replace(
        {"org_id": 200}, at=t1, valid_until=None, reason="upgraded", plan="pro"
    )
    base = IlPeriod.objects.filter(org_id=200)
    at_start = await base.current(T0).first()
    before_end = await base.current(t1 - timedelta(microseconds=1)).first()
    at_end = await base.current(t1).first()
    before_start = await base.current(T0 - timedelta(microseconds=1)).first()
    check(
        "current() honours [): the start is inside, the end belongs to the next",
        at_start is not None
        and at_start.id == first.id
        and before_end is not None
        and before_end.id == first.id
        and at_end is not None
        and at_end.id == second.id
        and before_start is None,
        f"{at_start} {before_end} {at_end} {before_start}",
    )
    closed = await IlPeriod.objects.get(id=first.id)
    check(
        "replace ends the old interval at the hand-off instant with its reason",
        closed.valid_until == t1
        and closed.reason == "upgraded"
        and second.valid_from == t1,
        f"closed={closed.valid_until} {closed.reason} second={second.valid_from}",
    )
    history = await base.history().all()
    check(
        "history() is newest first",
        [h.id for h in history] == [second.id, first.id],
        f"history={[h.id for h in history]}",
    )
    overlapping = (
        await IlPeriod.objects.filter(
            LEDGER_SPAN.overlaps(T0 + timedelta(days=29), T0 + timedelta(days=31))
        )
        .filter(org_id=200)
        .count()
    )
    outside = (
        await IlPeriod.objects.filter(org_id=200)
        .exclude(LEDGER_SPAN.contains(T0 + timedelta(days=5)))
        .count()
    )
    check(
        "range lookups: overlaps() finds both sides of the hand-off, exclude(contains) the other",
        overlapping == 2 and outside == 1,
        f"overlapping={overlapping} outside={outside}",
    )
    backwards = None
    try:
        await IlPeriod(org_id=201, valid_from=t1, valid_until=T0).save()
    except IntegrityError as exc:
        backwards = exc
    check("an interval ending before it starts is refused", backwards is not None)


async def test_one_clock_for_the_pair(db: Database) -> None:
    """open/close/replace stamp on the clock current() judges by: the platform's.

    open() used to stamp valid_from with the database's clock (locked_key's
    clock_timestamp) while current() judged against utc_now(), and a caller's
    valid_until was the platform's: with the platform's clock stepped back a
    month, utc_now() + 1 day fell before the database-stamped start and the
    CHECK refused the interval; stepped forward, current() at the start found
    nothing for the stretch between the two clocks.
    """
    for direction in ("back", "forward"):
        org_id = 300 if direction == "back" else 301
        with shifted_wall_clock() as clock:
            if direction == "back":
                clock.step_back(timedelta(days=30))
            else:
                clock.advance(timedelta(days=30))
            before = utc_now()
            opened = await IlPeriod.open(
                {"org_id": org_id}, valid_until=utc_now() + timedelta(days=1)
            )
            after = utc_now()
            found = await IlPeriod.objects.filter(org_id=org_id).current().first()
            check(
                f"clock moved {direction}: open stamps valid_from on the platform "
                "clock, and current() finds it",
                before <= opened.valid_from <= after
                and found is not None
                and found.id == opened.id,
                f"{before} <= {opened.valid_from} <= {after}; found={found}",
            )
            replaced = await IlPeriod.replace(
                {"org_id": org_id}, valid_until=None, reason="moved", plan="next"
            )
            closed = await IlPeriod.objects.get(id=opened.id)
            check(
                f"clock moved {direction}: replace hands off at the platform's now",
                closed.valid_until == replaced.valid_from
                and before <= replaced.valid_from <= utc_now()
                and closed.ended_at is not None
                and before <= closed.ended_at <= utc_now(),
                f"closed={closed.valid_until} ended={closed.ended_at} "
                f"next={replaced.valid_from}",
            )


async def test_skewed_hosts_on_one_key(db: Database) -> None:
    """Two app hosts a day apart write one key: every write lands, in order.

    Since writes stamp the platform clock under the key's lock, a host whose
    clock is behind stamped "now" before the instant the faster host had just
    recorded: its replace found nothing to close at its now and its open
    overlapped the faster host's interval -- refused (409). Each write's
    default instant is now ``held_now()``: ``max(utc_now(), the key's latest
    recorded write)``. Host A runs a day ahead, host B on the real clock; the
    process's clock is moved between them (it is process-wide, as a host's
    clock is), so each write reads its own host's clock.
    """
    key = {"org_id": 400}
    skew = timedelta(days=1)
    with shifted_wall_clock() as clock:
        clock.advance(skew)  # host A
        a1 = await IlPeriod.open(key, valid_until=None, plan="a1")
        clock.step_back(skew)  # host B
        boundary = a1.created_at
        b1 = await IlPeriod.replace(key, valid_until=None, plan="b1")
        check(
            "the lagging host's replace lands at the key's boundary, not before it",
            b1.valid_from == boundary and utc_now() < boundary,
            f"b1 from {b1.valid_from}, boundary {boundary}",
        )
        clock.advance(skew)  # host A
        a2 = await IlPeriod.replace(key, valid_until=None, plan="a2")
        check(
            "the faster host stamps its own clock, past the boundary",
            a2.valid_from > b1.created_at and a2.valid_from >= b1.valid_from,
            f"a2 from {a2.valid_from}",
        )
        clock.step_back(skew)  # host B
        closed = await IlPeriod.close(key, by=7, reason="lagging close")
        check(
            "the lagging host's close ends the interval at the boundary",
            closed is not None
            and closed.id == a2.id
            and closed.valid_until == a2.created_at
            and closed.ended_at == a2.created_at,
            f"closed {closed}",
        )
        b2 = await IlPeriod.open(key, valid_until=None, plan="b2")
        check(
            "the lagging host's open starts where the close ended",
            b2.valid_from == a2.created_at,
            f"b2 from {b2.valid_from}, close at {a2.created_at}",
        )
        own_open: IntervalConflictError | None = None
        try:
            await IlPeriod.open(key, valid_from=utc_now(), valid_until=None, plan="x")
        except IntervalConflictError as exc:
            own_open = exc
        own_replace: IntervalConflictError | None = None
        try:
            await IlPeriod.replace(key, at=utc_now(), valid_until=None, plan="y")
        except IntervalConflictError as exc:
            own_replace = exc
        check(
            "an instant the lagging host names before the boundary is refused by name",
            own_open is not None and own_replace is not None,
            f"open: {own_open!r}, replace: {own_replace!r}",
        )
    rows = await IlPeriod.objects.filter(org_id=400).order_by("id").all()
    check(
        "the key's history is the writes in lock order, each ending where the "
        "next starts",
        [row.plan for row in rows] == ["a1", "b1", "a2", "b2"]
        and all(
            earlier.valid_until == later.valid_from
            for earlier, later in zip(rows, rows[1:], strict=False)
        )
        and all(
            earlier.valid_from <= later.valid_from
            for earlier, later in zip(rows, rows[1:], strict=False)
        )
        and rows[-1].valid_until is None,
        [(row.plan, row.valid_from, row.valid_until) for row in rows],
    )


async def run() -> bool:
    db = Database(DB_URL, max_size=RACERS + 24)
    await db.connect()
    set_db(db)
    try:
        for model in (IlPeriod, IlBooking, IlLock, IlScoped):
            await create_table_for_model(model, db=db, drop=True)
        test_ddl()
        await test_database_refuses_overlap(db)
        await test_repair(db)
        await test_rekeyed_ledger(db)
        await test_enum_key(db)
        await test_locked_key(db)
        await test_ledger_concurrency(db)
        await test_current_and_history(db)
        await test_one_clock_for_the_pair(db)
        await test_skewed_hosts_on_one_key(db)
    finally:
        for table in ("il_periods", "il_bookings", "il_locks", "il_scoped"):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
