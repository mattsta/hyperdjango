"""A model declares UNIQUE NULLS NOT DISTINCT, and every writer of the schema honours it.

# hyper-test: db_isolated

Run: uv run hyper-test unique_nulls_not_distinct

What was missing
----------------
PostgreSQL's UNIQUE treats every NULL as distinct from every other, so a key
``(owner_id, code)`` whose ``owner_id`` is NULL for platform-owned rows holds
nothing for those rows: two ``(NULL, 'x')`` are both admitted. PostgreSQL 15
added ``UNIQUE NULLS NOT DISTINCT``; a model had no way to say it, so a
"one code per owner, the platform being an owner too" invariant could only be
approximated with partial indexes or not held at all. ``get_or_create`` with
``owner_id=None`` was also accepted as race-safe on such a key although
nothing would refuse the second insert.

What this proves
----------------
``Meta.constraints = [Unique(("owner_id", "code"), nulls_distinct=False)]``:

* ``hyper setup``'s DDL and ``makemigrations``' CREATE TABLE both write
  ``UNIQUE NULLS NOT DISTINCT ("owner_id", "code")``; a plain ``Unique`` or
  ``unique_together`` writes ``UNIQUE (...)``.
* Bad declarations are refused at class creation: an empty, string or
  repeated-column key, a column that does not exist, a column set declared
  twice, a single-column ``Unique`` over a ``Field(unique=True)`` column, a
  proxy re-declaring the table's keys. An abstract parent's ``Unique`` reaches
  its concrete subclass.
* The catalogue reads the constraint back with ``nulls_distinct=False``
  (``pg_index.indnullsnotdistinct``); a snapshot round-trips it; the
  makemigrations diff and the schema repair plan of a fresh table are empty.
* A second ``(NULL, 'x')`` is refused by the constraint; on the plain key it
  is admitted.
* ``bulk_create(update_conflicts=True, unique_fields=("owner_id", "code"))``
  and ``ignore_conflicts`` target it: a NULL-owner row conflicts and is
  updated / skipped, never duplicated.
* ``get_or_create(owner_id=None, code=...)`` is accepted on the NULLS NOT
  DISTINCT key and refused (``RaceUnsafeLookupError``) on the plain key; eight
  concurrent calls make one row and all return it.
* A table created with the plain key is repaired to NULLS NOT DISTINCT under
  the same name (drop, then add, in one transaction), refused by name when
  two NULL-owner rows already share a code; makemigrations' diff drops and
  re-adds it.

Peak RSS: 54 MB (measured; a handful of rows).
"""

from __future__ import annotations

import asyncio

from hyperdjango.constraints import Unique
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import IntegrityError, is_unique_violation
from hyperdjango.migrations import (
    AddConstraint,
    DatabaseIntrospector,
    DropConstraint,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
    SchemaRepairRefused,
    SchemaSnapshot,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.query import RaceUnsafeLookupError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
TABLE = "unnd_predicates"
PLAIN_TABLE = "unnd_plain_predicates"
NND_CLAUSE = 'UNIQUE NULLS NOT DISTINCT ("owner_id", "code")'
CONCURRENT_CALLS = 8


class Predicate(TimestampMixin, Model):
    """One code per owner; a NULL owner (the platform) is one owner."""

    class Meta:
        table = TABLE
        constraints = [Unique(("owner_id", "code"), nulls_distinct=False)]

    id: int = Field(primary_key=True, auto=True)
    owner_id: int | None = Field(default=None)
    code: str = Field(default="")
    label: str = Field(default="")


class PlainPredicate(TimestampMixin, Model):
    """The same key with PostgreSQL's default NULL rule."""

    class Meta:
        table = PLAIN_TABLE
        unique_together = [("owner_id", "code")]

    id: int = Field(primary_key=True, auto=True)
    owner_id: int | None = Field(default=None)
    code: str = Field(default="")
    label: str = Field(default="")


class PredicateBefore(TimestampMixin, Model):
    """The predicate table as a release before the NULL rule created it."""

    class Meta:
        table = TABLE
        unique_together = [("owner_id", "code")]

    id: int = Field(primary_key=True, auto=True)
    owner_id: int | None = Field(default=None)
    code: str = Field(default="")
    label: str = Field(default="")


class OwnedCode(TimestampMixin, Model):
    """An abstract parent declaring the key its concrete subclasses keep."""

    class Meta:
        abstract = True
        constraints = [Unique(("owner_id", "code"), nulls_distinct=False)]

    owner_id: int | None = Field(default=None)
    code: str = Field(default="")


class InheritedPredicate(OwnedCode):
    class Meta:
        table = "unnd_inherited"

    id: int = Field(primary_key=True, auto=True)


def _refused(build, exc_type: type[Exception]) -> str:
    try:
        build()
    except exc_type as exc:
        return str(exc)
    return ""


def test_declaration() -> None:
    ddl = "\n".join(generate_ddl_for_model(Predicate))
    check("hyper setup writes UNIQUE NULLS NOT DISTINCT", NND_CLAUSE in ddl, ddl)
    plain = "\n".join(generate_ddl_for_model(PlainPredicate))
    check(
        "the plain key keeps PostgreSQL's NULL rule",
        'UNIQUE ("owner_id", "code")' in plain and "NULLS NOT DISTINCT" not in plain,
        plain,
    )
    create = SchemaDiffer._create_table_op(ModelExtractor.extract(Predicate)).up_sql()
    check("makemigrations writes the same clause", NND_CLAUSE in create, create)
    check(
        "the key is one of the table's unique keys, named NULLS NOT DISTINCT",
        Predicate._meta.unique_together == [("owner_id", "code")]
        and Predicate._meta.nulls_not_distinct == frozenset({("owner_id", "code")}),
        repr(Predicate._meta.unique_together),
    )
    check(
        "an abstract parent's Unique reaches the concrete subclass",
        InheritedPredicate._meta.nulls_not_distinct == frozenset({("owner_id", "code")})
        and 'UNIQUE NULLS NOT DISTINCT ("owner_id", "code")'
        in "\n".join(generate_ddl_for_model(InheritedPredicate)),
    )
    for label, build in (
        ("an empty key", lambda: Unique(())),
        ("a string key", lambda: Unique("code")),  # type: ignore[arg-type]
        ("a repeated column", lambda: Unique(("code", "code"))),
        ("an unsafe column name", lambda: Unique(("code; drop",))),
    ):
        check(
            f"{label} is refused",
            # ConstraintDefinitionError and the identifier refusal are both ValueErrors
            _refused(build, ValueError) != "",
        )

    def twice() -> None:
        class Twice(TimestampMixin, Model):
            class Meta:
                table = "unnd_twice"
                unique_together = [("owner_id", "code")]
                constraints = [Unique(("code", "owner_id"), nulls_distinct=False)]

            id: int = Field(primary_key=True, auto=True)
            owner_id: int | None = Field(default=None)
            code: str = Field(default="")

    check(
        "a column set declared twice is refused",
        "twice" in _refused(twice, TypeError),
        _refused(twice, TypeError),
    )

    def missing() -> None:
        class Missing(TimestampMixin, Model):
            class Meta:
                table = "unnd_missing"
                constraints = [Unique(("owner_id", "nope"), nulls_distinct=False)]

            id: int = Field(primary_key=True, auto=True)
            owner_id: int | None = Field(default=None)

    check(
        "a key over a missing column is refused", "nope" in _refused(missing, TypeError)
    )

    def doubled_column() -> None:
        class Doubled(TimestampMixin, Model):
            class Meta:
                table = "unnd_doubled"
                constraints = [Unique(("slug",), nulls_distinct=False)]

            id: int = Field(primary_key=True, auto=True)
            slug: str | None = Field(default=None, unique=True)

    check(
        "Unique over a Field(unique=True) column is refused",
        "declare it once" in _refused(doubled_column, TypeError),
    )

    def proxy() -> None:
        class ProxyPredicate(Predicate):
            class Meta:
                proxy = True
                constraints = [Unique(("label",))]

    check(
        "a proxy cannot re-declare the table's keys",
        "cannot declare Meta.constraints" in _refused(proxy, TypeError),
    )


async def _live_unique(db: Database, table: str) -> dict[str, str]:
    rows = await db.query(
        "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = to_regclass($1) AND contype = 'u'",
        table,
    )
    return {str(r["conname"]): str(r["def"]) for r in rows}


async def _fresh(db: Database, model: type) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {model._meta.table} CASCADE")
    await create_table_for_model(model, db=db)


async def _only_ops_for(db: Database, model: type) -> list[str]:
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({model._meta.table})
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(model)], snapshot)
    return [op.description() for op in ops]


async def test_catalogue(db: Database) -> None:
    await _fresh(db, Predicate)
    live = await _live_unique(db, TABLE)
    check(
        "the table holds the NULLS NOT DISTINCT key under PostgreSQL's name",
        live
        == {f"{TABLE}_owner_id_code_key": "UNIQUE NULLS NOT DISTINCT (owner_id, code)"},
        repr(live),
    )
    snapshot = await DatabaseIntrospector.introspect(db, only_tables=frozenset({TABLE}))
    found = snapshot.tables[TABLE].get_unique_constraints()
    check(
        "introspection reads nulls_distinct=False",
        [(c.columns, c.nulls_distinct) for c in found]
        == [(["owner_id", "code"], False)],
        repr(found),
    )
    again = SchemaSnapshot.from_dict(snapshot.to_dict())
    check(
        "a snapshot round-trips the NULL rule",
        [c.nulls_distinct for c in again.tables[TABLE].get_unique_constraints()]
        == [False],
    )
    ops = await _only_ops_for(db, Predicate)
    check("the makemigrations diff of a fresh table is empty", ops == [], repr(ops))
    plan = await SchemaRepairer.plan(db, Predicate)
    check(
        "the repair plan of a fresh table has no drift", not plan.has_drift, repr(plan)
    )


async def _insert_violation(model: type, **values: int | str | None) -> str:
    try:
        await model(**values).save()
    except IntegrityError as exc:
        return str(exc) if is_unique_violation(exc) else f"not unique: {exc}"
    return ""


async def test_null_key_conflicts(db: Database) -> None:
    await _fresh(db, Predicate)
    await _fresh(db, PlainPredicate)
    await Predicate(owner_id=None, code="x", label="first").save()
    refused = await _insert_violation(
        Predicate, owner_id=None, code="x", label="second"
    )
    check(
        "a second (NULL, 'x') is refused by the key",
        f"{TABLE}_owner_id_code_key" in refused,
        refused,
    )
    check(
        "a (NULL, 'y') and an (7, 'x') are still admitted",
        await _insert_violation(Predicate, owner_id=None, code="y") == ""
        and await _insert_violation(Predicate, owner_id=7, code="x") == "",
    )
    await PlainPredicate(owner_id=None, code="x").save()
    check(
        "on the plain key a second (NULL, 'x') is admitted",
        await _insert_violation(PlainPredicate, owner_id=None, code="x") == ""
        and await PlainPredicate.objects.filter(owner_id=None, code="x").count() == 2,
    )


async def test_upsert_targets_the_key(db: Database) -> None:
    await _fresh(db, Predicate)
    await Predicate(owner_id=None, code="x", label="old").save()
    await Predicate.objects.bulk_create(
        [
            Predicate(owner_id=None, code="x", label="new"),
            Predicate(owner_id=3, code="x", label="owned"),
        ],
        update_conflicts=True,
        unique_fields=["owner_id", "code"],
        update_fields=["label"],
    )
    rows = (
        await Predicate.objects.order_by("id").values("owner_id", "code", "label").all()
    )
    check(
        "update_conflicts on (owner_id, code) updates the NULL-owner row in place",
        rows
        == [
            {"owner_id": None, "code": "x", "label": "new"},
            {"owner_id": 3, "code": "x", "label": "owned"},
        ],
        repr(rows),
    )
    await Predicate.objects.bulk_create(
        [Predicate(owner_id=None, code="x", label="ignored")],
        ignore_conflicts=True,
        unique_fields=["owner_id", "code"],
    )
    check(
        "ignore_conflicts on the key skips the NULL-owner duplicate",
        await Predicate.objects.filter(owner_id=None, code="x").count() == 1
        and (await Predicate.objects.get(owner_id=None, code="x")).label == "new",
    )


async def test_get_or_create(db: Database) -> None:
    await _fresh(db, Predicate)
    await _fresh(db, PlainPredicate)
    first, created = await Predicate.objects.get_or_create(
        owner_id=None, code="g", defaults={"label": "made"}
    )
    again, created_again = await Predicate.objects.get_or_create(
        owner_id=None, code="g"
    )
    check(
        "get_or_create with a NULL owner creates once, then finds it",
        created and not created_again and first.id == again.id,
    )
    refusal = ""
    try:
        await PlainPredicate.objects.get_or_create(owner_id=None, code="g")
    except RaceUnsafeLookupError as exc:
        refusal = str(exc)
    check(
        "on the plain key a NULL owner is not race-safe, and the refusal says why",
        "nulls_distinct=False" in refusal,
        refusal,
    )
    _, owned = await PlainPredicate.objects.get_or_create(owner_id=4, code="g")
    check("on the plain key a non-NULL owner is still accepted", owned)
    results = await asyncio.gather(
        *(
            Predicate.objects.get_or_create(owner_id=None, code="race")
            for _ in range(CONCURRENT_CALLS)
        )
    )
    ids = {instance.id for instance, _ in results}
    check(
        "concurrent get_or_create of a NULL-owner key makes one row, returned to all",
        len(ids) == 1
        and sum(1 for _, made in results if made) == 1
        and await Predicate.objects.filter(owner_id=None, code="race").count() == 1,
        repr(results),
    )


async def test_repair_and_diff(db: Database) -> None:
    await _fresh(db, PredicateBefore)
    await PredicateBefore(owner_id=None, code="a").save()
    await PredicateBefore(owner_id=1, code="a").save()
    ops = await _only_ops_for(db, Predicate)
    check(
        "makemigrations drops the plain key and re-adds it NULLS NOT DISTINCT",
        len(ops) == 2
        and ops[0].startswith("Drop constraint")
        and ops[1].startswith("Add constraint"),
        repr(ops),
    )
    snapshot = await DatabaseIntrospector.introspect(db, only_tables=frozenset({TABLE}))
    diff_ops = SchemaDiffer.diff([ModelExtractor.extract(Predicate)], snapshot)
    check(
        "the re-added clause is NULLS NOT DISTINCT and the drop is reversible",
        isinstance(diff_ops[0], DropConstraint)
        and diff_ops[0].sql_clause == 'UNIQUE ("owner_id", "code")'
        and isinstance(diff_ops[1], AddConstraint)
        and diff_ops[1].sql_clause == NND_CLAUSE,
        repr(diff_ops),
    )
    plan = await SchemaRepairer.plan(db, Predicate)
    name = f"{TABLE}_owner_id_code_key"
    check(
        "the repair replaces the key under its own name",
        [(op.name, op.replaces, op.nulls_distinct) for op in plan.add_uniques]
        == [(name, name, False)]
        and not plan.drop_stale_uniques,
        repr(plan.describe()),
    )
    await SchemaRepairer.repair(db, Predicate)
    live = await _live_unique(db, TABLE)
    check(
        "the repaired table holds only the NULLS NOT DISTINCT key",
        live == {name: "UNIQUE NULLS NOT DISTINCT (owner_id, code)"},
        repr(live),
    )
    after = await SchemaRepairer.plan(db, Predicate)
    check("the repaired table plans no drift", not after.has_drift, repr(after))

    await _fresh(db, PredicateBefore)
    await PredicateBefore(owner_id=None, code="dup").save()
    await PredicateBefore(owner_id=None, code="dup").save()
    raised: SchemaRepairRefused | None = None
    try:
        await SchemaRepairer.repair(db, Predicate)
    except SchemaRepairRefused as exc:
        raised = exc
    refusal = raised.refusals[0] if raised is not None else None
    check(
        "rows sharing a NULL-owner key refuse the repair, naming the two rows",
        refusal is not None
        and refusal.subject == name
        and refusal.rows == 2
        and "NULLS NOT DISTINCT" in refusal.reason,
        repr(raised),
    )
    live = await _live_unique(db, TABLE)
    check(
        "and the plain key is left in place",
        live == {name: "UNIQUE (owner_id, code)"},
        repr(live),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=CONCURRENT_CALLS)
    await db.connect()
    set_db(db)
    try:
        print("\n── the declaration and its DDL ──")
        test_declaration()
        print("\n── the catalogue reads it back ──")
        await test_catalogue(db)
        print("\n── a NULL in the key collides ──")
        await test_null_key_conflicts(db)
        print("\n── upserts target it ──")
        await test_upsert_targets_the_key(db)
        print("\n── get_or_create is race-safe on it, and only on it ──")
        await test_get_or_create(db)
        print("\n── repair and makemigrations bring an old table to it ──")
        await test_repair_and_diff(db)
    finally:
        for table in (TABLE, PLAIN_TABLE):
            await db.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
