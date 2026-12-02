#!/usr/bin/env python3
# hyper-test: db_isolated
"""A single-table child keeps every column it declares, and fixtures move whole tables.

Run: uv run hyper-test sti_followups

What was wrong
--------------
Three defects in single-table inheritance, each silent.

A child redeclaring one of the ROOT's own columns with a different type was
accepted. The class-creation check compared a child's columns with the other
branches' columns only, and the registration skipped every name the root
already had, so ``amount: str`` on a child of a root with ``amount: int`` was
quietly handed the root's INTEGER column while the child's own field table
said text: its writes were refused or coerced by PostgreSQL and its reads came
back as a type it never declared.

A child that listed an abstract mixin beside its parent —
``class Memo(ExtraMixin, OwnershipMixin, Paper)`` — lost every column the
mixin declares. The single-table branch of the metaclass built the child's
fields from the parent's plus the child's own ``__annotations__``, which hold
only what the class body itself declared, so the mixin's columns were in
neither the table nor the child's field table: ``hyper setup`` created the
table without them, and ``save()`` wrote the mixin's attributes nowhere.
``TimestampMixin`` added only on a child stamped ``created_at`` on the
instance and dropped it on the way to the row.

``dumpdata`` chose, for each table, the model to dump it through with a rule
meant to prefer the root: "the class without an ``sti_type``". The root's
``sti_type`` is filled in when its first child is declared, so the rule never
fired and the table was dumped through whichever of its classes the caller
listed first. Listing a child first dumped that child's rows only, and even
the root dumped only the root's columns, so every child-only value was lost;
``loaddata`` then refused a child column as an unknown field of the root.

What this proves
----------------
* a child redeclaring a root column as another type is refused at class
  creation, naming both classes, the column and the table, with the root's
  metadata untouched; the same type is the root's column, shared; two classes
  claiming one discriminator value on one table are refused the same way;
* a mixin listed on a child only contributes its columns to the child's field
  table, the owner's DDL, the created table and the schema ``makemigrations``
  reads, and they round-trip through ``save()``, ``save_as()`` and reads;
  ``TimestampMixin`` on a child only stamps a stored ``created_at``;
* ``_sort_by_dependencies`` picks the table's owner however the classes are
  listed, and orders a table after the table its children's foreign keys
  point at;
* ``dumpdata`` with a child listed before its root, then ``loaddata`` into
  the emptied table, restores every row of every class with every column.

Reverting any one of the three fixes fails that fix's checks.

Measured peak RSS: 75 MB (run JSON ``peak_rss_mb``): the interpreter and the
native extension; a dozen model classes and a handful of rows.
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.fixtures import _sort_by_dependencies, dumpdata, loaddata
from hyperdjango.migrations import DatabaseIntrospector, ModelExtractor, SchemaDiffer
from hyperdjango.mixins import OwnershipMixin, TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.query import QuerySet, _get_model_by_table
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


# ── A child redeclaring a root column ────────────────────────────────────


class Ledger(TimestampMixin):
    class Meta:
        table = "stifu_ledgers"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="ledger")
    name: str = Field(default="")
    amount: int = Field(default=0)


class Entry(Ledger):
    class Meta:
        sti = True
        sti_type = "entry"

    memo: str = Field(default="")


def _declare_root_retyped() -> type:
    class Retyped(Ledger):
        class Meta:
            sti = True
            sti_type = "retyped"

        amount: str = Field(default="")

    return Retyped


def _declare_root_retyped_deep() -> type:
    class RetypedDeep(Entry):
        class Meta:
            sti = True
            sti_type = "retyped_deep"

        amount: str = Field(default="")

    return RetypedDeep


def _declare_root_same_type() -> type:
    class SameAmount(Ledger):
        class Meta:
            sti = True
            sti_type = "same"

        amount: int = Field(default=5)

    return SameAmount


def _declare_duplicate_discriminator() -> type:
    class EntryAgain(Ledger):
        class Meta:
            sti = True
            sti_type = "entry"

        extra: str = Field(default="")

    return EntryAgain


def _refused(label: str, declare, names: tuple[str, ...]) -> None:
    try:
        declare()
    except TypeError as exc:
        text = str(exc)
        missing = [n for n in names if n not in text]
        check(f"{label}: refused naming {names}", not missing, text)
        return
    check(f"{label}: refused at class creation", False, "no TypeError raised")


def test_root_column_retyped_is_refused() -> None:
    print("\n=== a child redeclaring a root column ===")
    fields_before = dict(Ledger._meta.fields)
    child_before = dict(Ledger._meta.sti_child_fields)
    _refused(
        "a child redeclaring the root's int column as str",
        _declare_root_retyped,
        ("Ledger", "Retyped", "'amount'", "'stifu_ledgers'"),
    )
    _refused(
        "a grandchild redeclaring the root's int column as str",
        _declare_root_retyped_deep,
        ("Ledger", "RetypedDeep", "'amount'", "'stifu_ledgers'"),
    )
    check(
        "the root's fields are untouched by a refused class",
        Ledger._meta.fields == fields_before
        and all(Ledger._meta.fields[k] is v for k, v in fields_before.items()),
        f"{list(Ledger._meta.fields)}",
    )
    check(
        "the root's child columns are untouched by a refused class",
        Ledger._meta.sti_child_fields == child_before,
        f"{list(Ledger._meta.sti_child_fields)}",
    )
    check(
        "a refused class is not registered",
        _get_model_by_table("stifu_ledgers__sti__retyped") is None
        and _get_model_by_table("stifu_ledgers__sti__retypeddeep") is None,
        "",
    )
    try:
        same = _declare_root_same_type()
    except TypeError as exc:
        check(
            "the root's column redeclared with its own type is allowed", False, f"{exc}"
        )
        return
    create_sql = generate_ddl_for_model(Ledger)[0]
    check(
        "the root's column redeclared with its own type stays the root's",
        "amount" not in Ledger._meta.sti_child_fields
        and create_sql.count('"amount"') == 1
        and "amount" in same._meta.fields,
        create_sql,
    )


def test_duplicate_discriminator_is_refused() -> None:
    print("\n=== two classes, one discriminator ===")
    types_before = dict(Ledger._meta.sti_types)
    _refused(
        "a second class claiming discriminator 'entry'",
        _declare_duplicate_discriminator,
        ("Entry", "EntryAgain", "'entry'", "'stifu_ledgers'"),
    )
    check(
        "the owner's discriminator map is untouched by a refused class",
        Ledger._meta.sti_types == types_before
        and Ledger._meta.sti_types.get("entry") is Entry,
        f"{ {k: v.__name__ for k, v in Ledger._meta.sti_types.items()} }",
    )
    check(
        "the owner's discriminator map names every class of the table",
        Ledger._meta.sti_types.get("ledger") is Ledger
        and Ledger._meta.sti_types.get("entry") is Entry,
        f"{ {k: v.__name__ for k, v in Ledger._meta.sti_types.items()} }",
    )


# ── A mixin listed on a child only ───────────────────────────────────────


class ExtraMixin(Model):
    class Meta:
        abstract = True

    flavor: str = Field(default="")
    rank: int = Field(default=0)


class Person(TimestampMixin):
    class Meta:
        table = "stifu_people"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


class Paper(TimestampMixin):
    class Meta:
        table = "stifu_papers"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="paper")
    name: str = Field(default="")


class Memo(ExtraMixin, OwnershipMixin, Paper):
    class Meta:
        sti = True
        sti_type = "memo"

    pages: int = Field(default=0)


class Letter(Paper):
    class Meta:
        sti = True
        sti_type = "letter"

    recipient: str = Field(default="")
    sender_id: int | None = Field(default=None, foreign_key="stifu_people")


class Bare(Model):
    """A root WITHOUT TimestampMixin, so the mixin arrives on the child only."""

    class Meta:
        table = "stifu_bares"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="bare")
    name: str = Field(default="")


class Stamped(TimestampMixin, Bare):
    class Meta:
        sti = True
        sti_type = "stamped"

    note: str = Field(default="")


MIXIN_COLUMNS: dict[type[Model], tuple[str, ...]] = {
    Memo: ("flavor", "rank", "created_by", "updated_by", "pages"),
    Stamped: ("created_at", "updated_at", "note"),
}
OWNER: dict[type[Model], type[Model]] = {Memo: Paper, Stamped: Bare}
ROOTS: tuple[type[Model], ...] = (Person, Paper, Bare, Ledger)


def test_mixin_columns_are_the_childs() -> None:
    print("\n=== a mixin listed on a child only ===")
    for child, columns in MIXIN_COLUMNS.items():
        owner = OWNER[child]
        missing = [c for c in columns if c not in child._meta.fields]
        check(
            f"{child.__name__}._meta.fields has its mixins' columns",
            not missing,
            f"missing {missing}",
        )
        on_table = {**owner._meta.fields, **owner._meta.sti_child_fields}
        missing = [c for c in columns if c not in on_table]
        check(
            f"{owner.__name__} records {child.__name__}'s mixin columns",
            not missing,
            f"missing {missing}",
        )
        create_sql = generate_ddl_for_model(owner)[0]
        missing = [c for c in columns if f'"{c}"' not in create_sql]
        check(
            f"{owner.__name__} DDL has {child.__name__}'s mixin columns",
            not missing,
            f"missing {missing} in:\n{create_sql}",
        )
    check(
        "a mixin column the root already has stays the root's",
        "created_at" in Paper._meta.fields
        and "created_at" not in Paper._meta.sti_child_fields,
        f"{list(Paper._meta.sti_child_fields)}",
    )


async def _rows(
    label: str, db: Database, sql: str, *params: object
) -> list[dict[str, object]]:
    """Rows a statement returns, or none — recorded as a failed check — when
    PostgreSQL refuses it (a column the table lacks)."""
    try:
        return await db.query(sql, *params)
    except DatabaseError as exc:
        check(f"{label}: read", False, f"{type(exc).__name__}: {exc}")
        return []


async def _read(label: str, queryset: QuerySet) -> list[Model]:
    """The same for an ORM read."""
    try:
        return await queryset.all()
    except DatabaseError as exc:
        check(f"{label}: read", False, f"{type(exc).__name__}: {exc}")
        return []


async def test_mixin_columns_on_the_table(db: Database) -> None:
    print("\n=== the table and the rows ===")
    schema = await db.query_val("SELECT current_schema()")
    tables = frozenset(m._meta.table for m in (Paper, Bare))
    snapshot = await DatabaseIntrospector.introspect(
        db, schema=schema, only_tables=tables
    )
    for child, columns in MIXIN_COLUMNS.items():
        live = snapshot.tables[child._meta.table].columns
        missing = [c for c in columns if c not in live]
        check(
            f"table {child._meta.table} has {child.__name__}'s mixin columns",
            not missing,
            f"missing {missing}",
        )
    schemas = [s for s in ModelExtractor.extract_all() if s.table in tables]
    for s in schemas:
        child = Memo if s.table == Paper._meta.table else Stamped
        missing = [c for c in MIXIN_COLUMNS[child] if c not in s.columns]
        check(
            f"makemigrations' schema of {s.table} has the mixin columns",
            not missing,
            f"missing {missing}",
        )
    ops = SchemaDiffer.diff(schemas, snapshot)
    check(
        "the created tables have nothing to migrate",
        not ops,
        "; ".join(sorted(op.description() for op in ops)),
    )

    memo = Memo(name="m", flavor="mint", rank=3, pages=2)
    await memo.save_as(7)
    rows = await _rows(
        "Memo",
        db,
        'SELECT "type", "flavor", "rank", "pages", "created_by", "updated_by" '
        'FROM "stifu_papers" WHERE "name" = $1',
        "m",
    )
    got = [
        (
            r["type"],
            r["flavor"],
            r["rank"],
            r["pages"],
            r["created_by"],
            r["updated_by"],
        )
        for r in rows
    ]
    check(
        "a child's mixin columns are stored by save_as()",
        got == [("memo", "mint", 3, 2, 7, 7)],
        f"{got}",
    )
    read = await _read("Memo", Memo.objects.filter(name="m"))
    got = [(r.flavor, r.rank, r.pages, r.created_by) for r in read]
    check(
        "a child's mixin columns read back through its manager",
        got == [("mint", 3, 2, 7)],
        f"{got}",
    )
    got = [r.name for r in await _read("Memo", Memo.objects.filter(flavor="mint"))]
    check("a child filters on a mixin column", got == ["m"], f"{got}")

    stamped = Stamped(name="s", note="n")
    await stamped.save()
    rows = await _rows(
        "Stamped",
        db,
        'SELECT "type", "note", "created_at", "updated_at" FROM "stifu_bares" '
        'WHERE "name" = $1',
        "s",
    )
    check(
        "TimestampMixin on a child only stores created_at and updated_at",
        len(rows) == 1
        and rows[0]["type"] == "stamped"
        and rows[0]["note"] == "n"
        and rows[0]["created_at"] is not None
        and rows[0]["created_at"] == stamped.created_at
        and rows[0]["updated_at"] == stamped.updated_at,
        f"{rows} vs {stamped.created_at}",
    )


# ── Fixtures ─────────────────────────────────────────────────────────────


def test_dependency_sort_picks_the_owner() -> None:
    print("\n=== _sort_by_dependencies ===")
    for listed in ([Memo, Paper], [Memo, Letter, Paper], [Paper, Memo]):
        got = _sort_by_dependencies(listed)
        check(
            f"{[m.__name__ for m in listed]}: the table is dumped through its owner",
            got == [Paper],
            f"{[m.__name__ for m in got]}",
        )
    got = _sort_by_dependencies([Letter, Paper, Person])
    check(
        "a child's foreign key orders its table after the target",
        got == [Person, Paper],
        f"{[m.__name__ for m in got]}",
    )


async def _table_rows(db: Database, table: str) -> list[dict[str, object]]:
    return await db.query(f'SELECT * FROM "{table}" ORDER BY "id"')


async def test_fixture_round_trip(db: Database) -> None:
    print("\n=== dumpdata → loaddata ===")
    alice = Person(name="alice")
    await alice.save()
    await Paper(name="p").save()
    await Letter(name="l", recipient="bob", sender_id=alice.id).save()
    await Memo(name="m2", flavor="lime", rank=9, pages=4).save()

    before = await _table_rows(db, "stifu_papers")
    check(
        "the table holds rows of every class before the dump",
        sorted(r["type"] for r in before) == ["letter", "memo", "memo", "paper"],
        f"{[r['type'] for r in before]}",
    )
    dumped = await dumpdata([Memo, Letter, Person, Paper])
    await db.execute('DELETE FROM "stifu_papers"')
    await db.execute('DELETE FROM "stifu_people"')
    result = await loaddata(dumped, db=db)
    check("loaddata reports no errors", not result.errors, f"{result.errors}")
    after = await _table_rows(db, "stifu_papers")
    check(
        "every row of every class comes back with every column",
        after == before,
        f"\nbefore {before}\nafter  {after}",
    )
    letters = await Letter.objects.all()
    got = [(r.name, r.recipient, r.sender_id) for r in letters]
    check(
        "a loaded child reads back its own columns",
        got == [("l", "bob", alice.id)],
        f"{got}",
    )


async def run_db_checks() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        for root in ROOTS:
            await create_table_for_model(root, db=db, drop=True)
        await test_mixin_columns_on_the_table(db)
        await test_fixture_round_trip(db)
        for root in reversed(ROOTS):
            await db.execute(f'DROP TABLE IF EXISTS "{root._meta.table}" CASCADE')
    finally:
        await db.disconnect()


def main() -> bool:
    test_root_column_retyped_is_refused()
    test_duplicate_discriminator_is_refused()
    test_mixin_columns_are_the_childs()
    test_dependency_sort_picks_the_owner()
    asyncio.run(run_db_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
