"""Columns fixed once a row exists, held by the database and refused by the ORM.

What was missing: ``Meta.append_only`` fixes a whole row, and nothing fixed
PART of one. A contract's take rate, a usage record's facts, an offer's terms
stayed UPDATE-able by any writer, and the next re-rating read the edit as
history. ``Meta.immutable_columns`` names the fixed columns,
``Meta.mutable_columns`` names the only changing ones, and an interval ledger
freezes its terms with ``LedgerConfig.frozen``. ``hyper setup`` installs a
BEFORE UPDATE trigger refusing a change with SQLSTATE 23H03
(``ImmutableColumnError``); the ORM refuses the same write before sending it.

What this proves, against real tables in this file's own schema:

* declarations: both forms at once, an unknown column, a managed column named
  fixed, a freeze beside ``append_only``, an empty ``immutable_columns``, a
  proxy re-declaring, and a frozen ledger beside ``immutable_columns`` are
  refused at class creation, by name;
* the database: a raw UPDATE of a fixed column is refused with 23H03 naming
  the column, raw UPDATEs of a changing column and of a fixed column to its
  own value pass, DELETE is untouched (but refused on a frozen ledger, unless
  it also declares ``deletable`` — whose columns stay fixed);
* the ORM: ``update()``, ``transition()``, ``bulk_update()``, an upsert and
  ``save()`` (a changed column, and ``update_fields``) are refused with the
  ORM's message before the statement is sent; a changing column still saves;
  a dict column changed IN PLACE reaches the trigger and is refused there;
* ``mutable_columns`` fixes every other column, created_at included, while
  ``updated_at`` still moves;
* a frozen ledger closes and replaces through its own verbs, while an edit of
  its payload, a longer or retroactive ``valid_until`` and any change to a
  closed interval are refused;
* skewed hosts (the platform's clock moved, the database's not): a host a day
  behind the database closes and replaces a frozen ledger "now", a ledger
  ended at the database's clock closes from a host a day ahead, and an end
  before the row was written is refused whatever instant the write claims;
* migrations: the diff is empty after setup, a dropped trigger is re-added by
  the repair, a trigger from another declaration is replaced, and a second
  repair does nothing.

Peak RSS: 75 MB from the run JSON (the interpreter and native module; a few
dozen rows).

Run: uv run hyper-test immutable_columns
"""

# hyper-test: db_isolated

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import ImmutableColumnError
from hyperdjango.immutable_columns import (
    ColumnFreeze,
    immutable_columns_trigger,
)
from hyperdjango.intervals import IntervalLedgerMixin
from hyperdjango.migrations import (
    AddTableTrigger,
    DatabaseIntrospector,
    DropTableTrigger,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
    model_triggers,
)
from hyperdjango.table_triggers import drop_trigger_sql
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.clock import shifted_wall_clock

DB_URL = isolated_database_url()
FAR_PAST = datetime(2020, 1, 1, tzinfo=UTC)


class IcContract(TimestampMixin, Model):
    class Meta:
        table = "ic_contracts"
        immutable_columns = ("take_bps", "terms")

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(unique=True)
    take_bps: int = Field()
    terms: dict = Field(default_factory=dict)
    note: str = Field(default="")


class IcUsage(TimestampMixin, Model):
    class Meta:
        table = "ic_usage"
        mutable_columns = ("finality",)

    id: int = Field(primary_key=True, auto=True)
    source: str = Field()
    quantity: int = Field()
    finality: str = Field(default="provisional")


class IcOffer(IntervalLedgerMixin, TimestampMixin, Model):
    class Meta:
        table = "ic_offers"

    class LedgerConfig:
        key = ("listing_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    listing_id: int = Field()
    price: int = Field()


class IcHold(IntervalLedgerMixin, TimestampMixin, Model):
    """A frozen ledger with one more changing column of its own."""

    class Meta:
        table = "ic_holds"
        mutable_columns = ("released",)

    class LedgerConfig:
        key = ("request_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    request_id: int = Field()
    amount: int = Field()
    released: bool = Field(default=False)


class IcVersion(IntervalLedgerMixin, TimestampMixin, Model):
    """A frozen ledger whose rows may go whole (an organization's purge)."""

    class Meta:
        table = "ic_versions"

    class LedgerConfig:
        key = ("owner_id",)
        frozen = True
        deletable = True

    id: int = Field(primary_key=True, auto=True)
    owner_id: int = Field()
    body: str = Field()


TABLES = ("ic_contracts", "ic_usage", "ic_offers", "ic_holds", "ic_versions")


def _refused(build) -> str:
    try:
        build()
    except TypeError as exc:
        return str(exc)
    return ""


def test_declarations() -> None:
    def both() -> None:
        class _Both(TimestampMixin, Model):
            class Meta:
                table = "ic_both"
                immutable_columns = ("a",)
                mutable_columns = ("b",)

            id: int = Field(primary_key=True, auto=True)
            a: int = Field()
            b: int = Field()

    def unknown() -> None:
        class _Unknown(TimestampMixin, Model):
            class Meta:
                table = "ic_unknown"
                immutable_columns = ("nope",)

            id: int = Field(primary_key=True, auto=True)

    def managed() -> None:
        class _Managed(TimestampMixin, Model):
            class Meta:
                table = "ic_managed"
                immutable_columns = ("updated_at",)

            id: int = Field(primary_key=True, auto=True)

    def append_only() -> None:
        class _AppendOnly(TimestampMixin, Model):
            class Meta:
                table = "ic_append"
                append_only = True
                mutable_columns = ()

            id: int = Field(primary_key=True, auto=True)

    def empty() -> None:
        class _Empty(TimestampMixin, Model):
            class Meta:
                table = "ic_empty"
                immutable_columns = ()

            id: int = Field(primary_key=True, auto=True)

    def proxy() -> None:
        class _Proxy(IcContract):
            class Meta:
                proxy = True
                immutable_columns = ("note",)

    def ledger_immutable() -> None:
        class _LedgerImmutable(IntervalLedgerMixin, TimestampMixin, Model):
            class Meta:
                table = "ic_ledger_bad"
                immutable_columns = ("x",)

            class LedgerConfig:
                key = ("k",)
                frozen = True

            id: int = Field(primary_key=True, auto=True)
            k: int = Field()
            x: int = Field()

    messages = {
        "both": _refused(both),
        "unknown": _refused(unknown),
        "managed": _refused(managed),
        "append_only": _refused(append_only),
        "empty": _refused(empty),
        "proxy": _refused(proxy),
        "ledger": _refused(ledger_immutable),
    }
    check(
        "both forms at once are refused",
        "both Meta.immutable_columns and" in messages["both"],
        messages["both"],
    )
    check(
        "an unknown column is refused by name",
        "['nope']" in messages["unknown"],
        messages["unknown"],
    )
    check(
        "a column every write moves cannot be fixed",
        "['updated_at']" in messages["managed"],
        messages["managed"],
    )
    check(
        "a freeze beside append_only is refused",
        "append_only" in messages["append_only"],
        messages["append_only"],
    )
    check(
        "an empty immutable_columns is refused",
        "names no column" in messages["empty"],
        messages["empty"],
    )
    check(
        "a proxy cannot re-declare the table's freeze",
        "immutable_columns" in messages["proxy"],
        messages["proxy"],
    )
    check(
        "a frozen ledger refuses immutable_columns beside it",
        "LedgerConfig.frozen" in messages["ledger"],
        messages["ledger"],
    )

    freeze = IcContract._meta.column_freeze
    usage = IcUsage._meta.column_freeze
    check(
        "immutable_columns fixes exactly the named columns",
        freeze is not None
        and freeze.freezes("take_bps")
        and freeze.freezes("terms")
        and not freeze.freezes("note"),
        repr(freeze),
    )
    check(
        "mutable_columns fixes the rest, keeping the managed stamp writable",
        usage is not None
        and usage.freezes("source")
        and usage.freezes("created_at")
        and not usage.freezes("finality")
        and not usage.freezes("updated_at"),
        repr(usage),
    )
    ddl = "\n".join(generate_ddl_for_model(IcContract))
    names = [t.name for t in model_triggers(IcContract)]
    check(
        "the DDL installs the trigger, named by its content",
        len(names) == 1
        and names[0].startswith("hyper_immutable_columns_")
        and names[0] in ddl
        and "BEFORE UPDATE" in ddl
        and "23H03" in ddl,
        str(names),
    )


async def _db_error(db: Database, sql: str, *params) -> ImmutableColumnError | None:
    try:
        await db.execute(sql, *params)
    except ImmutableColumnError as exc:
        return exc
    return None


async def test_database_holds_it(db: Database) -> None:
    row = IcContract(code="c1", take_bps=250, terms={"deadline": "P7D"})
    await row.save()
    error = await _db_error(
        db, "UPDATE ic_contracts SET take_bps = 300 WHERE id = $1", row.id
    )
    check(
        "a raw UPDATE of a fixed column is refused with 23H03, naming the column",
        error is not None
        and error.sqlstate == "23H03"
        and "ic_contracts.take_bps" in str(error),
        repr(error),
    )
    error = await _db_error(
        db,
        'UPDATE ic_contracts SET terms = \'{"deadline": "P30D"}\' WHERE id = $1',
        row.id,
    )
    check("a raw UPDATE of a fixed jsonb column is refused", error is not None)
    await db.execute(
        "UPDATE ic_contracts SET note = 'renewed', take_bps = 250 WHERE id = $1",
        row.id,
    )
    stored = await db.query_one(
        "SELECT note, take_bps FROM ic_contracts WHERE id = $1", row.id
    )
    check(
        "a changing column updates, and a fixed one set to its own value passes",
        stored["note"] == "renewed" and stored["take_bps"] == 250,
        repr(stored),
    )
    await IcContract(code="gone", take_bps=1).save()
    await db.execute("DELETE FROM ic_contracts WHERE code = 'gone'")
    left = await db.query_val("SELECT count(*) FROM ic_contracts WHERE code = 'gone'")
    check("DELETE is untouched (append_only's job, not this one's)", left == 0)


async def _orm_error(action) -> ImmutableColumnError | None:
    try:
        await action()
    except ImmutableColumnError as exc:
        return exc
    return None


async def test_orm_refuses_first(db: Database) -> None:
    await IcContract(code="c2", take_bps=100, terms={"a": 1}).save()

    error = await _orm_error(
        lambda: IcContract.objects.filter(code="c2").update(take_bps=5)
    )
    check(
        "update() of a fixed column is refused by the ORM, before the statement",
        error is not None
        and "objects.update() would write ['take_bps']" in str(error)
        and error.sqlstate == "23H03",
        repr(error),
    )
    error = await _orm_error(
        lambda: IcContract.objects.filter(code="c2").transition(
            expect={"take_bps": 100}, set={"take_bps": 7}
        )
    )
    check("transition() of a fixed column is refused", error is not None, repr(error))
    loaded = await IcContract.objects.get(code="c2")
    loaded.take_bps = 9
    error = await _orm_error(
        lambda: IcContract.objects.bulk_update([loaded], ["take_bps"])
    )
    check(
        "bulk_update() of a fixed column is refused",
        error is not None and "bulk_update" in str(error),
        repr(error),
    )
    error = await _orm_error(
        lambda: IcContract.objects.bulk_create(
            [IcContract(code="c2", take_bps=1)],
            update_conflicts=True,
            unique_fields=["code"],
            update_fields=["take_bps"],
        )
    )
    check("an upsert that updates a fixed column is refused", error is not None)
    error = await _orm_error(loaded.save)
    check(
        "save() of a stored row whose fixed column changed is refused by the ORM",
        error is not None
        and "save() would change ['take_bps']" in str(error)
        and "Meta.immutable_columns" in str(error),
        repr(error),
    )
    fresh = await IcContract.objects.get(code="c2")
    fresh.note = "ok"
    await fresh.save()
    fresh.take_bps = 1
    error = await _orm_error(lambda: fresh.save(update_fields=["take_bps"]))
    again = await IcContract.objects.get(code="c2")
    check(
        "a changing column saves; update_fields naming a changed fixed one is refused",
        again.note == "ok" and again.take_bps == 100 and error is not None,
        f"note={again.note!r} take={again.take_bps} error={error!r}",
    )
    await IcContract.objects.filter(code="c2").update(note="set-based")
    check(
        "a set-based update of a changing column still runs",
        (await IcContract.objects.get(code="c2")).note == "set-based",
    )

    in_place = await IcContract.objects.get(code="c2")
    in_place.terms["a"] = 2
    error = await _orm_error(in_place.save)
    check(
        "a fixed dict changed in place reaches the trigger and is refused there",
        error is not None and "immutable column ic_contracts.terms" in str(error),
        repr(error),
    )
    untouched = await IcContract.objects.get(code="c2")
    untouched.note = "dict untouched"
    await untouched.save()
    check(
        "a loaded dict left alone does not block a save of another column",
        (await IcContract.objects.get(code="c2")).note == "dict untouched",
    )


async def test_mutable_columns(db: Database) -> None:
    usage = IcUsage(source="router", quantity=10)
    await usage.save()
    loaded = await IcUsage.objects.get(id=usage.id)
    stamped = loaded.updated_at
    loaded.finality = "final"
    await loaded.save()
    after = await IcUsage.objects.get(id=usage.id)
    check(
        "the changing column saves and updated_at still moves",
        after.finality == "final" and after.updated_at >= stamped,
        f"{after.finality} {after.updated_at} {stamped}",
    )
    raw = [
        await _db_error(
            db, f"UPDATE ic_usage SET {column} = {value} WHERE id = $1", usage.id
        )
        for column, value in (
            ("source", "'provider'"),
            ("quantity", "99"),
            ("created_at", "now() - interval '1 day'"),
        )
    ]
    check(
        "every other column, created_at included, is fixed at the database",
        all(error is not None for error in raw),
        repr(raw),
    )
    error = await _orm_error(
        lambda: IcUsage.objects.filter(id=usage.id).update(quantity=1)
    )
    check(
        "and refused by the ORM",
        error is not None and "Meta.mutable_columns" in str(error),
        repr(error),
    )


async def test_frozen_ledger(db: Database) -> None:
    now = datetime.now(UTC)
    offer = await IcOffer.open(
        {"listing_id": 1}, valid_from=FAR_PAST, valid_until=None, price=10
    )
    error = await _db_error(
        db, "UPDATE ic_offers SET price = 11 WHERE id = $1", offer.id
    )
    check(
        "a frozen ledger's payload is fixed at the database",
        error is not None,
        repr(error),
    )
    error = await _orm_error(
        lambda: IcOffer.objects.filter(id=offer.id).update(price=12)
    )
    check(
        "and at the ORM, naming LedgerConfig.frozen",
        error is not None and "LedgerConfig.frozen" in str(error),
        repr(error),
    )
    await db.execute(
        "UPDATE ic_offers SET valid_until = $1 WHERE id = $2",
        now + timedelta(days=30),
        offer.id,
    )
    later = await _db_error(
        db,
        "UPDATE ic_offers SET valid_until = $1 WHERE id = $2",
        now + timedelta(days=60),
        offer.id,
    )
    past = await _db_error(
        db,
        "UPDATE ic_offers SET valid_until = $1 WHERE id = $2",
        now - timedelta(days=1),
        offer.id,
    )
    reopened = await _db_error(
        db, "UPDATE ic_offers SET valid_until = NULL WHERE id = $1", offer.id
    )
    check(
        "valid_until may be cut short, not lengthened, reopened or moved into the past",
        later is not None and past is not None and reopened is not None,
        f"later={later!r} past={past!r} reopened={reopened!r}",
    )

    replaced = await IcOffer.replace(
        {"listing_id": 1}, valid_until=None, by=7, reason="new terms", price=20
    )
    closed = await IcOffer.objects.get(id=offer.id)
    check(
        "replace() closes the old interval and opens the next through the freeze",
        closed.ended_at is not None
        and closed.ended_by == 7
        and replaced.price == 20
        and replaced.valid_from == closed.valid_until,
        f"closed={closed!r} replaced={replaced!r}",
    )
    sealed = await _db_error(
        db, "UPDATE ic_offers SET reason = 'edited' WHERE id = $1", offer.id
    )
    check(
        "a closed interval is sealed: even its reason no longer changes",
        sealed is not None and "sealed row of ic_offers" in str(sealed),
        repr(sealed),
    )
    closed.reason = "edited"
    error = await _orm_error(closed.save)
    check(
        "the ORM refuses a save of a sealed interval",
        error is not None and "sealed" in str(error),
        repr(error),
    )
    ended = await IcOffer.close({"listing_id": 1}, by=8, reason="delisted")
    check(
        "close() of the current interval runs under the freeze",
        ended is not None and ended.reason == "delisted",
        repr(ended),
    )

    hold = await IcHold.open(
        {"request_id": 1}, valid_from=FAR_PAST, valid_until=None, amount=5
    )
    await IcHold.objects.filter(id=hold.id).update(released=True)
    error = await _orm_error(lambda: IcHold.objects.filter(id=hold.id).update(amount=6))
    check(
        "a ledger's own mutable_columns join its closing columns; the payload stays fixed",
        (await IcHold.objects.get(id=hold.id)).released and error is not None,
        repr(error),
    )

    # A frozen ledger's rows are history: no DELETE, sealed or open.
    rows_before = await db.query_val("SELECT count(*) FROM ic_offers")
    sealed_delete = await _db_error(db, "DELETE FROM ic_offers WHERE id = $1", offer.id)
    open_delete = await _db_error(db, "DELETE FROM ic_holds WHERE id = $1", hold.id)
    check(
        "the database refuses a DELETE of a frozen ledger's row, sealed or open",
        sealed_delete is not None
        and "undeletable row of ic_offers" in str(sealed_delete)
        and open_delete is not None
        and await db.query_val("SELECT count(*) FROM ic_offers") == rows_before,
        f"sealed={sealed_delete!r} open={open_delete!r}",
    )
    by_queryset = await _orm_error(lambda: IcOffer.objects.filter(id=offer.id).delete())
    by_instance = await _orm_error(closed.delete)
    check(
        "and the ORM refuses both delete verbs before sending them, naming "
        "LedgerConfig.frozen",
        by_queryset is not None
        and by_instance is not None
        and "LedgerConfig.frozen" in str(by_queryset)
        and "LedgerConfig.frozen" in str(by_instance),
        f"queryset={by_queryset!r} instance={by_instance!r}",
    )


async def test_frozen_ledger_on_skewed_hosts(db: Database) -> None:
    """The moment a frozen ledger's end may not precede: the earlier of the
    database's now() and the instant the write carries.

    A ledger closes at its held_now() -- the platform's clock. Judged on the
    database's now() alone, a host whose clock is behind the database's by
    more than its transaction was refused closing "now": its end read as the
    past. A subsystem that ends intervals at the database's lock clock while
    the close records a platform instant ahead of it closes too. An end past
    on both clocks is still refused."""
    with shifted_wall_clock() as clock:
        clock.step_back(timedelta(days=1))  # this host: a day behind the database
        opened = await IcOffer.open({"listing_id": 5}, valid_until=None, price=1)
        closed = await IcOffer.close({"listing_id": 5}, by=3, reason="lagging")
        db_now = await db.query_val("SELECT clock_timestamp()")
        check(
            "a host a day behind the database closes a frozen ledger now: its "
            "end, the instant the close carries, is a day before the "
            "database's now()",
            closed is not None
            and closed.valid_until == closed.ended_at
            and opened.valid_from <= closed.valid_until
            and closed.valid_until < db_now - timedelta(hours=23),
            f"closed={closed!r} db_now={db_now}",
        )
        await IcOffer.open({"listing_id": 6}, valid_until=None, price=1)
        replaced = await IcOffer.replace(
            {"listing_id": 6}, valid_until=None, reason="lagging", price=2
        )
        check(
            "and replaces one: the old interval ends where the new begins",
            replaced.price == 2 and replaced.valid_from < db_now - timedelta(hours=23),
            repr(replaced),
        )
        past = closed.valid_until - timedelta(days=1)
        await IcOffer.open(
            {"listing_id": 7}, valid_from=FAR_PAST, valid_until=None, price=1
        )
        retroactive = await _db_error(
            db,
            "UPDATE ic_offers SET valid_until = $1, ended_at = $1 "
            "WHERE listing_id = 7 AND ended_at IS NULL",
            past,
        )
        check(
            "an end a day before the row was written is refused, whatever "
            "instant the write claims to carry",
            retroactive is not None
            and "not before the moment of the write" in str(retroactive),
            repr(retroactive),
        )
        clock.advance(timedelta(days=2))  # this host: a day ahead of the database
        lock_clock = await db.query_val("SELECT clock_timestamp()")
        await IcOffer.open(
            {"listing_id": 8}, valid_from=lock_clock, valid_until=None, price=1
        )
        async with db.transaction():
            at = await db.query_val("SELECT clock_timestamp()")
            ended = await IcOffer.close({"listing_id": 8}, at=at, db=db)
        check(
            "a ledger ended at the database's clock closes from a host a day "
            "ahead of it, its close recorded at the platform's instant",
            ended is not None
            and ended.valid_until == at
            and ended.ended_at is not None
            and ended.ended_at > at + timedelta(hours=23),
            repr(ended),
        )


async def test_deletable_frozen_ledger(db: Database) -> None:
    def unfrozen_deletable() -> None:
        class _Bad(IntervalLedgerMixin, TimestampMixin, Model):
            class Meta:
                table = "ic_bad_deletable"

            class LedgerConfig:
                key = ("k",)
                deletable = True

            id: int = Field(primary_key=True, auto=True)
            k: int = Field()

    try:
        unfrozen_deletable()
        refusal = ""
    except ValueError as exc:
        refusal = str(exc)
    check(
        "deletable without frozen is refused at class creation",
        "deletable means something only for a frozen ledger" in refusal,
        refusal,
    )
    first = await IcVersion.open({"owner_id": 1}, valid_until=None, body="v1")
    edited = await _db_error(
        db, "UPDATE ic_versions SET body = 'x' WHERE id = $1", first.id
    )
    check(
        "a deletable frozen ledger's columns are still fixed",
        edited is not None and edited.sqlstate == "23H03",
        repr(edited),
    )
    await db.execute("DELETE FROM ic_versions WHERE id = $1", first.id)
    second = await IcVersion.open({"owner_id": 2}, valid_until=None, body="v1")
    await IcVersion.objects.filter(id=second.id).delete()
    left = await db.query_val("SELECT count(*) FROM ic_versions")
    check(
        "and its rows may be deleted whole, raw and through the ORM",
        left == 0,
        str(left),
    )


async def test_migrations(db: Database) -> None:
    only = frozenset(TABLES)
    models = [IcContract, IcUsage, IcOffer, IcHold, IcVersion]

    async def diff() -> list[str]:
        snapshot = await DatabaseIntrospector.introspect(db, only_tables=only)
        ops = SchemaDiffer.diff([ModelExtractor.extract(m) for m in models], snapshot)
        return [op.description() for op in ops]

    check("after setup the migration diff is empty", await diff() == [], "")

    (declared,) = model_triggers(IcContract)
    await db.execute(drop_trigger_sql("ic_contracts", declared.name))
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"ic_contracts"})
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(IcContract)], snapshot)
    check(
        "a dropped trigger is a diff that adds it",
        [type(op) for op in ops] == [AddTableTrigger],
        str([op.description() for op in ops]),
    )
    other = immutable_columns_trigger(
        "ic_contracts",
        ColumnFreeze(source="test", immutable=frozenset({"note"})),
        IcContract._meta.fields,
    )
    await db.execute(other.create_sql())
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"ic_contracts"})
    )
    kinds = sorted(
        type(op).__name__
        for op in SchemaDiffer.diff([ModelExtractor.extract(IcContract)], snapshot)
    )
    check(
        "a trigger from another declaration is replaced: one add, one drop",
        kinds == [AddTableTrigger.__name__, DropTableTrigger.__name__],
        str(kinds),
    )
    repair = await SchemaRepairer.repair(db, IcContract)
    again = await SchemaRepairer.repair(db, IcContract)
    check(
        "the repair installs the declared trigger, and a second one does nothing",
        repair.added_triggers == (declared.name,) and not again.changed,
        f"repair={repair} again={again}",
    )
    error = await _db_error(db, "UPDATE ic_contracts SET take_bps = take_bps + 1")
    check("the repaired trigger holds", error is not None)
    check("and the diff is empty again", await diff() == [], "")


async def run() -> bool:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    try:
        for model in (IcContract, IcUsage, IcOffer, IcHold, IcVersion):
            await create_table_for_model(model, db=db, drop=True)
        test_declarations()
        await test_database_holds_it(db)
        await test_orm_refuses_first(db)
        await test_mutable_columns(db)
        await test_frozen_ledger(db)
        await test_frozen_ledger_on_skewed_hosts(db)
        await test_deletable_frozen_ledger(db)
        await test_migrations(db)
    finally:
        for table in TABLES:
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
