#!/usr/bin/env python3
"""
bulk_create() must produce exactly what a loop of .save() produces.

bulk_create used to build its VALUES list from raw attribute reads, bypassing
everything the single-row INSERT path does: enum values went to the wire as
Enum objects, a VectorField went out as a Python list (which the driver renders
as PostgreSQL array syntax that pgvector rejects), a db_default column with no
value was written as an explicit NULL that OVERRODE the database default, and
the instances were never marked as persisted — so a later .save() re-INSERTed
the row instead of updating it.

It also left TimestampMixin's created_at and updated_at NULL, because the mixin
fills them in save() and a bulk insert never calls save() — so a bulk-inserted
row and an identically-shaped .save() row disagreed in two columns that every
model in this framework carries.

Both paths now share Model._stamp_managed_columns and
Model._prepare_insert_values, so these tests compare the two row-for-row
instead of asserting either one in isolation.

Usage:
    uv run hyper-test orm_bulk_create_parity

# hyper-test: db_isolated
"""

import asyncio
import enum
import inspect
import sys
import traceback
import uuid
from datetime import UTC, datetime, timedelta

from hyperdjango.database import Database, get_db, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    DatabaseDefault,
    Field,
    Model,
    VectorField,
    create_table_for_model,
)
from hyperdjango.testkit import isolated_database_url
from hyperdjango.validation.core import field_validator

RESULTS = {"passed": 0, "failed": 0, "errors": []}
DB_URL = isolated_database_url()


def test(name):
    def decorator(func):
        async def wrapper():
            try:
                if inspect.iscoroutinefunction(func):
                    await func()
                else:
                    func()
                RESULTS["passed"] += 1
                print(f"  ✓ {name}")
            except Exception as e:
                RESULTS["failed"] += 1
                RESULTS["errors"].append((name, traceback.format_exc()))
                print(f"  ✗ {name}: {e}")

        wrapper.__name__ = name
        wrapper._is_test = True
        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# Test models
# ---------------------------------------------------------------------------


class Tier(enum.StrEnum):
    FREE = "free"
    PRO = "pro"
    ENTERPRISE = "enterprise"


class BulkAccount(TimestampMixin, Model):
    """Enum column + literal and expression db_defaults."""

    class Meta:
        table = "bulk_parity_accounts"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    tier: Tier = Field(default=Tier.FREE)
    credits: int = Field(db_default=100)
    joined_at: object = Field(db_default=DatabaseDefault("now()"))


class BulkDoc(TimestampMixin, Model):
    """VectorField column — the driver's generic list path is wrong for pgvector."""

    class Meta:
        table = "bulk_parity_docs"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=100)
    embedding: list[float] = VectorField(dimensions=4, index=False)


class BulkManualPK(TimestampMixin, Model):
    """No auto column — the pk is supplied by the caller."""

    class Meta:
        table = "bulk_parity_manual"

    id: int = Field(primary_key=True)
    label: str = Field(max_length=50)


class ValidatedUpper(TimestampMixin, Model):
    """A custom field validator — work the batch pass cannot stand in for."""

    class Meta:
        table = "bulk_parity_upper"

    id: int = Field(primary_key=True, auto=True)
    code: str = Field(max_length=20)

    @field_validator("code")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()


class PlainRow(Model):
    """No TimestampMixin — the stamping hook must be a no-op here."""

    class Meta:
        table = "bulk_parity_plain"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=50)


class DefaultsBox(Model):
    """Every flavour of default: literal, mutable literal, factory.

    Construction-only (never inserted), so it declares no table.
    """

    class Meta:
        table = "bulk_parity_defaults"

    label: str = Field(max_length=20)
    count: int = Field(default=3)
    tags: list[str] = Field(default_factory=list)
    meta: dict[str, bool] = Field(default_factory=lambda: {"seeded": True})
    serial: str = Field(default_factory=lambda: uuid.uuid4().hex)


async def setup_db():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await db.execute("CREATE EXTENSION IF NOT EXISTS vector")
    await create_table_for_model(BulkAccount, db=db, drop=True)
    await create_table_for_model(BulkDoc, db=db, drop=True)
    await create_table_for_model(BulkManualPK, db=db, drop=True)
    await create_table_for_model(ValidatedUpper, db=db, drop=True)
    await create_table_for_model(PlainRow, db=db, drop=True)
    return db


async def teardown_db(db):
    for table in (
        "bulk_parity_accounts",
        "bulk_parity_docs",
        "bulk_parity_manual",
        "bulk_parity_upper",
        "bulk_parity_plain",
    ):
        await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    await db.disconnect()


ACCOUNT_COLS = "name, tier, credits, joined_at"


async def _account_row(pk):
    db = get_db()
    return await db.query_one(
        f"SELECT {ACCOUNT_COLS} FROM bulk_parity_accounts WHERE id = $1", pk
    )


# ---------------------------------------------------------------------------
# Row-for-row parity
# ---------------------------------------------------------------------------


@test("parity: bulk_create rows match a .save() loop, column for column")
async def test_rows_match_save_loop():
    saved = []
    for i in range(3):
        acct = BulkAccount(name=f"loop-{i}", tier=Tier.PRO)
        await acct.save()
        saved.append(acct)

    bulk = [BulkAccount(name=f"bulk-{i}", tier=Tier.PRO) for i in range(3)]
    await BulkAccount.objects.bulk_create(bulk)

    for s, b in zip(saved, bulk):
        srow = await _account_row(s.id)
        brow = await _account_row(b.id)
        assert srow["tier"] == brow["tier"], (srow, brow)
        assert srow["credits"] == brow["credits"], (srow, brow)
        assert (srow["joined_at"] is None) == (brow["joined_at"] is None), (srow, brow)


@test("enum: bulk_create stores the enum VALUE, not its repr")
async def test_enum_value_stored():
    rows = [
        BulkAccount(name="enum-a", tier=Tier.ENTERPRISE),
        BulkAccount(name="enum-b", tier=Tier.FREE),
    ]
    await BulkAccount.objects.bulk_create(rows)
    stored = await _account_row(rows[0].id)
    assert stored["tier"] == "enterprise", stored["tier"]
    stored_b = await _account_row(rows[1].id)
    assert stored_b["tier"] == "free", stored_b["tier"]


@test("enum: a bulk-created row reads back as the enum member")
async def test_enum_roundtrip():
    row = BulkAccount(name="enum-roundtrip", tier=Tier.PRO)
    await BulkAccount.objects.bulk_create([row])
    fetched = await BulkAccount.objects.get(id=row.id)
    assert fetched.tier is Tier.PRO, repr(fetched.tier)


@test("db_default: an omitted column keeps the database DEFAULT")
async def test_db_default_not_nulled():
    rows = [BulkAccount(name=f"default-{i}") for i in range(3)]
    await BulkAccount.objects.bulk_create(rows)
    for r in rows:
        stored = await _account_row(r.id)
        assert stored["credits"] == 100, stored
        assert stored["joined_at"] is not None, stored


@test("db_default: the generated values are read back onto the instances")
async def test_db_default_read_back():
    rows = [BulkAccount(name=f"readback-{i}") for i in range(2)]
    await BulkAccount.objects.bulk_create(rows)
    for r in rows:
        assert r.credits == 100, repr(r.credits)
        assert r.joined_at is not None, repr(r.joined_at)


@test("db_default: an explicit value still overrides the database DEFAULT")
async def test_db_default_explicit_override():
    rows = [
        BulkAccount(name="override-a", credits=7),
        BulkAccount(name="override-b"),
    ]
    await BulkAccount.objects.bulk_create(rows)
    a = await _account_row(rows[0].id)
    b = await _account_row(rows[1].id)
    assert a["credits"] == 7, a
    assert b["credits"] == 100, b


@test("db_default: mixed column subsets in one batch all insert correctly")
async def test_mixed_column_subsets():
    rows = [
        BulkAccount(name="mix-0"),
        BulkAccount(name="mix-1", credits=1),
        BulkAccount(name="mix-2"),
        BulkAccount(name="mix-3", credits=3),
    ]
    await BulkAccount.objects.bulk_create(rows)
    got = {}
    for r in rows:
        stored = await _account_row(r.id)
        got[stored["name"]] = stored["credits"]
    assert got == {"mix-0": 100, "mix-1": 1, "mix-2": 100, "mix-3": 3}, got
    assert len({r.id for r in rows}) == 4, [r.id for r in rows]


# ---------------------------------------------------------------------------
# Persistence marking
# ---------------------------------------------------------------------------


@test("persistence: bulk_create marks instances as loaded from the database")
async def test_marks_loaded():
    rows = [BulkAccount(name=f"persist-{i}") for i in range(2)]
    await BulkAccount.objects.bulk_create(rows)
    for r in rows:
        assert r._loaded_from_db is True
        assert r.is_persisted is True


@test("persistence: save() after bulk_create UPDATEs, it does not re-INSERT")
async def test_save_after_bulk_create_updates():
    rows = [BulkAccount(name=f"update-{i}") for i in range(3)]
    await BulkAccount.objects.bulk_create(rows)
    db = get_db()
    before = await db.query_val("SELECT COUNT(*) FROM bulk_parity_accounts")

    rows[1].name = "update-renamed"
    await rows[1].save()

    after = await db.query_val("SELECT COUNT(*) FROM bulk_parity_accounts")
    assert after == before, f"row count changed {before} -> {after}"
    stored = await _account_row(rows[1].id)
    assert stored["name"] == "update-renamed", stored


@test("persistence: a manual-PK bulk_create is also marked persisted")
async def test_manual_pk_marks_loaded():
    rows = [BulkManualPK(id=i + 1, label=f"m{i}") for i in range(3)]
    await BulkManualPK.objects.bulk_create(rows)
    for r in rows:
        assert r._loaded_from_db is True, r.id
    db = get_db()
    count = await db.query_val("SELECT COUNT(*) FROM bulk_parity_manual")
    assert count == 3, count

    rows[0].label = "renamed"
    await rows[0].save()
    count2 = await db.query_val("SELECT COUNT(*) FROM bulk_parity_manual")
    assert count2 == 3, count2
    label = await db.query_val(
        "SELECT label FROM bulk_parity_manual WHERE id = $1", rows[0].id
    )
    assert label == "renamed", label


# ---------------------------------------------------------------------------
# pgvector
# ---------------------------------------------------------------------------


@test("vector: bulk_create writes pgvector bracket format, not array syntax")
async def test_vector_format():
    docs = [
        BulkDoc(title="v0", embedding=[0.0, 1.0, 0.0, 0.0]),
        BulkDoc(title="v1", embedding=[1.0, 0.0, 0.0, 0.0]),
    ]
    await BulkDoc.objects.bulk_create(docs)
    db = get_db()
    stored = await db.query_val(
        "SELECT embedding::text FROM bulk_parity_docs WHERE id = $1", docs[0].id
    )
    assert stored.startswith("["), stored
    assert stored.endswith("]"), stored


@test("vector: bulk_create and .save() store the same vector")
async def test_vector_parity_with_save():
    vec = [0.25, 0.5, 0.75, 1.0]
    single = BulkDoc(title="single", embedding=list(vec))
    await single.save()
    bulk = BulkDoc(title="bulk", embedding=list(vec))
    await BulkDoc.objects.bulk_create([bulk])

    db = get_db()
    a = await db.query_val(
        "SELECT embedding::text FROM bulk_parity_docs WHERE id = $1", single.id
    )
    b = await db.query_val(
        "SELECT embedding::text FROM bulk_parity_docs WHERE id = $1", bulk.id
    )
    assert a == b, (a, b)


@test("vector: a bulk-created embedding is queryable by distance")
async def test_vector_queryable():
    docs = [
        BulkDoc(title="near", embedding=[1.0, 0.0, 0.0, 0.0]),
        BulkDoc(title="far", embedding=[0.0, 0.0, 0.0, 1.0]),
    ]
    await BulkDoc.objects.bulk_create(docs)
    db = get_db()
    title = await db.query_val(
        "SELECT title FROM bulk_parity_docs WHERE id = ANY($1) "
        "ORDER BY embedding <=> '[1,0,0,0]'::vector LIMIT 1",
        [d.id for d in docs],
    )
    assert title == "near", title


# ---------------------------------------------------------------------------
# General behavior preserved
# ---------------------------------------------------------------------------


@test("auto pk: every bulk-created instance gets its generated id")
async def test_auto_pk_assigned():
    rows = [BulkAccount(name=f"pk-{i}") for i in range(5)]
    await BulkAccount.objects.bulk_create(rows)
    ids = [r.id for r in rows]
    assert all(isinstance(i, int) and i > 0 for i in ids), ids
    assert len(set(ids)) == 5, ids
    db = get_db()
    names = await db.query(
        "SELECT id, name FROM bulk_parity_accounts WHERE id = ANY($1) ORDER BY id", ids
    )
    assert [r["name"] for r in names] == [f"pk-{i}" for i in range(5)], names


@test("empty input returns an empty list without touching the database")
async def test_empty_input():
    assert await BulkAccount.objects.bulk_create([]) == []


@test("bulk_create_validated funnels through the same preparation")
async def test_bulk_create_validated():
    created = await BulkAccount.objects.bulk_create_validated(
        [{"name": "val-0", "tier": Tier.PRO}, {"name": "val-1", "tier": Tier.FREE}]
    )
    assert len(created) == 2, len(created)
    for inst in created:
        assert inst.id is not None
        assert inst._loaded_from_db is True
        stored = await _account_row(inst.id)
        assert stored["credits"] == 100, stored
    assert (await _account_row(created[0].id))["tier"] == "pro"


# ---------------------------------------------------------------------------
# Validated construction: one validation pass, same instance
# ---------------------------------------------------------------------------


@test("the ordinary ORM shape is eligible for validated construction")
def test_construct_fast_gate():
    assert BulkAccount.__dhi_bulk_construct_fast__ is True
    assert BulkDoc.__dhi_bulk_construct_fast__ is True
    # A custom validator is real work __init__ does and the batch pass does
    # not, so that shape must NOT take the skip-validation path.
    assert ValidatedUpper.__dhi_bulk_construct_fast__ is False


@test("from_validated_data produces the same instance __init__ does")
def test_construct_parity_with_init():
    rows = [
        {"name": "a", "tier": Tier.PRO},
        {"name": "b", "tier": "enterprise"},
        {"name": "c"},
        {"name": "d", "credits": 7},
    ]
    for row in rows:
        fast = BulkAccount.from_validated_data(dict(row))
        slow = BulkAccount(**dict(row))
        assert fast.to_dict() == slow.to_dict(), (row, fast.to_dict(), slow.to_dict())
        assert fast.__pydantic_fields_set__ == slow.__pydantic_fields_set__, row
        assert type(fast.tier) is Tier, row


@test("defaults are filled, factories called, mutable literals not shared")
def test_construct_defaults():
    a = DefaultsBox.from_validated_data({"label": "a"})
    b = DefaultsBox.from_validated_data({"label": "b"})
    assert a.tags == [] and b.tags == []
    assert a.tags is not b.tags, "two rows must not share one list"
    assert a.meta == {"seeded": True} and a.meta is not b.meta
    assert isinstance(a.serial, str) and a.serial != b.serial, (a.serial, b.serial)
    a.tags.append("x")
    assert b.tags == [], b.tags


@test("keys that are not fields are dropped, matching extra='ignore'")
def test_construct_drops_extra_keys():
    inst = BulkAccount.from_validated_data({"name": "x", "nope": 1, "also": "no"})
    assert inst.to_dict() == BulkAccount(name="x", nope=1).to_dict()
    assert "nope" not in inst.__dict__, inst.__dict__
    assert inst.__pydantic_fields_set__ == {"name"}, inst.__pydantic_fields_set__


@test("an unmappable enum is a row error, not an escaping exception")
async def test_validated_bad_enum_is_a_row_error():
    rows = [
        {"name": "enum-ok", "tier": "pro"},
        {"name": "enum-bad", "tier": "platinum"},
    ]
    kept = await BulkAccount.objects.bulk_create_validated(
        [dict(r) for r in rows], raise_on_error=False
    )
    assert [i.name for i in kept] == ["enum-ok"], [i.name for i in kept]

    try:
        await BulkAccount.objects.bulk_create_validated([dict(r) for r in rows])
    except ValueError as exc:
        assert "row 1" in str(exc), str(exc)
        assert "tier" in str(exc), str(exc)
    else:
        raise AssertionError("raise_on_error=True must reject the bad enum row")


@test("validated rows land identically to a save() loop")
async def test_validated_matches_save_loop():
    payloads = [
        {"name": "vp-0", "tier": Tier.PRO},
        {"name": "vp-1", "tier": "enterprise"},
        {"name": "vp-2"},
    ]
    bulk = await BulkAccount.objects.bulk_create_validated([dict(p) for p in payloads])
    saved = []
    for p in payloads:
        kwargs = dict(p)
        kwargs["name"] = f"{p['name']}-save"
        inst = BulkAccount(**kwargs)
        await inst.save()
        saved.append(inst)

    for b, s in zip(bulk, saved):
        brow = dict(await _account_row(b.id))
        srow = dict(await _account_row(s.id))
        brow.pop("name")
        srow.pop("name")
        # joined_at is an expression default; the two rows are inserted at
        # different instants, so compare its presence, not its value.
        assert brow.pop("joined_at") is not None
        assert srow.pop("joined_at") is not None
        assert brow == srow, (brow, srow)
        assert type(b.tier) is Tier


@test("a vector column survives validated construction")
async def test_validated_vector():
    created = await BulkDoc.objects.bulk_create_validated(
        [{"title": "vdoc", "embedding": [0.5, 0.25, 0.125, 0.0625]}]
    )
    assert len(created) == 1
    db = get_db()
    stored = await db.query_val(
        "SELECT embedding::text FROM bulk_parity_docs WHERE id = $1", created[0].id
    )
    assert stored == "[0.5,0.25,0.125,0.0625]", stored


@test("a model with a custom validator still runs it")
async def test_validated_custom_validator_runs():
    created = await ValidatedUpper.objects.bulk_create_validated(
        [{"code": "abc"}, {"code": "dEf"}]
    )
    assert [c.code for c in created] == ["ABC", "DEF"], [c.code for c in created]
    db = get_db()
    codes = await db.query(
        "SELECT code FROM bulk_parity_upper ORDER BY id",
    )
    assert [r["code"] for r in codes] == ["ABC", "DEF"], codes


# ---------------------------------------------------------------------------
# TimestampMixin: a bulk-created row is stamped exactly as a saved one
# ---------------------------------------------------------------------------


async def _stamps(pk):
    db = get_db()
    return await db.query_one(
        "SELECT created_at, updated_at FROM bulk_parity_accounts WHERE id = $1", pk
    )


@test("timestamps: a bulk-created row carries both, not NULL")
async def test_bulk_create_stamps_timestamps():
    before = datetime.now(UTC)
    rows = [BulkAccount(name=f"ts-{i}") for i in range(3)]
    await BulkAccount.objects.bulk_create(rows)
    after = datetime.now(UTC)
    for r in rows:
        stored = await _stamps(r.id)
        assert stored["created_at"] is not None, stored
        assert stored["updated_at"] is not None, stored
        assert before <= stored["created_at"] <= after, (before, stored, after)
        # An insert stamps both columns from ONE clock read, so they are equal
        # rather than a few hundred nanoseconds apart.
        assert stored["created_at"] == stored["updated_at"], stored


@test("timestamps: a bulk row and a save() row are indistinguishable")
async def test_timestamp_parity_with_save():
    saved = BulkAccount(name="ts-saved")
    await saved.save()
    bulk = BulkAccount(name="ts-bulk")
    await BulkAccount.objects.bulk_create([bulk])

    srow = await _stamps(saved.id)
    brow = await _stamps(bulk.id)
    for col in ("created_at", "updated_at"):
        assert srow[col] is not None, (col, srow)
        assert brow[col] is not None, (col, brow)
        assert type(srow[col]) is type(brow[col]), (col, srow, brow)
        assert (srow[col].tzinfo is None) == (brow[col].tzinfo is None), (
            col,
            srow,
            brow,
        )
        # Same test run, seconds apart at most.
        assert abs(brow[col] - srow[col]) < timedelta(seconds=30), (col, srow, brow)


@test("timestamps: the instance carries exactly what the row carries")
async def test_timestamps_land_on_the_instance():
    inst = BulkAccount(name="ts-instance")
    assert inst.created_at is None, inst.created_at
    await BulkAccount.objects.bulk_create([inst])
    assert isinstance(inst.created_at, datetime), repr(inst.created_at)
    assert inst.created_at.tzinfo is not None, inst.created_at
    stored = await _stamps(inst.id)
    assert stored["created_at"] == inst.created_at, (
        stored,
        inst.created_at,
    )
    assert stored["updated_at"] == inst.updated_at, (
        stored,
        inst.updated_at,
    )


@test("timestamps: a TIMESTAMPTZ round trip keeps its zone, not just its instant")
async def test_timestamptz_roundtrip_is_lossless_in_type():
    """The column names an instant, so what comes back must say which.

    These columns are TIMESTAMPTZ and the ORM writes aware datetimes into them.
    A read that dropped the tzinfo made the round trip lossy in type: the two
    halves of an equality could no longer be compared at all (TypeError), and
    callers flattened both sides to get an answer, which is a workaround in the
    caller for an asymmetry in the driver.
    """
    inst = BulkAccount(name="ts-roundtrip")
    await BulkAccount.objects.bulk_create([inst])

    fetched = await BulkAccount.objects.get(id=inst.id)
    assert fetched.created_at.tzinfo is not None, repr(fetched.created_at)
    assert fetched.created_at.utcoffset() == timedelta(0), fetched.created_at
    # No normalisation on either side: written value in, same value out.
    assert fetched.created_at == inst.created_at, (fetched.created_at, inst.created_at)
    assert fetched.updated_at == inst.updated_at, (fetched.updated_at, inst.updated_at)

    # The raw driver row agrees with the hydrated instance, so the contract is
    # the driver's rather than something the ORM layer puts back afterwards.
    stored = await _stamps(inst.id)
    assert stored["created_at"].tzinfo is not None, repr(stored["created_at"])
    assert stored["created_at"] == inst.created_at, stored


@test("timestamps: an explicit created_at survives, updated_at is refreshed")
async def test_explicit_created_at_preserved():
    pinned = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)

    bulk = BulkAccount(name="ts-pinned-bulk", created_at=pinned)
    await BulkAccount.objects.bulk_create([bulk])
    brow = await _stamps(bulk.id)

    saved = BulkAccount(name="ts-pinned-save", created_at=pinned)
    await saved.save()
    srow = await _stamps(saved.id)

    # The rule save() applies, applied by bulk_create for the same reason.
    # Compared against the aware value as written: a TIMESTAMPTZ round trip is
    # lossless in type as well as in instant, so neither side needs flattening.
    assert brow["created_at"] == pinned, brow
    assert srow["created_at"] == pinned, srow
    assert brow["updated_at"] > pinned, brow
    assert srow["updated_at"] > pinned, srow


@test("timestamps: bulk_create_validated stamps too, without __init__")
async def test_validated_stamps_timestamps():
    created = await BulkAccount.objects.bulk_create_validated(
        [{"name": "ts-val-0"}, {"name": "ts-val-1", "tier": Tier.PRO}]
    )
    assert len(created) == 2, len(created)
    for inst in created:
        stored = await _stamps(inst.id)
        assert stored["created_at"] is not None, stored
        assert stored["updated_at"] is not None, stored
        assert stored["created_at"] == inst.created_at, (
            stored,
            inst.created_at,
        )


@test("timestamps: a model without the mixin bulk-creates unchanged")
async def test_plain_model_unaffected():
    rows = [PlainRow(label=f"plain-{i}") for i in range(3)]
    await PlainRow.objects.bulk_create(rows)
    assert all(r.id is not None for r in rows), [r.id for r in rows]
    db = get_db()
    stored = await db.query("SELECT label FROM bulk_parity_plain ORDER BY id")
    assert [r["label"] for r in stored] == ["plain-0", "plain-1", "plain-2"], stored


async def main():
    tests = [
        obj
        for name, obj in globals().items()
        if callable(obj) and getattr(obj, "_is_test", False)
    ]

    db = await setup_db()

    print(f"\nbulk_create parity tests ({len(tests)} tests)")
    print("=" * 60)

    for t in tests:
        await t()

    print(f"\n{'=' * 60}")
    print(f"Results: {RESULTS['passed']} passed, {RESULTS['failed']} failed")

    if RESULTS["errors"]:
        print("\nFailures:")
        for name, tb in RESULTS["errors"]:
            print(f"\n--- {name} ---")
            print(tb)

    await teardown_db(db)
    return 0 if RESULTS["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
