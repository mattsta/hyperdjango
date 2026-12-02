"""A double-entry journal the database keeps balanced at COMMIT: ``Meta.balanced_by``.

What was missing: a journal's one invariant — each group's debits equal its
credits — was held only by the writer that computed the lines, which summed
them before it committed. A second writer (``loaddata`` with the bypass, a
repair script, raw SQL) could commit an unbalanced group and nothing below the
application noticed. ``Meta.balanced_by = JournalBalance(group=...)`` now
makes ``hyper setup`` install a DEFERRABLE INITIALLY DEFERRED constraint
trigger that sums each touched group at COMMIT and refuses it with SQLSTATE
23H04 (``UnbalancedJournalError``).

What this proves, against real tables in this file's own schema:

* declarations: a column the table lacks, a group with no index leading it,
  a value that is not a JournalBalance, a malformed JournalBalance and a proxy
  re-declaring are refused when the class is built;
* a balanced group written line by line over several statements commits —
  the check waits for COMMIT, so a half-written group is not refused early;
* an unbalanced group is refused at COMMIT (the INSERTs themselves pass), and
  nothing of it is left; a single autocommit line is refused the same way;
* the group is the declared columns: equal amounts in two currencies of one
  request do not balance each other;
* a reversal bundle (every line mirrored on the other side, then the new set)
  commits; UPDATE and DELETE that unbalance a committed group are refused;
  a side that is neither value is refused; raw SQL is held like the ORM;
* the check is cheap and exact: a nullable group or amount column and a float
  amount are refused at declaration; a negative amount is refused even in a
  group that nets zero; 30 lines in two groups cost two indexed sums (read
  from ``pg_stat_xact_user_tables``), and a line written after its group was
  judged is judged again; the per-group sum is an index scan on a long
  journal (EXPLAIN); a session whose ``search_path`` names another schema's
  copy of the table cannot commit an unbalanced line;
* ``unbalanced_groups`` lists groups already out of balance (written while the
  trigger was disabled) and nothing else;
* migrations: the diff is empty after setup, a dropped constraint trigger is
  re-added by the repair, and a second repair does nothing.

Peak RSS: 74 MB from the run JSON (the interpreter and native module; a few
dozen rows).

Run: uv run hyper-test journal_balance
"""

# hyper-test: db_isolated

import asyncio
from decimal import Decimal

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import UnbalancedJournalError
from hyperdjango.journal import JournalBalance, group_net_sql, unbalanced_groups
from hyperdjango.migrations import (
    AddTableTrigger,
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
    model_triggers,
)
from hyperdjango.table_triggers import drop_trigger_sql
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.pgactivity import activity_rows

DB_URL = isolated_database_url()
TABLE = "jb_lines"
#: Lines in the plan test's journal: long enough that a seq scan is not the
#: cheaper plan (bounded: a few MB of rows, one INSERT ... SELECT).
PLAN_ROWS = 20_000


class JbLine(TimestampMixin, Model):
    class Meta:
        table = TABLE
        balanced_by = JournalBalance(group=("request_id", "currency"))
        indexes = [Index(fields=("request_id", "currency"))]

    id: int = Field(primary_key=True, auto=True)
    request_id: int = Field()
    currency: str = Field(max_length=3)
    account: str = Field()
    side: str = Field()
    amount: Decimal = Field(max_digits=20, decimal_places=6)


def _line(request_id: int, side: str, amount: str, currency: str = "USD") -> JbLine:
    return JbLine(
        request_id=request_id,
        currency=currency,
        account="receivable" if side == "debit" else "payable",
        side=side,
        amount=Decimal(amount),
    )


def _refused(build) -> str:
    try:
        build()
    except TypeError as exc:
        return str(exc)
    return ""


def test_declarations() -> None:
    def missing() -> None:
        class _Missing(TimestampMixin, Model):
            class Meta:
                table = "jb_missing"
                balanced_by = JournalBalance(group=("request_id",))

            id: int = Field(primary_key=True, auto=True)
            request_id: int = Field(index=True)
            amount: Decimal = Field(max_digits=20, decimal_places=6)

    def unindexed() -> None:
        class _Unindexed(TimestampMixin, Model):
            class Meta:
                table = "jb_unindexed"
                balanced_by = JournalBalance(group=("request_id",))

            id: int = Field(primary_key=True, auto=True)
            request_id: int = Field()
            side: str = Field()
            amount: Decimal = Field(max_digits=20, decimal_places=6)

    def wrong_type() -> None:
        class _WrongType(TimestampMixin, Model):
            class Meta:
                table = "jb_wrong"
                balanced_by = ("request_id",)

            id: int = Field(primary_key=True, auto=True)

    def proxy() -> None:
        class _Proxy(JbLine):
            class Meta:
                proxy = True
                balanced_by = JournalBalance(group=("request_id",))

    def nullable_group() -> None:
        class _NullableGroup(TimestampMixin, Model):
            class Meta:
                table = "jb_nullable_group"
                balanced_by = JournalBalance(group=("request_id", "currency"))
                indexes = [Index(fields=("request_id", "currency"))]

            id: int = Field(primary_key=True, auto=True)
            request_id: int = Field()
            currency: str | None = Field(default=None, max_length=3)
            side: str = Field()
            amount: Decimal = Field(max_digits=20, decimal_places=6)

    def nullable_amount() -> None:
        class _NullableAmount(TimestampMixin, Model):
            class Meta:
                table = "jb_nullable_amount"
                balanced_by = JournalBalance(group=("request_id",))
                indexes = [Index(fields=("request_id",))]

            id: int = Field(primary_key=True, auto=True)
            request_id: int = Field()
            side: str = Field()
            amount: Decimal | None = Field(
                default=None, max_digits=20, decimal_places=6
            )

    def float_amount() -> None:
        class _FloatAmount(TimestampMixin, Model):
            class Meta:
                table = "jb_float_amount"
                balanced_by = JournalBalance(group=("request_id",))
                indexes = [Index(fields=("request_id",))]

            id: int = Field(primary_key=True, auto=True)
            request_id: int = Field()
            side: str = Field()
            amount: float = Field()

    messages = {
        "nullable_group": _refused(nullable_group),
        "nullable_amount": _refused(nullable_amount),
        "float_amount": _refused(float_amount),
        "missing": _refused(missing),
        "unindexed": _refused(unindexed),
        "wrong_type": _refused(wrong_type),
        "proxy": _refused(proxy),
        "same_sides": _refused(
            lambda: JournalBalance(group=("a",), debit="x", credit="x")
        ),
        "empty": _refused(lambda: JournalBalance(group=())),
        "side_in_group": _refused(lambda: JournalBalance(group=("side",))),
    }
    check(
        "a nullable group column is refused by name (= never matches NULL)",
        "nullable: ['currency']" in messages["nullable_group"],
        messages["nullable_group"],
    )
    check(
        "a nullable amount column is refused by name",
        "nullable: ['amount']" in messages["nullable_amount"],
        messages["nullable_amount"],
    )
    check(
        "a float amount column is refused: a journal sums exact amounts",
        "exact amounts" in messages["float_amount"],
        messages["float_amount"],
    )
    check(
        "a column the table lacks is refused by name",
        "['side']" in messages["missing"],
        messages["missing"],
    )
    check(
        "a group with no index leading it is refused, naming the index to declare",
        "Index(fields=('request_id',))" in messages["unindexed"],
        messages["unindexed"],
    )
    check(
        "a value that is not a JournalBalance is refused",
        "JournalBalance(...)" in messages["wrong_type"],
        messages["wrong_type"],
    )
    check(
        "a proxy cannot re-declare the table's balance",
        "balanced_by" in messages["proxy"],
        messages["proxy"],
    )
    check(
        "a malformed JournalBalance is refused",
        all(messages[key] for key in ("same_sides", "empty", "side_in_group")),
        str(messages),
    )
    trigger, _memo = model_triggers(JbLine)
    ddl = "\n".join(generate_ddl_for_model(JbLine))
    check(
        "the DDL installs a deferred constraint trigger named by its content",
        trigger.name.startswith("hyper_journal_balance_")
        and "CREATE CONSTRAINT TRIGGER" in ddl
        and "DEFERRABLE INITIALLY DEFERRED" in ddl
        and "23H04" in ddl,
        trigger.name,
    )
    check(
        "the group is matched with = (index-usable), never IS NOT DISTINCT FROM",
        'WHERE t."request_id" = NEW."request_id" AND t."currency" = NEW."currency"'
        in trigger.body
        and "IS NOT DISTINCT FROM" not in trigger.body,
        trigger.body,
    )
    check(
        "the check's function is pinned to its schema, and a statement trigger "
        "resets its memo",
        "SET search_path = pg_catalog, %I, pg_temp" in ddl
        and _memo.name.startswith("hyper_journal_memo_")
        and "FOR EACH STATEMENT" in ddl,
        _memo.name,
    )


async def _count(db: Database, request_id: int) -> int:
    return await db.query_val(
        f"SELECT count(*) FROM {TABLE} WHERE request_id = $1", request_id
    )


async def _commit_error(
    db: Database, writes
) -> tuple[bool, UnbalancedJournalError | None]:
    """Run ``writes`` in one transaction; whether they all ran, and the COMMIT's refusal."""
    wrote = False
    try:
        async with db.transaction():
            await writes()
            wrote = True
    except UnbalancedJournalError as exc:
        return wrote, exc
    return wrote, None


async def test_commit_holds_it(db: Database) -> None:
    async def balanced() -> None:
        await _line(1, "debit", "10.50").save(db=db)
        await _line(1, "credit", "7.50").save(db=db)
        await _line(1, "credit", "3.00").save(db=db)

    wrote, error = await _commit_error(db, balanced)
    check(
        "a balanced group written over three statements commits",
        wrote and error is None and await _count(db, 1) == 3,
        repr(error),
    )

    async def unbalanced() -> None:
        await _line(2, "debit", "10").save(db=db)
        await _line(2, "credit", "9.99").save(db=db)

    wrote, error = await _commit_error(db, unbalanced)
    check(
        "an unbalanced group is refused at COMMIT, not at its INSERTs",
        wrote
        and error is not None
        and error.sqlstate == "23H04"
        and "unbalanced journal jb_lines" in str(error)
        and "request_id=2" in str(error),
        repr(error),
    )
    check("and nothing of it is left", await _count(db, 2) == 0)

    single: UnbalancedJournalError | None = None
    try:
        await _line(3, "debit", "1").save(db=db)
    except UnbalancedJournalError as exc:
        single = exc
    check(
        "a single autocommit line is refused",
        single is not None and await _count(db, 3) == 0,
        repr(single),
    )

    async def two_currencies() -> None:
        await _line(4, "debit", "10", currency="USD").save(db=db)
        await _line(4, "credit", "10", currency="EUR").save(db=db)

    _, error = await _commit_error(db, two_currencies)
    check(
        "equal amounts in two currencies do not balance each other",
        error is not None and await _count(db, 4) == 0,
        repr(error),
    )


async def test_reversal_and_edits(db: Database) -> None:
    async def original() -> None:
        await _line(10, "debit", "10").save(db=db)
        await _line(10, "credit", "10").save(db=db)

    await _commit_error(db, original)

    async def reversal_bundle() -> None:
        # Every line of the set it replaces, on the other side, then the new set.
        await _line(10, "credit", "10").save(db=db)
        await _line(10, "debit", "10").save(db=db)
        await _line(10, "debit", "12.25").save(db=db)
        await _line(10, "credit", "12.25").save(db=db)

    wrote, error = await _commit_error(db, reversal_bundle)
    check(
        "a reversal bundle commits",
        wrote and error is None and await _count(db, 10) == 6,
        repr(error),
    )

    async def edit() -> None:
        await db.execute(
            f"UPDATE {TABLE} SET amount = amount + 1 WHERE request_id = 10 "
            "AND side = 'debit' AND amount = 12.25"
        )

    _, updated = await _commit_error(db, edit)

    async def delete() -> None:
        await db.execute(
            f"DELETE FROM {TABLE} WHERE id = (SELECT min(id) FROM {TABLE} "
            "WHERE request_id = 10)"
        )

    _, deleted = await _commit_error(db, delete)
    check(
        "a raw UPDATE or DELETE that unbalances a committed group is refused",
        updated is not None and deleted is not None and await _count(db, 10) == 6,
        f"updated={updated!r} deleted={deleted!r}",
    )

    async def moved() -> None:
        await db.execute(f"UPDATE {TABLE} SET request_id = 11 WHERE request_id = 10")

    _, error = await _commit_error(db, moved)
    check(
        "moving a whole balanced group to another key keeps both sides balanced",
        error is None and await _count(db, 11) == 6,
        repr(error),
    )

    async def bad_side() -> None:
        await db.execute(
            f"INSERT INTO {TABLE} (request_id, currency, account, side, amount) "
            "VALUES (12, 'USD', 'x', 'sideways', 0)"
        )

    _, error = await _commit_error(db, bad_side)
    check(
        "a side that is neither debit nor credit is refused",
        error is not None and "sideways" in str(error),
        repr(error),
    )


async def test_amounts(db: Database) -> None:
    async def negative() -> None:
        await db.execute(
            f"INSERT INTO {TABLE} (request_id, currency, account, side, amount) "
            "VALUES (13, 'USD', 'x', 'debit', -5), (13, 'USD', 'y', 'credit', -5)"
        )

    _, error = await _commit_error(db, negative)
    check(
        "a negative amount is refused even when its group nets zero",
        error is not None
        and "not a non-negative amount" in str(error)
        and await _count(db, 13) == 0,
        repr(error),
    )


async def _idx_scans(db: Database) -> int:
    rows = await activity_rows(
        db,
        "SELECT idx_scan FROM pg_stat_xact_user_tables WHERE relid = $1::regclass",
        TABLE,
    )
    return int(rows[0]["idx_scan"])


async def test_once_per_group(db: Database) -> None:
    """A bundle's group is summed once per pass, not once per line; and a line
    written after its group was judged is judged again."""
    scans: list[int] = []

    async def bundle() -> None:
        before = await _idx_scans(db)
        for _ in range(12):
            await _line(50, "debit", "1.25").save(db=db)
            await _line(50, "credit", "1.25").save(db=db)
        for _ in range(3):
            await _line(51, "debit", "2").save(db=db)
            await _line(51, "credit", "2").save(db=db)
        await db.execute("SET CONSTRAINTS ALL IMMEDIATE")
        scans.append(await _idx_scans(db) - before)

    wrote, error = await _commit_error(db, bundle)
    check(
        "30 lines in two groups: two indexed sums, not thirty",
        wrote and error is None and scans == [2] and await _count(db, 50) == 24,
        f"scans={scans} error={error!r}",
    )

    async def judged_then_written() -> None:
        await _line(52, "debit", "3").save(db=db)
        await _line(52, "credit", "3").save(db=db)
        await db.execute("SET CONSTRAINTS ALL IMMEDIATE")
        await db.execute("SET CONSTRAINTS ALL DEFERRED")
        await _line(52, "debit", "1").save(db=db)

    _, error = await _commit_error(db, judged_then_written)
    check(
        "a line written after its group was judged is judged again at COMMIT",
        error is not None
        and "request_id=52" in str(error)
        and await _count(db, 52) == 0,
        repr(error),
    )


async def test_search_path_cannot_redirect(db: Database) -> None:
    schema = await db.query_val("SELECT current_schema()")
    other = f"{schema}_jb_other"
    await db.execute(f"DROP SCHEMA IF EXISTS {other} CASCADE")
    await db.execute(f"CREATE SCHEMA {other}")
    await db.execute(f"CREATE TABLE {other}.{TABLE} (LIKE {schema}.{TABLE})")
    try:

        async def elsewhere() -> None:
            await db.execute(f"SET LOCAL search_path = {other}")
            await db.execute(
                f"INSERT INTO {schema}.{TABLE} "
                "(request_id, currency, account, side, amount) "
                "VALUES (60, 'USD', 'x', 'debit', 7)"
            )

        _, error = await _commit_error(db, elsewhere)
        check(
            "a session whose search_path names another schema's copy of the "
            "table cannot commit an unbalanced line",
            error is not None
            and "request_id=60" in str(error)
            and await _count(db, 60) == 0,
            repr(error),
        )
    finally:
        await db.execute(f"DROP SCHEMA IF EXISTS {other} CASCADE")


async def test_index_plan(db: Database) -> None:
    """The trigger's per-group sum is an index scan on a long journal."""
    await db.execute(
        f"INSERT INTO {TABLE} (request_id, currency, account, side, amount) "
        "SELECT 100000 + g / 2, 'USD', 'x', "
        "CASE WHEN g % 2 = 0 THEN 'debit' ELSE 'credit' END, 5 "
        f"FROM generate_series(0, {PLAN_ROWS - 1}) g"
    )
    await db.execute(f"ANALYZE {TABLE}")
    # The driver binds every $N it sees, and EXPLAIN takes no parameters: the
    # group's values go in as literals, one group from the middle.
    sql = (
        group_net_sql(TABLE, JbLine._meta.balanced_by)
        .replace("$1", str(100000 + PLAN_ROWS // 4))
        .replace("$2", "'USD'")
    )
    rows = await db.query("EXPLAIN " + sql)
    plan = "\n".join(row["QUERY PLAN"] for row in rows)
    check(
        f"on {PLAN_ROWS} lines the group sum is an index scan, not a seq scan",
        "Index" in plan and "Seq Scan" not in plan,
        plan,
    )
    await db.execute(f"DELETE FROM {TABLE} WHERE request_id >= 100000")


async def test_unbalanced_groups(db: Database) -> None:
    trigger, _memo = model_triggers(JbLine)
    await db.execute(f"ALTER TABLE {TABLE} DISABLE TRIGGER {trigger.name}")
    try:
        await db.execute(
            f"INSERT INTO {TABLE} (request_id, currency, account, side, amount) "
            "VALUES (20, 'USD', 'x', 'debit', 5)"
        )
    finally:
        await db.execute(f"ALTER TABLE {TABLE} ENABLE TRIGGER {trigger.name}")
    found = await unbalanced_groups(JbLine, db)
    check(
        "unbalanced_groups lists a group written around the trigger, and only it",
        [(row["request_id"], row["currency"], row["net"]) for row in found]
        == [(20, "USD", Decimal(5))],
        repr(found),
    )
    await db.execute(f"ALTER TABLE {TABLE} DISABLE TRIGGER {trigger.name}")
    try:
        await db.execute(f"DELETE FROM {TABLE} WHERE request_id = 20")
    finally:
        await db.execute(f"ALTER TABLE {TABLE} ENABLE TRIGGER {trigger.name}")


async def test_migrations(db: Database) -> None:
    only = frozenset({TABLE})

    async def diff() -> list:
        snapshot = await DatabaseIntrospector.introspect(db, only_tables=only)
        return SchemaDiffer.diff([ModelExtractor.extract(JbLine)], snapshot)

    check("after setup the migration diff is empty", await diff() == [], "")
    trigger, _memo = model_triggers(JbLine)
    await db.execute(drop_trigger_sql(TABLE, trigger.name))
    ops = await diff()
    check(
        "a dropped constraint trigger is a diff that adds it",
        [type(op) for op in ops] == [AddTableTrigger],
        str([op.description() for op in ops]),
    )
    repair = await SchemaRepairer.repair(db, JbLine)
    again = await SchemaRepairer.repair(db, JbLine)
    check(
        "the repair installs it, and a second repair does nothing",
        repair.added_triggers == (trigger.name,) and not again.changed,
        f"repair={repair} again={again}",
    )
    single: UnbalancedJournalError | None = None
    try:
        await _line(30, "credit", "1").save(db=db)
    except UnbalancedJournalError as exc:
        single = exc
    check("the repaired trigger holds", single is not None)
    check("and the diff is empty again", await diff() == [], "")


async def run() -> bool:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(JbLine, db=db, drop=True)
        test_declarations()
        await test_commit_holds_it(db)
        await test_reversal_and_edits(db)
        await test_amounts(db)
        await test_once_per_group(db)
        await test_search_path_cannot_redirect(db)
        await test_index_plan(db)
        await test_unbalanced_groups(db)
        await test_migrations(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await db.disconnect()
    return finish()


def main() -> bool:
    return asyncio.run(run())


if __name__ == "__main__":
    run_main(main)
