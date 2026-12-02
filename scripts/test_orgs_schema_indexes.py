"""Every index the organization models declare exists after the tables are made.

The compound and partial indexes here are not decoration. The partial UNIQUE on
``(user_id) WHERE is_default`` is what makes "a user has exactly one default
membership" true in the database rather than only in the code that writes it,
and the two partial UNIQUEs on a key table are what stop one member holding two
live keys with the same name in one organization.

They used to be literal ``CREATE INDEX`` strings executed from a startup hook,
which meant ``hyper setup`` — the single DDL authority — could not see them.
A database built the documented way had the tables and none of the invariants.
The mixin's three were worse off still: an abstract model could not declare
indexes at all, so they lived in a classmethod that every application had to
know to call.

These checks read ``pg_indexes`` after building the tables the ordinary way,
and then prove each invariant by trying to violate it.

Run: uv run hyper-test orgs_schema_indexes
"""

# hyper-test: db_isolated

import asyncio

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    Membership,
    MembershipState,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

KEY_TABLE = "orgs_schema_index_keys"


class SchemaKey(OrgAPIKeyMixin, TimestampMixin):
    """A concrete key model, declaring nothing but its table and its secrets.

    Everything this suite asserts about its indexes therefore comes from the
    mixin, which is the point: an application gets the invariants by using the
    mixin, not by remembering to call something.
    """

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-schema-index-secret-0123456789", version=1)]
        key_display_prefix = "sk_schema_"

    id: int = Field(primary_key=True, auto=True)


async def indexes_on(db: Database, table: str) -> dict[str, str]:
    """Every index on ``table``, name → its CREATE statement, from the catalog."""
    rows = await db.query(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = current_schema() AND tablename = $1",
        table,
    )
    return {r["indexname"]: r["indexdef"] for r in rows}


def has_index(
    found: dict[str, str], *, columns: str, unique: bool, where: str = ""
) -> tuple[bool, str]:
    """Whether an index over ``columns`` with the given shape exists.

    Matched on the catalog's own rendering rather than on a name, so renaming
    an index does not silently pass and a hand-written duplicate does not
    silently count twice.
    """
    for name, ddl in found.items():
        if columns not in ddl:
            continue
        if unique and "CREATE UNIQUE INDEX" not in ddl:
            continue
        if not unique and "CREATE UNIQUE INDEX" in ddl:
            continue
        if where and where not in ddl:
            continue
        return True, name
    return False, ""


async def test_membership_indexes_exist(db: Database) -> None:
    """The two Membership declares, including the one carrying its invariant."""
    found = await indexes_on(db, Membership._meta.table)

    ok, name = has_index(
        found, columns="(user_id)", unique=True, where="WHERE is_default"
    )
    check(
        "the partial UNIQUE on one default membership per user exists",
        ok,
        f"indexes={sorted(found)}",
    )

    ok, _ = has_index(found, columns="(org_id, user_id) INCLUDE (state)", unique=True)
    check(
        "the unique (org_id, user_id) roster index, carrying status, exists",
        ok,
        f"indexes={sorted(found)}",
    )
    ok, _ = has_index(found, columns="(user_id)", unique=False)
    check(
        "the (user_id) index for a user's memberships exists",
        ok,
        f"indexes={sorted(found)}",
    )


async def test_key_indexes_come_from_the_mixin(db: Database) -> None:
    """A concrete key model gets all three without declaring or calling anything."""
    found = await indexes_on(db, KEY_TABLE)

    ok, _ = has_index(
        found,
        columns="(org_id, created_by_user_id, name)",
        unique=True,
        where="created_by_user_id IS NOT NULL",
    )
    check("the per-creator partial UNIQUE exists", ok, f"indexes={sorted(found)}")

    ok, _ = has_index(
        found,
        columns="(org_id, name)",
        unique=True,
        where="created_by_user_id IS NULL",
    )
    check("the org-owned partial UNIQUE exists", ok, f"indexes={sorted(found)}")

    ok, _ = has_index(found, columns="(org_id, created_by_user_id)", unique=False)
    check("the (org_id, created_by_user_id) lookup index exists", ok)


async def test_default_membership_is_enforced(db: Database, org, other_org) -> None:
    """The invariant, proven by trying to break it rather than by reading DDL."""
    user = await User.objects.create(
        username="dupe-default", email="dd@example.test", password_hash="x"
    )
    # authority-write: the invariant is proven by trying to break it, so these rows are
    # written the way the database sees them
    await Membership.objects.create(
        user_id=user.id, org_id=org.id, state=MembershipState.ACTIVE, is_default=True
    )

    refused = ""
    try:
        # authority-write: the refused write IS the assertion about the index
        await Membership.objects.create(
            user_id=user.id,
            org_id=other_org.id,
            state=MembershipState.ACTIVE,
            is_default=True,
        )
    except Exception as exc:  # noqa: BLE001 — the refusal IS the assertion
        refused = str(exc)
    check(
        "a second default membership for one user is refused by the database",
        bool(refused),
        "the partial UNIQUE index is missing, so the invariant holds only in code",
    )

    # A non-default second membership is the normal case and must still work.
    # authority-write: the second NON-default membership must still be accepted, which
    # is what makes the index partial
    second = await Membership.objects.create(
        user_id=user.id,
        org_id=other_org.id,
        state=MembershipState.ACTIVE,
        is_default=False,
    )
    check("a second NON-default membership is allowed", second.id is not None)


async def test_key_name_uniqueness_is_enforced(db: Database, org, other_org) -> None:
    """One live key per (org, creator, name); a revoked one frees the name."""
    user = await User.objects.create(
        username="keyowner", email="ko@example.test", password_hash="x"
    )
    first = await SchemaKey.generate(
        org_id=org.id, created_by_user_id=user.id, name="ci", db=db
    )
    check("the first key is minted", first.instance.id is not None)

    refused = ""
    try:
        await SchemaKey.generate(
            org_id=org.id, created_by_user_id=user.id, name="ci", db=db
        )
    except Exception as exc:  # noqa: BLE001 — the refusal IS the assertion
        refused = str(exc)
    check(
        "a second live key with the same name in the same org is refused",
        bool(refused),
        "the per-creator partial UNIQUE is missing",
    )

    other = await SchemaKey.generate(
        org_id=other_org.id, created_by_user_id=user.id, name="ci", db=db
    )
    check(
        "the same name in a DIFFERENT organization is allowed",
        other.instance.id is not None,
    )

    await (
        SchemaKey.objects.using(db).filter(id=first.instance.id).update(is_active=False)
    )
    reissued = await SchemaKey.generate(
        org_id=org.id, created_by_user_id=user.id, name="ci", db=db
    )
    check(
        "revoking a key frees its name for re-issue",
        reissued.instance.id is not None,
        "the partial UNIQUE is not restricted to is_active, so a revoked key "
        "reserves its name forever",
    )


async def test_org_owned_keys_are_constrained_too(db: Database, org) -> None:
    """The NULL-creator half, which a plain unique_together cannot express."""
    first = await SchemaKey.generate(org_id=org.id, name="service", db=db)
    check("an organization-owned key is minted", first.instance.id is not None)

    refused = ""
    try:
        await SchemaKey.generate(org_id=org.id, name="service", db=db)
    except Exception as exc:  # noqa: BLE001 — the refusal IS the assertion
        refused = str(exc)
    check(
        "a second org-owned key with the same name is refused",
        bool(refused),
        "NULL != NULL in SQL, so without the second partial index these are exempt",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        # No ensure_indexes() call anywhere: creating the table is what creates
        # the indexes, which is the behaviour under test.
        await create_table_for_model(SchemaKey, db=db)

        # authority-write: fixture organizations; this file tests the declared indexes, not how one is created
        org = await Organization.objects.create(slug="acme", name="Acme")
        # authority-write: a fixture organization; this file tests the declared indexes, not how one is created
        other_org = await Organization.objects.create(slug="globex", name="Globex")

        print("\n── declared indexes exist ──")
        await test_membership_indexes_exist(db)
        await test_key_indexes_come_from_the_mixin(db)

        print("\n── and each one actually binds ──")
        await test_default_membership_is_enforced(db, org, other_org)
        await test_key_name_uniqueness_is_enforced(db, org, other_org)
        await test_org_owned_keys_are_constrained_too(db, org)

        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
