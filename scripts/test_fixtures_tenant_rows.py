"""loaddata and dumpdata keep every tenant row in its tenant.

What was wrong
--------------
``hyperdjango/fixtures.py`` loads a record with raw statements, and none of
them knew a ``TenantMixin`` table from any other:

  * a record whose primary key was already another tenant's row was
    ``INSERT ... ON CONFLICT (id) DO UPDATE SET <every column>`` — the row's
    body was overwritten and ``tenant_id`` SET to the record's, so the row
    MOVED into the record's tenant;
  * a natural-key record was matched with ``Model.objects.filter(<key>)``,
    which under ``TENANT_STRICT`` with no context matches nothing (a duplicate
    was inserted beside the existing row), and whose UPDATE matched by key
    alone;
  * a record naming no ``tenant_id`` was inserted with none;
  * ``dumpdata`` read ``Model.objects.all()``, which under ``TENANT_STRICT``
    with no context returns nothing: the dump of a tenant table was empty.

What this proves
----------------
  * a record naming no tenant is refused by name with no context and nothing
    is written; inside a tenant context it is stamped with that tenant, and one
    naming another tenant is refused;
  * a record whose key is another tenant's row is refused by name and the row
    keeps its tenant and its values; a record for a row of its own tenant
    updates it;
  * a natural key is matched within the record's tenant: the same key in two
    tenants updates only the record's tenant's row and inserts no duplicate;
  * ``dumpdata`` with no context dumps every tenant's rows with their tenant,
    and loading that dump into the emptied table restores them exactly.

Run: uv run hyper-test fixtures_tenant_rows
"""

# hyper-test: db_isolated

import asyncio
import json

from hyperdjango.database import Database, set_db
from hyperdjango.fixtures import dumpdata, loaddata
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.tenancy import TenantMixin, tenant_context
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)

DB_URL = isolated_database_url()

A = 1
B = 2
TABLE = "fxt_notes"


class FxtNote(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = TABLE

    id: int = Field(primary_key=True, auto=True)
    slug: str = Field(default="")
    body: str = Field(default="")


async def rows(db: Database) -> list[tuple[int, int, str, str]]:
    found = await db.query(f"SELECT id, tenant_id, slug, body FROM {TABLE} ORDER BY id")
    return [(r["id"], r["tenant_id"], r["slug"], r["body"]) for r in found]


async def reset(db: Database) -> None:
    await db.execute(f"DELETE FROM {TABLE}")


async def test_tenant_named(db: Database) -> None:
    await reset(db)
    result = await loaddata(
        [{"model": TABLE, "pk": 1, "fields": {"slug": "s", "body": "x"}}], db=db
    )
    check(
        "a record naming no tenant is refused by name with no context",
        any("loaddata" in e and "tenant_id" in e for e in result.errors),
        result.errors,
    )
    check("and nothing is written", await rows(db) == [], await rows(db))

    with tenant_context(A):
        stamped = await loaddata(
            [{"model": TABLE, "pk": 1, "fields": {"slug": "s", "body": "x"}}], db=db
        )
        forged = await loaddata(
            [
                {
                    "model": TABLE,
                    "pk": 2,
                    "fields": {"tenant_id": B, "slug": "y", "body": "y"},
                }
            ],
            db=db,
        )
    check(
        "inside a context a record naming no tenant is stamped with it",
        stamped.errors == [] and await rows(db) == [(1, A, "s", "x")],
        (stamped.errors, await rows(db)),
    )
    check(
        "inside a context a record naming another tenant is refused",
        bool(forged.errors) and await rows(db) == [(1, A, "s", "x")],
        (forged.errors, await rows(db)),
    )


async def test_pk_conflict(db: Database) -> None:
    await reset(db)
    await loaddata(
        [
            {
                "model": TABLE,
                "pk": 1,
                "fields": {"tenant_id": A, "slug": "", "body": "a"},
            }
        ],
        db=db,
    )
    moved = await loaddata(
        [
            {
                "model": TABLE,
                "pk": 1,
                "fields": {"tenant_id": B, "slug": "", "body": "taken"},
            }
        ],
        db=db,
    )
    check(
        "a record whose key is another tenant's row is refused by name",
        any("outside tenant_id=2" in e for e in moved.errors),
        moved.errors,
    )
    check(
        "and the row keeps its tenant and its values",
        await rows(db) == [(1, A, "", "a")],
        await rows(db),
    )
    own = await loaddata(
        [
            {
                "model": TABLE,
                "pk": 1,
                "fields": {"tenant_id": A, "slug": "", "body": "a2"},
            }
        ],
        db=db,
    )
    check(
        "a record for a row of its own tenant updates it",
        own.errors == [] and own.updated == 1 and await rows(db) == [(1, A, "", "a2")],
        (own.errors, await rows(db)),
    )


async def test_natural_key(db: Database) -> None:
    await reset(db)
    await loaddata(
        [
            {
                "model": TABLE,
                "pk": 1,
                "fields": {"tenant_id": A, "slug": "k", "body": "a"},
            },
            {
                "model": TABLE,
                "pk": 2,
                "fields": {"tenant_id": B, "slug": "k", "body": "b"},
            },
        ],
        db=db,
    )
    result = await loaddata(
        [
            {
                "model": TABLE,
                "natural_key": ["k"],
                "natural_key_fields": ["slug"],
                "fields": {"tenant_id": B, "body": "b2"},
            }
        ],
        db=db,
    )
    check(
        "a natural key updates only the record's tenant's row, no duplicate",
        result.errors == []
        and result.updated == 1
        and await rows(db) == [(1, A, "k", "a"), (2, B, "k", "b2")],
        (result.errors, await rows(db)),
    )


async def test_dump_round_trip(db: Database) -> None:
    await reset(db)
    await loaddata(
        [
            {
                "model": TABLE,
                "pk": 1,
                "fields": {"tenant_id": A, "slug": "p", "body": "a"},
            },
            {
                "model": TABLE,
                "pk": 2,
                "fields": {"tenant_id": B, "slug": "q", "body": "b"},
            },
        ],
        db=db,
    )
    before = await rows(db)
    dumped = await dumpdata([FxtNote])
    records = json.loads(dumped)
    check(
        "dumpdata with no context dumps every tenant's rows with their tenant",
        sorted((r["pk"], r["fields"]["tenant_id"]) for r in records)
        == [(1, A), (2, B)],
        records,
    )
    await reset(db)
    restored = await loaddata(dumped, db=db)
    check(
        "and loading the dump restores them exactly",
        restored.errors == [] and await rows(db) == before,
        (restored.errors, await rows(db)),
    )


async def run_all(db: Database) -> None:
    await create_table_for_model(FxtNote, db=db, drop=True)
    with override_setting("TENANT_STRICT", True):
        await test_tenant_named(db)
        await test_pk_conflict(db)
        await test_natural_key(db)
        await test_dump_round_trip(db)


def main() -> bool:
    db = Database(DB_URL, max_size=4)
    asyncio.run(db.connect())
    set_db(db)
    try:
        asyncio.run(run_all(db))
    finally:
        asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
