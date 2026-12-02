#!/usr/bin/env python3
"""
Every write of a row's contents moves updated_at: bulk_update() and update().

  bulk_update(instances, fields) takes model INSTANCES. It is the bulk form of
  "mutate these objects, then persist the change", the same reading that makes
  bulk_create the bulk form of .save(). Measured against a .save() loop over
  the same objects, a row whose fields moved while updated_at stood still is a
  row that lies to everything downstream that reads the column.

  update(**values) is SET-based, and it is a write of the rows' contents all
  the same: the rows it changes moved, so their updated_at moves with them.
  A caller who deliberately wants the timestamp left alone (a backfill, a
  counter bump that should not register as a content change) names it —
  updated_at=F("updated_at") keeps it — and the stamp stands down.

So these tests assert bulk_update against a .save() loop and update() against
the same rule, and they pin the escape hatches: naming updated_at stands the
stamp down on both, and a model without TimestampMixin gets a SET clause
exactly as wide as the caller wrote it.

created_at is the other half of the contract and is asserted everywhere here:
a partial update of an existing row must never move it.

Usage:
    uv run hyper-test orm_bulk_update_stamp

# hyper-test: db_isolated
"""

import asyncio
import inspect
import sys
import traceback
from datetime import UTC, datetime

from hyperdjango.database import Database, get_db, set_db
from hyperdjango.expressions import F
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import isolated_database_url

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


class StampedItem(TimestampMixin, Model):
    """The mandatory shape: every model in this framework carries the mixin."""

    class Meta:
        table = "bulk_stamp_items"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=50)
    counter: int = Field(default=0)


class UnstampedItem(Model):
    """No TimestampMixin — the hook must be a no-op and widen nothing."""

    class Meta:
        table = "bulk_stamp_plain"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=50)
    counter: int = Field(default=0)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


async def setup_db():
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    await create_table_for_model(StampedItem, db=db, drop=True)
    await create_table_for_model(UnstampedItem, db=db, drop=True)
    return db


async def teardown_db(db):
    for table in ("bulk_stamp_items", "bulk_stamp_plain"):
        await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
    await db.disconnect()


async def _stamps(pk: int) -> tuple[datetime, datetime, str, int]:
    """Read a row's two timestamps and its payload straight out of the table."""
    db = get_db()
    row = await db.query_one(
        "SELECT created_at, updated_at, label, counter "
        "FROM bulk_stamp_items WHERE id = $1",
        pk,
    )
    return row["created_at"], row["updated_at"], row["label"], row["counter"]


def _aware(value: datetime) -> datetime:
    """Read a stored timestamp as the aware UTC instant the ORM wrote."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def _fresh(label: str) -> StampedItem:
    item = StampedItem(label=label)
    await item.save()
    return item


# ---------------------------------------------------------------------------
# bulk_update stamps
# ---------------------------------------------------------------------------


@test("bulk_update moves updated_at on every row it writes")
async def test_bulk_update_moves_updated_at():
    items = [await _fresh(f"row-{i}") for i in range(3)]
    before = [await _stamps(i.id) for i in items]

    for item in items:
        item.label = f"{item.label}-changed"
    await StampedItem.objects.bulk_update(items, ["label"])

    after = [await _stamps(i.id) for i in items]
    for (created_b, updated_b, _, _), (created_a, updated_a, label_a, _) in zip(
        before, after, strict=True
    ):
        assert label_a.endswith("-changed"), label_a
        assert _aware(updated_a) > _aware(updated_b), (updated_b, updated_a)
        assert _aware(created_a) == _aware(created_b), (created_b, created_a)


@test("bulk_update leaves created_at exactly where the INSERT put it")
async def test_bulk_update_does_not_move_created_at():
    item = await _fresh("keep-created")
    created_before, _, _, _ = await _stamps(item.id)

    item.counter = 42
    await StampedItem.objects.bulk_update([item], ["counter"])

    created_after, _, _, counter = await _stamps(item.id)
    assert counter == 42, counter
    assert _aware(created_after) == _aware(created_before), (
        created_before,
        created_after,
    )


@test("bulk_update matches a save() loop over the same objects")
async def test_bulk_update_matches_a_save_loop():
    """The parity that decides the convention, asserted directly.

    Two rows created together, one persisted through .save() and one through
    bulk_update, with the same field changed on each. If the two paths agree
    about what a write means, both rows have an updated_at strictly newer than
    their created_at and neither has moved created_at.
    """
    via_save = await _fresh("via-save")
    via_bulk = await _fresh("via-bulk")
    save_created, save_first, _, _ = await _stamps(via_save.id)
    bulk_created, bulk_first, _, _ = await _stamps(via_bulk.id)

    via_save.counter = 7
    await via_save.save()
    via_bulk.counter = 7
    await StampedItem.objects.bulk_update([via_bulk], ["counter"])

    save_created_after, save_updated, _, save_counter = await _stamps(via_save.id)
    bulk_created_after, bulk_updated, _, bulk_counter = await _stamps(via_bulk.id)

    assert save_counter == bulk_counter == 7, (save_counter, bulk_counter)
    assert _aware(save_updated) > _aware(save_first), (save_first, save_updated)
    assert _aware(bulk_updated) > _aware(bulk_first), (bulk_first, bulk_updated)
    assert _aware(save_created_after) == _aware(save_created), save_created_after
    assert _aware(bulk_created_after) == _aware(bulk_created), bulk_created_after


@test("bulk_update writes the stamp onto the in-memory instance too")
async def test_bulk_update_stamps_the_instance():
    """obj.updated_at must agree with the row, the way it does after save()."""
    item = await _fresh("in-memory")
    before = item.updated_at

    item.label = "in-memory-changed"
    await StampedItem.objects.bulk_update([item], ["label"])

    assert item.updated_at > before, (before, item.updated_at)
    _, stored, _, _ = await _stamps(item.id)
    assert _aware(stored) == _aware(item.updated_at), (stored, item.updated_at)


# ---------------------------------------------------------------------------
# The escape hatches
# ---------------------------------------------------------------------------


@test("naming updated_at in fields stands the stamp down")
async def test_named_updated_at_wins():
    """A backfill states the timestamp itself and must not be overwritten."""
    item = await _fresh("backfill")
    chosen = datetime(2001, 2, 3, 4, 5, 6, tzinfo=UTC)

    item.label = "backfill-changed"
    item.updated_at = chosen
    await StampedItem.objects.bulk_update([item], ["label", "updated_at"])

    _, stored, label, _ = await _stamps(item.id)
    assert label == "backfill-changed", label
    assert _aware(stored) == chosen, (stored, chosen)
    assert item.updated_at == chosen, item.updated_at


@test("update() moves updated_at on the rows it changes")
async def test_update_stamps():
    """The set-based path is a write of the rows' contents like any other."""
    item = await _fresh("set-based")
    created_before, updated_before, _, _ = await _stamps(item.id)

    await StampedItem.objects.filter(id=item.id).update(counter=99)

    created_after, updated_after, _, counter = await _stamps(item.id)
    assert counter == 99, counter
    assert _aware(updated_after) > _aware(updated_before), (
        updated_before,
        updated_after,
    )
    assert _aware(created_after) == _aware(created_before), (
        created_before,
        created_after,
    )


@test("update() naming updated_at stands the stamp down")
async def test_update_named_updated_at_wins():
    """updated_at=F("updated_at") keeps the column where it was."""
    item = await _fresh("set-based-kept")
    _, updated_before, _, _ = await _stamps(item.id)

    await StampedItem.objects.filter(id=item.id).update(
        counter=7, updated_at=F("updated_at")
    )

    _, updated_after, _, counter = await _stamps(item.id)
    assert counter == 7, counter
    assert _aware(updated_after) == _aware(updated_before), (
        updated_before,
        updated_after,
    )


@test("a model without the mixin gets no extra column")
async def test_unstamped_model_is_untouched():
    """The hook is a no-op, so the SET clause is exactly what the caller wrote."""
    rows = [UnstampedItem(label=f"plain-{i}") for i in range(3)]
    for row in rows:
        await row.save()
    for row in rows:
        row.counter = 5
    await UnstampedItem.objects.bulk_update(rows, ["counter"])

    db = get_db()
    stored = await db.query("SELECT label, counter FROM bulk_stamp_plain ORDER BY id")
    assert [r["counter"] for r in stored] == [5, 5, 5], stored
    # The labels are the assertion that matters: the caller named `counter` and
    # only `counter`, so nothing else in the row may have moved.
    assert [r["label"] for r in stored] == ["plain-0", "plain-1", "plain-2"], stored


@test("bulk_update writes every column it names on a typed column")
async def test_typed_columns_reach_the_wire():
    """An integer column must not go out as text.

    PostgreSQL types a CASE by unifying its result branches, so `THEN $n` with
    no other branch to unify against resolved the parameter to text and the
    statement was rejected outright -- "column is of type integer but
    expression is of type text" -- for every column that is not text. Which is
    to say bulk_update wrote nothing at all on an int, a bool, a timestamp or
    an enum. Asserted here across an int and a text column in one call, so a
    regression in the branch that supplies the type is caught by the write
    failing rather than by a count nobody reads.
    """
    items = [await _fresh(f"typed-{i}") for i in range(2)]
    for n, item in enumerate(items):
        item.counter = 100 + n
        item.label = f"typed-{n}-changed"
    await StampedItem.objects.bulk_update(items, ["counter", "label"])

    for n, item in enumerate(items):
        _, _, label, counter = await _stamps(item.id)
        assert counter == 100 + n, (counter, n)
        assert label == f"typed-{n}-changed", label


@test("bulk_update still rejects a field the model does not have")
async def test_unknown_field_still_rejected():
    """Validation runs before anything is stamped, so a typo mutates nothing."""
    item = await _fresh("typo")
    before = item.updated_at
    try:
        await StampedItem.objects.bulk_update([item], ["labell"])
    except ValueError as exc:
        assert "labell" in str(exc), str(exc)
    else:
        raise AssertionError("expected ValueError for an unknown field")
    assert item.updated_at == before, (before, item.updated_at)


@test("bulk_update with no fields writes nothing and stamps nothing")
async def test_empty_fields_is_a_no_op():
    item = await _fresh("no-fields")
    before = item.updated_at
    affected = await StampedItem.objects.bulk_update([item], [])
    assert affected == 0, affected
    assert item.updated_at == before, (before, item.updated_at)


async def main():
    tests = [
        obj
        for name, obj in globals().items()
        if callable(obj) and getattr(obj, "_is_test", False)
    ]

    db = await setup_db()

    print(f"\nbulk_update timestamp tests ({len(tests)} tests)")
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
