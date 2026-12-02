# Database Migrations Guide

This guide covers HyperDjango's migration system: auto-detecting schema changes,
generating migration files, applying and rolling back migrations, squashing,
reverse-engineering schemas, and writing data migrations.

For the API reference, see [migrations.md](migrations.md).

---

## Table of Contents

- [How It Works](#how-it-works)
- [Auto-Detecting Schema Changes](#auto-detecting-schema-changes)
- [Migration Operations](#migration-operations)
- [Running Migrations](#running-migrations)
- [Rollback](#rollback)
- [Migration Squashing](#migration-squashing)
- [Reverse Engineering with inspectdb](#reverse-engineering-with-inspectdb)
- [Dry-Run Mode](#dry-run-mode)
- [Data Migrations](#data-migrations)
- [Schema Snapshots](#schema-snapshots)
- [Deployment Safety](#deployment-safety)
- [Migration from Django Migrations](#migration-from-django-migrations)

---

## How It Works

HyperDjango's migration system diffs your Python model definitions against
the **live database schema**, introspected from the PostgreSQL system catalogs
through pg.zig. There is no stored model state to drift from reality: what
`makemigrations` compares against is what the database actually holds.

A migration is a **SQL file**, not Python. `makemigrations` writes the
statements the detected operations produce under `-- UP`, and the reverse of
each one under `-- DOWN`, so a migration can be read, edited, reviewed and
applied by `psql` as well as by `hyper migrate`. Applied migrations are recorded
by name in the `hyper_migrations` table.

Key principles:

- **Live introspection**: models are compared to the actual database, which
  also catches drift from manual SQL changes (`hyper db verify`).
- **Every operation has a reverse**: each operation class produces both
  `up_sql()` and `down_sql()`; `hyper rollback` runs the `-- DOWN` section.
- **One transaction per migration**: a migration's statements and its
  `hyper_migrations` row commit together, or not at all (see
  [Non-atomic migrations](#non-atomic-migrations) for the exception).
- **Deployment safety analysis**: `makemigrations` prints a warning for every
  operation that rewrites or locks a table, sized by the table's row estimate.
- **Refused, not guessed**: a difference only an operator can decide (rows that
  would not convert, an undeclared rename) is refused by name before any file
  is written.

`hyper setup` and `makemigrations` read the same model definitions: `hyper setup`
creates and additively repairs tables directly (development, tests, a fresh
database); migration files are the reviewed, ordered history a production
database is moved through.

---

## Auto-Detecting Schema Changes

Generate a migration by comparing your models to the live database. Pass
`--app` so the models are imported and registered:

```bash
uv run hyper makemigrations --app app:app --name add_product_fields
uv run hyper makemigrations --app app:app --dry-run   # print the operations and SQL, write nothing
```

The system detects:

- New models (tables to create, in foreign-key order) and removed models
- New and removed columns, and columns renamed with `Field(renamed_from="old")`
- Type changes, converted row by row (`AlterColumnType ... USING`)
- Nullability and default changes
- Declared indexes, unique and check constraints, foreign keys and their
  `ON DELETE` action
- Many-to-many junction tables, declared triggers (`Meta.triggers`), table and
  column comments, and storage parameters (`Meta.storage`)

The command lists each operation by its description, then the safety warnings,
then the file it wrote:

```
Operations (3):
  - Add column products.description (TEXT)
  - Add column products.sku (TEXT)
  - Create index idx_products_sku on products(sku)
Created migration 0003_add_product_fields_20260214_120355.sql (3 operations)
```

With nothing to do it prints `No changes detected`. When the diff contains a
change only an operator can decide, the command exits non-zero with
`MigrationRefused`, naming each table and column and why, and writes no file.

### Model-to-SQL Type Mapping

| Python Type                    | PostgreSQL Type                               |
| ------------------------------ | --------------------------------------------- |
| `int`                          | `INTEGER`                                     |
| `str`                          | `TEXT` (a `max_length` adds a length `CHECK`) |
| `float`                        | `DOUBLE PRECISION`                            |
| `Decimal`                      | `NUMERIC`, `NUMERIC(p, s)` with `max_digits`  |
| `bool`                         | `BOOLEAN`                                     |
| `date`                         | `DATE`                                        |
| `datetime`                     | `TIMESTAMPTZ`                                 |
| `time`                         | `TIME`                                        |
| `timedelta`                    | `INTERVAL`                                    |
| `bytes`                        | `BYTEA`                                       |
| `uuid.UUID`                    | `UUID`                                        |
| `dict`, `list`, `tuple`, `set` | `JSONB`                                       |

A native PostgreSQL array or any other explicit type is asked for by name:
`Field(db_type="integer[]")`.

---

## Migration Operations

The diff is a list of operation objects from `hyperdjango.migrations`. Each one
renders its forward and reverse SQL; the migration file is those statements.
The common ones:

| Operation             | Emitted when                                   | Forward SQL                                         | Reverse SQL                          |
| --------------------- | ---------------------------------------------- | --------------------------------------------------- | ------------------------------------ |
| `CreateTable`         | a model has no table                           | `CREATE TABLE IF NOT EXISTS ...`                    | `DROP TABLE IF EXISTS ... CASCADE`   |
| `DropTable`           | a table no model declares                      | `DROP TABLE IF EXISTS ... CASCADE`                  | the stored `CREATE TABLE`            |
| `AddColumn`           | a field has no column                          | `ALTER TABLE ... ADD COLUMN ...`                    | `ALTER TABLE ... DROP COLUMN ...`    |
| `DropColumn`          | a column no field declares                     | `ALTER TABLE ... DROP COLUMN ...`                   | `ADD COLUMN` with the old type       |
| `RenameColumn`        | `Field(renamed_from="old")`                    | `ALTER TABLE ... RENAME COLUMN old TO new`          | the rename back                      |
| `AlterColumnType`     | the declared type changed                      | `ALTER COLUMN ... TYPE ... USING <conversion>`      | the conversion back to the old type  |
| `AlterColumnNullable` | `NOT NULL` added or removed                    | `SET NOT NULL` / `DROP NOT NULL`                    | the opposite                         |
| `AlterColumnDefault`  | the default changed                            | `SET DEFAULT ...` / `DROP DEFAULT`                  | the old default                      |
| `CreateIndex`         | a declared index is missing                    | `CREATE [UNIQUE] INDEX [CONCURRENTLY] ...`          | `DROP INDEX IF EXISTS ...`           |
| `DropIndex`           | an index no model declares                     | `DROP INDEX IF EXISTS ...`                          | the stored index definition          |
| `AddForeignKey`       | a foreign key is missing or its action changed | `ADD CONSTRAINT ... NOT VALID`, then `VALIDATE`     | `DROP CONSTRAINT IF EXISTS ...`      |
| `AddCheckConstraint`  | a declared check is missing                    | `ADD CONSTRAINT ... CHECK (...)`                    | `DROP CONSTRAINT IF EXISTS ...`      |
| `RunSQL`              | written by hand                                | your forward SQL                                    | your reverse SQL                     |

The operations are dataclasses, so the SQL a change will produce can be read
without a database:

```python
from hyperdjango.migrations import AddColumn, AlterColumnType, CreateIndex

ops = [
    AddColumn(table="products", column="sku", type_sql="TEXT", nullable=True),
    AlterColumnType(
        table="products", column="price", old_type="NUMERIC", new_type="NUMERIC(10, 2)"
    ),
    CreateIndex(table="products", name="idx_products_sku", columns=["sku"]),
]
for op in ops:
    print(op.description())
    print("  up:  ", op.up_sql())
    print("  down:", op.down_sql())
```

`AddForeignKey` adds the key `NOT VALID` first (a brief lock; every later write
is checked) and validates the existing rows second, under a lock that lets
writes continue. `AlterColumnType` converts with the platform's one conversion
table (`column_conversion`), so a generated migration and `hyper setup`'s repair
convert a column identically.

The full operation list and the diff rules are in the API reference,
[migrations.md](migrations.md#operations).

---

## Running Migrations

Apply all pending migrations, in file-name order:

```bash
uv run hyper migrate
```

```
  Applied: 0001_initial
  Applied: 0002_add_users
  Applied: 0003_add_product_fields
3 migration(s) applied.
```

With nothing pending the command prints `No pending migrations.` `migrate`
holds a PostgreSQL advisory lock for the run, so two concurrent `migrate`
processes do not interleave: the second fails with
`Another migration is in progress`.

Each migration runs in one transaction with its `hyper_migrations` row. A
failing statement rolls the whole migration back and the command reports
`Migration <name> failed: ... Database has been rolled back to pre-migration
state.`

### Show Migration Status

```bash
uv run hyper showmigrations
```

```
  [X] 0001_initial_20260210_090000
  [X] 0002_add_users_20260212_101500
  [ ] 0003_add_product_fields_20260214_120355
```

### Mark a migration applied

When a change was applied by hand, record it without executing any SQL.
`--fake` takes the migration name:

```bash
uv run hyper migrate --fake 0003_add_product_fields_20260214_120355
```

### Verify Schema

Check that the models match the live database without changing anything:

```bash
uv run hyper db verify --app app:app
```

On a match it prints `Schema matches models. No drift detected.`; otherwise it
lists every operation a migration would need, one description per line:

```
Schema drift detected (2 issues):
  - Drop column products.temp_flag
  - Change products.price from NUMERIC to NUMERIC(10, 2)
```

---

## Rollback

`hyper rollback` runs a migration's `-- DOWN` section and removes its
`hyper_migrations` row, in one transaction. With no argument it rolls back the
most recent migration:

```bash
uv run hyper rollback
```

`--target` rolls back every migration applied after the named one (the target
itself stays applied):

```bash
uv run hyper rollback --target 0002_add_users_20260212_101500
```

```
  Rolled back: 0003_add_product_fields_20260214_120355
1 migration(s) rolled back.
```

A migration whose file is gone, or whose file has no `-- DOWN` statements, is
refused (`Cannot rollback <name>: migration file not found` /
`no DOWN statements`) rather than skipped.

### How Reversibility Works

Every operation writes its reverse into the file when the migration is
generated, in reverse order under `-- DOWN`:

```sql
-- UP
-- Add column products.sku (TEXT)
ALTER TABLE "products" ADD COLUMN "sku" TEXT;

-- Create index idx_products_sku on products(sku)
CREATE INDEX "idx_products_sku" ON "products" ("sku");

-- DOWN
-- Reverse: Create index idx_products_sku on products(sku)
DROP INDEX IF EXISTS "idx_products_sku";

-- Reverse: Add column products.sku (TEXT)
ALTER TABLE "products" DROP COLUMN IF EXISTS "sku";
```

A reverse brings the schema back, not dropped data: rolling back a
`DropColumn` re-adds the column empty.

---

## Migration Squashing

Squashing is a programmatic operation on `MigrationEngine` (there is no CLI
flag). It snapshots the live schema, writes one `squashed_initial` migration
that builds the present tables from scratch, deletes the squashed files and
replaces their `hyper_migrations` rows with the new one:

```python
from hyperdjango.migrations import MigrationEngine


async def squash(db):
    engine = MigrationEngine("migrations")
    result = await engine.squash(db, up_to="0010_add_search_20260301_120000")
    print(result["message"])
```

At least two applied migrations are required. See
[migrations.md](migrations.md#migration-squashing) for the result keys.

---

## Reverse Engineering with inspectdb

Generate HyperDjango model definitions from an existing database:

```bash
uv run hyper inspectdb
```

Output:

```python
from hyperdjango import Model, Field
from decimal import Decimal
from datetime import datetime


class Product(Model):
    class Meta:
        table = "products"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    description: str = Field(default="")
    price: Decimal = Field()
    stock: int = Field(default=0)
    is_active: bool = Field(default=True)
    created_at: datetime = Field()
```

### Inspecting Specific Tables

`--table` takes one or more table names:

```bash
uv run hyper inspectdb --table products orders
```

The generated code includes:

- Correct Python type annotations from PostgreSQL types
- `primary_key=True` for PK columns
- `auto=True` for `SERIAL`/`BIGSERIAL` columns
- `max_length` for `VARCHAR(n)` columns
- `default` values where detected
- `foreign_key` references
- `nullable=True` where `NOT NULL` is absent
- Unique constraints noted in comments

---

## Dry-Run Mode

Preview without changing anything, at either end:

```bash
uv run hyper makemigrations --app app:app --dry-run   # the operations and SQL a new migration would hold
uv run hyper migrate --dry-run                        # each pending migration's UP statements
```

`migrate --dry-run` takes no lock and writes nothing, including
`hyper_migrations`. For a complete script a DBA can review or apply with
`psql` — no database connection needed — use `MigrationEngine.generate_sql()`
([Offline SQL Generation](migrations.md#offline-sql-generation)).

---

## Data Migrations

A migration file is SQL, so a data step is SQL in the file. Generate the schema
change, then edit the file: the statements between `-- UP` and `-- DOWN` run in
order, in one transaction. The usual shape for a new required column is add
nullable, backfill, then tighten:

```sql
-- Migration 0004: add_product_slug
-- Operations: 3

-- UP
ALTER TABLE "products" ADD COLUMN "slug" TEXT;

UPDATE "products"
   SET "slug" = lower(regexp_replace("name", '[^a-zA-Z0-9]+', '-', 'g'))
 WHERE "slug" IS NULL;

ALTER TABLE "products" ALTER COLUMN "slug" SET NOT NULL;
CREATE UNIQUE INDEX "idx_products_slug" ON "products" ("slug");

-- DOWN
DROP INDEX IF EXISTS "idx_products_slug";
ALTER TABLE "products" DROP COLUMN IF EXISTS "slug";
```

Dollar-quoted bodies (`$$ ... $$`) and multi-line string literals are kept
whole; a `;` inside them does not end the statement.

To build such a step in code, `RunSQL(forward=..., reverse=...)` is the
operation for hand-written SQL; both directions are required.

### Non-atomic migrations

PostgreSQL refuses `CREATE INDEX CONCURRENTLY` inside a transaction. A
migration containing a `CONCURRENTLY` statement, or with the header line
`-- hyper:atomic = false` above `-- UP`, runs each statement on its own. Such a
migration is **not** rolled back on failure: earlier statements stay applied
and the migration stays unrecorded, and the error says so. Drop any `INVALID`
index it left before re-running.

---

## Schema Snapshots

Save a snapshot of the live schema, and check the models against it:

```bash
# Save current schema to migrations/snapshots/<last-applied>_snapshot.json
uv run hyper db snapshot

# Detect drift: compare the models with the live schema
uv run hyper db verify --app app:app
```

A snapshot is JSON holding every table's columns, types, constraints and
indexes, a checksum, and the name of the last applied migration (`initial`
when none). Snapshots are useful for comparing schemas across environments
(staging against production) and for an audit trail of the shape a release
ran against.

---

## Deployment Safety

`makemigrations` prints a warning under each operation that needs care in
production, sized by the table's planner row estimate (`pg_class.reltuples`):

- **NOT NULL without a default**: `AddColumn` of a required column with no
  default names the three-step alternative (add nullable, backfill, set
  `NOT NULL`)
- **Large tables**: an `ALTER TABLE` on a table past a million rows, and a type
  change on one past 100,000, are flagged with the add-backfill-swap
  alternative
- **Index builds**: a non-concurrent `CreateIndex` on a table past 100,000
  rows suggests `CREATE INDEX CONCURRENTLY`
- **Destructive operations**: `DropTable` and `DropColumn` always warn that
  data will be lost; a dropped column beside an added one names
  `Field(renamed_from=...)` in case it is a rename

---

## Migration from Django Migrations

| Django                              | HyperDjango                                     |
| ----------------------------------- | ----------------------------------------------- |
| `python manage.py makemigrations`   | `uv run hyper makemigrations --app app:app`     |
| `python manage.py migrate`          | `uv run hyper migrate`                          |
| `python manage.py migrate app 0002` | `uv run hyper rollback --target 0002_...`       |
| `python manage.py showmigrations`   | `uv run hyper showmigrations`                   |
| `python manage.py sqlmigrate`       | read the `.sql` file, or `hyper migrate --dry-run` |
| `python manage.py inspectdb`        | `uv run hyper inspectdb`                        |
| `python manage.py squashmigrations` | `MigrationEngine.squash()`                      |
| Migration dependency graph          | Linear order by file number                     |
| `RunPython(forward, reverse)`       | SQL statements in the migration file            |
| `migrations.CreateModel`            | `CreateTable`                                   |
| `migrations.AddField`               | `AddColumn`                                     |
| `migrations.RenameField`            | `Field(renamed_from=...)` → `RenameColumn`      |
| Stored migration state              | Live DB introspection                           |

The key architectural difference is that HyperDjango diffs against the live
database rather than replaying a stored model state. Migrations always reflect
what the database holds, and manual schema changes show up in
`hyper db verify`.
