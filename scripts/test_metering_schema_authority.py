"""The metering schema has one authority, and the columns it says it has.

The seven metering tables were described twice: seven Model classes, which
``hyper setup`` reads, and seven literal ``CREATE TABLE IF NOT EXISTS`` strings,
which ``MeterEngine.ensure_tables()`` ran from an application's startup hook.
All seven disagreed. Both said IF NOT EXISTS, so the schema a database ended up
with was decided by which of the two ran first, and an operator could not answer
"what is my schema" from the source at all.

The differences were not cosmetic. The event log's key was SERIAL on one side
and BIGSERIAL on the other, so one of the two stops recording usage at two
billion events. Its ``timestamp`` was nullable on one side and ``NOT NULL
DEFAULT NOW()`` on the other, and neither writer names that column — so under
one schema every recorded event carried a NULL in the column the retention
sweep and both time-ordered indexes read. Foreign keys cascaded on one side and
raised on the other. The account type defaulted to a string that is not a member
of the enum the column holds.

The Model classes are now the only description, and ``ensure_tables()`` builds
them through ``create_table_for_model`` — the same call ``hyper setup`` makes.
The index creation is no longer wrapped in a swallow, so an index that fails to
be created fails the provisioning step instead of leaving an operator believing
in an invariant they do not have.

These checks build the schema the way an application does, read the catalog for
the widths, the defaults and the cascades, and then prove the invariants bind by
attempting what they forbid: a duplicate idempotency key, a NULL timestamp, a
meter deleted out from under its dimensions.

Run: uv run hyper-test metering_schema_authority
"""

# hyper-test: db_isolated

import asyncio
from datetime import datetime

from hyperdjango.database import Database, set_db
from hyperdjango.metering import METERING_MODELS, DimensionSpec, MeterEngine
from hyperdjango.models import acyclic_guard, generate_ddl_for_model, model_triggers
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


async def column(db: Database, table: str, name: str) -> dict[str, str] | None:
    """One column's catalog entry: its type, nullability and default."""
    return await db.query_one(
        "SELECT data_type, is_nullable, column_default "
        "FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 AND column_name = $2",
        table,
        name,
    )


async def probe_row(db: Database, sql: str, *params):
    """A read whose columns may not exist, or a write a missing rule may refuse.

    Under a broken schema the failure IS the finding, so it is recorded rather
    than raised: the remaining checks still run and the report names every
    divergence at once instead of stopping at the first.
    """
    try:
        return await db.query_one(sql, *params)
    except Exception as exc:  # noqa: BLE001 — the refusal IS the finding
        print(f"        (refused: {exc})")
        return None


async def index_names(db: Database, table: str) -> set[str]:
    rows = await db.query(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = $1",
        table,
    )
    return {r["indexname"] for r in rows}


async def cascade_rule(db: Database, table: str, col: str) -> str:
    """The ON DELETE rule PostgreSQL recorded for a foreign key column."""
    row = await db.query_one(
        "SELECT CASE con.confdeltype WHEN 'c' THEN 'CASCADE' WHEN 'n' THEN 'SET NULL' WHEN 'a' THEN 'NO ACTION' WHEN 'r' THEN 'RESTRICT' WHEN 'd' THEN 'SET DEFAULT' END AS delete_rule "
        "FROM pg_catalog.pg_constraint con "
        "JOIN pg_catalog.pg_attribute a "
        "  ON a.attrelid = con.conrelid AND a.attnum = ANY(con.conkey) "
        "WHERE con.contype = 'f' AND con.conrelid = to_regclass($1) "
        "AND a.attname = $2",
        table,
        col,
    )
    return "" if row is None else str(row["delete_rule"])


# ── 1. one authority ────────────────────────────────────────────────────────


def test_there_is_only_one_description() -> None:
    check(
        "the engine names nine models to build",
        len(METERING_MODELS) == 9,
        f"models={[m.__name__ for m in METERING_MODELS]}",
    )
    tables = {m._meta.table for m in METERING_MODELS}
    check(
        "and each names a distinct table",
        len(tables) == 9,
        f"tables={sorted(tables)}",
    )
    # Every statement the engine will run comes out of the generator; there is
    # no second body of DDL text for the two to disagree about. The account
    # tree's hierarchy guard and the corrections' append-only triggers are the
    # statements that are not a CREATE, and they too are the models'
    # (``Meta.acyclic_parent``, ``Meta.append_only``).
    emitted = [
        stmt
        for model_cls in METERING_MODELS
        for stmt in generate_ddl_for_model(model_cls)
    ]
    guards = {
        guard.create_sql()
        for guard in (acyclic_guard(model_cls) for model_cls in METERING_MODELS)
        if guard is not None
    }
    triggers = {
        trigger.create_sql()
        for model_cls in METERING_MODELS
        for trigger in model_triggers(model_cls)
    }
    check(
        "every metering statement is generated from a model",
        all(
            s.startswith(("CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE INDEX"))
            or s in guards
            or s in triggers
            for s in emitted
        ),
        f"statements={emitted}",
    )
    check(
        "the account tree carries its hierarchy guard",
        len(guards) == 1 and guards <= set(emitted),
        f"guards={len(guards)}",
    )
    check(
        "and both correction tables their append-only trigger",
        len(triggers) == 2 and triggers <= set(emitted),
        f"triggers={len(triggers)}",
    )


# ── 2. the widths the event log needs ───────────────────────────────────────


async def test_the_high_volume_keys_are_64_bit(db: Database) -> None:
    for table in (
        "hyper_meter_events",
        "hyper_meter_event_values",
        "hyper_meter_aggregates",
    ):
        col = await column(db, table, "id")
        check(
            f"{table}.id is 64-bit",
            col is not None and col["data_type"] == "bigint",
            f"data_type={None if col is None else col['data_type']!r}",
        )

    col = await column(db, "hyper_meter_event_values", "event_id")
    check(
        "the event values FK is as wide as the key it points at",
        col is not None and col["data_type"] == "bigint",
        f"data_type={None if col is None else col['data_type']!r}",
    )

    col = await column(db, "hyper_meter_aggregates", "value_count")
    check(
        "an aggregate's event count is 64-bit",
        col is not None and col["data_type"] == "bigint",
        f"data_type={None if col is None else col['data_type']!r}",
    )


# ── 3. the defaults the writers rely on ─────────────────────────────────────


async def test_columns_no_writer_names_have_defaults(db: Database) -> None:
    col = await column(db, "hyper_meter_events", "timestamp")
    check(
        "an event's timestamp is NOT NULL",
        col is not None and col["is_nullable"] == "NO",
        f"is_nullable={None if col is None else col['is_nullable']!r}",
    )
    check(
        "and the database supplies it, because no writer names the column",
        col is not None and "now()" in str(col["column_default"]),
        f"column_default={None if col is None else col['column_default']!r}",
    )

    col = await column(db, "hyper_meter_accounts", "account_type")
    check(
        "an account's type defaults to a member of the enum it holds",
        col is not None and str(col["column_default"]).startswith("'user'"),
        f"column_default={None if col is None else col['column_default']!r}",
    )


async def test_recorded_events_carry_a_real_timestamp(db: Database) -> None:
    """The outcome the default exists for, through the real write path."""
    engine = MeterEngine(db)
    await engine.define_meter(
        "schema_probe", [DimensionSpec("requests", "counter", "req", "sum")]
    )
    await engine.record("schema_probe", "acct:1", {"requests": 1})

    row = await probe_row(
        db,
        "SELECT timestamp, created_at, updated_at FROM hyper_meter_events "
        "WHERE account_id = $1",
        "acct:1",
    )
    check(
        "a recorded event has a timestamp",
        row is not None and isinstance(row["timestamp"], datetime),
        f"timestamp={None if row is None else row['timestamp']!r}",
    )
    check(
        "and a write time, so the row can say when it was written",
        row is not None
        and isinstance(row["created_at"], datetime)
        and isinstance(row["updated_at"], datetime),
        f"created_at={None if row is None else row['created_at']!r}",
    )

    agg = await probe_row(
        db,
        "SELECT bucket_start, updated_at FROM hyper_meter_aggregates "
        "WHERE account_id = $1 LIMIT 1",
        "acct:1",
    )
    check(
        "an aggregate bucket has a start, which is half its conflict target",
        agg is not None and isinstance(agg["bucket_start"], datetime),
        f"bucket_start={None if agg is None else agg['bucket_start']!r}",
    )
    check(
        "and a last-touched time",
        agg is not None and isinstance(agg["updated_at"], datetime),
        f"updated_at={None if agg is None else agg['updated_at']!r}",
    )


# ── 4. the invariants, proven by trying to break them ───────────────────────


async def test_idempotency_binds(db: Database) -> None:
    engine = MeterEngine(db)
    await engine.define_meter(
        "idem_probe", [DimensionSpec("requests", "counter", "req", "sum")]
    )
    first = await engine.record(
        "idem_probe", "acct:idem", {"requests": 1}, idempotency_key="k-1"
    )
    second = await engine.record(
        "idem_probe", "acct:idem", {"requests": 1}, idempotency_key="k-1"
    )
    check("the first event with an idempotency key is recorded", first is not None)
    check(
        "the second with the same key is dropped, not recorded twice",
        second is None,
        f"second={second!r}",
    )
    count = await db.query_val(
        "SELECT count(*) FROM hyper_meter_events WHERE idempotency_key = $1", "k-1"
    )
    check("exactly one row carries that key", count == 1, f"count={count!r}")

    # Two key-less events must still both land: SQL treats NULLs as distinct,
    # which is what exempts an event that carries no key.
    await engine.record("idem_probe", "acct:nokey", {"requests": 1})
    await engine.record("idem_probe", "acct:nokey", {"requests": 1})
    count = await db.query_val(
        "SELECT count(*) FROM hyper_meter_events WHERE account_id = $1", "acct:nokey"
    )
    check("two events with no key both land", count == 2, f"count={count!r}")


async def test_a_null_timestamp_is_refused(db: Database) -> None:
    refused = ""
    try:
        await db.execute(
            "INSERT INTO hyper_meter_events (meter_id, account_id, timestamp) "
            "SELECT id, 'acct:null', NULL FROM hyper_meters LIMIT 1"
        )
    except Exception as exc:  # noqa: BLE001 — the refusal IS the assertion
        refused = str(exc)
    check(
        "an event with a NULL timestamp is refused by the database",
        bool(refused),
        "the column is nullable, so events land with no time on them",
    )


async def test_deleting_a_meter_cascades(db: Database) -> None:
    engine = MeterEngine(db)
    meter_id = await engine.define_meter(
        "cascade_probe", [DimensionSpec("requests", "counter", "req", "sum")]
    )
    await engine.record("cascade_probe", "acct:cascade", {"requests": 1})

    before = await db.query_val(
        "SELECT count(*) FROM hyper_meter_dimensions WHERE meter_id = $1", meter_id
    )
    check("the meter has a dimension to cascade to", before == 1, f"count={before!r}")

    await probe_row(db, "DELETE FROM hyper_meters WHERE id = $1 RETURNING id", meter_id)

    after = await db.query_val(
        "SELECT count(*) FROM hyper_meter_dimensions WHERE meter_id = $1", meter_id
    )
    check(
        "deleting the meter took its dimensions with it",
        after == 0,
        f"count={after!r} — without ON DELETE CASCADE the DELETE raises instead",
    )
    orphans = await db.query_val(
        "SELECT count(*) FROM hyper_meter_events WHERE meter_id = $1", meter_id
    )
    check("and its events", orphans == 0, f"count={orphans!r}")

    for table, col in (
        ("hyper_meter_dimensions", "meter_id"),
        ("hyper_meter_events", "meter_id"),
        ("hyper_meter_event_values", "event_id"),
        ("hyper_meter_event_values", "dimension_id"),
        ("hyper_meter_aggregates", "meter_id"),
        ("hyper_meter_aggregates", "dimension_id"),
        ("hyper_meter_quotas", "dimension_id"),
    ):
        rule = await cascade_rule(db, table, col)
        check(f"{table}.{col} cascades", rule == "CASCADE", f"delete_rule={rule!r}")


# ── 5. the indexes, which no longer fail in silence ─────────────────────────


async def test_every_declared_index_exists(db: Database) -> None:
    expected = {
        "hyper_meter_events": {"idx_me_acct_ts", "idx_me_meter_ts", "idx_me_tenant"},
        "hyper_meter_event_values": {"idx_mev_event", "idx_mev_dim"},
        "hyper_meter_aggregates": {"idx_ma_acct", "idx_ma_meter", "idx_ma_tenant"},
        "hyper_meter_accounts": {"idx_mac_parent", "idx_mac_type", "idx_mac_tier"},
        "hyper_meter_quotas": {"idx_mq_acct"},
    }
    for table, names in expected.items():
        found = await index_names(db, table)
        check(
            f"{table} has all {len(names)} of its declared indexes",
            names <= found,
            f"missing={sorted(names - found)}",
        )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        for model_cls in reversed(METERING_MODELS):
            await db.execute(
                f"DROP TABLE IF EXISTS {model_cls._meta.table} CASCADE"  # noqa: S608
            )
        # Provisioned the way an application provisions, which is the behaviour
        # under test: one call, and it reaches the same generator hyper setup does.
        await MeterEngine(db).ensure_tables()

        print("\n── one description of the schema ──")
        test_there_is_only_one_description()

        print("\n── with the widths the event log needs ──")
        await test_the_high_volume_keys_are_64_bit(db)

        print("\n── and the defaults its writers rely on ──")
        await test_columns_no_writer_names_have_defaults(db)
        await test_recorded_events_carry_a_real_timestamp(db)

        print("\n── the invariants bind ──")
        await test_idempotency_binds(db)
        await test_a_null_timestamp_is_refused(db)
        await test_deleting_a_meter_cascades(db)

        print("\n── and every declared index is there ──")
        await test_every_declared_index_exists(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
