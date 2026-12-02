#!/usr/bin/env python3
# hyper-test: db_isolated
"""A single-table hierarchy of any depth gets every descendant's columns.

Run: uv run hyper-test sti_deep_chain

What was wrong
--------------
A single-table child's own columns live on the shared table, and the table is
created from ONE model — the one that owns it, the root. ``hyper setup`` asks
``generate_ddl_for_model(root)`` and ``makemigrations`` asks
``ModelExtractor.extract(root)``; both read the root's ``sti_child_fields``.
The metaclass recorded a child's columns on its IMMEDIATE parent. For
``Root → Child`` the parent is the root, so a two-level hierarchy worked. For
``Root → Mid → Leaf`` the leaf's columns landed on ``Mid``, which no DDL is
generated from: the table was created with ``mid_col`` and without
``leaf_col``, while ``Leaf._meta.fields`` had ``leaf_col`` — so the first
``Leaf(...).save()`` sent an INSERT naming a column the table did not have,
and PostgreSQL refused it. Every level below the second was unusable.

A second defect lived in the same line: two sibling branches declaring a
column of the same name overwrote each other's entry, so the table got the
type of whichever class was defined last and the other branch read and wrote
through a column of a type it never declared.

The contract now: every descendant's own columns, at any depth, are recorded
on the table's owner in declaration order, nullable on the shared table as a
two-level child's are; the same name declared twice with the same type is one
shared column; with a different type the second class is refused at class
creation, naming both classes.

The query contract at a middle level is unchanged and is the two-level one
stated in ``docs/models.md``: a child's manager adds ``WHERE type = '<its
own type>'``, so a middle-level query returns rows of exactly that class —
not its descendants' (which it would hydrate as the middle class, dropping
their columns). The owner's manager returns every row.

What this proves
----------------
For a three-level chain with two sibling branches (soft-delete on the root)
and a four-level chain (versioning on the root):

* the owner's generated DDL, and the table ``create_table_for_model`` built
  from it, has every column of every class in the hierarchy;
* every level round-trips its own and its ancestors' columns through
  ``save()`` and ``bulk_create()``, with its own discriminator stored;
* each level's manager returns that level's rows only and still applies the
  root's mixin (soft-deleted and superseded rows stay hidden at every depth);
* the schema ``makemigrations`` reads (``ModelExtractor.extract_all``) has
  every descendant column too, and ``SchemaDiffer`` finds nothing to migrate
  against the table ``hyper setup`` builds — the empty diff alone would not
  catch the defect, since both generators read the same incomplete owner;
* a same-named column of a different type in another branch (sibling, and a
  grandchild of a sibling) is refused with both class names; one of the same
  type is shared.

Reverting the registration to the immediate parent fails the DDL, table,
round-trip, bulk and extractor checks for every class below the second
level; reverting the conflict refusal fails the two refusal checks.

Measured peak RSS: 74 MB (run JSON ``peak_rss_mb``): the interpreter and the
native extension; it builds a dozen model classes and a few dozen rows.
"""

import asyncio

from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.migrations import DatabaseIntrospector, ModelExtractor, SchemaDiffer
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin, VersionedMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.query import QuerySet
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


# ── Three levels, two sibling branches, soft-delete on the root ──────────


class Vehicle(SoftDeleteMixin, TimestampMixin):
    class Meta:
        table = "stideep_vehicles"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="vehicle")
    name: str = Field(default="")


class Car(Vehicle):
    class Meta:
        sti = True
        sti_type = "car"

    doors: int = Field(default=4)


class SportsCar(Car):
    class Meta:
        sti = True
        sti_type = "sports"

    turbo: bool = Field(default=False)
    wheels: int = Field(default=4)


class Truck(Vehicle):
    class Meta:
        sti = True
        sti_type = "truck"

    payload_tons: int = Field(default=0)
    # Same name and type as SportsCar's column: one shared column.
    wheels: int = Field(default=6)


class Tanker(Truck):
    class Meta:
        sti = True
        sti_type = "tanker"

    capacity_litres: int = Field(default=0)
    cargo: str = Field(default="")


# ── Four levels, versioning on the root ──────────────────────────────────


class Doc(VersionedMixin, TimestampMixin):
    class Meta:
        table = "stideep_docs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="doc")
    name: str = Field(default="")


class Report(Doc):
    class Meta:
        sti = True
        sti_type = "report"

    pages: int = Field(default=0)


class AuditReport(Report):
    class Meta:
        sti = True
        sti_type = "audit"

    auditor: str = Field(default="")


class TaxAudit(AuditReport):
    class Meta:
        sti = True
        sti_type = "tax"

    fiscal_year: int = Field(default=0)
    region: str = Field(default="")


ROOTS: tuple[type[Model], ...] = (Vehicle, Doc)
HIERARCHY: dict[type[Model], tuple[type[Model], ...]] = {
    Vehicle: (Vehicle, Car, SportsCar, Truck, Tanker),
    Doc: (Doc, Report, AuditReport, TaxAudit),
}


# ── DDL, before any database ─────────────────────────────────────────────


def test_generated_ddl_has_every_descendant_column() -> None:
    print("\n=== generated DDL ===")
    for root, classes in HIERARCHY.items():
        create_sql = generate_ddl_for_model(root)[0]
        for model in classes:
            missing = [c for c in model._meta.fields if f'"{c}"' not in create_sql]
            check(
                f"{root.__name__} DDL has every column of {model.__name__}",
                not missing,
                f"missing {missing} in:\n{create_sql}",
            )
    create_sql = generate_ddl_for_model(Vehicle)[0]
    check(
        "a column two branches declare with one type is created once",
        create_sql.count('"wheels"') == 1,
        create_sql,
    )


def test_child_columns_in_declaration_order() -> None:
    got = list(Vehicle._meta.sti_child_fields)
    want = ["doors", "turbo", "wheels", "payload_tons", "capacity_litres", "cargo"]
    check("the owner records every descendant column in order", got == want, f"{got}")
    got = list(Doc._meta.sti_child_fields)
    want = ["pages", "auditor", "fiscal_year", "region"]
    check("four levels: every descendant column in order", got == want, f"{got}")
    for model in (Car, SportsCar, Truck, Tanker, Report, AuditReport, TaxAudit):
        check(
            f"{model.__name__} (not the owner) records no table columns",
            not model._meta.sti_child_fields,
            f"{list(model._meta.sti_child_fields)}",
        )


# ── Conflicting declarations ─────────────────────────────────────────────


class ConflictRoot(TimestampMixin):
    class Meta:
        table = "stideep_conflicts"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="root")


class SizedByNumber(ConflictRoot):
    class Meta:
        sti = True
        sti_type = "number"

    size: int = Field(default=0)


class Plain(ConflictRoot):
    class Meta:
        sti = True
        sti_type = "plain"


def _declare_sibling_conflict() -> type:
    class SizedByName(ConflictRoot):
        class Meta:
            sti = True
            sti_type = "name"

        size: str = Field(default="")

    return SizedByName


def _declare_grandchild_conflict() -> type:
    class SizedDeep(Plain):
        class Meta:
            sti = True
            sti_type = "deep"

        size: str = Field(default="")

    return SizedDeep


def _declare_same_type() -> type:
    class SizedAgain(Plain):
        class Meta:
            sti = True
            sti_type = "again"

        size: int = Field(default=1)

    return SizedAgain


def _refusal(label: str, declare, other: str, this: str) -> None:
    try:
        declare()
    except TypeError as exc:
        text = str(exc)
        check(
            f"{label}: refused naming both classes and the column",
            other in text and this in text and "'size'" in text,
            text,
        )
        return
    check(f"{label}: refused at class creation", False, "no TypeError raised")


def test_conflicting_types_are_refused() -> None:
    print("\n=== conflicting declarations ===")
    before = dict(ConflictRoot._meta.sti_child_fields)
    _refusal(
        "a sibling redeclaring a column as str",
        _declare_sibling_conflict,
        "SizedByNumber",
        "SizedByName",
    )
    _refusal(
        "a sibling's grandchild redeclaring it as str",
        _declare_grandchild_conflict,
        "SizedByNumber",
        "SizedDeep",
    )
    after = ConflictRoot._meta.sti_child_fields
    check(
        "the owner's column table is untouched by a refused class",
        dict(after) == before and after["size"][0] is SizedByNumber,
        f"{ {k: v[0].__name__ for k, v in after.items()} }",
    )
    try:
        again = _declare_same_type()
    except TypeError as exc:
        check("the same name with the same type is allowed", False, str(exc))
        return
    check(
        "the same name with the same type is one shared column",
        list(ConflictRoot._meta.sti_child_fields) == ["size"]
        and "size" in again._meta.fields,
        f"{list(ConflictRoot._meta.sti_child_fields)}",
    )


# ── Against PostgreSQL ───────────────────────────────────────────────────


async def test_created_table_has_every_column(db: Database) -> None:
    print("\n=== the table hyper setup creates ===")
    schema = await db.query_val("SELECT current_schema()")
    tables = frozenset(root._meta.table for root in ROOTS)
    snapshot = await DatabaseIntrospector.introspect(
        db, schema=schema, only_tables=tables
    )
    for root, classes in HIERARCHY.items():
        live = snapshot.tables[root._meta.table].columns
        for model in classes:
            missing = [c for c in model._meta.fields if c not in live]
            check(
                f"table {root._meta.table} has every column of {model.__name__}",
                not missing,
                f"missing {missing}",
            )
        for name in root._meta.sti_child_fields:
            check(
                f"{root._meta.table}.{name} is nullable on the shared table",
                live[name].nullable,
                "NOT NULL",
            )
    schemas = [s for s in ModelExtractor.extract_all() if s.table in tables]
    check(
        "the extractor reads each shared table from its owner",
        sorted(s.table for s in schemas) == sorted(tables),
        f"{[s.table for s in schemas]}",
    )
    by_table = {s.table: s for s in schemas}
    for root, classes in HIERARCHY.items():
        table = root._meta.table
        extracted = by_table[table].columns if table in by_table else {}
        for model in classes:
            missing = [c for c in model._meta.fields if c not in extracted]
            check(
                f"makemigrations' schema of {table} has every column of "
                f"{model.__name__}",
                not missing,
                f"missing {missing}",
            )
    ops = SchemaDiffer.diff(schemas, snapshot)
    check(
        "a freshly created deep hierarchy has nothing to migrate",
        not ops,
        "; ".join(sorted(op.description() for op in ops)),
    )


async def _save(label: str, instance: Model) -> bool:
    try:
        await instance.save()
    except DatabaseError as exc:
        check(f"{label}: save()", False, f"{type(exc).__name__}: {exc}")
        return False
    return True


async def _bulk(label: str, model: type[Model], instances: list[Model]) -> bool:
    try:
        await model.objects.bulk_create(instances)
    except DatabaseError as exc:
        check(f"{label}: bulk_create()", False, f"{type(exc).__name__}: {exc}")
        return False
    return True


async def _read(label: str, queryset: QuerySet) -> list[Model]:
    """Rows a queryset returns, or none — recorded as a failed check — when
    PostgreSQL refuses the statement (a column the table lacks)."""
    try:
        return await queryset.all()
    except DatabaseError as exc:
        check(f"{label}: read", False, f"{type(exc).__name__}: {exc}")
        return []


def _names(rows: list[Model]) -> list[str]:
    return sorted(r.name for r in rows)


async def test_vehicle_rows() -> None:
    print("\n=== three levels, soft-delete ===")
    saved = [
        await _save("Vehicle", Vehicle(name="v")),
        await _save("Car", Car(name="c", doors=2)),
        await _save("SportsCar", SportsCar(name="s", doors=2, turbo=True, wheels=3)),
        await _save("Truck", Truck(name="t", payload_tons=9, wheels=10)),
        await _save(
            "Tanker",
            Tanker(name="k", payload_tons=20, capacity_litres=30000, cargo="oil"),
        ),
        await _save("SportsCar gone", SportsCar(name="s-gone", is_deleted=True)),
        await _save("Tanker gone", Tanker(name="k-gone", is_deleted=True)),
    ]
    check("every level saves", all(saved), f"{saved}")
    bulk = await _bulk(
        "SportsCar",
        SportsCar,
        [SportsCar(name="s-bulk", doors=3, turbo=True, wheels=5)],
    ) and await _bulk(
        "Tanker",
        Tanker,
        [Tanker(name="k-bulk", capacity_litres=7, cargo="milk", wheels=18)],
    )
    check("every level bulk-creates", bulk, "")

    sport = await _read("SportsCar", SportsCar.objects.filter(name="s"))
    check(
        "a three-level row reads back its own and inherited columns",
        [(r.type, r.doors, r.turbo, r.wheels) for r in sport]
        == [("sports", 2, True, 3)],
        f"{[(r.type, r.doors, r.turbo, r.wheels) for r in sport]}",
    )
    tank = await _read("Tanker", Tanker.objects.filter(name="k-bulk"))
    check(
        "a bulk-created three-level row reads back its columns and type",
        [(r.type, r.capacity_litres, r.cargo, r.wheels) for r in tank]
        == [("tanker", 7, "milk", 18)],
        f"{[(r.type, r.capacity_litres, r.cargo, r.wheels) for r in tank]}",
    )

    per_level = {
        Vehicle: ["c", "k", "k-bulk", "s", "s-bulk", "t", "v"],
        Car: ["c"],
        SportsCar: ["s", "s-bulk"],
        Truck: ["t"],
        Tanker: ["k", "k-bulk"],
    }
    for model, want in per_level.items():
        got = _names(await _read(model.__name__, model.objects))
        check(
            f"{model.__name__}.objects: its own rows, soft-deleted hidden",
            got == want,
            f"{got}",
        )
    got = _names(await _read("Tanker", Tanker.objects.with_deleted()))
    check(
        "the leaf's with_deleted() reaches its deleted row",
        got == ["k", "k-bulk", "k-gone"],
        f"{got}",
    )
    try:
        got = await Car.objects.count()
    except DatabaseError as exc:
        got = -1
        print(f"count refused: {exc}")
    check("a middle level counts its own rows only", got == 1, f"{got}")


async def test_doc_rows() -> None:
    print("\n=== four levels, versioning ===")
    saved = [
        await _save("Doc", Doc(name="d")),
        await _save("Report", Report(name="r", pages=5)),
        await _save("AuditReport", AuditReport(name="a", pages=6, auditor="kim")),
        await _save(
            "TaxAudit",
            TaxAudit(name="x", pages=7, auditor="lee", fiscal_year=2025, region="eu"),
        ),
        await _save("TaxAudit old", TaxAudit(name="x-old", fiscal_year=2024)),
    ]
    check("every level of four saves", all(saved), f"{saved}")
    bulk = await _bulk(
        "TaxAudit",
        TaxAudit,
        [TaxAudit(name="x-bulk", auditor="ann", fiscal_year=2023, region="us")],
    )
    check("the fourth level bulk-creates", bulk, "")

    rows = await _read("TaxAudit", TaxAudit.objects.filter(name="x"))
    check(
        "a four-level row reads back every level's columns",
        [(r.type, r.pages, r.auditor, r.fiscal_year, r.region) for r in rows]
        == [("tax", 7, "lee", 2025, "eu")],
        f"{[(r.type, r.pages, r.auditor, r.fiscal_year, r.region) for r in rows]}",
    )
    rows = await _read("TaxAudit", TaxAudit.objects.filter(name="x-bulk"))
    check(
        "a bulk-created four-level row reads back its columns and type",
        [(r.type, r.auditor, r.fiscal_year, r.region) for r in rows]
        == [("tax", "ann", 2023, "us")],
        f"{[(r.type, r.auditor, r.fiscal_year, r.region) for r in rows]}",
    )
    # A change through the root's queryset supersedes the four-level row:
    # its current version is renamed and the version it replaced — still a
    # TaxAudit, discriminator and all — is kept as history.
    try:
        await Doc.objects.filter(name="x-old").update(name="x-new")
    except DatabaseError as exc:
        check("superseding a four-level row", False, f"{exc}")
    per_level = {
        Doc: ["a", "d", "r", "x", "x-bulk", "x-new"],
        Report: ["r"],
        AuditReport: ["a"],
        TaxAudit: ["x", "x-bulk", "x-new"],
    }
    for model, want in per_level.items():
        got = _names(await _read(model.__name__, model.objects))
        check(
            f"{model.__name__}.objects: its own rows, superseded hidden",
            got == want,
            f"{got}",
        )
    got = _names(await _read("TaxAudit", TaxAudit.objects.with_versions()))
    check(
        "the fourth level's with_versions() reaches the superseded row",
        got == ["x", "x-bulk", "x-new", "x-old"],
        f"{got}",
    )


async def run_db_checks() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        for root in ROOTS:
            await create_table_for_model(root, db=db, drop=True)
        await test_created_table_has_every_column(db)
        await test_vehicle_rows()
        await test_doc_rows()
        for root in ROOTS:
            await db.execute(f'DROP TABLE IF EXISTS "{root._meta.table}" CASCADE')
    finally:
        await db.disconnect()


def main() -> bool:
    test_generated_ddl_has_every_descendant_column()
    test_child_columns_in_declaration_order()
    test_conflicting_types_are_refused()
    asyncio.run(run_db_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
