"""The rate-limit rules table has one description, and the tier column has one home.

``hyper_rate_limit_rules`` was described twice: a ``RateLimitRule`` model, which
``hyper setup`` reads and which the platform calls the single source of truth for
schema, and a literal ``CREATE TABLE IF NOT EXISTS`` string plus a literal
``CREATE INDEX`` that ``RuleBasedRateLimitMiddleware.ensure_tables()`` ran from
an application's startup hook. Both said IF NOT EXISTS, so which description a
database got was decided by whichever ran first.

The two disagreed about something an operator can measure. The model declared no
``Meta.indexes`` at all, so an application provisioned by ``hyper setup`` — the
route the platform documents — got the table with NO index, and every rules
reload ran ``WHERE is_active ORDER BY priority DESC`` as a sequential scan. Only
the startup-hook route created it. Two provisioning routes, two different tables.

The same method also ran ``ALTER TABLE hyper_groups ADD COLUMN IF NOT EXISTS
rate_limit_tier``, a third statement of a fact the ``Group`` model already
declares as a field — and the documentation wrote it a fourth time, as
``VARCHAR(50)``, which is not what either of the other two said.

Every one of those statements sat inside ``contextlib.suppress(Exception)``. A
rules table that could not be created left a limiter that matches no rule and
lets every request through at the tier default, and said nothing.

The model is now the only description, its index is in ``Meta.indexes``, and
``ensure_tables()`` calls ``create_table_for_model`` — the same call ``hyper
setup`` makes, with nothing swallowed. The tier column is provisioned by the RBAC
models alone, which is where it is declared.

What these checks prove, and what fails if only this change is reverted: the
``hyper setup`` route alone produces the index (reverted, the model declares
none, so the index is absent); provisioning that cannot succeed raises rather
than returning quietly (reverted, the suppress swallows it and the caller
proceeds against a table that does not exist); and the module carries no second
description of either fact (reverted, the literal strings are back). The
catalog and behaviour checks in between pin the shape that was decided — the
model's, which matched the literal column-for-column, so nothing about the table
changes except that it is now described once.

Run: uv run hyper-test ratelimit_schema_authority

# hyper-test: db_isolated
"""

import asyncio
import contextlib
from pathlib import Path

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import Group, drop_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.models import create_table_for_model, generate_ddl_for_model
from hyperdjango.ratelimit import (
    InMemoryRateLimitBackend,
    RateLimitRule,
    RuleBasedRateLimitMiddleware,
    TieredRateLimitMiddleware,
    match_rule,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

_RULES_TABLE = "hyper_rate_limit_rules"
_INDEX = "idx_rl_rules_active"
_SOURCE = Path(__file__).parent.parent / "hyperdjango" / "ratelimit.py"

_TIERS: dict[str, dict[str, int]] = {"free": {"max_requests": 10, "window": 60}}

# Every column the literal CREATE TABLE named, and the catalog type the model's
# description produces for it. The two agreed here, and this pins that.
_EXPECTED_COLUMNS: dict[str, str] = {
    "id": "integer",
    "name": "text",
    "path_pattern": "text",
    "method": "text",
    "tier": "text",
    "max_requests": "integer",
    "window_seconds": "integer",
    "cost": "integer",
    "priority": "integer",
    "is_active": "boolean",
    "created_at": "timestamp with time zone",
    "updated_at": "timestamp with time zone",
}

_EXPECTED_DEFAULTS: dict[str, str] = {
    "path_pattern": "'*'",
    "method": "'*'",
    "tier": "'*'",
    "max_requests": "100",
    "window_seconds": "60",
    "cost": "1",
    "priority": "100",
    "is_active": "true",
}


async def column(db: Database, table: str, name: str) -> dict[str, str] | None:
    return await db.query_one(
        "SELECT data_type, is_nullable, column_default "
        "FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1 AND column_name = $2",
        table,
        name,
    )


async def index_names(db: Database, table: str) -> set[str]:
    rows = await db.query(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = $1",
        table,
    )
    return {r["indexname"] for r in rows}


def _middleware(db: Database) -> RuleBasedRateLimitMiddleware:
    return RuleBasedRateLimitMiddleware(
        tiers=_TIERS, db=db, backend=InMemoryRateLimitBackend()
    )


# ── 1. one description, and it is the model's ───────────────────────────────


def test_the_module_states_neither_fact_twice() -> None:
    """No second body of DDL text for the two routes to disagree about."""
    source = _SOURCE.read_text()
    check(
        "the module carries no literal CREATE TABLE for the rules table",
        "CREATE TABLE IF NOT EXISTS hyper_rate_limit_rules" not in source,
        "a second description of a table a Model already declares",
    )
    check(
        "nor a literal CREATE INDEX on it",
        _INDEX not in source.replace(f'name="{_INDEX}"', ""),
        "the index belongs in Meta.indexes, where hyper setup can see it",
    )
    check(
        "nor an ALTER adding the tier column the Group model declares",
        "ALTER TABLE hyper_groups" not in source,
        "a third statement of one fact",
    )
    check(
        "and the tiered limiter no longer offers to provision that column",
        not hasattr(TieredRateLimitMiddleware, "ensure_column"),
        "provisioning hyper_groups is the RBAC models' job",
    )

    emitted = generate_ddl_for_model(RateLimitRule)
    check(
        "every statement that builds the rules table comes from its model",
        all(s.startswith(("CREATE TABLE", "CREATE INDEX")) for s in emitted),
        f"statements={emitted}",
    )
    check(
        "and the model declares the index the reload query needs",
        any(_INDEX in s and '("is_active", "priority")' in s for s in emitted),
        f"statements={emitted}",
    )


# ── 2. the hyper setup route produces the whole table ───────────────────────


async def test_hyper_setup_alone_produces_the_index(db: Database) -> None:
    """The route the platform documents, with no startup hook anywhere.

    This is the disagreement the two authorities had. ``create_table_for_model``
    is exactly what ``hyper setup`` calls; with the index declared only in the
    middleware's literal SQL it left the table without one.
    """
    await db.execute(f"DROP TABLE IF EXISTS {_RULES_TABLE} CASCADE")
    await create_table_for_model(RateLimitRule, db=db)

    live = await index_names(db, _RULES_TABLE)
    check(
        "hyper setup's own call creates the rules index",
        _INDEX in live,
        f"indexes={sorted(live)} — every rules reload is a sequential scan",
    )

    definition = await db.query_val(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() AND tablename = $1 AND indexname = $2",
        _RULES_TABLE,
        _INDEX,
    )
    check(
        "and it is the index the reload query needs: filter first, sort carried",
        definition is not None
        and "is_active" in definition
        and "priority" in definition
        and "DESC" not in definition,
        repr(definition),
    )


async def test_the_middleware_builds_the_same_table(db: Database) -> None:
    """The startup-hook route, on the same declaration."""
    await db.execute(f"DROP TABLE IF EXISTS {_RULES_TABLE} CASCADE")
    mw = _middleware(db)
    await mw.ensure_tables()

    for name, data_type in _EXPECTED_COLUMNS.items():
        col = await column(db, _RULES_TABLE, name)
        check(
            f"rules.{name} is {data_type}",
            col is not None and col["data_type"] == data_type,
            f"catalog={None if col is None else col['data_type']!r}",
        )

    for name, literal in _EXPECTED_DEFAULTS.items():
        col = await column(db, _RULES_TABLE, name)
        default = "" if col is None else str(col["column_default"])
        check(
            f"rules.{name} defaults to {literal}",
            literal in default,
            f"column_default={default!r}",
        )

    live = await index_names(db, _RULES_TABLE)
    check(
        "the middleware's route creates the same index",
        _INDEX in live,
        f"indexes={sorted(live)}",
    )

    await mw.ensure_tables()
    col = await column(db, _RULES_TABLE, "cost")
    check(
        "provisioning twice leaves the same table",
        col is not None and col["data_type"] == "integer",
        f"catalog={None if col is None else col['data_type']!r}",
    )


# ── 3. provisioning that cannot succeed says so ─────────────────────────────


async def test_a_failure_to_provision_is_raised(db: Database) -> None:
    """The swallow is gone, so a limiter cannot start against a missing table.

    A relation of the wrong kind under the table's name is the cheapest way to
    make the DDL genuinely fail. Whatever the cause, the caller has to hear it:
    a rules table that is not there matches no rule, and a limiter that matches
    no rule lets every request through at the tier default, silently.
    """
    await db.execute(f"DROP TABLE IF EXISTS {_RULES_TABLE} CASCADE")
    await db.execute(f"DROP VIEW IF EXISTS {_RULES_TABLE} CASCADE")
    await db.execute(f"CREATE VIEW {_RULES_TABLE} AS SELECT 1 AS id")
    try:
        await _middleware(db).ensure_tables()
        check(
            "ensure_tables raises when it cannot build the table",
            False,
            "returned normally — the caller believes it has a rules table",
        )
    except Exception as exc:  # noqa: BLE001 — the refusal IS what is asserted
        check(
            "ensure_tables raises when it cannot build the table",
            _RULES_TABLE in str(exc),
            f"raised, but not about the table: {exc}",
        )
    finally:
        await db.execute(f"DROP VIEW IF EXISTS {_RULES_TABLE} CASCADE")


# ── 4. the table works as the rule source ───────────────────────────────────


async def test_a_stored_rule_reaches_the_matcher(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {_RULES_TABLE} CASCADE")
    await _middleware(db).ensure_tables()

    await RateLimitRule(
        name="reports",
        path_pattern="/api/reports*",
        method="GET",
        tier="free",
        max_requests=5,
        window_seconds=60,
        cost=3,
        priority=10,
    ).save()

    stored = await db.query_one(
        f"SELECT created_at, updated_at, cost, priority, is_active "
        f"FROM {_RULES_TABLE} WHERE name = $1",
        "reports",
    )
    check("rules.the row was written", stored is not None, "no row")
    if stored is None:
        return
    check("rules.the cost survived", stored["cost"] == 3, repr(stored["cost"]))
    check(
        "rules.the priority survived",
        stored["priority"] == 10,
        repr(stored["priority"]),
    )
    check(
        "rules.is_active defaulted true",
        stored["is_active"] is True,
        repr(stored["is_active"]),
    )
    check(
        "rules.the row is stamped",
        stored["created_at"] is not None and stored["updated_at"] is not None,
        f"created_at={stored['created_at']!r} updated_at={stored['updated_at']!r}",
    )

    # A row from a statement that names one column: the column defaults, which
    # both descriptions agreed on, are what make the rest of it a valid rule.
    await db.execute(f"INSERT INTO {_RULES_TABLE} (name) VALUES ($1)", "catch-all")

    rows = await db.query(
        f"SELECT * FROM {_RULES_TABLE} WHERE is_active = TRUE ORDER BY priority ASC"
    )
    matched = match_rule(rows, "/api/reports/monthly", "GET", "free")
    check(
        "the stored rule claims the request it describes",
        matched is not None and matched["name"] == "reports",
        repr(None if matched is None else matched["name"]),
    )
    check(
        "with the cost the row holds",
        matched is not None and matched["cost"] == 3,
        repr(None if matched is None else matched["cost"]),
    )
    fell_through = match_rule(rows, "/api/reports/monthly", "POST", "free")
    check(
        "a method it does not describe falls through to the wildcard row",
        fell_through is not None and fell_through["name"] == "catch-all",
        repr(None if fell_through is None else fell_through["name"]),
    )
    check(
        "whose defaults came from the one description",
        fell_through is not None
        and fell_through["max_requests"] == 100
        and fell_through["window_seconds"] == 60
        and fell_through["cost"] == 1,
        repr(fell_through),
    )


# ── 5. the tier column has one home ─────────────────────────────────────────


async def test_the_tier_column_comes_from_the_group_model(db: Database) -> None:
    """Only the RBAC models ran, and the column the limiter reads is there."""
    col = await column(db, "hyper_groups", "rate_limit_tier")
    check(
        "hyper_groups.rate_limit_tier exists after RBAC provisioning alone",
        col is not None,
        "column absent",
    )
    if col is None:
        return
    check(
        "it is text, as the model's str field says",
        col["data_type"] == "text",
        f"data_type={col['data_type']!r} — the documented ALTER said VARCHAR(50)",
    )
    check(
        "and NOT NULL with an empty-string default, which the ALTER never gave it",
        col["is_nullable"] == "NO" and "''" in str(col["column_default"]),
        f"is_nullable={col['is_nullable']!r} default={col['column_default']!r}",
    )

    await Group(name="paid_users", rate_limit_tier="pro", priority=5).save()
    stored = await db.query_val(
        "SELECT rate_limit_tier FROM hyper_groups WHERE name = $1", "paid_users"
    )
    check("a group's tier reads back through the column", stored == "pro", repr(stored))


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        with contextlib.suppress(Exception):
            await db.execute(f"DROP VIEW IF EXISTS {_RULES_TABLE} CASCADE")
        await db.execute(f"DROP TABLE IF EXISTS {_RULES_TABLE} CASCADE")

        # An application's provisioning of hyper_groups, and nothing else.
        await PermissionChecker(db).ensure_tables()

        print("\n── one description of each fact ──")
        test_the_module_states_neither_fact_twice()

        print("\n── which every provisioning route builds ──")
        await test_hyper_setup_alone_produces_the_index(db)
        await test_the_middleware_builds_the_same_table(db)

        print("\n── and a route that cannot finish says so ──")
        await test_a_failure_to_provision_is_raised(db)

        print("\n── the table works as the rule source ──")
        await test_a_stored_rule_reaches_the_matcher(db)

        print("\n── and the tier column has one home ──")
        await test_the_tier_column_comes_from_the_group_model(db)

        await db.execute(f"DROP TABLE IF EXISTS {_RULES_TABLE} CASCADE")
        await drop_rbac_tables(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
