"""A foreign key references its target model's real key column, in every DDL path.

# hyper-test: db_isolated

Run: uv run hyper-test foreign_key_target_column

What was wrong
--------------
``hyper setup``'s CREATE TABLE (``generate_ddl_for_model``) wrote
``REFERENCES <table>(id)`` for every foreign key, while the migration path
resolved the target's real primary key. A model whose key is not ``id`` —
``hyper_sessions`` is keyed by ``session_id`` — could therefore not be a
``foreign_key=`` target: the flash-message table had to spell its key as the
string ``"hyper_sessions.session_id"``. And the migration path read a
composite key's last column as "the" key, and wrote a dotted declaration into
``REFERENCES`` as one table name.

What this proves
----------------
One authority, ``models.foreign_key_target``, for the CREATE TABLE, the
migration extractor's CreateTable and AddColumn, and the repair: a key to a
model keyed by a TEXT ``code`` is created as ``REFERENCES parent(code)`` with
a TEXT column (read back from the catalog), its ``ON DELETE CASCADE`` takes
the child with the parent, and a migration diff of the created tables is
empty — while a missing table or a missing column diffs to a CreateTable /
AddColumn whose SQL references ``code`` too. ``HyperSessionFlash`` declares
its key as ``foreign_key=HyperSession`` and gets ``REFERENCES
hyper_sessions(session_id)``. A key to a composite-key model that does not
name its column is refused by name (``ForeignKeyTargetError``); one that
names it is written as named.

Peak RSS: 88 MB (measured) — a handful of rows.
"""

from __future__ import annotations

import asyncio

from hyperdjango.auth.db_sessions import HyperSession, HyperSessionFlash
from hyperdjango.database import Database, set_db
from hyperdjango.migrations import (
    AddColumn,
    CreateTable,
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    ForeignKeyTargetError,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
PARENTS = "fkt_code_parents"
CHILDREN = "fkt_code_children"


class CodeParent(TimestampMixin, Model):
    """Keyed by a TEXT code, not an ``id``."""

    class Meta:
        table = PARENTS

    code: str = Field(primary_key=True)
    name: str = Field(default="")


class CodeChild(TimestampMixin, Model):
    class Meta:
        table = CHILDREN

    id: int = Field(primary_key=True, auto=True)
    parent_code: str = Field(foreign_key=CodeParent, on_delete="CASCADE")


class PairParent(TimestampMixin, Model):
    """Keyed by two columns: no one column to reference."""

    class Meta:
        table = "fkt_pair_parents"

    a: int = Field(primary_key=True)
    b: int = Field(primary_key=True)
    tag: str = Field(default="", unique=True)


class PairChildBare(TimestampMixin, Model):
    class Meta:
        table = "fkt_pair_children_bare"

    id: int = Field(primary_key=True, auto=True)
    pair: int = Field(foreign_key=PairParent)


class PairChildNamed(TimestampMixin, Model):
    class Meta:
        table = "fkt_pair_children_named"

    id: int = Field(primary_key=True, auto=True)
    pair_tag: str = Field(foreign_key="fkt_pair_parents.tag")


_FK_DEF = (
    "SELECT pg_get_constraintdef(c.oid) AS def FROM pg_constraint c "
    "WHERE c.conrelid = to_regclass($1) AND c.contype = 'f'"
)
_COLUMN_TYPE = (
    "SELECT format_type(a.atttypid, a.atttypmod) AS t FROM pg_attribute a "
    "WHERE a.attrelid = to_regclass($1) AND a.attname = $2"
)


async def test_a_key_to_a_non_id_primary_key(db: Database) -> None:
    ddl = " ".join(generate_ddl_for_model(CodeChild))
    check(
        "the CREATE TABLE references the target's real key column",
        f'REFERENCES "{PARENTS}"("code") ON DELETE CASCADE' in ddl
        or f"REFERENCES {PARENTS}(code) ON DELETE CASCADE" in ddl,
        ddl,
    )
    for model in (CodeParent, CodeChild):
        await create_table_for_model(model, db=db, drop=True)
    defs = [r["def"] for r in await db.query(_FK_DEF, CHILDREN)]
    check(
        "the catalog holds the key as declared: (parent_code) -> parent(code), "
        "cascading",
        defs
        == [f"FOREIGN KEY (parent_code) REFERENCES {PARENTS}(code) ON DELETE CASCADE"],
        repr(defs),
    )
    column_type = await db.query_val(_COLUMN_TYPE, CHILDREN, "parent_code")
    check("the key column has the target key's type (text)", column_type == "text")
    await CodeParent(code="eu-1", name="Europe").save()
    await CodeChild(parent_code="eu-1").save()
    await db.execute(f"DELETE FROM {PARENTS} WHERE code = $1", "eu-1")
    left = await db.query_val(f"SELECT count(*) FROM {CHILDREN}")
    check("deleting the parent cascades to the child", left == 0, str(left))

    schemas = [ModelExtractor.extract(CodeParent), ModelExtractor.extract(CodeChild)]
    live = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({PARENTS, CHILDREN})
    )
    ops = SchemaDiffer.diff(schemas, live)
    check(
        "a migration diff of the created tables is empty",
        ops == [],
        "; ".join(op.description() for op in ops),
    )

    await db.execute(f"DROP TABLE {CHILDREN}")
    created = SchemaDiffer.diff(
        schemas,
        await DatabaseIntrospector.introspect(
            db, only_tables=frozenset({PARENTS, CHILDREN})
        ),
    )
    creates = [op.up_sql() for op in created if isinstance(op, CreateTable)]
    check(
        "a missing table diffs to a CreateTable that references parent(code)",
        len(creates) == 1 and _references_code(creates[0]),
        repr(creates),
    )
    await create_table_for_model(CodeChild, db=db, drop=True)
    await db.execute(f"ALTER TABLE {CHILDREN} DROP COLUMN parent_code")
    added = SchemaDiffer.diff(
        schemas,
        await DatabaseIntrospector.introspect(
            db, only_tables=frozenset({PARENTS, CHILDREN})
        ),
    )
    adds = [op.up_sql() for op in added if isinstance(op, AddColumn)]
    check(
        "a missing key column diffs to an AddColumn that references parent(code)",
        len(adds) == 1 and _references_code(adds[0]),
        repr(adds),
    )


def _references_code(sql: str) -> bool:
    return (
        f'REFERENCES "{PARENTS}"("code")' in sql or f"REFERENCES {PARENTS}(code)" in sql
    )


async def test_session_flash_references_the_session_key(db: Database) -> None:
    ddl = " ".join(generate_ddl_for_model(HyperSessionFlash))
    check(
        "HyperSessionFlash names its session by model and references "
        "hyper_sessions(session_id)",
        HyperSessionFlash._meta.fields["session_id"].foreign_key == "hyper_sessions"
        and (
            'REFERENCES "hyper_sessions"("session_id") ON DELETE CASCADE' in ddl
            or "REFERENCES hyper_sessions(session_id) ON DELETE CASCADE" in ddl
        ),
        ddl,
    )
    for model in (HyperSession, HyperSessionFlash):
        await create_table_for_model(model, db=db, drop=True)
    defs = [r["def"] for r in await db.query(_FK_DEF, "hyper_session_flash")]
    check(
        "the flash table's key is (session_id) -> hyper_sessions(session_id), "
        "cascading",
        defs
        == [
            "FOREIGN KEY (session_id) REFERENCES hyper_sessions(session_id) "
            "ON DELETE CASCADE"
        ],
        repr(defs),
    )


async def test_a_key_to_a_composite_key_names_its_column() -> None:
    refused = ""
    try:
        generate_ddl_for_model(PairChildBare)
    except ForeignKeyTargetError as exc:
        refused = str(exc)
    check(
        "a key to a composite-key model that names no column is refused by name",
        "PairParent" in refused and "a, b" in refused and ".<column>" in refused,
        refused,
    )
    ddl = " ".join(generate_ddl_for_model(PairChildNamed))
    check(
        "one that names its (unique) column is written as named",
        'REFERENCES "fkt_pair_parents"("tag")' in ddl
        or "REFERENCES fkt_pair_parents(tag)" in ddl,
        ddl,
    )


async def run_tests() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    try:
        await test_a_key_to_a_non_id_primary_key(db)
        await test_session_flash_references_the_session_key(db)
        await test_a_key_to_a_composite_key_names_its_column()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
