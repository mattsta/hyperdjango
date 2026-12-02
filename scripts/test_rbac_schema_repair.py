"""An RBAC table created by an older model is brought forward, not left broken.

``ensure_rbac_tables`` was ``CREATE TABLE IF NOT EXISTS`` and nothing else. On a
database where the table already existed it did nothing whatsoever — including
nothing about a table created by an EARLIER version of the model. When
``TimestampMixin`` reached the RBAC models, every database created before that
kept a ``hyper_permissions`` with no ``created_at`` and no ``updated_at``, and
the next write through the ORM — a seed, a permission catalogue refresh, a grant
— failed with ``column "created_at" does not exist``. A database created that
morning was fine, so the failure only ever appeared on the installations that
had been running longest, with nothing in the error naming the cause.

The repair is the migration system's own diff restricted to what cannot
invalidate an existing row: add the columns and the declared indexes the live
table lacks, with the model's own type, nullability and default. Never drop,
never retype, never invent a value for a row that is already there.

This test builds the old shape on purpose — it creates the tables, then strips
``created_at``/``updated_at`` off ``hyper_permissions`` and drops one of
``hyper_user_permissions``'s declared indexes with raw SQL — and then asserts on
outcomes: a permission written through the real API lands and the stored row
carries a creation time; a grant through ``PermissionChecker`` lands and its row
is stamped too; the dropped index is back; the diff reports no remaining drift;
and a further call issues no ALTER at all, so the repair is not a per-boot
rewrite.

Reverting the repair leaves the write failing on the missing column, which is
where the checks below break.

Run: uv run hyper-test rbac_schema_repair
"""

# hyper-test: db_isolated

import asyncio
from datetime import datetime

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import (
    RBAC_MODELS,
    Permission,
    User,
    UserPermission,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.doctor._checks_database import check_rbac_schema
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.migrations import SchemaRepairer
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

# The index `hyper_user_permissions` declares in Meta.indexes. It is a partial
# unique index rather than a constraint, so it is exactly the kind of object a
# table created by an older model can be missing.
DECLARED_INDEX = "idx_userperm_global_uniq"


async def column_names(db: Database, table: str) -> set[str]:
    rows = await db.query(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = $1 AND table_schema = current_schema()",
        table,
    )
    return {row["column_name"] for row in rows}


async def index_exists(db: Database, name: str) -> bool:
    found = await db.query_val(
        "SELECT count(*) FROM pg_indexes "
        "WHERE schemaname = current_schema() AND indexname = $1",
        name,
    )
    return int(found) > 0


async def age_the_schema(db: Database) -> None:
    """Rewind hyper_permissions and one index to their pre-mixin shape."""
    await db.execute(
        "ALTER TABLE hyper_permissions DROP COLUMN created_at, DROP COLUMN updated_at"
    )
    await db.execute(f"DROP INDEX {DECLARED_INDEX}")


async def test_the_old_shape_really_is_broken(db: Database) -> None:
    """The premise: on the aged table the ORM write fails, and says why."""
    cols = await column_names(db, "hyper_permissions")
    check(
        "the aged table has lost its timestamp columns",
        "created_at" not in cols and "updated_at" not in cols,
        f"columns={sorted(cols)}",
    )
    failure = ""
    try:
        await Permission(
            codename="add_widget", name="Can add widget", model_name="widget"
        ).save(db=db)
    # blind-except: the point of this probe is to capture whatever the driver raises for the missing column, as text, without deciding its class here.
    except Exception as exc:
        failure = str(exc)
    check(
        "and writing a permission to it fails on the missing column",
        "created_at" in failure,
        f"error={failure!r}",
    )


async def run_doctor_rbac_check() -> tuple[CheckStatus, str, str]:
    """Run the doctor's RBAC drift check off-loop, as the doctor runner does.

    The check is synchronous and opens its own connection, so it is called in a
    worker thread — that is how ``hyper doctor`` invokes it, and it is the only
    place ``asyncio.run`` is legal from inside this test's event loop.
    """
    ctx = DoctorContext(database_url=DB_URL)
    results = await asyncio.to_thread(check_rbac_schema, ctx)
    result = results[0]
    return result.status, result.message, result.detail


async def test_the_doctor_names_the_drift(db: Database) -> None:
    """An operator should read about this before a seed fails, not after."""
    status, message, detail = await run_doctor_rbac_check()
    check(
        "hyper doctor warns about the aged RBAC schema",
        status is CheckStatus.WARN,
        f"status={status} message={message!r}",
    )
    check(
        "and names the table that drifted",
        "hyper_permissions" in detail,
        f"detail={detail!r}",
    )
    check(
        "and names the columns that are missing",
        "created_at" in detail and "updated_at" in detail,
        f"detail={detail!r}",
    )


async def test_the_doctor_is_quiet_once_repaired(db: Database) -> None:
    status, message, detail = await run_doctor_rbac_check()
    check(
        "hyper doctor passes the RBAC schema once it is repaired",
        status is CheckStatus.PASS,
        f"status={status} message={message!r} detail={detail!r}",
    )


async def test_the_columns_come_back(db: Database) -> None:
    cols = await column_names(db, "hyper_permissions")
    check(
        "the repair restored created_at",
        "created_at" in cols,
        f"columns={sorted(cols)}",
    )
    check(
        "the repair restored updated_at",
        "updated_at" in cols,
        f"columns={sorted(cols)}",
    )


async def test_the_index_comes_back(db: Database) -> None:
    check(
        f"the declared index {DECLARED_INDEX} is present again",
        await index_exists(db, DECLARED_INDEX),
        DECLARED_INDEX,
    )


async def test_a_real_rbac_write_lands_and_is_stamped(db: Database) -> None:
    """The outcome that matters: the API writes, and the row holds a time.

    The API calls are guarded so that an unrepaired table reports a FAILED
    CHECK naming the column, rather than tearing the whole run down with a
    traceback — the failure this test exists to describe should read as a
    result, not as a crash.
    """
    checker = PermissionChecker(db)
    before = datetime.now().astimezone()
    catalogue_error = ""
    perm = None
    try:
        await checker.create_default_permissions("widget", "widget")
        perm = await Permission.objects.filter(
            codename="add_widget", model_name="widget"
        ).first()
    # blind-except: an unrepaired table raises the driver's "column does not exist" here; capturing it as text is what turns the defect into a readable failed check.
    except Exception as exc:
        catalogue_error = str(exc)
    check(
        "the permission catalogue write landed",
        perm is not None,
        f"perm={perm!r} error={catalogue_error!r}",
    )
    if perm is None:
        check(
            "and the stored permission row carries a creation time",
            False,
            f"no permission row to read: {catalogue_error!r}",
        )
        return
    row = await db.query_one(
        "SELECT created_at, updated_at FROM hyper_permissions "
        "WHERE codename = $1 AND model_name = $2",
        "add_widget",
        "widget",
    )
    check(
        "and the stored permission row carries a creation time",
        row is not None and isinstance(row["created_at"], datetime),
        f"row={row!r}",
    )
    check(
        "at or after the moment it was written",
        row is not None and row["created_at"] >= before,
        f"created_at={None if row is None else row['created_at']!r} before={before!r}",
    )

    user = await User.objects.create(
        username="repair-subject", email="repair@example.test", password_hash="x"
    )
    await checker.grant_user_perm(user.id, "add_widget", "widget")
    grant = await UserPermission.objects.filter(user_id=user.id).first()
    check(
        "a grant through the real API landed",
        grant is not None and grant.permission_id == perm.id,
        f"grant={grant!r}",
    )
    grant_row = await db.query_one(
        "SELECT created_at FROM hyper_user_permissions WHERE user_id = $1",
        user.id,
    )
    check(
        "and the grant row carries a creation time too",
        grant_row is not None and isinstance(grant_row["created_at"], datetime),
        f"row={grant_row!r}",
    )


async def test_no_drift_remains(db: Database) -> None:
    """The diff that drove the repair now reports nothing left to do."""
    plans = await SchemaRepairer.plan_many(db, RBAC_MODELS)
    drifted = [p.table for p in plans if p.exists and p.has_drift]
    check(
        "the additive diff finds no remaining drift on any RBAC table",
        not drifted,
        f"drifted={drifted}",
    )
    check(
        "and every RBAC table is present",
        all(p.exists for p in plans),
        f"missing={[p.table for p in plans if not p.exists]}",
    )


async def test_a_repeat_call_alters_nothing(db: Database) -> None:
    """Idempotence, measured: a healthy database gets no ALTER at all."""
    seen: list[str] = []

    def record(execute, sql, params):
        seen.append(sql)
        return execute(sql, params)

    with db.execute_wrapper(record):
        await ensure_rbac_tables(db)

    alters = [sql for sql in seen if sql.lstrip().upper().startswith("ALTER TABLE")]
    check(
        "a further ensure_rbac_tables issues no ALTER TABLE",
        not alters,
        f"alters={alters}",
    )
    creates = [sql for sql in seen if sql.lstrip().upper().startswith("CREATE INDEX")]
    check(
        "and creates no index it already has",
        all("IF NOT EXISTS" in sql.upper() for sql in creates),
        f"creates={creates}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await age_the_schema(db)

        print("\n── the shape an upgraded database is left in ──")
        await test_the_old_shape_really_is_broken(db)
        await test_the_doctor_names_the_drift(db)

        await ensure_rbac_tables(db)

        print("\n── what the repair put back ──")
        await test_the_columns_come_back(db)
        await test_the_index_comes_back(db)

        print("\n── and the RBAC API works again ──")
        await test_a_real_rbac_write_lands_and_is_stamped(db)

        print("\n── nothing left to do, and nothing done twice ──")
        await test_no_drift_remains(db)
        await test_a_repeat_call_alters_nothing(db)
        await test_the_doctor_is_quiet_once_repaired(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
