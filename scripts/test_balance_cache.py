"""Running balances the database keeps: ``Meta.balances``.

What was missing: a journal's balance per key (what an organization owes, in
one currency) was the signed sum of every line it ever had, read on every
check — a read that grows with the journal's history, forever.
``Meta.balances = (BalanceCache(...),)`` makes ``hyper setup`` install two
statement triggers (transition tables) that keep the balance in a model of
its own, sharded per writing backend.

What this proves, against real tables in this file's own schema:

* declarations: a journal that is not append_only, a key or amount column the
  journal lacks, a float amount, a balance model with no unique key over its
  key and shard, a non-integer shard, a value that is not a BalanceCache, an
  abstract model declaring one, and two journals keeping one balance under
  different keys are refused when the class is built;
* inserts: lines of two organizations in two currencies on both sides, over
  two journals, keep each key's balance at debits less credits, exactly; a
  line outside ``where`` and a line whose key has a NULL are not counted; a
  statement of many lines is one upsert; a rolled-back insert leaves the
  balance as it was;
* shards: two backends writing one key land on their own shard rows (chosen
  by backend) and neither waits on the other's open transaction;
* delete: lines written by raw SQL are kept too, and the retention sweeper's
  delete of those past the window takes them away from the balance;
* drift: ``balance_drift`` names a key written some other way, and
  ``reconcile_balances`` sets it from the lines (a second pass finds none);
* migrations: the diff is empty after setup;
* the measure: a one-line journal insert's median cost with and without the
  balance's trigger is printed (nothing asserted on a clock).

Peak RSS: about 80 MB from the run JSON (the interpreter and native module;
a few hundred rows).

Run: uv run hyper-test balance_cache
"""

# hyper-test: db_isolated

import asyncio
import statistics
from datetime import timedelta
from decimal import Decimal
from time import perf_counter

from hyperdjango.balances import BalanceCache, balance_drift, reconcile_balances
from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Q
from hyperdjango.migrations import DatabaseIntrospector, ModelExtractor, SchemaDiffer
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model, model_triggers
from hyperdjango.retention import Retention, sweep_retention
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
SHARDS = 64
SPARE_POOLS = 8
MEASURED_WRITES = 500
"""One-line journal inserts per arm of the measure."""
"""Pools tried for a backend on another shard than the first writer's."""
KEEP = timedelta(days=1)


class BcBalance(TimestampMixin, Model):
    class Meta:
        table = "bc_balances"
        unique_together = [("org_id", "currency", "shard")]

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    currency: str = Field(max_length=3)
    shard: int = Field()
    balance: Decimal = Field(max_digits=28, decimal_places=6, default=Decimal(0))


_RECEIVABLE = Q(account="receivable")


def _cache() -> BalanceCache:
    return BalanceCache(
        BcBalance,
        key=(("party_org_id", "org_id"), ("currency", "currency")),
        where=_RECEIVABLE,
        shards=SHARDS,
    )


class BcLine(TimestampMixin, Model):
    class Meta:
        table = "bc_lines"
        append_only = True
        retention = Retention(keep=KEEP)
        balances = (_cache(),)

    id: int = Field(primary_key=True, auto=True)
    party_org_id: int | None = Field(default=None)
    currency: str = Field(max_length=3)
    account: str = Field()
    side: str = Field()
    amount: Decimal = Field(max_digits=20, decimal_places=6)


class BcOther(TimestampMixin, Model):
    """A second journal keeping the same balance (a receivable spans four)."""

    class Meta:
        table = "bc_other_lines"
        append_only = True
        balances = (_cache(),)

    id: int = Field(primary_key=True, auto=True)
    party_org_id: int | None = Field(default=None)
    currency: str = Field(max_length=3)
    account: str = Field()
    side: str = Field()
    amount: Decimal = Field(max_digits=20, decimal_places=6)


class BcPlain(TimestampMixin, Model):
    """The same journal keeping no balance — the measure's other arm."""

    class Meta:
        table = "bc_plain_lines"
        append_only = True

    id: int = Field(primary_key=True, auto=True)
    party_org_id: int | None = Field(default=None)
    currency: str = Field(max_length=3)
    account: str = Field()
    side: str = Field()
    amount: Decimal = Field(max_digits=20, decimal_places=6)


def _refused(build) -> str:
    try:
        build()
    except TypeError as exc:
        return str(exc)
    return ""


def test_declarations() -> None:
    print("\n── declarations ──")

    def mutable() -> None:
        class _Mutable(TimestampMixin, Model):
            class Meta:
                table = "bc_mutable"
                balances = (_cache(),)

            id: int = Field(primary_key=True, auto=True)
            party_org_id: int = Field()
            currency: str = Field(max_length=3)
            account: str = Field()
            side: str = Field()
            amount: Decimal = Field(max_digits=20, decimal_places=6)

    def missing() -> None:
        class _Missing(TimestampMixin, Model):
            class Meta:
                table = "bc_missing"
                append_only = True
                balances = (_cache(),)

            id: int = Field(primary_key=True, auto=True)
            currency: str = Field(max_length=3)
            account: str = Field()
            side: str = Field()
            amount: Decimal = Field(max_digits=20, decimal_places=6)

    def floating() -> None:
        class _Float(TimestampMixin, Model):
            class Meta:
                table = "bc_float"
                append_only = True
                balances = (_cache(),)

            id: int = Field(primary_key=True, auto=True)
            party_org_id: int = Field()
            currency: str = Field(max_length=3)
            account: str = Field()
            side: str = Field()
            amount: float = Field()

    def no_unique() -> None:
        class _Loose(TimestampMixin, Model):
            class Meta:
                table = "bc_loose"

            id: int = Field(primary_key=True, auto=True)
            org_id: int = Field()
            currency: str = Field(max_length=3)
            shard: int = Field()
            balance: Decimal = Field(max_digits=28, decimal_places=6)

        class _Into(TimestampMixin, Model):
            class Meta:
                table = "bc_into_loose"
                append_only = True
                balances = (
                    BalanceCache(
                        _Loose,
                        key=(("party_org_id", "org_id"), ("currency", "currency")),
                    ),
                )

            id: int = Field(primary_key=True, auto=True)
            party_org_id: int = Field()
            currency: str = Field(max_length=3)
            side: str = Field()
            amount: Decimal = Field(max_digits=20, decimal_places=6)

    def text_shard() -> None:
        class _TextShard(TimestampMixin, Model):
            class Meta:
                table = "bc_text_shard"
                unique_together = [("org_id", "currency", "shard")]

            id: int = Field(primary_key=True, auto=True)
            org_id: int = Field()
            currency: str = Field(max_length=3)
            shard: str = Field()
            balance: Decimal = Field(max_digits=28, decimal_places=6)

        class _Into(TimestampMixin, Model):
            class Meta:
                table = "bc_into_text"
                append_only = True
                balances = (
                    BalanceCache(
                        _TextShard,
                        key=(("party_org_id", "org_id"), ("currency", "currency")),
                    ),
                )

            id: int = Field(primary_key=True, auto=True)
            party_org_id: int = Field()
            currency: str = Field(max_length=3)
            side: str = Field()
            amount: Decimal = Field(max_digits=20, decimal_places=6)

    def not_a_cache() -> None:
        class _Wrong(TimestampMixin, Model):
            class Meta:
                table = "bc_wrong"
                append_only = True
                balances = ("balance",)

            id: int = Field(primary_key=True, auto=True)

    def abstract() -> None:
        class _Abstract(TimestampMixin, Model):
            class Meta:
                abstract = True
                balances = (_cache(),)

            party_org_id: int = Field()

    def other_key() -> None:
        class _OtherKey(TimestampMixin, Model):
            class Meta:
                table = "bc_other_key"
                append_only = True
                balances = (
                    BalanceCache(
                        BcBalance,
                        key=(("party_org_id", "org_id"), ("ccy", "currency")),
                        # Another balance column than the other journals keep.
                        column="id",
                    ),
                )

            id: int = Field(primary_key=True, auto=True)
            party_org_id: int = Field()
            ccy: str = Field(max_length=3)
            side: str = Field()
            amount: Decimal = Field(max_digits=20, decimal_places=6)

    cases = {
        "a journal that is not append_only": (mutable, "append_only"),
        "a key column the journal lacks": (missing, "'party_org_id' is not a column"),
        "a float amount": (floating, "exact number"),
        "no unique key over the key and shard": (no_unique, "unique key"),
        "a text shard column": (text_shard, "integer column"),
        "a value that is not a BalanceCache": (not_a_cache, "BalanceCache"),
        "an abstract model declaring one": (abstract, "abstract model"),
        "a second journal keeping the balance under another shape": (
            other_key,
            "every journal keeping it must use the same",
        ),
    }
    for what, (build, named) in cases.items():
        message = _refused(build)
        check(f"refused when the class is built: {what}", named in message, message)


async def _balance(db: Database, org_id: int, currency: str) -> Decimal:
    value = await db.query_val(
        "SELECT coalesce(sum(balance), 0) FROM bc_balances "
        "WHERE org_id = $1 AND currency = $2",
        org_id,
        currency,
    )
    return Decimal(value)


def _line(
    org: int | None, currency: str, account: str, side: str, amount: str
) -> BcLine:
    return BcLine(
        party_org_id=org,
        currency=currency,
        account=account,
        side=side,
        amount=Decimal(amount),
    )


async def test_inserts(db: Database) -> None:
    print("\n── inserts ──")
    await BcLine.objects.using(db).bulk_create(
        [
            _line(1, "USD", "receivable", "debit", "10.50"),
            _line(1, "USD", "receivable", "credit", "0.25"),
            _line(1, "EUR", "receivable", "debit", "3"),
            _line(2, "USD", "receivable", "debit", "7.000001"),
            _line(1, "USD", "revenue", "credit", "100"),
            _line(None, "USD", "receivable", "debit", "999"),
        ]
    )
    await BcOther.objects.using(db).bulk_create(
        [
            BcOther(
                party_org_id=1,
                currency="USD",
                account="receivable",
                side="credit",
                amount=Decimal("0.25"),
            )
        ]
    )
    check(
        "each key's balance is its debits less its credits over both journals, "
        "exactly; a line outside where and a line with no party are not counted",
        await _balance(db, 1, "USD") == Decimal("10.00")
        and await _balance(db, 1, "EUR") == Decimal(3)
        and await _balance(db, 2, "USD") == Decimal("7.000001"),
        f"{await _balance(db, 1, 'USD')} {await _balance(db, 1, 'EUR')} "
        f"{await _balance(db, 2, 'USD')}",
    )
    rows = await db.query_val("SELECT count(*) FROM bc_balances")
    check(
        "one statement of many lines is one row per key it touched (on the "
        "writer's shard)",
        rows == 3,
        f"{rows} rows",
    )
    try:
        async with db.transaction():
            await BcLine.objects.using(db).bulk_create(
                [_line(1, "USD", "receivable", "debit", "5")]
            )
            raise RuntimeError("rolled back")
    except RuntimeError:
        pass
    check(
        "a rolled-back insert leaves the balance as it was",
        await _balance(db, 1, "USD") == Decimal("10.00"),
    )


async def test_shards(db: Database) -> None:
    print("\n── shards ──")
    # Pools of equal parameters are one pool: each writer gets a size of its
    # own, so each is its own backend.
    first = Database(DB_URL, max_size=2)
    await first.connect()
    pid_a = await first.query_val("SELECT pg_backend_pid()")
    size = 3
    second = Database(DB_URL, max_size=size)
    await second.connect()
    pid_b = await second.query_val("SELECT pg_backend_pid()")
    spare: list[Database] = []
    try:
        # A backend on another shard (take another pool until one is).
        while pid_a % SHARDS == pid_b % SHARDS and size < 3 + SPARE_POOLS:
            spare.append(second)
            size += 1
            second = Database(DB_URL, max_size=size)
            await second.connect()
            pid_b = await second.query_val("SELECT pg_backend_pid()")
        if pid_a % SHARDS == pid_b % SHARDS:
            raise AssertionError(f"no backend off shard {pid_a % SHARDS} found")
        async with first.transaction():
            await BcLine.objects.using(first).bulk_create(
                [_line(3, "USD", "receivable", "debit", "1")]
            )
            # The first transaction is still open: the second writer's
            # statement would wait for it on one shared row.
            await second.execute("SET lock_timeout = '5s'")
            await BcLine.objects.using(second).bulk_create(
                [_line(3, "USD", "receivable", "debit", "2")]
            )
        shards = await db.query_val(
            "SELECT count(DISTINCT shard) FROM bc_balances WHERE org_id = 3"
        )
        check(
            "two backends writing one key each keep their own shard row, and "
            "the second never waits on the first's open transaction; the key's "
            "balance is both",
            shards == 2 and await _balance(db, 3, "USD") == Decimal(3),
            f"{shards} shards",
        )
    finally:
        for held in (first, second, *spare):
            await held.disconnect()


async def test_delete(db: Database) -> None:
    print("\n── the retention sweeper's delete ──")
    # Lines written past the window (raw SQL: the trigger keeps them too).
    await db.execute(
        "INSERT INTO bc_lines (party_org_id, currency, account, side, amount, "
        "created_at, updated_at) VALUES "
        "(4, 'USD', 'receivable', 'debit', 8, now() - $1::interval, now()), "
        "(4, 'USD', 'receivable', 'credit', 3, now() - $1::interval, now()), "
        "(4, 'USD', 'receivable', 'debit', 1, now(), now())",
        timedelta(days=2),
    )
    before = await _balance(db, 4, "USD")
    gone = await sweep_retention(db=db)
    after = await _balance(db, 4, "USD")
    check(
        "the sweeper deletes the lines past the window and the balance loses "
        "them: what is left is the line inside it",
        gone.deleted.get("bc_lines", 0) == 2
        and before == Decimal(6)
        and after == Decimal(1),
        f"{gone.deleted} {before} → {after}",
    )


async def test_drift(db: Database) -> None:
    print("\n── drift ──")
    check("no drift under the triggers", await balance_drift(BcBalance, db) == [])
    await db.execute(
        "UPDATE bc_balances SET balance = balance + 1 WHERE org_id = 1 "
        "AND currency = 'USD'"
    )
    drift = await balance_drift(BcBalance, db)
    check(
        "a balance written some other way is named, with what it holds and "
        "what its lines sum to",
        len(drift) == 1
        and drift[0].key == (1, "USD")
        and drift[0].kept == drift[0].summed + 1,
        repr(drift),
    )
    fixed = await reconcile_balances(BcBalance, db)
    check(
        "reconcile sets it from the lines; a second look finds nothing",
        len(fixed) == 1
        and await balance_drift(BcBalance, db) == []
        and await _balance(db, 1, "USD") == Decimal("10.00"),
        repr(fixed),
    )


async def test_migrations(db: Database) -> None:
    print("\n── migrations ──")
    names = {t.name for t in model_triggers(BcLine)}
    live = {
        r["tgname"]
        for r in await db.query(
            "SELECT tgname FROM pg_trigger WHERE tgrelid = 'bc_lines'::regclass "
            "AND NOT tgisinternal"
        )
    }
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=["bc_balances", "bc_lines", "bc_other_lines"]
    )
    ops = SchemaDiffer.diff(
        [ModelExtractor.extract(m) for m in (BcBalance, BcLine, BcOther)], snapshot
    )
    check(
        "hyper setup installed both balance triggers; the diff is empty",
        {n for n in names if n.startswith("hyper_balance_")} <= live and not ops,
        f"{names - live} {ops}",
    )


async def measure(db: Database) -> None:
    print("\n── the measure ──")
    sql = (
        "INSERT INTO {} (party_org_id, currency, account, side, amount, "
        "created_at, updated_at) VALUES ($1, 'USD', 'receivable', 'debit', 1, "
        "now(), now())"
    )
    arms: dict[str, list[float]] = {"bc_other_lines": [], "bc_plain_lines": []}
    for n in range(MEASURED_WRITES):
        for table, times in arms.items():
            start = perf_counter()
            await db.execute(sql.format(table), 100 + n % 7)
            times.append(perf_counter() - start)
    kept = statistics.median(arms["bc_other_lines"])
    plain = statistics.median(arms["bc_plain_lines"])
    print(
        f"  measure: one-line journal insert median {kept * 1e6:.0f} µs keeping "
        f"the balance, {plain * 1e6:.0f} µs without ({MEASURED_WRITES} each, "
        "interleaved)"
    )


async def run(db: Database) -> None:
    for model in (BcBalance, BcLine, BcOther, BcPlain):
        await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
        await create_table_for_model(model, db=db)
    await test_inserts(db)
    await test_shards(db)
    await test_delete(db)
    await test_drift(db)
    await test_migrations(db)
    await measure(db)


def main() -> bool:
    test_declarations()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=4)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
