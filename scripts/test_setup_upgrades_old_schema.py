"""``hyper setup`` brings a schema an older release created forward.

# hyper-test: db_isolated

Run: uv run hyper-test setup_upgrades_old_schema

What was wrong
--------------
``hyper service run live_config`` against a database created months earlier
failed: ``5 of 60 table(s) could not be created: hyper_status_events,
hyper_groups, hyper_user_groups, hyper_user_permissions,
hyper_group_permissions`` — ``column "due_at" does not exist [CREATE INDEX IF
NOT EXISTS idx_stev_due ...]``, ``column "tenant_id" does not exist [CREATE
UNIQUE INDEX ... WHERE tenant_id IS NULL]``. Setup ran every model's DDL
(``CREATE TABLE IF NOT EXISTS`` and then its indexes, in one batch) first and
the additive schema repair only after: on a table an older release created,
the CREATE TABLE is a no-op and an index over a column the model gained since
is refused before the repair could add the column. The ensure_* provisioning
paths (RBAC, organizations, tenancy, pricing, metering) had the same order.

Now every provisioning path goes through ``migrations.provision_tables``:
missing tables are created whole, existing ones are repaired, and only then
are the existing tables' own statements (indexes, triggers, comments) run.

What this proves
----------------
* The old shape is built from the platform's own DDL: the current schema by
  ``setup_schema``, then the columns a later release added are dropped
  (their indexes and constraints go with them) — ``hyper_status_events``
  without ``due_at`` and ``idx_stev_due``; ``hyper_groups`` and
  ``hyper_user_permissions`` without their tenant scope and its partial
  unique indexes; a table created by a reduced model, without the foreign key
  and index the full model declares to a table that does not exist yet.
* On that shape a table's own DDL is refused naming the missing column (the
  hazard the order has to avoid), and ``setup_schema`` succeeds: every column,
  index and constraint is back, and the catalog is exactly the one a fresh
  setup built.
* A second setup changes nothing: no catalog row of the schema is rewritten.
* ``ensure_rbac_tables`` brings an aged ``hyper_groups`` forward the same way.
* A UNIQUE over a column the same repair adds (``hyper_groups``' scoped name
  key) is counted over the rows as the repair leaves them — the planner used
  to count it over the live table and was refused at the missing column —
  so rows that would share a key are refused by name and distinct rows take
  the column and the key in one setup.

The operator's decisions (seen live against months-old service databases,
each failing RAW — "Execute failed: ..." — before):

* A new UNIQUE ``Meta.indexes`` entry over rows that already share a key
  (hypernews ``uq_hn_votes_post_id_user_id``): refused naming the table, the
  index, the rows in a shared key and the keys; nothing is built. The same
  for a UNIQUE expression index, and for a live non-unique index of the name
  the model now declares unique (the old index stays). Once the rows are
  fixed the index is built, and a further setup changes nothing.
* A renamed column (hyperpager ``status`` -> ``state``, a declared partial
  index of the same name over it): undeclared, the pair is refused by name
  ("declare the rename (renamed_from) or drop it") and nothing is added — the
  index probe no longer meets a column that is not there. Declared with
  ``Field(renamed_from="status")``, setup renames it in place (rows keep their
  values, the index follows) and the catalog is the one a fresh setup builds.
  ``makemigrations``' diff agrees: a declared rename is a RenameColumn, an
  undeclared one is no longer guessed (DROP + ADD, the drop's warning naming
  ``renamed_from``).
* A rename that also changed the type (text ``priority`` -> integer
  ``rank``): undeclared, refused naming both columns and both types, nothing
  added and the old column never left silently beside an empty new one; two
  undeclared beside two missing are each refused naming every candidate, no
  pair guessed. Declared, setup renames, loosens and converts (an empty text
  is NULL), the catalog is a fresh setup's; makemigrations' diff is RENAME
  then the conversion, and applied it keeps every row's value.
* A column an older release made a PostgreSQL enum (pyjobby's ``jorbstate``
  without ``dead_lettered``), with a partial index comparing it to a label:
  the platform declares no enum types — an enum field is TEXT held by a
  derived CHECK — so the column is converted to text (every label is text),
  the index built again as declared, and a label the enum class no longer
  has (a removed or renamed member) refused by name with its rows by key;
  the CHECK goes on NOT VALID and is validated by the setup after the rows
  are fixed. An undeclared index reading the column through the enum type is
  refused by name and the column left as it is. ``makemigrations`` writes
  the same: the declared index dropped before the conversion and created
  again as declared after it, reversible back to the enum; the undeclared
  index refused by name (``MigrationRefused``) before any file is written.
* A column whose type changes under views (text ``amount`` -> integer, a
  view over it and a view over that view, all declared ``Meta.views``): the
  views are dropped (the deepest first) and created again as declared around
  the conversion, in setup (one transaction) and in the migration
  makemigrations writes (reversible); an undeclared view over the column is
  refused by name -- not PostgreSQL's "cannot alter type of a column used by
  a view or rule" -- and the column left as it is.

Peak RSS: under 200 MB — one small pool and fifteen tables.
"""

from __future__ import annotations

import asyncio
import enum

from hyperdjango.auth.user import RBAC_MODELS, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.migrations import (
    AddColumn,
    AlterColumnType,
    CreateDeclaredIndex,
    CreateDeclaredView,
    DatabaseIntrospector,
    DropColumn,
    DropDeclaredView,
    DropIndex,
    MigrationEngine,
    MigrationRefused,
    ModelExtractor,
    RenameColumn,
    RepairRefusal,
    SchemaDiffer,
    SchemaRepairer,
    SchemaRepairRefused,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    create_table_for_model,
    drop_table_for_model,
)
from hyperdjango.schema_objects import SqlView
from hyperdjango.schema_setup import setup_schema
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.catalog import snapshot
from hyperdjango.timeline import StatusEvent

DB_URL = isolated_database_url()


class UpChildBefore(TimestampMixin, Model):
    """``test_up_children`` as a release before it referenced a parent made it."""

    class Meta:
        table = "test_up_children"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")


class UpParent(TimestampMixin, Model):
    class Meta:
        table = "test_up_parents"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


class UpChild(TimestampMixin, Model):
    """The same table now: a key to a table the old release did not have,
    and an index over it."""

    class Meta:
        table = "test_up_children"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")
    parent_id: int | None = Field(default=None, foreign_key=UpParent, index=True)


MODELS: list[type[Model]] = [*RBAC_MODELS, StatusEvent, UpParent, UpChild]


class UpTagBefore(TimestampMixin, Model):
    """``test_up_tags`` before a release scoped its labels by kind."""

    class Meta:
        table = "test_up_tags"

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")


class UpTag(TimestampMixin, Model):
    """The same table now: a kind column and a key over it, added together."""

    class Meta:
        table = "test_up_tags"
        unique_together = [("label", "kind")]

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(default="")
    kind: str = Field(default="topic")


class UgVoteBefore(TimestampMixin, Model):
    """``test_ug_votes`` before a release made one vote per (post, user)."""

    class Meta:
        table = "test_ug_votes"

    id: int = Field(primary_key=True, auto=True)
    post_id: int | None = Field(default=None)
    user_id: int = Field(default=0)
    label: str = Field(default="")


class UgVoteLoose(TimestampMixin, Model):
    """The same table with the vote index under its later name, not unique."""

    class Meta:
        table = "test_ug_votes"
        indexes = [
            Index(
                fields=("post_id", "user_id"),
                where="post_id IS NOT NULL",
                name="uq_test_ug_votes_post_user",
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    post_id: int | None = Field(default=None)
    user_id: int = Field(default=0)
    label: str = Field(default="")


class UgVote(TimestampMixin, Model):
    """The same table now: one vote per (post, user), and one label per
    spelling — both unique ``Meta.indexes`` entries."""

    class Meta:
        table = "test_ug_votes"
        indexes = [
            Index(
                fields=("post_id", "user_id"),
                unique=True,
                where="post_id IS NOT NULL",
                name="uq_test_ug_votes_post_user",
            ),
            Index(
                expressions=("lower(label)",),
                unique=True,
                where="label <> ''",
                name="uq_test_ug_votes_label",
            ),
        ]

    id: int = Field(primary_key=True, auto=True)
    post_id: int | None = Field(default=None)
    user_id: int = Field(default=0)
    label: str = Field(default="")


class UgTicketBefore(TimestampMixin, Model):
    """``test_ug_tickets`` before the lifecycle rename: ``status``."""

    class Meta:
        table = "test_ug_tickets"
        indexes = [
            Index(fields=("id",), where="status = 'open'", name="ix_test_ug_open"),
        ]

    id: int = Field(primary_key=True, auto=True)
    status: str = Field(default="open")
    title: str = Field(default="")


class UgTicketUndeclared(TimestampMixin, Model):
    """After the rename, the model not saying so."""

    class Meta:
        table = "test_ug_tickets"
        indexes = [
            Index(fields=("id",), where="state = 'open'", name="ix_test_ug_open"),
        ]

    id: int = Field(primary_key=True, auto=True)
    state: str = Field(default="open")
    title: str = Field(default="")


class UgTicket(TimestampMixin, Model):
    """After the rename, declared."""

    class Meta:
        table = "test_ug_tickets"
        indexes = [
            Index(fields=("id",), where="state = 'open'", name="ix_test_ug_open"),
        ]

    id: int = Field(primary_key=True, auto=True)
    state: str = Field(default="open", renamed_from="status")
    title: str = Field(default="")


class UgState(enum.StrEnum):
    """The job states now: ``crashed`` became ``dead_lettered``."""

    QUEUED = "queued"
    RUNNING = "running"
    DEAD_LETTERED = "dead_lettered"
    FINISHED = "finished"


class UgJob(TimestampMixin, Model):
    class Meta:
        table = "test_ug_jobs"
        indexes = [
            Index(fields=("id",), where="state = 'queued'", name="ix_test_ug_claim"),
        ]

    id: int = Field(primary_key=True, auto=True)
    state: UgState = UgState.QUEUED


class UgTaskBefore(TimestampMixin, Model):
    """``test_ug_tasks`` before a release renamed its text ``priority`` to an
    integer ``rank``, and kept a free-text ``note``."""

    class Meta:
        table = "test_ug_tasks"

    id: int = Field(primary_key=True, auto=True)
    priority: str = Field(default="")
    note: str = Field(default="")


class UgTaskUndeclared(TimestampMixin, Model):
    """After the rename and the type change, the model not saying so."""

    class Meta:
        table = "test_ug_tasks"

    id: int = Field(primary_key=True, auto=True)
    rank: int | None = Field(default=None)
    note: str = Field(default="")


class UgTask(TimestampMixin, Model):
    """After the rename and the type change, declared."""

    class Meta:
        table = "test_ug_tasks"

    id: int = Field(primary_key=True, auto=True)
    rank: int | None = Field(default=None, renamed_from="priority")
    note: str = Field(default="")


class UgTaskTwo(TimestampMixin, Model):
    """Two columns gone and two new ones, none declared: no pair to guess."""

    class Meta:
        table = "test_ug_tasks"

    id: int = Field(primary_key=True, auto=True)
    rank: int | None = Field(default=None)
    weight: int | None = Field(default=None)


#: The enum an older release created ``test_ug_jobs.state`` as.
UG_ENUM = "test_ug_state"
UG_ENUM_LABELS = ("queued", "running", "crashed", "finished")

#: The views over ``test_ug_prices.amount``: one over the table and one over
#: that view, so the conversion meets a view at depth 2 too.
UG_PRICE_VIEWS = (
    SqlView(name="test_ug_price_list", query="SELECT id, amount FROM test_ug_prices"),
    SqlView(
        name="test_ug_price_top",
        query="SELECT id FROM test_ug_price_list WHERE id > 0",
    ),
)


class UgPriceBefore(TimestampMixin, Model):
    """``test_ug_prices`` when ``amount`` was text, its views declared."""

    class Meta:
        table = "test_ug_prices"
        views = UG_PRICE_VIEWS

    id: int = Field(primary_key=True, auto=True)
    amount: str = Field(default="")


class UgPriceWithExtra(TimestampMixin, Model):
    """The same, with a view over ``amount`` the model now no longer declares."""

    class Meta:
        table = "test_ug_prices"
        views = (
            *UG_PRICE_VIEWS,
            SqlView(
                name="test_ug_price_extra", query="SELECT amount FROM test_ug_prices"
            ),
        )

    id: int = Field(primary_key=True, auto=True)
    amount: str = Field(default="")


class UgPrice(TimestampMixin, Model):
    """Now: ``amount`` an integer, the same two views declared."""

    class Meta:
        table = "test_ug_prices"
        views = UG_PRICE_VIEWS

    id: int = Field(primary_key=True, auto=True)
    amount: int | None = Field(default=None)


#: The columns a later release added, by table, as the older release lacked
#: them: dropping a column drops every index and constraint over it.
AGED_COLUMNS: dict[str, tuple[str, ...]] = {
    "hyper_status_events": ("due_at",),
    "hyper_groups": ("tenant_id", "tenant_kind"),
    "hyper_user_permissions": ("tenant_id", "tenant_kind"),
}

#: Indexes over those columns, each of which setup used to be refused at.
AGED_INDEXES: tuple[str, ...] = (
    "idx_stev_due",
    "idx_group_name_global_uniq",
    "idx_group_tenant",
    "idx_userperm_global_uniq",
    "idx_userperm_tenant",
)

#: Every catalog row a DDL statement on the schema's tables rewrites, with the
#: transaction that last wrote it. An in-place statistics update (ANALYZE,
#: autovacuum) keeps xmin, so only DDL moves a line.
_CATALOG_ROWS_SQL = """
WITH ns AS (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
SELECT line FROM (
    SELECT 'class ' || c.relname || ' ' || c.xmin::text AS line
      FROM pg_class c WHERE c.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT 'attribute ' || c.relname || '.' || a.attname || ' ' || a.xmin::text
      FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
     WHERE c.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT 'constraint ' || co.conname || ' ' || co.xmin::text
      FROM pg_constraint co WHERE co.connamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT 'trigger ' || t.tgname || ' ' || t.xmin::text
      FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
     WHERE c.relnamespace = (SELECT oid FROM ns)
    UNION ALL
    SELECT 'comment ' || c.relname || '.' || d.objsubid || ' ' || d.xmin::text
      FROM pg_description d JOIN pg_class c ON c.oid = d.objoid
     WHERE d.classoid = 'pg_class'::regclass AND c.relnamespace = (SELECT oid FROM ns)
) rows ORDER BY line
"""


async def catalog_rows(db: Database) -> tuple[str, ...]:
    rows = await db.query_tuples(_CATALOG_ROWS_SQL)
    return tuple(row[0] for row in rows)


async def present(db: Database, names: tuple[str, ...]) -> tuple[str, ...]:
    rows = await db.query_tuples(
        "SELECT n FROM unnest($1::text[]) n WHERE to_regclass(n) IS NOT NULL",
        list(names),
    )
    return tuple(row[0] for row in rows)


async def columns_of(db: Database, table: str) -> frozenset[str]:
    rows = await db.query_tuples(
        "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass($1) "
        "AND attnum > 0 AND NOT attisdropped",
        table,
    )
    return frozenset(row[0] for row in rows)


async def age(db: Database) -> None:
    """Rewind the schema to what an older release created."""
    for table, columns in AGED_COLUMNS.items():
        drops = ", ".join(f"DROP COLUMN {column} CASCADE" for column in columns)
        await db.execute(f"ALTER TABLE {table} {drops}")
    await drop_table_for_model(UpChild, db=db)
    await drop_table_for_model(UpParent, db=db)
    await create_table_for_model(UpChildBefore, db=db)


async def test_setup_upgrades_an_old_schema(db: Database) -> None:
    await setup_schema(MODELS, db=db, drop=True)
    fresh = await snapshot(db)

    await age(db)
    check(
        "the aged schema lacks the later columns' indexes",
        await present(db, AGED_INDEXES) == (),
        f"{await present(db, AGED_INDEXES)}",
    )
    check(
        "and the parent table, and the child's key column",
        await present(db, ("test_up_parents",)) == ()
        and "parent_id" not in await columns_of(db, "test_up_children"),
        "",
    )
    refused: DatabaseError | None = None
    try:
        await create_table_for_model(StatusEvent, db=db)
    except DatabaseError as exc:
        refused = exc
    check(
        "a table's own DDL on the old shape is refused at the missing column "
        "(what setup ran before the repair)",
        refused is not None and "due_at" in str(refused),
        f"{refused!r}",
    )

    failed: Exception | None = None
    try:
        await setup_schema(MODELS, db=db)
    except Exception as exc:  # noqa: BLE001 — the outcome under test
        failed = exc
    check("setup of the old schema succeeds", failed is None, f"{failed!r}")
    check(
        "every index over a later column is back",
        await present(db, AGED_INDEXES) == AGED_INDEXES,
        f"{await present(db, AGED_INDEXES)}",
    )
    for table, columns in AGED_COLUMNS.items():
        have = await columns_of(db, table)
        check(
            f"{table} has its later columns",
            all(column in have for column in columns),
            f"{sorted(have)}",
        )
    check(
        "the table the old release lacked is created before the key to it is added",
        "parent_id" in await columns_of(db, "test_up_children")
        and await present(db, ("test_up_parents", "idx_test_up_children_parent_id"))
        == ("test_up_parents", "idx_test_up_children_parent_id"),
        "",
    )
    difference = fresh.difference(await snapshot(db))
    check(
        "the upgraded catalog is the one a fresh setup built",
        difference.same,
        difference.report("fresh", "upgraded"),
    )

    before = await catalog_rows(db)
    await setup_schema(MODELS, db=db)
    after = await catalog_rows(db)
    changed = sorted(set(before) ^ set(after))
    check(
        "a second setup rewrites no catalog row (no DDL ran)",
        not changed,
        "\n".join(changed[:20]),
    )


async def test_ensure_rbac_tables_upgrades(db: Database) -> None:
    await db.execute(
        "ALTER TABLE hyper_groups DROP COLUMN tenant_id CASCADE, "
        "DROP COLUMN tenant_kind CASCADE"
    )
    failed: Exception | None = None
    try:
        await ensure_rbac_tables(db)
    except Exception as exc:  # noqa: BLE001 — the outcome under test
        failed = exc
    check(
        "ensure_rbac_tables on an old hyper_groups succeeds",
        failed is None,
        f"{failed!r}",
    )
    check(
        "and its tenant indexes are back",
        await present(db, ("idx_group_name_global_uniq", "idx_group_tenant"))
        == ("idx_group_name_global_uniq", "idx_group_tenant"),
        "",
    )


async def _tag_uniques(db: Database) -> int:
    return int(
        await db.query_val(
            "SELECT count(*) FROM pg_constraint "
            "WHERE conrelid = to_regclass('test_up_tags') AND contype = 'u'"
        )
    )


async def test_unique_over_a_column_the_repair_adds(db: Database) -> None:
    """A key over a column added in the same repair is counted over the rows
    as the repair leaves them, not over a column that is not there yet."""
    await drop_table_for_model(UpTag, db=db)
    await create_table_for_model(UpTagBefore, db=db)
    await db.execute(
        "INSERT INTO test_up_tags (label, created_at, updated_at) VALUES "
        "('a', now(), now()), ('a', now(), now()), ('b', now(), now())"
    )
    plan = await SchemaRepairer.plan(db, UpTag)
    refused = [r for r in plan.refusals if r.subject != "kind"]
    check(
        "rows that would share (label, kind) once kind is added are named, not "
        "a query over a missing column",
        len(refused) == 1 and refused[0].rows == 2 and "UNIQUE" in refused[0].reason,
        f"{[str(r) for r in plan.refusals]}",
    )
    raised: SchemaRepairRefused | None = None
    try:
        await setup_schema([UpTag], db=db)
    except SchemaRepairRefused as exc:
        raised = exc
    check(
        "setup refuses the key by name and adds the column",
        raised is not None
        and "kind" in await columns_of(db, "test_up_tags")
        and await _tag_uniques(db) == 0,
        f"{raised!r}",
    )
    await db.execute(
        "DELETE FROM test_up_tags WHERE id = (SELECT max(id) FROM test_up_tags "
        "WHERE label = 'a')"
    )
    await setup_schema([UpTag], db=db)
    check("once the rows allow it, the key is added", await _tag_uniques(db) == 1)

    await drop_table_for_model(UpTag, db=db)
    await create_table_for_model(UpTagBefore, db=db)
    await db.execute(
        "INSERT INTO test_up_tags (label, created_at, updated_at) VALUES "
        "('a', now(), now()), ('b', now(), now())"
    )
    await setup_schema([UpTag], db=db)
    check(
        "rows that stay distinct take the column and its key in one setup",
        "kind" in await columns_of(db, "test_up_tags") and await _tag_uniques(db) == 1,
    )


async def indexes_of(db: Database, table: str) -> dict[str, str]:
    """Each index on ``table`` by name, with its definition."""
    rows = await db.query_tuples(
        "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = to_regclass($1)",
        table,
    )
    return {row[0]: row[1] for row in rows}


async def refused_setup(
    db: Database, models: list[type[Model]]
) -> SchemaRepairRefused | DatabaseError | None:
    """What setup of ``models`` raised: the named refusal, or the raw error
    the operator used to get, or None."""
    try:
        await setup_schema(models, db=db)
    except (SchemaRepairRefused, DatabaseError) as exc:
        return exc
    return None


async def test_unique_index_over_rows_that_share_a_key(db: Database) -> None:
    await drop_table_for_model(UgVote, db=db)
    await create_table_for_model(UgVoteBefore, db=db)
    await db.execute(
        "INSERT INTO test_ug_votes (id, post_id, user_id, label) VALUES "
        "(1, 1, 7, 'a'), (2, 1, 7, 'b'), (3, 1, 7, 'c'), (4, 2, 8, 'A'), "
        "(5, NULL, 7, 'a'), (6, NULL, 7, '')"
    )
    plan = await SchemaRepairer.plan(db, UgVote)
    by_subject = {refusal.subject: refusal for refusal in plan.refusals}
    pair = by_subject.get("uq_test_ug_votes_post_user")
    check(
        "a unique index over rows that share (post_id, user_id) is refused with "
        "the count and the key, the NULL posts outside its predicate",
        pair is not None
        and pair.rows == 3
        and pair.examples == ("(1,7)",)
        and "unique index (post_id, user_id) WHERE post_id IS NOT NULL" in pair.reason,
        f"{[str(r) for r in plan.refusals]}",
    )
    spelled = by_subject.get("uq_test_ug_votes_label")
    check(
        "a unique expression index is counted over its expression and predicate",
        spelled is not None and spelled.rows == 3 and spelled.examples == ("(a)",),
        f"{[str(r) for r in plan.refusals]}",
    )
    check(
        "neither is planned for creation",
        not plan.add_indexes,
        f"{plan.index_descriptions}",
    )
    raised = await refused_setup(db, [UgVote])
    check(
        "setup refuses them by name — table, index, rows, key — not 'Execute failed'",
        isinstance(raised, SchemaRepairRefused)
        and "test_ug_votes.uq_test_ug_votes_post_user: unique index" in str(raised)
        and "(3 row(s)), e.g. (1,7)" in str(raised),
        f"{raised!r}",
    )
    check(
        "and builds neither",
        not {"uq_test_ug_votes_post_user", "uq_test_ug_votes_label"}
        & set(await indexes_of(db, "test_ug_votes")),
        f"{sorted(await indexes_of(db, 'test_ug_votes'))}",
    )

    await db.execute("DELETE FROM test_ug_votes WHERE id IN (2, 3)")
    await db.execute("UPDATE test_ug_votes SET label = 'd' WHERE id = 4")
    await db.execute("UPDATE test_ug_votes SET label = 'e' WHERE id = 5")
    raised = await refused_setup(db, [UgVote])
    check("once the rows are fixed, setup succeeds", raised is None, f"{raised!r}")
    built = await indexes_of(db, "test_ug_votes")
    check(
        "and both unique indexes are built",
        "CREATE UNIQUE INDEX" in built.get("uq_test_ug_votes_post_user", "")
        and "CREATE UNIQUE INDEX" in built.get("uq_test_ug_votes_label", ""),
        f"{built}",
    )
    before = await catalog_rows(db)
    await setup_schema([UgVote], db=db)
    check(
        "a further setup rewrites no catalog row",
        before == await catalog_rows(db),
        "",
    )

    # A live index of the declared name that is not unique: the rebuild that
    # makes it unique is refused over shared keys and the old index stays.
    await drop_table_for_model(UgVote, db=db)
    await create_table_for_model(UgVoteLoose, db=db)
    await db.execute(
        "INSERT INTO test_ug_votes (id, post_id, user_id) VALUES (1, 1, 7), (2, 1, 7)"
    )
    raised = await refused_setup(db, [UgVote])
    live = await indexes_of(db, "test_ug_votes")
    check(
        "a rebuild to unique over shared keys is refused by name and the live "
        "index is kept as it was",
        isinstance(raised, SchemaRepairRefused)
        and "uq_test_ug_votes_post_user: unique index" in str(raised)
        and "(2 row(s))" in str(raised)
        and live.get("uq_test_ug_votes_post_user", "").startswith("CREATE INDEX"),
        f"{raised!r} {live}",
    )
    await db.execute("DELETE FROM test_ug_votes WHERE id = 2")
    raised = await refused_setup(db, [UgVote])
    check(
        "and rebuilt unique once they are fixed",
        raised is None
        and "CREATE UNIQUE INDEX"
        in (await indexes_of(db, "test_ug_votes")).get(
            "uq_test_ug_votes_post_user", ""
        ),
        f"{raised!r}",
    )


def _table_ops(ops: list, table: str) -> list[AddColumn | DropColumn | RenameColumn]:
    return [
        op
        for op in ops
        if isinstance(op, AddColumn | DropColumn | RenameColumn) and op.table == table
    ]


async def test_renamed_column(db: Database) -> None:
    await setup_schema([UgTicket], db=db, drop=True)
    fresh = await snapshot(db)
    await drop_table_for_model(UgTicket, db=db)
    await create_table_for_model(UgTicketBefore, db=db)
    await db.execute(
        "INSERT INTO test_ug_tickets (id, status, title) VALUES "
        "(1, 'open', 'a'), (2, 'closed', 'b')"
    )

    live = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"test_ug_tickets"})
    )
    guessed = _table_ops(
        SchemaDiffer.diff([ModelExtractor.extract(UgTicketUndeclared)], live),
        "test_ug_tickets",
    )
    drops = [op for op in guessed if isinstance(op, DropColumn)]
    check(
        "makemigrations does not guess an undeclared rename: DROP + ADD, the "
        "drop's warning naming the declaration that keeps the rows",
        not any(isinstance(op, RenameColumn) for op in guessed)
        and any(isinstance(op, AddColumn) and op.column == "state" for op in guessed)
        and len(drops) == 1
        and drops[0].rename_candidates == ("state",)
        and any(
            "Field(renamed_from='status')" in warning
            for warning in drops[0].safety_warnings()
        ),
        f"{[op.description() for op in guessed]}",
    )
    declared = _table_ops(
        SchemaDiffer.diff([ModelExtractor.extract(UgTicket)], live), "test_ug_tickets"
    )
    check(
        "and reads a declared one as RENAME COLUMN, nothing added or dropped",
        [op.description() for op in declared]
        == ["Rename column test_ug_tickets.status to state"],
        f"{[op.description() for op in declared]}",
    )

    plan = await SchemaRepairer.plan(db, UgTicketUndeclared)
    check(
        "the repair refuses the undeclared pair by name and adds nothing",
        [refusal.subject for refusal in plan.refusals] == ["status"]
        and "declare the rename (Field(renamed_from='status') on state) or drop status"
        in plan.refusals[0].reason
        and not plan.add_columns,
        f"{[str(r) for r in plan.refusals]} {plan.column_names}",
    )
    raised = await refused_setup(db, [UgTicketUndeclared])
    columns = await columns_of(db, "test_ug_tickets")
    check(
        "setup refuses it by name — not the index probe's 'column \"state\" does "
        "not exist' — and leaves the table as it was",
        isinstance(raised, SchemaRepairRefused)
        and "test_ug_tickets.status: is not declared and state is missing"
        in str(raised)
        and "status" in columns
        and "state" not in columns,
        f"{raised!r} {sorted(columns)}",
    )

    raised = await refused_setup(db, [UgTicket])
    columns = await columns_of(db, "test_ug_tickets")
    states = await db.query_tuples("SELECT state FROM test_ug_tickets ORDER BY id")
    check(
        "declared, setup renames the column in place: the rows keep their values",
        raised is None
        and "state" in columns
        and "status" not in columns
        and [row[0] for row in states] == ["open", "closed"],
        f"{raised!r} {sorted(columns)} {states}",
    )
    check(
        "the index over it follows the rename",
        "(state = 'open'::text)"
        in (await indexes_of(db, "test_ug_tickets")).get("ix_test_ug_open", ""),
        f"{await indexes_of(db, 'test_ug_tickets')}",
    )
    difference = fresh.difference(await snapshot(db))
    check(
        "the renamed catalog is the one a fresh setup built",
        difference.same,
        difference.report("fresh", "renamed"),
    )
    before = await catalog_rows(db)
    await setup_schema([UgTicket], db=db)
    check(
        "a further setup rewrites no catalog row (the rename is not re-read)",
        before == await catalog_rows(db),
        "",
    )


async def test_renamed_column_of_another_type(db: Database) -> None:
    """A rename that also changes the column's type: undeclared it is refused
    naming both columns and both types (never the old column left beside an
    empty new one); declared, the column is renamed and then converted."""
    await setup_schema([UgTask], db=db, drop=True)
    fresh = await snapshot(db)
    await drop_table_for_model(UgTask, db=db)
    await create_table_for_model(UgTaskBefore, db=db)
    await db.execute(
        "INSERT INTO test_ug_tasks (id, priority, note) VALUES "
        "(1, '10', 'a'), (2, '', 'b'), (3, '30', 'c')"
    )

    plan = await SchemaRepairer.plan(db, UgTaskUndeclared)
    check(
        "the repair refuses the undeclared pair of different types by name, both "
        "columns and both types, and adds nothing",
        [refusal.subject for refusal in plan.refusals] == ["priority"]
        and "is not declared and rank is missing, of another type (priority is "
        "TEXT, rank declared INTEGER): declare the rename "
        "(Field(renamed_from='priority') on rank; the column is renamed, then "
        "converted) or drop priority"
        in plan.refusals[0].reason
        and not plan.add_columns
        and "priority" not in plan.undeclared_columns,
        f"{[str(r) for r in plan.refusals]} {plan.column_names}",
    )
    raised = await refused_setup(db, [UgTaskUndeclared])
    columns = await columns_of(db, "test_ug_tasks")
    check(
        "setup refuses it by name and leaves the table as it was",
        isinstance(raised, SchemaRepairRefused)
        and "test_ug_tasks.priority: is not declared and rank is missing, of "
        "another type"
        in str(raised)
        and "priority" in columns
        and "rank" not in columns,
        f"{raised!r} {sorted(columns)}",
    )

    live = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"test_ug_tasks"})
    )
    guessed = _table_ops(
        SchemaDiffer.diff([ModelExtractor.extract(UgTaskUndeclared)], live),
        "test_ug_tasks",
    )
    drops = [op for op in guessed if isinstance(op, DropColumn)]
    check(
        "makemigrations writes the DROP + ADD the model states, the drop's "
        "warning naming the declaration (rename, then convert)",
        len(drops) == 1
        and drops[0].rename_candidates == ("rank",)
        and any(
            "Field(renamed_from='priority') on rank" in warning
            and "converted" in warning
            for warning in drops[0].safety_warnings()
        ),
        f"{[op.description() for op in guessed]}",
    )
    declared_ops = [
        op.description()
        for op in SchemaDiffer.diff([ModelExtractor.extract(UgTask)], live)
        if isinstance(op, RenameColumn | AlterColumnType | AddColumn | DropColumn)
    ]
    check(
        "makemigrations reads the declared rename as RENAME COLUMN, then the "
        "conversion of the renamed column",
        declared_ops
        == [
            "Rename column test_ug_tasks.priority to rank",
            "Change test_ug_tasks.rank from TEXT to INTEGER",
        ],
        f"{declared_ops}",
    )

    plan = await SchemaRepairer.plan(db, UgTaskTwo)
    by_subject = {refusal.subject: refusal.reason for refusal in plan.refusals}
    check(
        "two undeclared beside two missing: every one named, no pair guessed, "
        "nothing added",
        sorted(by_subject) == ["note", "priority"]
        and all(
            "rank, weight are missing, beside undeclared priority, note: no rename "
            "between them is guessed" in reason
            for reason in by_subject.values()
        )
        and not plan.add_columns,
        f"{[str(r) for r in plan.refusals]} {plan.column_names}",
    )

    raised = await refused_setup(db, [UgTask])
    columns = await columns_of(db, "test_ug_tasks")
    ranks = (
        await db.query_tuples("SELECT rank FROM test_ug_tasks ORDER BY id")
        if "rank" in columns
        else []
    )
    check(
        "declared, setup renames the column and converts it (loosened first): "
        "every row's value kept, the empty text no value",
        raised is None
        and "priority" not in columns
        and await _column_type(db, "test_ug_tasks", "rank") == "integer"
        and [row[0] for row in ranks] == [10, None, 30],
        f"{raised!r} {sorted(columns)} {ranks}",
    )
    difference = fresh.difference(await snapshot(db))
    check(
        "the renamed and converted catalog is the one a fresh setup built",
        difference.same,
        difference.report("fresh", "upgraded"),
    )
    before = await catalog_rows(db)
    await setup_schema([UgTask], db=db)
    check("a further setup rewrites no catalog row", before == await catalog_rows(db))

    # The migration makemigrations writes for the declared model, applied.
    await drop_table_for_model(UgTask, db=db)
    await create_table_for_model(UgTaskBefore, db=db)
    await db.execute(
        "INSERT INTO test_ug_tasks (id, priority, note) VALUES (1, '10', 'a'), (2, '', 'b')"
    )
    live = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"test_ug_tasks"})
    )
    for op in SchemaDiffer.diff([ModelExtractor.extract(UgTask)], live):
        await db.execute(op.up_sql())
    ranks = await db.query_tuples("SELECT rank FROM test_ug_tasks ORDER BY id")
    again = SchemaDiffer.diff(
        [ModelExtractor.extract(UgTask)],
        await DatabaseIntrospector.introspect(
            db, only_tables=frozenset({"test_ug_tasks"})
        ),
    )
    check(
        "the migration applies (rename, loosen, convert) with the rows' values, "
        "and a second diff is empty",
        [row[0] for row in ranks] == [10, None] and not again,
        f"{ranks} {[op.description() for op in again]}",
    )


async def _column_type(db: Database, table: str, column: str) -> str:
    return str(
        await db.query_val(
            "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
            "WHERE attrelid = to_regclass($1) AND attname = $2",
            table,
            column,
        )
    )


async def age_jobs_to_an_enum(db: Database) -> None:
    """``test_ug_jobs`` as an older release made it: ``state`` a PostgreSQL
    enum without ``dead_lettered``, its claim index comparing it with a label
    of that type. Built from the model's own table, then rewound."""
    await setup_schema([UgJob], db=db, drop=True)
    await db.execute(f"DROP TYPE IF EXISTS {UG_ENUM}")
    for check_name in (c.name for c in ModelExtractor.extract(UgJob).checks):
        await db.execute(f"ALTER TABLE test_ug_jobs DROP CONSTRAINT {check_name}")
    await db.execute("DROP INDEX ix_test_ug_claim")
    await db.execute("ALTER TABLE test_ug_jobs ALTER COLUMN state DROP DEFAULT")
    labels = ", ".join(f"'{label}'" for label in UG_ENUM_LABELS)
    await db.execute(f"CREATE TYPE {UG_ENUM} AS ENUM ({labels})")
    await db.execute(
        f"ALTER TABLE test_ug_jobs ALTER COLUMN state TYPE {UG_ENUM} "
        f"USING state::{UG_ENUM}"
    )
    await db.execute("ALTER TABLE test_ug_jobs ALTER COLUMN state SET DEFAULT 'queued'")
    await db.execute(
        "CREATE INDEX ix_test_ug_claim ON test_ug_jobs (id) WHERE state = 'queued'"
    )
    await db.execute(
        "INSERT INTO test_ug_jobs (id, state) VALUES "
        "(1, 'queued'), (2, 'running'), (3, 'crashed')"
    )


async def test_enum_column_from_an_older_release(db: Database) -> None:
    await setup_schema([UgJob], db=db, drop=True)
    fresh = await snapshot(db)
    (enum_check,) = (c.name for c in ModelExtractor.extract(UgJob).checks)

    await age_jobs_to_an_enum(db)
    await db.execute(
        "CREATE INDEX ix_test_ug_extra ON test_ug_jobs (id) WHERE state = 'running'"
    )
    raised = await refused_setup(db, [UgJob])
    check(
        "an undeclared index reading the column through the enum type is refused "
        "by name, and the column left as it is",
        isinstance(raised, SchemaRepairRefused)
        and "test_ug_jobs.state: is the enum type test_ug_state, declared text; "
        "index ix_test_ug_extra"
        in str(raised)
        and await _column_type(db, "test_ug_jobs", "state") == UG_ENUM,
        f"{raised!r}",
    )
    await db.execute("DROP INDEX ix_test_ug_extra")

    plan = await SchemaRepairer.plan(db, UgJob)
    check(
        "the plan converts the enum column, drops and rebuilds its claim index "
        "around the conversion, and refuses the removed label's rows by name",
        [op.name for op in plan.drop_before_conversion] == ["ix_test_ug_claim"]
        and [op.name for op in plan.rebuild_indexes] == ["ix_test_ug_claim"]
        and [r.subject for r in plan.refusals] == [enum_check]
        and plan.refusals[0].rows == 1
        and plan.refusals[0].examples == ("(3)",),
        f"{plan.describe()}",
    )
    raised = await refused_setup(db, [UgJob])
    check(
        "setup refuses the label the enum class no longer has, naming the "
        "constraint and the row — not 'invalid input value for enum'",
        isinstance(raised, SchemaRepairRefused)
        and f"test_ug_jobs.{enum_check}: check constraint declared" in str(raised)
        and "(1 row(s)), e.g. (3)" in str(raised),
        f"{raised!r}",
    )
    claim = (await indexes_of(db, "test_ug_jobs")).get("ix_test_ug_claim", "")
    check(
        "the column is text, every row's label kept, its index built as declared",
        await _column_type(db, "test_ug_jobs", "state") == "text"
        and [
            row[0]
            for row in await db.query_tuples(
                "SELECT state FROM test_ug_jobs ORDER BY id"
            )
        ]
        == ["queued", "running", "crashed"]
        and "(state = 'queued'::text)" in claim,
        f"{claim}",
    )
    await db.execute("INSERT INTO test_ug_jobs (id, state) VALUES (4, 'dead_lettered')")
    held: DatabaseError | None = None
    try:
        await db.execute("INSERT INTO test_ug_jobs (id, state) VALUES (5, 'crashed')")
    except DatabaseError as exc:
        held = exc
    check(
        "the added label is accepted and the removed one refused for new writes "
        "(the CHECK binds them NOT VALID)",
        held is not None,
        "",
    )

    await db.execute(
        "UPDATE test_ug_jobs SET state = 'dead_lettered' WHERE state = 'crashed'"
    )
    raised = await refused_setup(db, [UgJob])
    check("once the rows are fixed, setup validates it", raised is None, f"{raised!r}")
    # The type the older release made is not the model's; the repair leaves
    # it, and the operator drops it once nothing uses it.
    await db.execute(f"DROP TYPE {UG_ENUM}")
    difference = fresh.difference(await snapshot(db))
    check(
        "the upgraded catalog is the one a fresh setup built",
        difference.same,
        difference.report("fresh", "upgraded"),
    )
    before = await catalog_rows(db)
    await setup_schema([UgJob], db=db)
    check("a further setup rewrites no catalog row", before == await catalog_rows(db))


async def _jobs_live(db: Database):
    return await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"test_ug_jobs"})
    )


async def test_enum_column_by_makemigrations(db: Database) -> None:
    """makemigrations converts an older release's enum column as setup does:
    to text, a declared index over a label dropped before and created again
    after, an undeclared one refused by name before any file is written."""
    await setup_schema([UgJob], db=db, drop=True)
    fresh = await snapshot(db)
    await age_jobs_to_an_enum(db)
    await db.execute(
        "CREATE INDEX ix_test_ug_extra ON test_ug_jobs (id) WHERE state = 'running'"
    )
    refusals: list[RepairRefusal] = []
    SchemaDiffer.diff([ModelExtractor.extract(UgJob)], await _jobs_live(db), refusals)
    check(
        "the diff refuses an undeclared index reading the enum column through "
        "its type, by name",
        [refusal.subject for refusal in refusals] == ["state"]
        and "is the enum type test_ug_state, declared text; index ix_test_ug_extra"
        in refusals[0].reason,
        f"{[str(r) for r in refusals]}",
    )
    raised: MigrationRefused | None = None
    try:
        # A dry run: nothing is written whatever the outcome.
        await MigrationEngine("logs/n9_never_written").makemigrations(db, dry_run=True)
    except MigrationRefused as exc:
        raised = exc
    check(
        "makemigrations refuses it by name instead of writing an ALTER "
        "PostgreSQL refuses",
        raised is not None
        and "test_ug_jobs.state: is the enum type test_ug_state, declared text; "
        "index ix_test_ug_extra"
        in str(raised),
        f"{raised!r}",
    )
    await db.execute("DROP INDEX ix_test_ug_extra")
    await db.execute(
        "UPDATE test_ug_jobs SET state = 'finished' WHERE state = 'crashed'"
    )

    refusals = []
    ops = SchemaDiffer.diff(
        [ModelExtractor.extract(UgJob)], await _jobs_live(db), refusals
    )
    kinds = [
        (
            type(op).__name__,
            op.name if isinstance(op, DropIndex | CreateDeclaredIndex) else "",
        )
        for op in ops
        if isinstance(op, DropIndex | CreateDeclaredIndex | AlterColumnType)
    ]
    check(
        "the migration drops the declared claim index, converts the column to "
        "text, then creates the index as declared",
        not refusals
        and kinds
        == [
            ("DropIndex", "ix_test_ug_claim"),
            ("AlterColumnType", ""),
            ("CreateDeclaredIndex", "ix_test_ug_claim"),
        ],
        f"{[op.description() for op in ops]} {[str(r) for r in refusals]}",
    )
    for op in ops:
        await db.execute(op.up_sql())
    claim = (await indexes_of(db, "test_ug_jobs")).get("ix_test_ug_claim", "")
    states = await db.query_tuples("SELECT state FROM test_ug_jobs ORDER BY id")
    check(
        "applied, the column is text with every label kept and the index over the text",
        await _column_type(db, "test_ug_jobs", "state") == "text"
        and [row[0] for row in states] == ["queued", "running", "finished"]
        and "(state = 'queued'::text)" in claim,
        f"{states} {claim}",
    )
    for op in reversed(ops):
        await db.execute(op.down_sql())
    claim = (await indexes_of(db, "test_ug_jobs")).get("ix_test_ug_claim", "")
    check(
        "reversed, the column is the enum again and the index as it was",
        await _column_type(db, "test_ug_jobs", "state") == UG_ENUM
        and f"(state = 'queued'::{UG_ENUM})" in claim,
        f"{claim}",
    )
    for op in ops:
        await db.execute(op.up_sql())
    await db.execute(f"DROP TYPE {UG_ENUM}")
    difference = fresh.difference(await snapshot(db))
    check(
        "the migrated catalog is the one a fresh setup built",
        difference.same,
        difference.report("fresh", "migrated"),
    )
    check(
        "and a second diff is empty",
        not SchemaDiffer.diff([ModelExtractor.extract(UgJob)], await _jobs_live(db)),
    )


async def _views_present(db: Database) -> tuple[str, ...]:
    return await present(
        db, ("test_ug_price_list", "test_ug_price_top", "test_ug_price_extra")
    )


async def _aged_prices(db: Database) -> None:
    """``test_ug_prices`` with a text ``amount`` and three views over it,
    every one from a model's declaration."""
    await setup_schema([UgPriceWithExtra], db=db, drop=True)
    await db.execute(
        "INSERT INTO test_ug_prices (id, amount) VALUES (1, '5'), (2, '20'), (3, '')"
    )


async def test_conversion_under_a_view(db: Database) -> None:
    """A column whose type changes under a view: a declared view (and every
    view over it) is dropped and created again around the conversion; an
    undeclared one is refused by name, not PostgreSQL's raw 'cannot alter type
    of a column used by a view or rule'."""
    await setup_schema([UgPrice], db=db, drop=True)
    fresh = await snapshot(db)
    await _aged_prices(db)

    plan = await SchemaRepairer.plan(db, UgPrice)
    check(
        "the repair refuses the conversion under an undeclared view by name, "
        "and converts nothing",
        [refusal.subject for refusal in plan.refusals] == ["amount"]
        and "is TEXT, declared INTEGER; view test_ug_price_extra reads it, and "
        "PostgreSQL changes no type of a column a view reads — declare the view "
        "in Meta.views"
        in plan.refusals[0].reason
        and not plan.alter_columns,
        f"{[str(r) for r in plan.refusals]}",
    )
    raised = await refused_setup(db, [UgPrice])
    check(
        "setup refuses it by name and leaves the column and every view as they were",
        isinstance(raised, SchemaRepairRefused)
        and "test_ug_prices.amount: is TEXT, declared INTEGER; view "
        "test_ug_price_extra reads it"
        in str(raised)
        and await _column_type(db, "test_ug_prices", "amount") == "text"
        and len(await _views_present(db)) == 3,
        f"{raised!r}",
    )

    await db.execute("DROP VIEW test_ug_price_extra")
    plan = await SchemaRepairer.plan(db, UgPrice)
    check(
        "with only declared views over it, the plan drops them around the "
        "conversion, the view over the view first",
        not plan.refusals
        and [cycled.view.name for cycled in plan.cycle_views]
        == ["test_ug_price_top", "test_ug_price_list"]
        and [cycled.depth for cycled in plan.cycle_views] == [2, 1],
        f"{plan.describe()}",
    )
    raised = await refused_setup(db, [UgPrice])
    amounts = await db.query_tuples(
        "SELECT l.amount FROM test_ug_price_list l JOIN test_ug_price_top t "
        "USING (id) ORDER BY id"
    )
    check(
        "setup converts the column and creates both views again as declared, "
        "every row's value kept",
        raised is None
        and await _column_type(db, "test_ug_prices", "amount") == "integer"
        and [row[0] for row in amounts] == [5, 20, None],
        f"{raised!r} {amounts}",
    )
    difference = fresh.difference(await snapshot(db))
    check(
        "the converted catalog is the one a fresh setup built",
        difference.same,
        difference.report("fresh", "upgraded"),
    )
    before = await catalog_rows(db)
    await setup_schema([UgPrice], db=db)
    check("a further setup rewrites no catalog row", before == await catalog_rows(db))


async def test_conversion_under_a_view_by_makemigrations(db: Database) -> None:
    await _aged_prices(db)
    live = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"test_ug_prices"})
    )
    refusals: list[RepairRefusal] = []
    SchemaDiffer.diff([ModelExtractor.extract(UgPrice)], live, refusals)
    check(
        "makemigrations' diff refuses the conversion under an undeclared view by name",
        [refusal.subject for refusal in refusals] == ["amount"]
        and "view test_ug_price_extra reads it" in refusals[0].reason,
        f"{[str(r) for r in refusals]}",
    )
    await db.execute("DROP VIEW test_ug_price_extra")
    live = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"test_ug_prices"})
    )
    refusals = []
    ops = SchemaDiffer.diff([ModelExtractor.extract(UgPrice)], live, refusals)
    around = [
        (type(op).__name__, op.view.name)
        for op in ops
        if isinstance(op, DropDeclaredView | CreateDeclaredView)
    ]
    alter_at = next(i for i, op in enumerate(ops) if isinstance(op, AlterColumnType))
    view_at = [
        i
        for i, op in enumerate(ops)
        if isinstance(op, DropDeclaredView | CreateDeclaredView)
    ]
    check(
        "the migration drops the declared views (the deepest first) before the "
        "conversion and creates them again after it",
        not refusals
        and around
        == [
            ("DropDeclaredView", "test_ug_price_top"),
            ("DropDeclaredView", "test_ug_price_list"),
            ("CreateDeclaredView", "test_ug_price_list"),
            ("CreateDeclaredView", "test_ug_price_top"),
        ]
        and view_at[1] < alter_at < view_at[2],
        f"{[op.description() for op in ops]} {[str(r) for r in refusals]}",
    )
    for op in ops:
        await db.execute(op.up_sql())
    amounts = await db.query_tuples("SELECT amount FROM test_ug_price_list ORDER BY id")
    check(
        "applied, the column is an integer under both views, every value kept",
        await _column_type(db, "test_ug_prices", "amount") == "integer"
        and [row[0] for row in amounts] == [5, 20, None]
        and len(await _views_present(db)) == 2,
        f"{amounts}",
    )
    # The empty text became NULL, which the old NOT NULL column cannot hold
    # back: the row gets a value before the migration is reversed.
    await db.execute("UPDATE test_ug_prices SET amount = 0 WHERE amount IS NULL")
    for op in reversed(ops):
        await db.execute(op.down_sql())
    check(
        "reversed, the column is text again under both views",
        await _column_type(db, "test_ug_prices", "amount") == "text"
        and len(await _views_present(db)) == 2,
    )
    for op in ops:
        await db.execute(op.up_sql())
    check(
        "and a second diff is empty",
        not SchemaDiffer.diff(
            [ModelExtractor.extract(UgPrice)],
            await DatabaseIntrospector.introspect(
                db, only_tables=frozenset({"test_ug_prices"})
            ),
        ),
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await test_setup_upgrades_an_old_schema(db)
        await test_ensure_rbac_tables_upgrades(db)
        await test_unique_over_a_column_the_repair_adds(db)
        await test_unique_index_over_rows_that_share_a_key(db)
        await test_renamed_column(db)
        await test_renamed_column_of_another_type(db)
        await test_enum_column_from_an_older_release(db)
        await test_enum_column_by_makemigrations(db)
        await test_conversion_under_a_view(db)
        await test_conversion_under_a_view_by_makemigrations(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
