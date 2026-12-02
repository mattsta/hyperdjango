# Models & ORM

Define your data schema as Python classes. HyperDjango models map to PostgreSQL tables with a high-performance async ORM backed by the native pg.zig driver.

All ORM operations are async. Every query flows through the pg.zig native PostgreSQL driver — there is no Python-level database adapter. Queries use parameterized `$1, $2, ...` placeholders and prepared statement caching for maximum throughput.

---

## Table of Contents

- [Defining Models](#defining-models)
- [Field Types](#field-types)
- [Field Options](#field-options)
- [Relationships](#relationships)
- [QuerySet API — Methods Returning New QuerySets](#queryset-api-methods-returning-new-querysets)
- [QuerySet API — Methods That Evaluate](#queryset-api-methods-that-evaluate)
- [Field Lookups](#field-lookups)
- [Aggregation Functions](#aggregation-functions)
- [Q Objects](#q-objects)
- [F Expressions](#f-expressions)
- [Raw SQL](#raw-sql)
- [Transactions](#transactions)
- [Model Inheritance](#model-inheritance)
- [Model Mixins](#model-mixins)
- [Model Instance Methods](#model-instance-methods)
- [Composite Primary Keys](#composite-primary-keys)
- [Meta Options](#meta-options)
- [Database Functions](#database-functions)
- [Query Cache](#query-cache)
- [Model Signals](#model-signals)
- [Performance](#performance)

---

## Defining Models

```python
from hyperdjango import Model, Field


class Article(Model):
    class Meta:
        table = "articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    content: str = Field(default="")
    published: bool = Field(default=False)
    views: int = Field(default=0)
    author_id: int = Field(foreign_key=User)
```

Every model needs:

- A `Meta` inner class with `table` — the PostgreSQL table name
- At least one primary key field (usually `id: int = Field(primary_key=True, auto=True)`)
- Type-annotated fields with `Field()` descriptors

---

## Field Types

HyperDjango uses Python type annotations for field types. The ORM maps them to PostgreSQL column types:

| Python Type | PostgreSQL Type      | Example                                              |
| ----------- | -------------------- | ---------------------------------------------------- |
| `int`       | `INTEGER` / `SERIAL` | `id: int = Field(primary_key=True, auto=True)`       |
| `str`       | `TEXT`               | `name: str = Field()`                                |
| `bool`      | `BOOLEAN`            | `active: bool = Field(default=True)`                 |
| `float`     | `DOUBLE PRECISION`   | `price: float = Field(default=0.0)`                  |
| `datetime`  | `TIMESTAMPTZ`        | `created: datetime = Field(default=None)`            |
| `date`      | `DATE`               | `birthday: date = Field(default=None)`               |
| `time`      | `TIME`               | `alarm: time = Field(default=None)`                  |
| `Decimal`   | `NUMERIC`            | `amount: Decimal = Field(default=Decimal("0"))`      |
| `uuid.UUID` | `UUID`               | `ref: UUID = Field(default=None)`                    |
| `bytes`     | `BYTEA`              | `data: bytes = Field(default=b"")`                   |
| `dict`      | `JSONB`              | `meta: dict[str, str] = Field(default_factory=dict)` |
| `list`      | `JSONB`              | `tags: list[str] = Field(default_factory=list)`      |
| `tuple`, `set`, `frozenset` | `JSONB` | `pair: tuple[int, str] \| None = Field(default=None)` |

A sequence column (`list`, `tuple`, `set`, `frozenset`, bare or parameterised) is
one JSON document and reads back as what was written: a set as a set, a tuple as
a tuple, and every element through the field's own type — a `list[Decimal]`
holds Decimals, a `list[Colour]` members, a `list[float]` floats. A native
PostgreSQL array is asked for by naming its type,
`ids: set[int] = Field(db_type="integer[]")`, and reads back the same way. A
sequence over any other explicit column type (`db_type="TEXT"`) is refused when
the class is defined: nothing reads a list back out of text.

---

## Field Options

```python
Field(
    default=None,  # Python-level default value (or _MISSING for required)
    db_default=None,  # Database-level DEFAULT (literal or DatabaseDefault)
    primary_key=False,  # This is the primary key
    auto=False,  # Auto-increment (SERIAL, or BIGSERIAL with big=True)
    big=False,  # 64-bit width: BIGSERIAL auto-PK / BIGINT int/FK column
    db_type=None,  # Explicit SQL column type override (e.g. "BIGINT")
    unique=False,  # UNIQUE constraint
    index=False,  # Create an index
    foreign_key=None,  # Model class for FK (e.g., User)
    related_name=None,  # Reverse relation name
    one_to_one=False,  # OneToOneField (unique FK)
    renamed_from=None,  # The column's name in an earlier release (RENAME COLUMN)
    ge=None,  # Greater than or equal (validation)
    le=None,  # Less than or equal (validation)
    gt=None,  # Greater than (validation)
    lt=None,  # Less than (validation)
    min_length=None,  # Minimum string length
    pattern=None,  # Regex pattern validation
)
```

### `db_default` — database-evaluated defaults

`default` is applied in Python when you construct an instance; `db_default`
emits a SQL `DEFAULT` clause that **PostgreSQL** evaluates on `INSERT`. Use it
when the value should be computed by the database — including for primary keys.

```python
import uuid
from hyperdjango import DatabaseDefault
from hyperdjango.models import Model, Field


class Event(Model):
    # Server-generated UUID primary key
    id: uuid.UUID = Field(
        primary_key=True, db_default=DatabaseDefault("gen_random_uuid()")
    )
    # Literal default (quoted/escaped automatically) → DEFAULT 'pending'
    state: str = Field(db_default="pending")
    # Raw SQL expression → DEFAULT now()
    seen_at: datetime = Field(db_default=DatabaseDefault("now()"))
```

- A literal (`"pending"`, `0`, `True`) is SQL-quoted/escaped for you;
  a `DatabaseDefault("…")` is emitted verbatim as a SQL expression.
- When you `save()` an instance without setting a `db_default` column, the
  column is omitted from the `INSERT` so PostgreSQL fills it; the generated
  value (e.g. a UUID primary key) is read back via `RETURNING` and assigned to
  the instance. Passing an explicit value overrides the database default.
- A `db_default` declared on an **abstract parent** reaches the concrete
  table. So do the rest of a field's declaration — the column type override, a
  vector field's dimensions and index options, a custom field's own SQL type —
  because the DDL generator resolves the declaration down the MRO and not only
  from the concrete model's own namespace.

### `big` — 64-bit integer columns

By default an `int` column is a 32-bit `INTEGER` (and an `auto=True` primary key
is a `SERIAL`), whose identity/value ceiling is ~2.1 billion. `Field(big=True)`
widens it to 64-bit — essential for high-volume append/cursor tables and for
storing values that exceed the int32 range (e.g. H3 cell indexes, Snowflake IDs):

```python
class Event(Model):
    class Meta:
        table = "events"

    # BIGSERIAL — 64-bit auto-increment primary key
    id: int = Field(primary_key=True, auto=True, big=True)
    # BIGINT — plain 64-bit integer column
    sequence: int = Field(big=True, index=True)
```

| Field                                | Without `big`       | With `big=True` |
| ------------------------------------ | ------------------- | --------------- |
| `Field(primary_key=True, auto=True)` | `SERIAL`            | `BIGSERIAL`     |
| `Field()` on an `int` column         | `INTEGER`           | `BIGINT`        |
| `Field(foreign_key=…)`               | derived (see below) | `BIGINT`        |

`big` is additive: a plain field is byte-for-byte unchanged (`SERIAL`/`INTEGER`).

### `renamed_from` — a column renamed between releases

A model cannot be read as having renamed a column: a column gone and a column
new may be a rename, or a withdrawal beside an addition. Say which:

```python
class Incident(TimestampMixin, Model):
    class Meta:
        table = "incidents"

    id: int = Field(primary_key=True, auto=True)
    state: str = Field(default="open", renamed_from="status")
```

On a table that still has `status` and lacks `state`, `hyper setup`'s repair and
`makemigrations` both issue `ALTER TABLE incidents RENAME COLUMN status TO state`
(and rename the `incidents_status_not_null` / `_key` / `_fkey` constraint and
`idx_incidents_status` index names that came from the old column) before comparing
anything else, so the rows keep their values and an index over the column follows
it. A rename whose type also changed (`status: str` becoming `rank: int`) is the
RENAME and then the column's conversion. On a table that already has `state` the
declaration does nothing; keep it until every database has been upgraded. Without
it, setup refuses an undeclared column beside a missing one by name (whatever their
types, and naming every one when there are several) and `makemigrations` writes a
DROP + ADD with a warning (see
[Migrations](migrations.md#upgrading-a-database-an-older-release-created)).

### `db_type` — explicit column-type override

When the SQL type you want can't be expressed by the Python annotation, set it
directly with `db_type`. The override wins over annotation inference and over
`big`:

```python
class Ledger(Model):
    class Meta:
        table = "ledger"

    id: int = Field(primary_key=True, auto=True, big=True)
    # Force a specific numeric type the annotation can't express
    balance: int = Field(db_type="NUMERIC(20, 4)")
    # Postgres money, tsvector, custom domains, etc.
    amount: int = Field(db_type="money")
```

On an `auto=True` primary key, an explicit `db_type` of `BIGINT`/`BIGSERIAL`
resolves to `BIGSERIAL`; any other value is used verbatim.

### Optional / nullable annotations

A column is generated `NOT NULL` unless its annotation admits `None`. HyperDjango
resolves both the column **type** and its **nullability** from every common
optional form — a real `X | None` (PEP 604) union, `typing.Optional[X]` /
`typing.Union[X, None]`, and the **string** annotations produced by
`from __future__ import annotations` (PEP 563), e.g. `"datetime | None"`:

```python
from __future__ import annotations  # annotations are strings at runtime


class Session(Model):
    class Meta:
        table = "sessions"

    id: int = Field(primary_key=True, auto=True)
    token: str = Field()  # TEXT NOT NULL
    expires_at: datetime | None = Field()  # TIMESTAMPTZ (nullable)
    payload: dict | None = Field()  # JSONB (nullable)
```

Both the base type (`TIMESTAMPTZ`, `JSONB`, …) and the nullability are derived
from the annotation, so a model-derived schema (`hyper setup`) matches
hand-written migrations for optional columns.

### Validators in `Annotated`

A field's validator can sit in its annotation; the column is still the wrapped
type's:

```python
def org_settings(
    value: dict[str, JSONValue],
) -> dict[str, JSONValue]: ...  # refuse with ValueError, or return the normalized value


class Organization(TimestampMixin, Model):
    settings: Annotated[dict[str, JSONValue], org_settings] = Field(
        default_factory=dict
    )  # JSONB NOT NULL, validated by org_settings
    nick: Annotated[str, check_nick] | None = Field(default=None)  # TEXT, nullable
```

Every type reader (`declared_annotations` — the DDL, NOT NULL inference, the
migration extractor, REST/forms/admin) sees the type with `Annotated` removed,
wherever it sits: the whole annotation, a union member, nested, or the text of
a string annotation. The callable runs wherever the field's compiled validator
runs — construction, `save()`, `update()`, `bulk_create` and every other
writer that goes through `validate_write`.

---

## Meta.indexes

Define composite, partial, GIN, and expression indexes declaratively on the Model:

```python
from hyperdjango.models import Index


class Ticket(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "tickets"
        indexes = [
            # Composite index
            Index(fields=("tenant_id", "state_id")),
            # DESC ordering
            Index(fields=("tenant_id", "-created_at")),
            # Unique constraint
            Index(fields=("tenant_id", "ticket_number"), unique=True),
            # Partial index (WHERE clause)
            Index(fields=("tenant_id", "assignee_id"), where="is_deleted = FALSE"),
            # GIN full-text search (expression index)
            Index(
                expressions=("(to_tsvector('english', title || ' ' || description))",),
                using="gin",
                name="ix_tickets_search",
            ),
            # GIN trigram (requires pg_trgm extension)
            Index(fields=("title",), using="gin", opclasses=("gin_trgm_ops",)),
            # HNSW vector index
            Index(
                fields=("embedding",),
                using="hnsw",
                opclasses=("vector_cosine_ops",),
                params={"m": 16, "ef_construction": 64},
            ),
        ]
```

### Index Options

| Option        | Type              | Default   | Description                                                    |
| ------------- | ----------------- | --------- | -------------------------------------------------------------- |
| `fields`      | `tuple[str, ...]` | `()`      | Column names. Prefix with `-` for DESC.                        |
| `name`        | `str \| None`     | auto      | Index name. Auto: `idx_{table}_{cols}` or `uq_{table}_{cols}`. |
| `unique`      | `bool`            | `False`   | UNIQUE constraint.                                             |
| `using`       | `str`             | `"btree"` | Index type: `btree`, `gin`, `gist`, `hnsw`, `ivfflat`.         |
| `where`       | `str \| None`     | `None`    | Partial index WHERE clause (raw SQL).                          |
| `opclasses`   | `tuple[str, ...]` | `()`      | Per-column operator classes (e.g., `gin_trgm_ops`).            |
| `include`     | `tuple[str, ...]` | `()`      | INCLUDE columns (covering index).                              |
| `params`      | `dict`            | `None`    | WITH parameters (e.g., `{"m": 16}`).                           |
| `expressions` | `tuple[str, ...]` | `()`      | Raw SQL expressions for functional indexes.                    |

Index names are auto-generated as `idx_{table}_{col1}_{col2}` (or `uq_` for unique), truncated to 63 characters. Override with explicit `name=`.

`Field(index=True)` still works for simple single-column B-tree indexes. Use `Meta.indexes` for composite, partial, GIN, expression, and other advanced index types.

All indexes are created by `hyper setup` via `generate_ddl_for_model()`.

### Abstract parents contribute indexes

An abstract model's `Meta.indexes` reach every concrete model that inherits it,
the same way its fields do — inherited first, so a concrete model's own
`Meta.indexes` add to what its mixins declared rather than replacing them. A
mixin that owns a database invariant can therefore express it where the columns
are, instead of handing the application a classmethod of `CREATE INDEX` strings
to remember to call from a startup hook, which `hyper setup` would never see.

## Meta.counters

A denormalized count (a forum's post count, a post's comment count) is
declared on the model whose rows it counts, and the database keeps it:

```python
from hyperdjango.counters import CounterCache


class Post(SoftDeleteMixin, TimestampMixin, Model):
    class Meta:
        table = "posts"
        counters = (
            CounterCache(
                Forum,
                "post_count",
                fk="forum_id",
                where=Q(is_deleted=False, state="published"),
            ),
        )

    forum_id: int | None = Field(default=None, foreign_key=Forum)
```

`hyper setup` installs a row trigger on the child table that moves the
parent's column in the same statement as the child write: an insert that
matches `where` adds one to the row `fk` names, a delete that matched takes one
away, and an update of `fk` or of a column `where` reads (a soft delete, a
restore, a publish, a move to another parent) moves the count as the old and
new rows say. Every writer is covered — the ORM, a set-based `update()`, raw
SQL — and the parent row's lock keeps concurrent writers exact. Updates of any
other column never fire it (`AFTER UPDATE OF fk, <where columns>`).

`fk` must be a foreign key to the parent; `where` is a `Q` over the child's
columns with literal values (the CHECK compiler writes it into the trigger).
Never write the counted column yourself (`tests/test_no_hand_kept_counters.py`
refuses it under `services/`). `counter_drift(Parent)` lists rows whose stored
count differs from their children (written some other way);
`reconcile_counters(Parent)` puts them back — it locks the drifted rows, then
recounts, so it is exact beside live writers.

The trigger is named by its counter and its whole definition. `makemigrations`
and the schema repair `hyper setup` runs compare the live triggers with the
model's: a counter added to a model is an `AddTableTrigger` operation, one
removed is a `DropTableTrigger`, and a changed condition or foreign key is the
new trigger installed and the old one dropped in the same statement, so a
migrated database carries exactly the triggers `hyper setup` would create. A
counter added to a table that already holds children starts from the column's
current value; run `reconcile_counters(Parent)` once after it is installed.

## Meta.balances

A journal's running balance per key — what an organization owes on its
receivable, in one currency — is declared on the journal, and the database
keeps it in a model of its own, so reading it costs a few rows however long
the journal's history is:

```python
from hyperdjango.balances import BalanceCache


class ReceivableBalance(TimestampMixin, Model):
    class Meta:
        table = "receivable_balances"
        unique_together = [("org_id", "currency", "shard")]

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    currency: str = Field(max_length=3)
    shard: int = Field()
    balance: Decimal = Field(max_digits=28, decimal_places=6, default=Decimal(0))


class LedgerEntry(TimestampMixin, Model):
    class Meta:
        table = "ledger_entries"
        append_only = True
        balances = (
            BalanceCache(
                ReceivableBalance,
                key=(("party_org_id", "org_id"), ("currency", "currency")),
                where=Q(account="customer_receivable"),
            ),
        )
```

`hyper setup` installs two statement triggers on the journal, reading
transition tables: after an INSERT statement the lines it wrote that meet
`where` are summed per key (debits less credits, `side`/`amount`/`debit`/
`credit` as in `JournalBalance`) and added to the key's balance; after a DELETE
(the retention sweeper's — the only delete an append-only journal allows) they
are taken away. One upsert per statement, every writer covered (ORM, bulk,
raw SQL), and the balance commits or rolls back with the lines. A key with a
NULL is not counted. Several journals may keep one balance model, each
declaring its own `BalanceCache` into the same key.

The balance is spread over `shards` rows per key (default 16), chosen by the
writing backend, so concurrent writers of one key never wait on each other's
row lock — the read sums at most `shards` rows. The journal must be
`append_only`; the balance model needs the key's columns, an integer shard
column, an exact balance column and a unique key over the key and the shard —
each refused at class creation otherwise. `balance_drift(Model)` lists keys
whose kept balance differs from their lines; `reconcile_balances(Model)` sets
them from the lines (it locks the balance table, then sums, so it is exact
beside live writers). A balance added to a journal that already holds lines
starts empty: run `reconcile_balances(Model)` once after it is installed.

## Meta.search

`Meta.search = SearchSpec(fields=(...), weights={...}, config="english")`
declares a model's full-text document: `hyper setup` creates the GIN index
`idx_<table>_search` from its vector, and `Model.objects.search(text)` matches
and ranks with the same vector, so the query can always use the index.
`trigram=("title",)` adds a fuzzy part: a `gin_trgm_ops` index per column and
a plain-mode match on word similarity above `trigram_threshold`. See
[search.md](search.md#quick-start).

---

## Relationships

### Foreign Keys

```python
class Author(Model):
    class Meta:
        table = "authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()


class Article(Model):
    class Meta:
        table = "articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    author_id: int = Field(foreign_key=Author)


# Query across FK
articles = await Article.objects.select_related("author").all()
for article in articles:
    print(article.author.name)  # resolved via JOIN
```

The foreign-key column's SQL type is **derived from the target model's primary
key**, so it always matches: a FK to a `BIGSERIAL`/`big=True` PK becomes `BIGINT`,
a FK to a `TEXT` or `UUID` PK uses that type, and a FK to a plain `SERIAL` PK
stays `INTEGER`. Override it explicitly with `Field(foreign_key=…, big=True)` or
`Field(foreign_key=…, db_type="BIGINT")` when you need to force the width (for
example, an FK declared before its target is importable).

The key **references the target model's primary-key column, whatever it is
named**: `Field(foreign_key=HyperSession)` is `REFERENCES hyper_sessions
(session_id)`, not `(id)`. `hyper setup`, `makemigrations` and the schema
repair take that column from one place (`models.foreign_key_target`), so
they agree. `foreign_key="table.column"` references a named column instead
(it must be unique), and its column takes that column's type. A model with a
composite primary key has no one column to reference, so a key naming only
the model is refused by name (`ForeignKeyTargetError`) — name the unique
column it means.

### Many-to-Many

```python
from hyperdjango.models import ManyToManyField


class Tag(Model):
    class Meta:
        table = "tags"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()


class Article(Model):
    class Meta:
        table = "articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    tags: ClassVar = ManyToManyField("tags")


# M2M operations
await article.tags.add(tag1, tag2)
await article.tags.remove(tag1)
all_tags = await article.tags.all()
await article.tags.clear()
await article.tags.set([tag1, tag2, tag3])
count = await article.tags.count()
```

### One-to-One

Use `OneToOneField` for relationships where each row in the source table maps to exactly one row in the target table (e.g., user profiles):

```python
from hyperdjango.models import Field, Model, OneToOneField


class User(Model):
    class Meta:
        table = "users"

    id: int = Field(primary_key=True, auto=True)
    username: str = Field(unique=True)


class Profile(Model):
    class Meta:
        table = "profiles"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = OneToOneField("users", related_name="profile")
    bio: str = Field(default="")
    website: str = Field(default="")


# Query
profile = await Profile.objects.filter(user_id=user.id).first()

# With JOIN
profiles = await Profile.objects.select_related("user_id").all()
```

`OneToOneField` creates a foreign key column with a UNIQUE constraint — the database enforces that each target row is referenced at most once.

---

## QuerySet API — Methods Returning New QuerySets

These methods are chainable. They return a new `QuerySet` without hitting the database until you evaluate it (by calling `.all()`, iterating, etc.).

---

### `filter(**kwargs) -> QuerySet`

Returns a new QuerySet containing objects that match the given lookup parameters.

**Signature:**

```python
QuerySet.filter(**kwargs) -> QuerySet
```

**Parameters:**

| Parameter  | Type              | Description                                      |
| ---------- | ----------------- | ------------------------------------------------ |
| `**kwargs` | keyword arguments | Field lookups using `field__lookup=value` syntax |

**SQL generated:**

```sql
SELECT * FROM articles WHERE published = $1
```

**Example:**

```python
# Simple equality (exact is the default lookup)
published = await Article.objects.filter(published=True).all()

# With lookup operator
recent = await Article.objects.filter(views__gt=100).all()

# Multiple conditions (AND)
popular_published = await Article.objects.filter(published=True, views__gt=1000).all()

# Chaining (also AND)
same = await Article.objects.filter(published=True).filter(views__gt=1000).all()
```

**Return type:** `QuerySet`

Multiple keyword arguments are joined with `AND`. For `OR` conditions, use [Q objects](#q-objects).

---

### `exclude(**kwargs) -> QuerySet`

Returns a new QuerySet containing objects that do NOT match the given lookup parameters. The inverse of `filter()`.

**Signature:**

```python
QuerySet.exclude(**kwargs) -> QuerySet
```

**Parameters:**

| Parameter  | Type              | Description             |
| ---------- | ----------------- | ----------------------- |
| `**kwargs` | keyword arguments | Field lookups to negate |

**SQL generated:**

```sql
SELECT * FROM articles WHERE NOT (published = $1)
```

**Example:**

```python
# Exclude unpublished
visible = await Article.objects.exclude(published=False).all()

# Exclude with lookups
not_empty = await Article.objects.exclude(content__isnull=True).all()

# Chain with filter
published_with_views = (
    await Article.objects.filter(published=True).exclude(views=0).all()
)
```

**Return type:** `QuerySet`

---

### `annotate(*args, **kwargs) -> QuerySet`

Adds computed fields to each object in the QuerySet using aggregation expressions.

**Signature:**

```python
QuerySet.annotate(*args, **kwargs) -> QuerySet
```

**Parameters:**

| Parameter  | Type                 | Description                                |
| ---------- | -------------------- | ------------------------------------------ |
| `**kwargs` | expression arguments | Named annotations: `alias=Expression(...)` |

**SQL generated:**

```sql
SELECT articles.*, COUNT(comments.id) AS comment_count
FROM articles
LEFT JOIN comments ON comments.article_id = articles.id
GROUP BY articles.id
```

**Example:**

```python
from hyperdjango.expressions import Count, Sum, Avg, F

# Count related objects
articles = await Article.objects.annotate(
    comment_count=Count("comments__id"),
).all()
for article in articles:
    print(article.comment_count)  # added attribute

# Sum across relations
authors = (
    await Author.objects.annotate(
        total_views=Sum("articles__views"),
    )
    .order_by("-total_views")
    .all()
)

# Annotate + filter on the annotation
popular = (
    await Article.objects.annotate(
        comment_count=Count("comments__id"),
    )
    .filter(comment_count__gt=10)
    .all()
)

# Multiple annotations
stats = await Article.objects.annotate(
    comment_count=Count("comments__id"),
    avg_rating=Avg("ratings__score"),
).all()
```

**Return type:** `QuerySet` (each object gains the annotated attribute)

---

### `order_by(*fields) -> QuerySet`

Returns a new QuerySet ordered by the given fields.

**Signature:**

```python
QuerySet.order_by(*fields) -> QuerySet
```

**Parameters:**

| Parameter | Type  | Description                                        |
| --------- | ----- | -------------------------------------------------- |
| `*fields` | `str` | Field names. Prefix with `-` for descending order. |

**SQL generated:**

```sql
SELECT * FROM articles ORDER BY views DESC, title ASC
```

**Example:**

```python
# Ascending (default)
await Article.objects.order_by("title").all()

# Descending (prefix with -)
await Article.objects.order_by("-views").all()

# Multiple columns
await Article.objects.order_by("-published", "title").all()

# Clear default ordering (if Meta.ordering is set)
await Article.objects.order_by().all()
```

**Return type:** `QuerySet`

---

### `reverse() -> QuerySet`

Reverses the ordering of the QuerySet. Only meaningful on an ordered QuerySet.

**Signature:**

```python
QuerySet.reverse() -> QuerySet
```

**Parameters:** None.

**SQL generated:**

```sql
-- If original order was ORDER BY views DESC:
SELECT * FROM articles ORDER BY views ASC
```

**Example:**

```python
# Get the last 5 articles by date
last_five = await Article.objects.order_by("pub_date").reverse().limit(5)
```

**Return type:** `QuerySet`

---

### `distinct(*fields) -> QuerySet`

Returns a new QuerySet that uses `SELECT DISTINCT` in its SQL query. On PostgreSQL, you can pass field names to use `DISTINCT ON`.

**Signature:**

```python
QuerySet.distinct(*fields) -> QuerySet
```

**Parameters:**

| Parameter | Type  | Description                                                                            |
| --------- | ----- | -------------------------------------------------------------------------------------- |
| `*fields` | `str` | (Optional) Field names for `DISTINCT ON`. If empty, applies `DISTINCT` to all columns. |

**SQL generated:**

```sql
-- No arguments:
SELECT DISTINCT * FROM articles

-- With field arguments (PostgreSQL DISTINCT ON):
SELECT DISTINCT ON (author_id) * FROM articles ORDER BY author_id, pub_date DESC
```

**Example:**

```python
# All distinct rows
unique_articles = await Article.objects.values("author_id").distinct().all()

# DISTINCT ON — one article per author (most recent)
one_per_author = (
    await Article.objects.distinct("author_id").order_by("author_id", "-pub_date").all()
)
```

**Return type:** `QuerySet`

---

### `values(*fields) -> QuerySet`

Returns a QuerySet that returns dictionaries instead of model instances, with only the specified fields.

**Signature:**

```python
QuerySet.values(*fields) -> QuerySet
```

**Parameters:**

| Parameter | Type  | Description                                                |
| --------- | ----- | ---------------------------------------------------------- |
| `*fields` | `str` | Field names to include. If empty, all fields are included. |

**SQL generated:**

```sql
SELECT title, views FROM articles
```

**Example:**

```python
# Specific columns as dicts
titles = await Article.objects.values("title", "views").all()
# [{"title": "Hello", "views": 42}, {"title": "World", "views": 99}]

# All columns as dicts
all_dicts = await Article.objects.values().all()

# Combined with filter
published_titles = await Article.objects.filter(published=True).values("title").all()
```

**Return type:** `QuerySet` (evaluates to `list[dict[str, ...]]`)

---

### `values_list(*fields, flat=False) -> QuerySet`

Like `values()` but returns tuples instead of dictionaries. With `flat=True` and a single field, returns a flat list.

**Signature:**

```python
QuerySet.values_list(*fields, flat=False) -> QuerySet
```

**Parameters:**

| Parameter | Type   | Description                                                           |
| --------- | ------ | --------------------------------------------------------------------- |
| `*fields` | `str`  | Field names to include                                                |
| `flat`    | `bool` | If `True` and exactly one field, return flat list instead of 1-tuples |

**SQL generated:**

```sql
SELECT title, views FROM articles
```

**Example:**

```python
# Tuples
pairs = await Article.objects.values_list("title", "views").all()
# [("Hello", 42), ("World", 99)]

# Flat list of single field
all_titles = await Article.objects.values_list("title", flat=True).all()
# ["Hello", "World"]

# All IDs
all_ids = await Article.objects.values_list("id", flat=True).all()
# [1, 2, 3, ...]
```

**Return type:** `QuerySet` (evaluates to `list[tuple[...]]` or `list[T]` when `flat=True`)

---

### `none() -> QuerySet`

Returns an empty QuerySet that never hits the database. Useful as a sentinel value or base for conditional query building.

**Signature:**

```python
QuerySet.none() -> QuerySet
```

**Parameters:** None.

**SQL generated:** No SQL is executed.

**Example:**

```python
# Returns empty list, no query
empty = await Article.objects.none().all()
# []

# Useful for conditional queries
if not user.is_authenticated:
    qs = Article.objects.none()
else:
    qs = Article.objects.filter(author_id=user.id)
results = await qs.all()
```

**Return type:** `QuerySet` (always evaluates to empty)

---

### `all() -> QuerySet`

Returns a copy of the current QuerySet. Often used to evaluate the QuerySet (triggering the database query) or to get a fresh copy of the manager's base QuerySet.

**Signature:**

```python
QuerySet.all() -> QuerySet
```

**Parameters:** None.

**SQL generated:**

```sql
SELECT * FROM articles
```

**Example:**

```python
# Get all objects
articles = await Article.objects.all()

# Clone a queryset
qs = Article.objects.filter(published=True)
qs_copy = qs.all()  # independent copy
```

**Return type:** `QuerySet`

---

### `union(*other_qs, all=False) -> QuerySet`

Combines results from two or more QuerySets using SQL `UNION`. By default, removes duplicates. Pass `all=True` for `UNION ALL`.

**Signature:**

```python
QuerySet.union(*other_qs, all=False) -> QuerySet
```

**Parameters:**

| Parameter   | Type       | Description                                  |
| ----------- | ---------- | -------------------------------------------- |
| `*other_qs` | `QuerySet` | One or more QuerySets to union with          |
| `all`       | `bool`     | If `True`, use `UNION ALL` (keep duplicates) |

**SQL generated:**

```sql
(SELECT * FROM articles WHERE published = true)
UNION
(SELECT * FROM articles WHERE views > 1000)
```

**Example:**

```python
qs1 = Article.objects.filter(published=True)
qs2 = Article.objects.filter(views__gt=1000)

# UNION (deduplicates)
combined = await qs1.union(qs2).all()

# UNION ALL (keeps duplicates)
combined_all = await qs1.union(qs2, all=True).all()
```

**Return type:** `QuerySet`

Only `LIMIT`, `OFFSET`, and `ORDER BY` are allowed after `union()`. You cannot call `filter()`, `exclude()`, etc. on the result.

---

### `intersection(*other_qs) -> QuerySet`

Returns only the rows that appear in ALL of the given QuerySets using SQL `INTERSECT`.

**Signature:**

```python
QuerySet.intersection(*other_qs) -> QuerySet
```

**Parameters:**

| Parameter   | Type       | Description                             |
| ----------- | ---------- | --------------------------------------- |
| `*other_qs` | `QuerySet` | One or more QuerySets to intersect with |

**SQL generated:**

```sql
(SELECT * FROM articles WHERE published = true)
INTERSECT
(SELECT * FROM articles WHERE views > 1000)
```

**Example:**

```python
published = Article.objects.filter(published=True)
popular = Article.objects.filter(views__gt=1000)

# Only published AND popular
both = await published.intersection(popular).all()
```

**Return type:** `QuerySet`

---

### `difference(*other_qs) -> QuerySet`

Returns rows from the first QuerySet that are NOT in any of the other QuerySets, using SQL `EXCEPT`.

**Signature:**

```python
QuerySet.difference(*other_qs) -> QuerySet
```

**Parameters:**

| Parameter   | Type       | Description                       |
| ----------- | ---------- | --------------------------------- |
| `*other_qs` | `QuerySet` | One or more QuerySets to subtract |

**SQL generated:**

```sql
(SELECT * FROM articles WHERE published = true)
EXCEPT
(SELECT * FROM articles WHERE views > 1000)
```

**Example:**

```python
published = Article.objects.filter(published=True)
popular = Article.objects.filter(views__gt=1000)

# Published but NOT popular
quiet = await published.difference(popular).all()
```

**Return type:** `QuerySet`

---

### `select_related(*fields) -> QuerySet`

Returns a QuerySet that follows foreign-key relationships via `LEFT JOIN`, loading related objects in the same database query. Eliminates N+1 queries for forward FK relationships.

**Signature:**

```python
QuerySet.select_related(*fields) -> QuerySet
```

**Parameters:**

| Parameter | Type  | Description                                                  |
| --------- | ----- | ------------------------------------------------------------ |
| `*fields` | `str` | FK field names to follow. Use `__` for nested relationships. |

**SQL generated:**

```sql
SELECT articles.*, authors.id AS author__id, authors.name AS author__name
FROM articles
LEFT JOIN authors ON articles.author_id = authors.id
```

**Example:**

```python
# Single FK — resolved via LEFT JOIN
articles = await Article.objects.select_related("author").all()
for a in articles:
    print(a.author.name)  # no extra query

# Nested FK (author -> publisher)
articles = await Article.objects.select_related("author__publisher").all()
for a in articles:
    print(a.author.publisher.name)  # all from one query

# Multiple FKs
articles = await Article.objects.select_related("author", "category").all()
```

**Return type:** `QuerySet`

Use `select_related` for foreign key and one-to-one relationships (forward direction). For reverse FK and many-to-many, use `prefetch_related`.

---
### `join_related(**aliases) -> QuerySet`

The non-destructive counterpart of `select_related`: each keyword maps a new
attribute name to a foreign-key field. The related rows come back through the
same LEFT JOIN, but the FK column keeps its integer value and the related
instance is attached under the alias (or `None` when the key is NULL).

**Signature:**

```python
QuerySet.join_related(**aliases: str) -> QuerySet
```

**Example:**

```python
ticket = await (
    Ticket.objects.join_related(state="state_id", assignee="assignee_id")
    .filter(id=ticket_id)
    .first()
)
ticket.state_id  # still the int, e.g. 47
ticket.state  # the TicketState instance, from the same query
```

**Return type:** `QuerySet`

Use it when code downstream compares or filters by the FK integer
(`ticket.state_id == closed_id`, `filter(state_id=...)`), which
`select_related`'s replacement of the attribute would break. For new code that
only follows the relation, `select_related` is the default. Calling it with no
aliases returns the queryset unchanged.

---

### `prefetch_related(*lookups) -> QuerySet`

Returns a QuerySet that prefetches reverse FK and many-to-many relationships in a separate query, then joins them in Python. Prevents N+1 queries for reverse and M2M relationships.

**Signature:**

```python
QuerySet.prefetch_related(*lookups) -> QuerySet
```

**Parameters:**

| Parameter  | Type  | Description               |
| ---------- | ----- | ------------------------- |
| `*lookups` | `str` | Related names to prefetch |

**SQL generated:**

```sql
-- First query: main objects
SELECT * FROM authors
-- Second query: related objects (executed separately)
SELECT * FROM articles WHERE author_id IN ($1, $2, $3, ...)
```

**Example:**

```python
# Reverse FK — resolved via separate query
authors = await Author.objects.prefetch_related("articles").all()
for author in authors:
    print(author.articles)  # pre-loaded, no N+1

# M2M
articles = await Article.objects.prefetch_related("tags").all()
for article in articles:
    print(article.tags)  # pre-loaded

# Multiple prefetches
authors = await Author.objects.prefetch_related("articles", "reviews").all()
```

**Return type:** `QuerySet`

Unlike `select_related` (which uses JOINs), `prefetch_related` executes a separate query for each prefetch and does the joining in Python. This is more efficient for one-to-many and many-to-many relationships.

---

### `defer(*fields) -> QuerySet`

Returns a QuerySet that leaves the specified columns out of the SELECT. Useful for skipping large text or binary columns.

An unloaded column is **not** fetched on access: attribute reads are synchronous and a database round trip is not, so there is no lazy load. The instance holds a `DeferredColumn` placeholder instead, and every use of it — truthiness, comparison, arithmetic, formatting, iteration, attribute access — raises `DeferredFieldError` naming the column (its `repr()` does not raise, so logging still works). Load it explicitly with `await obj.refresh_from_db(fields=[...])`, which clears the deferral for those columns, or run the query without the narrowing.

**Signature:**

```python
QuerySet.defer(*fields) -> QuerySet
```

**Parameters:**

| Parameter | Type  | Description                                    |
| --------- | ----- | ---------------------------------------------- |
| `*fields` | `str` | Field names to exclude from the initial SELECT |

**SQL generated:**

```sql
SELECT id, title, published, views, author_id FROM articles
-- (content column omitted)
```

**Example:**

```python
from hyperdjango.query import DeferredFieldError

articles = await Article.objects.defer("content").all()
for a in articles:
    print(a.title)  # loaded
    try:
        print(a.content)  # not loaded: raises, never a stale default
    except DeferredFieldError:
        await a.refresh_from_db(fields=["content"])
        print(a.content)  # loaded now
```

**Return type:** `QuerySet`

On a narrowed instance:

- `to_dict()` omits the unloaded columns rather than reporting a value nobody read.
- `save()` writes only the loaded columns; `save(update_fields=[...])` naming an unloaded column raises `ValueError` (refresh it first).
- Under `select_related()` a name may address a joined table by its relation path: `.defer("body", "author_id__bio")`.

---

### `only(*fields) -> QuerySet`

The opposite of `defer()`. Returns a QuerySet that loads ONLY the specified columns. Every other column is unloaded and raises `DeferredFieldError` on use, exactly as with `defer()`.

**Signature:**

```python
QuerySet.only(*fields) -> QuerySet
```

**Parameters:**

| Parameter | Type  | Description                          |
| --------- | ----- | ------------------------------------ |
| `*fields` | `str` | Field names to include in the SELECT |

**SQL generated:**

```sql
SELECT id, title FROM articles
```

**Example:**

```python
articles = await Article.objects.only("id", "title").all()
for a in articles:
    print(a.title)  # loaded
    await a.refresh_from_db(fields=["content"])  # the explicit way to read content
    print(a.content)
```

**Return type:** `QuerySet`

The primary key is always included even if not specified, so the instance can still be saved, deleted and refreshed.

---

### `using(alias) -> QuerySet`

Selects which database to use for the query. For multi-database setups.

**Signature:**

```python
QuerySet.using(alias) -> QuerySet
```

**Parameters:**

| Parameter | Type  | Description                                            |
| --------- | ----- | ------------------------------------------------------ |
| `alias`   | `str` | Database alias as configured in your database settings |

**SQL generated:** Same SQL, routed to a different database connection.

**Example:**

```python
# Read from replica
articles = await Article.objects.using("replica").filter(published=True).all()

# Write to primary
await Article.objects.using("primary").create(title="New Article")
```

**Return type:** `QuerySet`

See [Multi-Database](multi-db.md) for full multi-database routing documentation.

---

### `select_for_update(nowait=False, skip_locked=False, of=()) -> QuerySet`

Locks the selected rows until the end of the transaction. Maps to PostgreSQL `SELECT ... FOR UPDATE`.

**Signature:**

```python
QuerySet.select_for_update(nowait=False, skip_locked=False, of=()) -> QuerySet
```

**Parameters:**

| Parameter     | Type              | Description                                                                              |
| ------------- | ----------------- | ---------------------------------------------------------------------------------------- |
| `nowait`      | `bool`            | If `True`, raise an error immediately if the row is already locked (`FOR UPDATE NOWAIT`) |
| `skip_locked` | `bool`            | If `True`, skip already-locked rows (`FOR UPDATE SKIP LOCKED`)                           |
| `of`          | `tuple[str, ...]` | Specific tables to lock in a multi-table query                                           |

**SQL generated:**

```sql
SELECT * FROM accounts WHERE id = $1 FOR UPDATE
-- With nowait:
SELECT * FROM accounts WHERE id = $1 FOR UPDATE NOWAIT
-- With skip_locked:
SELECT * FROM accounts WHERE id = $1 FOR UPDATE SKIP LOCKED
```

**Example:**

```python
# Basic row locking
async with db.transaction():
    account = await Account.objects.filter(id=1).select_for_update().get()
    account.balance -= 100
    await account.save()

# NOWAIT — fail immediately if locked
async with db.transaction():
    try:
        account = (
            await Account.objects.filter(id=1).select_for_update(nowait=True).get()
        )
    except DatabaseError:
        # Row is locked by another transaction
        pass

# SKIP LOCKED — process unlocked rows (job queue pattern)
async with db.transaction():
    jobs = (
        await Job.objects.filter(state="pending")
        .select_for_update(skip_locked=True)
        .limit(10)
    )
    for job in jobs:
        job.state = "processing"
        await job.save()
```

**Return type:** `QuerySet`

Must be used inside a `db.transaction()`. The lock is released when the transaction commits or rolls back.

---

### `raw(sql, params=()) -> QuerySet`

Execute raw SQL and return the results mapped to model instances. For queries that do not map to models, use `db.query()` instead.

**Signature:**

```python
Model.objects.raw(sql, params=()) -> QuerySet
```

**Parameters:**

| Parameter | Type    | Description                                   |
| --------- | ------- | --------------------------------------------- |
| `sql`     | `str`   | Raw SQL query with `$1, $2, ...` placeholders |
| `params`  | `tuple` | Parameter values                              |

**SQL generated:** The exact SQL you provide.

**Example:**

```python
# Raw query returning model instances
articles = await Article.objects.raw(
    "SELECT * FROM articles WHERE views > $1 ORDER BY views DESC", (100,)
)

# With complex SQL
articles = await Article.objects.raw(
    """
    SELECT a.*, COUNT(c.id) as comment_count
    FROM articles a
    LEFT JOIN comments c ON c.article_id = a.id
    WHERE a.published = $1
    GROUP BY a.id
    ORDER BY comment_count DESC
""",
    (True,),
)
```

**Return type:** `QuerySet` (model instances with extra attributes from raw columns)

For non-model queries, use [Raw SQL](#raw-sql) (`db.query()`).

---

## QuerySet API — Methods That Evaluate

These methods execute a database query and return results. They are terminal — you cannot chain further QuerySet methods after them.

---

### `get(**kwargs) -> Model`

Returns exactly one object matching the given lookups. Raises `DoesNotExist` if no object is found, or `MultipleObjectsReturned` if more than one object matches.

**Signature:**

```python
await QuerySet.get(**kwargs) -> Model
```

**Parameters:**

| Parameter  | Type              | Description                        |
| ---------- | ----------------- | ---------------------------------- |
| `**kwargs` | keyword arguments | Field lookups (same as `filter()`) |

**SQL generated:**

```sql
SELECT * FROM articles WHERE id = $1 LIMIT 2
```

The `LIMIT 2` is used internally to detect if more than one row matches.

**Example:**

```python
# Get by primary key
article = await Article.objects.get(id=1)

# Get by unique field
user = await User.objects.get(email="alice@example.com")

# Chained with filter
article = await Article.objects.filter(published=True).get(title="Hello World")

# Handle exceptions
from hyperdjango.models import DoesNotExist, MultipleObjectsReturned

try:
    article = await Article.objects.get(id=999)
except DoesNotExist:
    print("Not found")
except MultipleObjectsReturned:
    print("Multiple matches")
```

**Return type:** Model instance

---

### `create(**kwargs) -> Model`

Creates a new object, saves it to the database, and returns it. Equivalent to instantiating, setting fields, and calling `save()`.

**Signature:**

```python
await QuerySet.create(**kwargs) -> Model
```

**Parameters:**

| Parameter  | Type              | Description                  |
| ---------- | ----------------- | ---------------------------- |
| `**kwargs` | keyword arguments | Field names and their values |

**SQL generated:**

```sql
INSERT INTO articles (title, published, views) VALUES ($1, $2, $3) RETURNING *
```

**Example:**

```python
# Create and save in one step
article = await Article.objects.create(
    title="New Article",
    content="Body text",
    published=True,
    author_id=1,
)
print(article.id)  # auto-assigned by PostgreSQL
```

**Return type:** Model instance (with auto-generated fields populated)

---

### `get_or_create(defaults=None, **kwargs) -> tuple[Model, bool]`

Looks up an object by the given kwargs. If not found, creates it using the `defaults` dict. Returns a tuple of `(object, created)`.

The lookup must be covered by a unique key of the table: the primary key, a
`unique=True` field, a `Meta.unique_together` tuple or a unique `Index`, each
named by plain equality (`field=` or `field__exact=`). Two concurrent calls
are told apart only by the unique violation the second insert raises; with no
unique key over the lookup both would create a row. So an uncovered lookup
raises `RaceUnsafeLookupError`, naming the model and the fields, before
anything is read or written — add the unique constraint the data model
implies, or read with `select_for_update()` inside a transaction. A lookup
that passes `None` for a column is covered only by a key declared
`Unique(..., nulls_distinct=False)` (or one that does not hold that column):
PostgreSQL's default UNIQUE never refuses a row holding a NULL. The check
runs once per model and lookup shape (the field set and which fields are
`None`). `update_or_create()` follows the same rule.

**Signature:**

```python
await QuerySet.get_or_create(defaults=None, **kwargs) -> tuple[Model, bool]
```

**Parameters:**

| Parameter  | Type                       | Description                                          |
| ---------- | -------------------------- | ---------------------------------------------------- |
| `defaults` | `dict[str, ...]` or `None` | Fields to set only on creation (not used for lookup) |
| `**kwargs` | keyword arguments          | Fields used for the lookup                           |

**SQL generated:**

```sql
-- First tries:
SELECT * FROM articles WHERE title = $1 LIMIT 2
-- If not found:
INSERT INTO articles (title, content, published) VALUES ($1, $2, $3) RETURNING *
```

**Example:**

```python
# Lookup by title, create with defaults if not found
article, created = await Article.objects.get_or_create(
    title="Welcome",
    defaults={"content": "Hello world", "published": True},
)
if created:
    print("Created new article")
else:
    print("Found existing article")
```

**Return type:** `tuple[Model, bool]` — the model instance and whether it was created

---

### `update_or_create(defaults=None, **kwargs) -> tuple[Model, bool]`

Like `get_or_create()`, but if the object already exists, updates it with the `defaults` dict.

**Signature:**

```python
await QuerySet.update_or_create(defaults=None, **kwargs) -> tuple[Model, bool]
```

**Parameters:**

| Parameter  | Type                       | Description                         |
| ---------- | -------------------------- | ----------------------------------- |
| `defaults` | `dict[str, ...]` or `None` | Fields to set on creation OR update |
| `**kwargs` | keyword arguments          | Fields used for the lookup          |

**SQL generated:**

```sql
-- First tries:
SELECT * FROM articles WHERE title = $1 LIMIT 2
-- If found, updates:
UPDATE articles SET content = $1, published = $2 WHERE id = $3
-- If not found, inserts:
INSERT INTO articles (title, content, published) VALUES ($1, $2, $3) RETURNING *
```

**Example:**

```python
# Upsert pattern: create or update
article, created = await Article.objects.update_or_create(
    title="Daily Report",
    defaults={"content": "Updated content", "published": True},
)
# If "Daily Report" existed, content and published are updated
# If it didn't exist, a new article is created with all fields
```

**Return type:** `tuple[Model, bool]` — the model instance and whether it was created

---

### `bulk_create(objs, batch_size=None, ignore_conflicts=False, update_conflicts=False, update_fields=None, unique_fields=None) -> list[Model]`

Inserts multiple objects in a single SQL statement. Dramatically faster than individual `save()` calls.

**Signature:**

```python
await QuerySet.bulk_create(
    objs,
    batch_size=None,
    ignore_conflicts=False,
    update_conflicts=False,
    update_fields=None,
    unique_fields=None,
) -> list[Model]
```

**Parameters:**

| Parameter          | Type                  | Description                                                                              |
| ------------------ | --------------------- | ---------------------------------------------------------------------------------------- |
| `objs`             | `list[Model]`         | Model instances to insert                                                                |
| `batch_size`       | `int` or `None`       | Maximum number of objects per INSERT statement                                           |
| `ignore_conflicts` | `bool`                | If `True`, silently skip rows that violate unique constraints (`ON CONFLICT DO NOTHING`) |
| `update_conflicts` | `bool`                | If `True`, update existing rows on conflict (`ON CONFLICT ... DO UPDATE`)                |
| `update_fields`    | `list[str]` or `None` | Fields to update on conflict (required when `update_conflicts=True`)                     |
| `unique_fields`    | `list[str]` or `None` | Fields that define the unique constraint for conflict detection                          |

Behaviour, exactly:

- Several statements (`batch_size`, rows that differ in which columns they
  supply) run in one transaction, or in the caller's — a failure writes none of
  the batch.
- `ignore_conflicts=True`: with `unique_fields`, the instances whose rows were
  inserted are read back and marked persisted, matched by those columns; a row
  the database skipped leaves its instance unsaved. Without `unique_fields` the
  database does not say which rows it skipped, so no instance is marked.
- `update_conflicts=True` needs `unique_fields` (the conflict target) and
  `update_fields`; `updated_at` moves with them unless you name it. Every
  instance is read back as the row now stands — inserted or updated — and
  marked persisted. The key and a tenant model's `tenant_id` cannot be
  `update_fields`, and a conflict with another tenant's row is refused
  (`TenantWriteRefused`) with nothing written.
- `ignore_conflicts` and `update_conflicts` together, `update_fields` without
  `update_conflicts`, or a name that is not a column, raise `ValueError`.
- A versioned model's `bulk_create` refuses the conflict options.

**SQL generated:**

```sql
-- Basic bulk insert:
INSERT INTO articles (title, content, published) VALUES
    ($1, $2, $3),
    ($4, $5, $6),
    ($7, $8, $9)
RETURNING *

-- With ignore_conflicts:
INSERT INTO articles (title, content) VALUES ($1, $2), ($3, $4)
ON CONFLICT DO NOTHING

-- With update_conflicts:
INSERT INTO articles (title, content) VALUES ($1, $2), ($3, $4)
ON CONFLICT (title) DO UPDATE SET content = EXCLUDED.content
```

**Example:**

```python
# Insert 100 articles in one query
articles = [Article(title=f"Article {i}") for i in range(100)]
created = await Article.objects.bulk_create(articles)

# With batch_size (split into smaller INSERTs)
articles = [Article(title=f"Article {i}") for i in range(10000)]
await Article.objects.bulk_create(articles, batch_size=1000)

# Ignore duplicates
await Article.objects.bulk_create(
    [Article(title="Unique Title", content="body")],
    ignore_conflicts=True,
)

# Upsert pattern
await Article.objects.bulk_create(
    [Article(title="Daily Report", content="Updated body")],
    update_conflicts=True,
    update_fields=["content"],
    unique_fields=["title"],
)
```

**Return type:** `list[Model]`

For truly massive inserts (100K+ rows), use the native COPY protocol via `db.copy_in()` which achieves 536K rows/sec.

---
### `bulk_create_validated(data, *, raise_on_error=True) -> list[Model]`

Validates a list of dicts in one native batch call (required fields, declared
types, compiled constraints) and inserts the accepted rows with one
`bulk_create`. Rows are hydrated without re-running the per-field validators,
which is where the time goes; a model with custom validators, a
`model_post_init` hook, a nested model field, a field alias or a non-ignore
`extra` mode is built with full construction instead.

```python
rows = [
    {"title": "First", "content": "..."},
    {"title": "Second", "content": "..."},
]
created = await Article.objects.bulk_create_validated(rows)

# Keep the valid rows, drop the rest
created = await Article.objects.bulk_create_validated(rows, raise_on_error=False)
```

With `raise_on_error=True` (the default) the first invalid row raises
`ValueError("Validation error in row <i>: ...")` and nothing is inserted; with
`False` invalid rows are skipped and only the valid instances are returned. An
empty list returns `[]` without a query.

**Return type:** `list[Model]`

---

### `bulk_update(objs, fields, batch_size=None) -> int`

Updates specific fields on multiple objects in a single query.

**Signature:**

```python
await QuerySet.bulk_update(objs, fields, batch_size=None) -> int
```

**Parameters:**

| Parameter    | Type            | Description                                    |
| ------------ | --------------- | ---------------------------------------------- |
| `objs`       | `list[Model]`   | Model instances with updated values            |
| `fields`     | `list[str]`     | Field names to update                          |
| `batch_size` | `int` or `None` | Maximum number of objects per UPDATE statement |

**SQL generated:**

```sql
UPDATE articles SET views = CASE
    WHEN id = $1 THEN $2
    WHEN id = $3 THEN $4
END
WHERE id IN ($1, $3)
```

**Example:**

```python
# Fetch, modify, bulk update
articles = await Article.objects.filter(published=True).all()
for article in articles:
    article.views += 1

count = await Article.objects.bulk_update(articles, ["views"])
print(f"Updated {count} articles")

# With batch_size
await Article.objects.bulk_update(articles, ["views", "title"], batch_size=500)
```

**Return type:** `int` (number of rows updated)

The primary key field cannot be updated. All objects must have their primary key set.

---

### `count() -> int`

Returns the number of rows matching the query. More efficient than `len(await qs.all())` because it uses `SELECT COUNT(*)`.

**Signature:**

```python
await QuerySet.count() -> int
```

**Parameters:** None.

**SQL generated:**

```sql
SELECT COUNT(*) FROM articles WHERE published = $1
```

**Example:**

```python
# Total count
total = await Article.objects.count()

# Filtered count
published_count = await Article.objects.filter(published=True).count()
```

**Return type:** `int`

---

### `in_bulk(id_list=None, field_name="pk") -> dict[..., Model]`

Returns a dictionary mapping a key column's values to this queryset's results.

**Signature:**

```python
await QuerySet.in_bulk(id_list=None, field_name="pk") -> dict[..., Model]
```

**Parameters:**

| Parameter    | Type             | Description                                                                        |
| ------------ | ---------------- | ---------------------------------------------------------------------------------- |
| `id_list`    | `list` or `None` | Values to look up. If `None`, returns every row the queryset matches.              |
| `field_name` | `str`            | Column to key by. Must be the primary key or a `unique` column, else `ValueError`. |

The key must identify a row on its own: keying by a non-unique column would silently collapse rows that share a value, so it is rejected up front. A composite primary key cannot be used as the key — pass a single unique column instead.

The values are whatever the queryset yields. After `values()` they are dicts, after `values_list()` tuples, otherwise model instances. If a `values()` / `only()` narrowing did not include the key column it is selected anyway (a row cannot be keyed by a column that was never fetched) and then stripped back out of `values()` / `values_list()` rows, so the caller still gets the shape they asked for.

**SQL generated:**

```sql
SELECT * FROM articles WHERE id = ANY($1)
```

**Example:**

```python
# Get multiple articles by ID, as a dict
articles_by_id = await Article.objects.in_bulk([1, 2, 3])
# {1: <Article id=1>, 2: <Article id=2>, 3: <Article id=3>}

article = articles_by_id[2]

# By a different unique field
users_by_email = await User.objects.in_bulk(
    ["alice@example.com", "bob@example.com"],
    field_name="email",
)

# Narrowed querysets keep their shape
labels_by_id = await Article.objects.values("title").in_bulk([1, 2])
# {1: {"title": "..."}, 2: {"title": "..."}}
```

**Return type:** `dict[key_type, Model | dict | tuple]`

---

### `aiterator(chunk_size=2000) -> AsyncIterator[Model]`

Returns an async iterator that streams results from a PostgreSQL server-side cursor, keeping memory usage constant for large result sets.

**Signature:**

```python
QuerySet.aiterator(chunk_size=2000) -> AsyncIterator[Model]
```

**Parameters:**

| Parameter    | Type  | Description                                             |
| ------------ | ----- | ------------------------------------------------------- |
| `chunk_size` | `int` | Rows fetched per round-trip. Must be strictly positive. |

**SQL generated:**

```sql
DECLARE hyper_sc_<id> CURSOR FOR SELECT * FROM articles
FETCH FORWARD 2000 FROM hyper_sc_<id>
```

The query executes **once**; each page is an O(1) `FETCH` against a cursor that holds its position in that single result set. Rows can therefore never be duplicated or skipped between chunks — which repeated `OFFSET` queries allow whenever the query has no total ordering, since the database is free to return rows in a different physical order on each execution.

The cursor pins one pool connection for the lifetime of the iteration and is always closed, including when the consumer abandons the iterator early.

`chunk_size <= 0` raises `ValueError("Chunk size must be strictly positive.")`.

**Example:**

```python
# Process millions of rows without loading all into memory
async for article in Article.objects.filter(published=True).aiterator(chunk_size=500):
    process(article)

# values() / values_list() stream in their own shape
async for title in Article.objects.values_list("title", flat=True).aiterator():
    index(title)
```

**Return type:** `AsyncIterator[Model]`

---

### `latest(*fields) -> Model`

Returns the latest object by the given date/time field(s). Raises `DoesNotExist` if the QuerySet is empty.

**Signature:**

```python
await QuerySet.latest(*fields) -> Model
```

**Parameters:**

| Parameter | Type  | Description                                                             |
| --------- | ----- | ----------------------------------------------------------------------- |
| `*fields` | `str` | Field names to order by (descending). If omitted, uses `Meta.ordering`. |

**SQL generated:**

```sql
SELECT * FROM articles ORDER BY pub_date DESC LIMIT 1
```

**Example:**

```python
# Latest by explicit field
latest_article = await Article.objects.latest("pub_date")

# Latest using Meta.ordering (if ordering = ["-pub_date"])
latest_article = await Article.objects.latest()

# Latest within a filtered set
latest_published = await Article.objects.filter(published=True).latest("pub_date")
```

**Return type:** Model instance

---

### `earliest(*fields) -> Model`

Returns the earliest (oldest) object by the given date/time field(s). Raises `DoesNotExist` if the QuerySet is empty.

**Signature:**

```python
await QuerySet.earliest(*fields) -> Model
```

**Parameters:**

| Parameter | Type  | Description                                                            |
| --------- | ----- | ---------------------------------------------------------------------- |
| `*fields` | `str` | Field names to order by (ascending). If omitted, uses `Meta.ordering`. |

**SQL generated:**

```sql
SELECT * FROM articles ORDER BY pub_date ASC LIMIT 1
```

**Example:**

```python
# Earliest by explicit field
first_article = await Article.objects.earliest("pub_date")

# First user ever created
first_user = await User.objects.earliest("id")
```

**Return type:** Model instance

---

### `first() -> Model | None`

Returns the first object of the QuerySet, or `None` if the QuerySet is empty. Does not raise an exception.

**Signature:**

```python
await QuerySet.first() -> Model | None
```

**Parameters:** None.

**SQL generated:**

```sql
SELECT * FROM articles ORDER BY id ASC LIMIT 1
```

**Example:**

```python
# First by primary key
article = await Article.objects.first()
if article:
    print(article.title)

# First by custom ordering
newest = await Article.objects.order_by("-pub_date").first()
```

**Return type:** `Model | None`

---

### `last() -> Model | None`

Returns the last object of the QuerySet, or `None` if the QuerySet is empty. Reverses the ordering and takes the first result.

**Signature:**

```python
await QuerySet.last() -> Model | None
```

**Parameters:** None.

**SQL generated:**

```sql
SELECT * FROM articles ORDER BY id DESC LIMIT 1
```

**Example:**

```python
# Last by primary key
article = await Article.objects.last()

# Last within ordered set
oldest = await Article.objects.order_by("-pub_date").last()
```

**Return type:** `Model | None`

---

### `aggregate(**kwargs) -> dict[str, ...]`

Returns a dictionary of aggregate values computed over the QuerySet. Unlike `annotate()`, this returns a single dict, not a QuerySet.

**Signature:**

```python
await QuerySet.aggregate(**kwargs) -> dict[str, ...]
```

**Parameters:**

| Parameter  | Type                 | Description                                        |
| ---------- | -------------------- | -------------------------------------------------- |
| `**kwargs` | expression arguments | Named aggregations: `alias=AggregateFunc("field")` |

**SQL generated:**

```sql
SELECT COUNT(id) AS total, AVG(views) AS avg_views, MAX(views) AS max_views
FROM articles
```

**Example:**

```python
# The ORM query primitives (F, Q, and the aggregates) are re-exported from
# hyperdjango.models, so a query can import everything from one place:
from hyperdjango.models import Count, Sum, Avg, Max, Min, StdDev, Variance
# (They also live in hyperdjango.expressions, their source module.)

# Single aggregate
result = await Article.objects.aggregate(total=Count("id"))
# {"total": 150}

# Multiple aggregates
stats = await Article.objects.aggregate(
    total=Count("id"),
    avg_views=Avg("views"),
    max_views=Max("views"),
    min_views=Min("views"),
    total_views=Sum("views"),
)
# {"total": 150, "avg_views": 42.5, "max_views": 1000, "min_views": 0, "total_views": 6375}

# Filtered aggregate
stats = await Article.objects.filter(published=True).aggregate(
    count=Count("id"),
    avg_views=Avg("views"),
)
```

**Return type:** `dict[str, int | float | Decimal | None]`

---

### `exists() -> bool`

Returns `True` if the QuerySet contains any results. More efficient than `count() > 0` because it uses `SELECT 1 ... LIMIT 1`.

**Signature:**

```python
await QuerySet.exists() -> bool
```

**Parameters:** None.

**SQL generated:**

```sql
SELECT 1 FROM articles WHERE published = $1 LIMIT 1
```

**Example:**

```python
# Check existence
has_published = await Article.objects.filter(published=True).exists()
if has_published:
    print("There are published articles")

# More efficient than:
# if await Article.objects.filter(published=True).count() > 0:
```

**Return type:** `bool`

---

### `contains(obj) -> bool`

Returns `True` if the QuerySet contains the given object.

**Signature:**

```python
await QuerySet.contains(obj) -> bool
```

**Parameters:**

| Parameter | Type    | Description                   |
| --------- | ------- | ----------------------------- |
| `obj`     | `Model` | A model instance to check for |

**SQL generated:**

```sql
SELECT 1 FROM articles WHERE id = $1 AND published = $2 LIMIT 1
```

**Example:**

```python
article = await Article.objects.get(id=1)
is_published = await Article.objects.filter(published=True).contains(article)
```

**Return type:** `bool`

---

### `update(**kwargs) -> int`

Updates all rows matched by the QuerySet and returns the number of rows affected. Does not call `save()` or trigger signals.

**Signature:**

```python
await QuerySet.update(**kwargs) -> int
```

**Parameters:**

| Parameter  | Type              | Description                                               |
| ---------- | ----------------- | --------------------------------------------------------- |
| `**kwargs` | keyword arguments | Field names and their new values. Supports F expressions. |

**SQL generated:**

```sql
UPDATE articles SET published = $1 WHERE views > $2
```

**Example:**

```python
# Publish all articles with enough views
count = await Article.objects.filter(views__gt=100).update(published=True)
print(f"Published {count} articles")

# Atomic increment with F expression
from hyperdjango.expressions import F

await Article.objects.filter(id=1).update(views=F("views") + 1)

# Bulk update multiple fields
await Article.objects.filter(archived=True).update(published=False, views=0)
```

**Return type:** `int` (number of rows updated)

This is a SQL-level update. It does NOT call model `save()`, does NOT trigger `pre_save`/`post_save` signals, and does NOT run model validation. For those, use individual `save()` calls.

---

### `delete() -> tuple[int, dict[str, int]]`

Deletes all rows matched by the QuerySet and returns the count of deleted objects (including cascaded deletes).

**Signature:**

```python
await QuerySet.delete() -> tuple[int, dict[str, int]]
```

**Parameters:** None.

**SQL generated:**

```sql
DELETE FROM articles WHERE published = $1
```

**Example:**

```python
# Delete unpublished articles
count, details = await Article.objects.filter(published=False).delete()
print(f"Deleted {count} objects")
# details: {"articles": 5, "comments": 23}  (includes cascaded deletes)

# Delete all (be careful!)
count, details = await Article.objects.all().delete()
```

**Return type:** `tuple[int, dict[str, int]]` — total count and per-table breakdown

This triggers `pre_delete` and `post_delete` signals. For bulk deletion without signals, use raw SQL.

---

### `explain(analyze=False, verbose=False, costs=True, buffers=False, format="text") -> str`

Returns the PostgreSQL query execution plan for the QuerySet.

**Signature:**

```python
await QuerySet.explain(
    analyze=False,
    verbose=False,
    costs=True,
    buffers=False,
    format="text",
) -> str
```

**Parameters:**

| Parameter | Type   | Description                                                         |
| --------- | ------ | ------------------------------------------------------------------- |
| `analyze` | `bool` | If `True`, actually executes the query and reports real timing data |
| `verbose` | `bool` | If `True`, show additional detail for each plan node                |
| `costs`   | `bool` | If `True`, show estimated startup and total costs (default)         |
| `buffers` | `bool` | If `True`, show buffer usage information (requires `analyze=True`)  |
| `format`  | `str`  | Output format: `"text"`, `"json"`, `"xml"`, or `"yaml"`             |

**SQL generated:**

```sql
EXPLAIN SELECT * FROM articles WHERE published = $1

-- With analyze:
EXPLAIN (ANALYZE) SELECT * FROM articles WHERE published = $1

-- Full options:
EXPLAIN (ANALYZE, VERBOSE, BUFFERS, FORMAT JSON) SELECT * FROM articles WHERE published = $1
```

**Example:**

```python
# Basic plan (estimated costs, no execution)
plan = await Article.objects.filter(published=True).explain()
print(plan)
# Seq Scan on articles  (cost=0.00..12.50 rows=100 width=256)
#   Filter: (published = true)

# Analyzed plan (actually executes the query)
plan = await Article.objects.filter(published=True).explain(analyze=True)
print(plan)
# Seq Scan on articles  (cost=0.00..12.50 rows=100 width=256) (actual time=0.015..0.032 rows=75 loops=1)
#   Filter: (published = true)
#   Rows Removed by Filter: 25
# Planning Time: 0.052 ms
# Execution Time: 0.048 ms

# JSON format for programmatic use
plan_json = await Article.objects.filter(published=True).explain(format="json")
```

**Return type:** `str`

Use `explain(analyze=True)` to see real execution times. Without `analyze`, PostgreSQL only estimates costs without executing the query.

---

## Limiting

```python
# First N results
await Article.objects.limit(10)

# Offset + limit (pagination)
await Article.objects.offset(20).limit(10)
```

These map to SQL `LIMIT` and `OFFSET`. For proper pagination with page objects, see [Pagination](pagination.md).

---

## Field Lookups

Field lookups are specified as keyword arguments to `filter()`, `exclude()`, and `get()`. The syntax is `field__lookup=value`. If no lookup is specified, `exact` is assumed.

### String Lookups

---

#### `exact`

Exact match. This is the default lookup when no lookup type is specified.

```python
await Article.objects.filter(id__exact=1).all()
# Shorthand (exact is default):
await Article.objects.filter(id=1).all()
```

**SQL:** `WHERE id = $1`

---

#### `iexact`

Case-insensitive exact match.

```python
await User.objects.filter(username__iexact="Alice").all()
```

**SQL:** `WHERE UPPER(username) = UPPER($1)` (or `WHERE username ILIKE $1`)

---

#### `contains`

Case-sensitive containment test.

```python
await Article.objects.filter(title__contains="Django").all()
```

**SQL:** `WHERE title LIKE '%' || $1 || '%'`

---

#### `icontains`

Case-insensitive containment test.

```python
await Article.objects.filter(title__icontains="django").all()
```

**SQL:** `WHERE title ILIKE '%' || $1 || '%'`

---

#### `startswith`

Case-sensitive starts-with.

```python
await Article.objects.filter(title__startswith="How").all()
```

**SQL:** `WHERE title LIKE $1 || '%'`

---

#### `istartswith`

Case-insensitive starts-with.

```python
await Article.objects.filter(title__istartswith="how").all()
```

**SQL:** `WHERE title ILIKE $1 || '%'`

---

#### `endswith`

Case-sensitive ends-with.

```python
await Article.objects.filter(title__endswith="?").all()
```

**SQL:** `WHERE title LIKE '%' || $1`

---

#### `iendswith`

Case-insensitive ends-with.

```python
await Article.objects.filter(title__iendswith="?").all()
```

**SQL:** `WHERE title ILIKE '%' || $1`

---

#### `regex`

Case-sensitive regular expression match (PostgreSQL `~` operator).

```python
await Article.objects.filter(title__regex=r"^\d+").all()
```

**SQL:** `WHERE title ~ $1`

---

#### `iregex`

Case-insensitive regular expression match (PostgreSQL `~*` operator).

```python
await Article.objects.filter(title__iregex=r"^how").all()
```

**SQL:** `WHERE title ~* $1`

---

### Comparison Lookups

---

#### `gt`

Greater than.

```python
await Article.objects.filter(views__gt=100).all()
```

**SQL:** `WHERE views > $1`

---

#### `gte`

Greater than or equal to.

```python
await Article.objects.filter(views__gte=100).all()
```

**SQL:** `WHERE views >= $1`

---

#### `lt`

Less than.

```python
await Article.objects.filter(views__lt=10).all()
```

**SQL:** `WHERE views < $1`

---

#### `lte`

Less than or equal to.

```python
await Article.objects.filter(views__lte=10).all()
```

**SQL:** `WHERE views <= $1`

---

#### `in`

In a given iterable (list, tuple, or subquery).

```python
# List of values
await Article.objects.filter(id__in=[1, 2, 3]).all()

# Subquery
published_author_ids = Article.objects.filter(published=True).values_list(
    "author_id", flat=True
)
await Author.objects.filter(id__in=published_author_ids).all()
```

**SQL:** `WHERE id IN ($1, $2, $3)`

---

#### `range`

Inclusive range (maps to `BETWEEN`).

```python
import datetime

await Article.objects.filter(views__range=(10, 100)).all()

await Article.objects.filter(
    pub_date__range=(datetime.date(2024, 1, 1), datetime.date(2024, 12, 31))
).all()
```

**SQL:** `WHERE views BETWEEN $1 AND $2`

---

#### `isnull`

Is NULL / IS NOT NULL.

```python
# NULL check
await Article.objects.filter(content__isnull=True).all()

# NOT NULL check
await Article.objects.filter(content__isnull=False).all()
```

**SQL:** `WHERE content IS NULL` / `WHERE content IS NOT NULL`

---

### Date/Time Lookups

These lookups extract components from date, datetime, and time fields.

---

#### `date`

Extract the date portion from a datetime field.

```python
import datetime

await Article.objects.filter(pub_date__date=datetime.date(2024, 6, 15)).all()
```

**SQL:** `WHERE pub_date::date = $1`

---

#### `year`

Extract the year.

```python
await Article.objects.filter(pub_date__year=2024).all()
```

**SQL:** `WHERE EXTRACT(YEAR FROM pub_date) = $1`

---

#### `iso_year`

Extract the ISO 8601 year (may differ from calendar year at year boundaries).

```python
await Article.objects.filter(pub_date__iso_year=2024).all()
```

**SQL:** `WHERE EXTRACT(ISOYEAR FROM pub_date) = $1`

---

#### `month`

Extract the month (1-12).

```python
await Article.objects.filter(pub_date__month=6).all()
```

**SQL:** `WHERE EXTRACT(MONTH FROM pub_date) = $1`

---

#### `day`

Extract the day of the month (1-31).

```python
await Article.objects.filter(pub_date__day=15).all()
```

**SQL:** `WHERE EXTRACT(DAY FROM pub_date) = $1`

---

#### `week`

Extract the ISO 8601 week number (1-52 or 53).

```python
await Article.objects.filter(pub_date__week=25).all()
```

**SQL:** `WHERE EXTRACT(WEEK FROM pub_date) = $1`

---

#### `week_day`

Day of the week (1=Sunday through 7=Saturday).

```python
# Monday articles
await Article.objects.filter(pub_date__week_day=2).all()
```

**SQL:** `WHERE EXTRACT(DOW FROM pub_date) + 1 = $1`

---

#### `iso_week_day`

ISO 8601 day of the week (1=Monday through 7=Sunday).

```python
# Monday articles (ISO)
await Article.objects.filter(pub_date__iso_week_day=1).all()
```

**SQL:** `WHERE EXTRACT(ISODOW FROM pub_date) = $1`

---

#### `quarter`

Quarter of the year (1-4).

```python
await Article.objects.filter(pub_date__quarter=2).all()
```

**SQL:** `WHERE EXTRACT(QUARTER FROM pub_date) = $1`

---

#### `time`

Extract the time portion from a datetime field.

```python
import datetime

await Article.objects.filter(pub_date__time=datetime.time(14, 30)).all()
```

**SQL:** `WHERE pub_date::time = $1`

---

#### `hour`

Extract the hour (0-23).

```python
await Article.objects.filter(pub_date__hour=14).all()
```

**SQL:** `WHERE EXTRACT(HOUR FROM pub_date) = $1`

---

#### `minute`

Extract the minute (0-59).

```python
await Article.objects.filter(pub_date__minute=30).all()
```

**SQL:** `WHERE EXTRACT(MINUTE FROM pub_date) = $1`

---

#### `second`

Extract the second (0-59).

```python
await Article.objects.filter(pub_date__second=0).all()
```

**SQL:** `WHERE EXTRACT(SECOND FROM pub_date) = $1`

---

### Lookup Chaining

Lookups can be chained with date/time transforms:

```python
# Articles published on a Monday in June
await Article.objects.filter(
    pub_date__month=6,
    pub_date__week_day=2,
).all()

# Articles from Q1 2024 with views > 100
await Article.objects.filter(
    pub_date__year=2024,
    pub_date__quarter=1,
    views__gt=100,
).all()
```

---

### Lookup Reference Table

| Lookup            | SQL                         | Example                                    |
| ----------------- | --------------------------- | ------------------------------------------ |
| `exact` (default) | `= $1`                      | `filter(id=1)`                             |
| `iexact`          | `ILIKE $1`                  | `filter(name__iexact="alice")`             |
| `contains`        | `LIKE '%..%'`               | `filter(title__contains="Django")`         |
| `icontains`       | `ILIKE '%..%'`              | `filter(title__icontains="django")`        |
| `startswith`      | `LIKE '..%'`                | `filter(title__startswith="How")`          |
| `istartswith`     | `ILIKE '..%'`               | `filter(title__istartswith="how")`         |
| `endswith`        | `LIKE '%..'`                | `filter(title__endswith="?")`              |
| `iendswith`       | `ILIKE '%..'`               | `filter(title__iendswith="?")`             |
| `gt`              | `> $1`                      | `filter(views__gt=100)`                    |
| `gte`             | `>= $1`                     | `filter(views__gte=100)`                   |
| `lt`              | `< $1`                      | `filter(views__lt=10)`                     |
| `lte`             | `<= $1`                     | `filter(views__lte=10)`                    |
| `in`              | `IN ($1, $2, ...)`          | `filter(id__in=[1, 2, 3])`                 |
| `range`           | `BETWEEN $1 AND $2`         | `filter(views__range=(10, 100))`           |
| `isnull`          | `IS NULL` / `IS NOT NULL`   | `filter(content__isnull=True)`             |
| `regex`           | `~ $1`                      | `filter(title__regex=r"^\d+")`             |
| `iregex`          | `~* $1`                     | `filter(title__iregex=r"^how")`            |
| `date`            | `::date = $1`               | `filter(pub_date__date=date(2024, 6, 15))` |
| `year`            | `EXTRACT(YEAR ...) = $1`    | `filter(pub_date__year=2024)`              |
| `iso_year`        | `EXTRACT(ISOYEAR ...) = $1` | `filter(pub_date__iso_year=2024)`          |
| `month`           | `EXTRACT(MONTH ...) = $1`   | `filter(pub_date__month=6)`                |
| `day`             | `EXTRACT(DAY ...) = $1`     | `filter(pub_date__day=15)`                 |
| `week`            | `EXTRACT(WEEK ...) = $1`    | `filter(pub_date__week=25)`                |
| `week_day`        | `EXTRACT(DOW ...) + 1 = $1` | `filter(pub_date__week_day=2)`             |
| `iso_week_day`    | `EXTRACT(ISODOW ...) = $1`  | `filter(pub_date__iso_week_day=1)`         |
| `quarter`         | `EXTRACT(QUARTER ...) = $1` | `filter(pub_date__quarter=2)`              |
| `time`            | `::time = $1`               | `filter(pub_date__time=time(14, 30))`      |
| `hour`            | `EXTRACT(HOUR ...) = $1`    | `filter(pub_date__hour=14)`                |
| `minute`          | `EXTRACT(MINUTE ...) = $1`  | `filter(pub_date__minute=30)`              |
| `second`          | `EXTRACT(SECOND ...) = $1`  | `filter(pub_date__second=0)`               |

---

## Aggregation Functions

All aggregation functions are imported from `hyperdjango.expressions`.

```python
from hyperdjango.expressions import Count, Sum, Avg, Max, Min, StdDev, Variance
```

---

### `Count(field, distinct=False)`

Counts the number of non-NULL values. Use `distinct=True` to count only distinct values.

```python
from hyperdjango.expressions import Count

# Total articles
stats = await Article.objects.aggregate(total=Count("id"))
# {"total": 150}

# Distinct authors
stats = await Article.objects.aggregate(authors=Count("author_id", distinct=True))
# {"authors": 12}

# As annotation
articles = await Author.objects.annotate(
    article_count=Count("articles__id"),
).all()
```

**SQL:** `COUNT(id)` or `COUNT(DISTINCT author_id)`

---

### `Sum(field)`

Computes the sum of all values. Returns `None` if the QuerySet is empty.

```python
from hyperdjango.expressions import Sum

stats = await Article.objects.aggregate(total_views=Sum("views"))
# {"total_views": 6375}

# Filtered sum
stats = await Article.objects.filter(published=True).aggregate(total_views=Sum("views"))

# As annotation
authors = await Author.objects.annotate(
    total_article_views=Sum("articles__views"),
).all()
```

**SQL:** `SUM(views)`

---

### `Avg(field)`

Computes the arithmetic mean. Returns `None` if the QuerySet is empty.

```python
from hyperdjango.expressions import Avg

stats = await Article.objects.aggregate(avg_views=Avg("views"))
# {"avg_views": 42.5}
```

**SQL:** `AVG(views)`

---

### `Max(field)`

Returns the maximum value. Returns `None` if the QuerySet is empty.

```python
from hyperdjango.expressions import Max

stats = await Article.objects.aggregate(max_views=Max("views"))
# {"max_views": 1000}

# Useful for dates
stats = await Article.objects.aggregate(latest=Max("pub_date"))
```

**SQL:** `MAX(views)`

---

### `Min(field)`

Returns the minimum value. Returns `None` if the QuerySet is empty.

```python
from hyperdjango.expressions import Min

stats = await Article.objects.aggregate(min_views=Min("views"))
# {"min_views": 0}

# Earliest date
stats = await Article.objects.aggregate(earliest=Min("pub_date"))
```

**SQL:** `MIN(views)`

---

### `StdDev(field, sample=False)`

Computes the standard deviation. By default uses population standard deviation. Pass `sample=True` for sample standard deviation.

```python
from hyperdjango.expressions import StdDev

# Population standard deviation
stats = await Article.objects.aggregate(stddev=StdDev("views"))

# Sample standard deviation
stats = await Article.objects.aggregate(stddev=StdDev("views", sample=True))
```

**SQL:** `STDDEV_POP(views)` or `STDDEV_SAMP(views)`

---

### `Variance(field, sample=False)`

Computes the variance. By default uses population variance. Pass `sample=True` for sample variance.

```python
from hyperdjango.expressions import Variance

# Population variance
stats = await Article.objects.aggregate(var=Variance("views"))

# Sample variance
stats = await Article.objects.aggregate(var=Variance("views", sample=True))
```

**SQL:** `VAR_POP(views)` or `VAR_SAMP(views)`

---

### Combining Aggregations

Multiple aggregation functions can be used together in a single `aggregate()` call:

```python
from hyperdjango.expressions import Count, Sum, Avg, Max, Min, StdDev, Variance

stats = await Article.objects.filter(published=True).aggregate(
    count=Count("id"),
    total_views=Sum("views"),
    avg_views=Avg("views"),
    max_views=Max("views"),
    min_views=Min("views"),
    stddev_views=StdDev("views"),
    variance_views=Variance("views"),
)
# Single query, one result dict
```

**SQL:**

```sql
SELECT
    COUNT(id) AS count,
    SUM(views) AS total_views,
    AVG(views) AS avg_views,
    MAX(views) AS max_views,
    MIN(views) AS min_views,
    STDDEV_POP(views) AS stddev_views,
    VAR_POP(views) AS variance_views
FROM articles
WHERE published = true
```

---

## Q Objects

Build complex queries with `AND`, `OR`, and `NOT` using `Q` objects.

```python
from hyperdjango.expressions import Q
```

### OR Queries

```python
# Published OR has many views
await Article.objects.filter(Q(published=True) | Q(views__gt=1000)).all()
```

**SQL:** `WHERE published = true OR views > 1000`

### AND Queries

```python
# Published AND recent (Q objects default to AND)
await Article.objects.filter(Q(published=True) & Q(pub_date__year=2024)).all()
```

**SQL:** `WHERE published = true AND EXTRACT(YEAR FROM pub_date) = 2024`

### NOT Queries

```python
# NOT published
await Article.objects.filter(~Q(published=True)).all()
```

**SQL:** `WHERE NOT published = true`

### Complex Combinations

```python
# (published OR featured) AND NOT archived
await Article.objects.filter(
    (Q(published=True) | Q(featured=True)) & ~Q(archived=True)
).all()
```

**SQL:** `WHERE (published = true OR featured = true) AND NOT archived = true`

### Mixing Q Objects with Keyword Arguments

```python
# Keyword args are ANDed, Q objects allow OR
await Article.objects.filter(
    Q(title__contains="Python") | Q(title__contains="Django"),
    published=True,  # ANDed with the Q expression
).all()
```

**SQL:** `WHERE (title LIKE '%Python%' OR title LIKE '%Django%') AND published = true`

### Dynamic Q Construction

```python
# Build queries programmatically
conditions = Q()
for tag_name in ["python", "django", "async"]:
    conditions |= Q(tags__name=tag_name)
await Article.objects.filter(conditions).all()
```

---

## F Expressions

Reference database columns in queries without loading them into Python. Enables atomic operations and column-to-column comparisons.

```python
from hyperdjango.expressions import F
```

### Atomic Updates

```python
# Increment views atomically (no race condition)
await Article.objects.filter(id=1).update(views=F("views") + 1)
```

**SQL:** `UPDATE articles SET views = views + 1 WHERE id = 1`

### Arithmetic Operations

```python
# Decrement
await Account.objects.filter(id=1).update(balance=F("balance") - 100)

# Multiply
await Product.objects.filter(id=1).update(price=F("price") * 1.1)

# Divide
await Stats.objects.update(average=F("total") / F("count"))

# Modulo
await Article.objects.update(bucket=F("id") % 10)
```

### Column Comparisons

```python
# Articles where views exceed the minimum threshold
await Article.objects.filter(views__gt=F("min_views")).all()

# Entries where word count exceeds the summary limit
await Article.objects.filter(word_count__gt=F("summary_limit")).all()
```

**SQL:** `WHERE views > min_views`

### F Expressions with Annotations

```python
from hyperdjango.expressions import F, Value

# Computed column
articles = await Article.objects.annotate(
    double_views=F("views") * 2,
).all()

# Difference between fields
articles = (
    await Article.objects.annotate(
        view_deficit=F("target_views") - F("views"),
    )
    .filter(view_deficit__gt=0)
    .all()
)
```

### F Expressions in order_by

```python
# Order by computed value
await Article.objects.order_by(F("views").desc(nulls_last=True)).all()
```

---

## Raw SQL

For queries that cannot be expressed with the ORM, use the `db` interface directly. All raw queries go through pg.zig.

### `db.query(sql, *params) -> list[tuple]`

Execute a SELECT and return rows as tuples.

```python
rows = await db.query("SELECT * FROM articles WHERE views > $1", 100)
for row in rows:
    print(row)
```

### `db.query_val(sql, *params) -> Any`

Execute a query and return a single scalar value.

```python
count = await db.query_val("SELECT COUNT(*) FROM articles")
max_views = await db.query_val(
    "SELECT MAX(views) FROM articles WHERE published = $1", True
)
```

### `db.execute(sql, *params) -> int`

Execute an INSERT, UPDATE, or DELETE and return the number of affected rows.

```python
affected = await db.execute(
    "UPDATE articles SET views = views + 1 WHERE id = $1", article_id
)
```

### `db.copy_in(table, columns, rows)`

Bulk-insert using PostgreSQL's COPY protocol (536K rows/sec).

```python
rows = [(f"Article {i}", f"Content {i}", True) for i in range(100000)]
await db.copy_in("articles", ["title", "content", "published"], rows)
```

---

## Transactions

### Basic Transactions

```python
async with db.transaction():
    article = await Article.objects.create(title="Draft")
    await Choice.objects.create(question_id=article.id, choice_text="Yes")
    # Both committed together, or both rolled back on error
```

### Nested Transactions (SAVEPOINTs)

```python
async with db.transaction():
    await do_outer_work()
    async with db.transaction():  # SAVEPOINT
        await do_inner_work()  # can fail independently

# Triple nesting
async with db.transaction():
    await step_one()
    async with db.transaction():  # SAVEPOINT sp1
        await step_two()
        async with db.transaction():  # SAVEPOINT sp2
            await step_three()  # can fail without rolling back sp1
```

### Transaction with select_for_update

```python
async with db.transaction():
    # Lock the account row
    account = await Account.objects.filter(id=1).select_for_update().get()
    if account.balance >= amount:
        account.balance -= amount
        await account.save()
    else:
        raise InsufficientFunds()
    # Lock released on commit/rollback
```

---

## Model Inheritance

### Abstract Models

Share fields without creating a table:

```python
class TimestampMixin(Model):
    class Meta:
        abstract = True

    created_at: datetime | None = Field(default=None)
    updated_at: datetime | None = Field(default=None)


class Article(TimestampMixin, Model):
    class Meta:
        table = "articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    # Inherits created_at and updated_at
```

Abstract models never create a database table. They exist purely to share field definitions and methods across concrete models.

### Proxy Models

Same table, different Python class:

```python
class PublishedArticle(Article):
    class Meta:
        proxy = True

    # Same table, can add methods or override behavior

    @classmethod
    async def get_recent(cls, days=7):
        cutoff = datetime.now() - timedelta(days=days)
        return await cls.objects.filter(published=True, pub_date__gte=cutoff).all()
```

Proxy models share the same database table as their parent. They can add Python methods, change default ordering, or customize the manager, but cannot add new fields.

### Single-Table Inheritance (STI)

Multiple model types sharing one table, distinguished by a discriminator column:

```python
class Vehicle(Model):
    class Meta:
        table = "vehicles"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    type: str = Field(default="vehicle")  # discriminator column
    top_speed: int = Field(default=0)


class Car(Vehicle):
    class Meta:
        sti = True  # shares parent's table
        sti_type = "car"  # discriminator value

    doors: int = Field(default=4)


class Truck(Vehicle):
    class Meta:
        sti = True
        sti_type = "truck"

    payload_tons: int = Field(default=0)
```

**How it works:**

- All rows live in `vehicles` table. `Car` and `Truck` add nullable columns.
- `Car.objects.all()` auto-adds `WHERE type = 'car'` — you only see cars.
- `Vehicle.objects.all()` returns all rows (cars, trucks, base vehicles).
- `car.save()` auto-sets `type = 'car'` before INSERT.
- Chains go any depth (`Vehicle → Car → SportsCar`, each with `sti = True`). Every descendant's own columns are created on the root's table, nullable. A middle level's manager returns rows of exactly that type: `Car.objects.all()` is `WHERE type = 'car'` and does not include sports cars; query the root to see every row.
- Two classes anywhere in one hierarchy may declare the same column name only with the same type (it is then one shared column); a different type raises `TypeError` at class creation, naming both classes.

**Configuration options:**

| Meta attribute | Default             | Description                        |
| -------------- | ------------------- | ---------------------------------- |
| `sti`          | `False`             | Enable single-table inheritance    |
| `sti_type`     | `classname.lower()` | Discriminator value for this child |
| `sti_column`   | `"type"`            | Name of the discriminator column   |

**When to use STI vs separate tables:**

- **STI**: Few child types, similar fields, query across types often. One table, one index.
- **Separate tables**: Many fields per child, rarely query across types, strict nullability.

### Multi-Level Inheritance

```python
class BaseContent(Model):
    class Meta:
        abstract = True

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    created_at: datetime | None = Field(default=None)


class Article(BaseContent):
    class Meta:
        table = "articles"

    content: str = Field(default="")
    published: bool = Field(default=False)


class Video(BaseContent):
    class Meta:
        table = "videos"

    url: str = Field()
    duration: int = Field(default=0)
```

---

## Model Mixins

Built-in mixins for common patterns:

```python
from hyperdjango.mixins import (
    TimestampMixin,
    SoftDeleteMixin,
    OwnershipMixin,
    VersionedMixin,
)


class Article(TimestampMixin, SoftDeleteMixin, Model):
    class Meta:
        table = "articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
```

### TimestampMixin

Auto-managed `created_at` and `updated_at` fields. `created_at` is set on first save, `updated_at` is set on every save.

### SoftDeleteMixin

Adds `deleted_at` field. Calling `.delete()` sets the timestamp instead of removing the row. Queries automatically exclude soft-deleted records. Use `.hard_delete()` to permanently remove.

```python
await article.delete()  # Sets deleted_at, row still in DB
await article.hard_delete()  # Actually removes the row

# Include soft-deleted in queries
all_including_deleted = await Article.objects.with_deleted().all()

# Restore a soft-deleted object
await article.restore()
```

### OwnershipMixin

Tracks `created_by` and `updated_by` user references.

```python
await article.save_as(user)  # Sets created_by/updated_by automatically
```

### VersionedMixin

Append-only versioning. Every save creates a new version record.

```python
history = await article.get_history()
# [<ArticleVersion v3>, <ArticleVersion v2>, <ArticleVersion v1>]
```

### Composing Mixins

```python
class AuditedArticle(
    TimestampMixin, SoftDeleteMixin, OwnershipMixin, VersionedMixin, Model
):
    class Meta:
        table = "audited_articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    # Has: created_at, updated_at, deleted_at, created_by, updated_by, version history
```

---

## Model Instance Methods

```python
article = Article(title="Hello")

# Save (INSERT on first save, UPDATE after)
await article.save()

# Check if persisted
article.is_persisted  # True after save

# Primary key
article.pk  # shortcut for article.id

# Refresh from database
await article.refresh_from_db()

# Delete
await article.delete()
```

### `save()`

Inserts a new row (if the object has no primary key or has not been saved before) or updates an existing row.

```python
article = Article(title="Draft", published=False)
await article.save()  # INSERT
print(article.id)  # auto-assigned

article.published = True
await article.save()  # UPDATE
```

**SQL:**

```sql
-- First save:
INSERT INTO articles (title, published) VALUES ($1, $2) RETURNING id
-- Subsequent saves:
UPDATE articles SET title = $1, published = $2 WHERE id = $3
```

### `refresh_from_db()`

Reloads the object's field values from the database.

```python
article = await Article.objects.get(id=1)
# ... another process updates the article ...
await article.refresh_from_db()
# article now has the latest values
```

### `delete()`

Deletes the object from the database.

```python
article = await Article.objects.get(id=1)
await article.delete()
# article.pk is now None
```

---

## Composite Primary Keys

```python
class OrderItem(Model):
    class Meta:
        table = "order_items"

    order_id: int = Field(primary_key=True)
    product_id: int = Field(primary_key=True)
    quantity: int = Field(default=1)


# Composite PK as tuple
item = await OrderItem.objects.get(order_id=1, product_id=42)
item.pk  # (1, 42)
```

Composite primary keys are fully supported. The `.pk` property returns a tuple of the key fields.

---

## Meta Options

Control model behavior with `Meta` inner class options:

```python
class Article(Model):
    class Meta:
        table = "articles"
        ordering = ["-pub_date"]  # Default sort order
        abstract = False  # Set True for abstract base models
        proxy = False  # Set True for proxy models
        unlogged = False  # Set True for UNLOGGED tables (no WAL, fast, lost on crash)
        append_only = False  # Set True to block UPDATE/DELETE at the DB tier
        cache_ttl_seconds = 60  # Query cache TTL in seconds
        database = "default"  # Database alias for multi-db routing
```

| Option        | Type        | Description                                                                                                                                  |
| ------------- | ----------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `table`       | `str`       | PostgreSQL table name (required for concrete models)                                                                                         |
| `ordering`    | `list[str]` | Default `ORDER BY` columns. Prefix `-` for descending.                                                                                       |
| `abstract`    | `bool`      | `True` for abstract base models (no table created)                                                                                           |
| `proxy`       | `bool`      | `True` for proxy models (same table, different class)                                                                                        |
| `unlogged`    | `bool`      | `True` for UNLOGGED tables — no WAL writes, faster inserts, data lost on crash. Ideal for caches, rate-limit logs, analytics scratch tables. |
| `append_only` | `bool`      | `True` makes the table append-only at the database tier — see below.                                                                         |
| `cache_ttl_seconds`   | `int`       | Query cache TTL in seconds (see [Query Cache](query-cache.md))                                                                               |
| `database`    | `str`       | Target database for multi-db routing (see [Multi-Database](multi-db.md))                                                                     |
| `constraints` | `list[Check]` | CHECK constraints on the table — see below. Enum-annotated columns get one automatically.                                                |
| `acyclic_parent` | `str \| AcyclicParent` | The column naming a row's parent in the same table; the table refuses a parent loop — see below.                                   |
| `write_authority` | `str \| tuple[str, ...] \| WriteAuthority` | The one service (or few) that writes the table; every generic writer refuses it — see below. |
| `immutable_columns` | `tuple[str, ...]` | Columns fixed once a row is inserted; an UPDATE that changes one is refused by a trigger and by the ORM — see below. |
| `mutable_columns` | `tuple[str, ...]` | The only columns that may change after insert; every other column is fixed (the managed `updated_at` stays writable) — see below. |
| `balanced_by` | `JournalBalance` | A double-entry journal: each group's debits must equal its credits at COMMIT, held by a deferred constraint trigger — see below. |
| `storage` | `TableStorage` | The table's storage parameters (`fillfactor`, autovacuum tuning) in its CREATE TABLE, kept by the repair — see below. |
| `comment` | `str` | The table's `COMMENT ON TABLE`; each `Field(description=...)` is its column's — see below. |
| `functions` | `tuple[SqlFunction, ...]` | SQL functions the table owns, created by `hyper setup` after every table — see below. |
| `views` | `tuple[SqlView, ...]` | Views the table owns, created after the functions — see below. |
| `triggers` | `tuple[SqlTrigger, ...]` | Application triggers on the table (WHEN, UPDATE OF, deferred constraint triggers, TG_ARGV), created after the functions — see below. |
| `indexes` | `list[Index]` | Composite, partial, GIN/GiST, expression and other indexes `hyper setup` creates — see [Meta.indexes](#metaindexes). |
| `unique_together` | `list[tuple[str, ...]]` | Composite UNIQUE constraints; for keys with nullable members see [`Unique`](#metaconstraints-unique-keys-and-nulls-unique). |
| `search` | `SearchSpec` | The full-text document `Model.objects.search(text)` matches and ranks, with its GIN index — see [Meta.search](#metasearch). |
| `counters` | `tuple[CounterCache, ...]` | Denormalized counts on another model, kept by the database — see [Meta.counters](#metacounters). |
| `balances` | `tuple[BalanceCache, ...]` | A journal's running balance per key, kept by the database — see [Meta.balances](#metabalances). |
| `change_token` | `str` | A column the database replaces with a fresh token on every write, for validating cached rows — see [change tokens](#database-owned-change-tokens). |
| `retention` | `Retention \| tuple[Retention, ...]` | How long rows live; the platform's retention sweeper deletes the rest — see [Retention](retention.md). |
| `hash_partition` | `HashPartition` | A fixed hash-partitioned layout on one column — see [Fixed hash partitions](database.md#fixed-hash-partitions). |

### `Meta.functions` and `Meta.views` — SQL functions and views from models

Some schema is not a table. A queue claims its next job in a PL/pgSQL function,
because only the database can enforce a queue's caps for every claimer, and it
reports progress through views. The model that owns them declares them
(`hyperdjango.schema_objects`):

```python
from hyperdjango.schema_objects import FunctionArg, SqlFunction, SqlView


class Job(TimestampMixin):
    class Meta:
        table = "jobs"
        functions = (
            SqlFunction(
                name="claim_job",
                args=(FunctionArg("p_queue", "text"),),
                returns="jobs",
                setof=True,
                body=CLAIM_BODY,  # the PL/pgSQL between BEGIN and END
                settings=frozendict({"lock_timeout": "50ms"}),
                comment="Atomically admit at most one queued job.",
            ),
        )
        views = (
            SqlView(
                name="job_counts",
                query="SELECT queue, count(*) AS total FROM jobs GROUP BY queue",
            ),
        )
```

`hyper setup` creates them once every table exists, functions first (a view
may call one). The same step is `create_schema_objects(models, db=db)` for code
that builds a schema itself. Each statement reads the catalog first and writes
only what is not as declared, so a re-run against a live schema writes nothing
for an object that is already right:

| Declaration change | What setup does |
| ------------------ | --------------- |
| none | nothing (the catalog rows keep their `xmin`) |
| a function's body, language, volatility, `SET`, security | `CREATE OR REPLACE` in place |
| a function's arguments | the old signature is dropped, so no overload lingers |
| a function's result type or argument names | dropped and recreated |
| a view's query, by PostgreSQL's own deparse | `CREATE OR REPLACE VIEW` (formatting alone is no change) |
| a view's columns change shape | dropped and recreated |
| a column the view reads changes type (the table's repair, or a migration) | dropped before the conversion and created again as declared after it, in the conversion's transaction, with every view over it; an undeclared view over the column is refused by name |

A function's identity is its name. Its `search_path` is pinned to
`pg_catalog, <its schema>, pg_temp`, as the framework's row triggers are, so no
schema earlier on a caller's path can shadow a table or builtin it names; a
`search_path` setting is therefore refused. Names are lowercase identifiers,
argument and result types are type names (a declaration cannot carry another
clause into the CREATE), a view query is one statement, and a proxy or
single-table child may not declare either. One name declared twice
differently across models is refused. `scripts/test_schema_objects.py` holds
all of this.

#### `Meta.triggers` — application triggers

```python
from hyperdjango.schema_objects import SqlTrigger


class Job(TimestampMixin):
    class Meta:
        table = "jobs"
        functions = (
            NOTIFY,
        )  # SqlFunction(name="job_notify", args=(), returns="trigger", ...)
        triggers = (
            SqlTrigger(
                name="job_enqueued_notify",
                timing="after",
                events=("insert", "update"),
                update_of=("state",),
                when="NEW.state = 'queued'",
                deferrable="deferred",  # a constraint trigger, fired at COMMIT
                function="job_notify",
                arguments=("job_enqueued", "idle_worker"),  # TG_ARGV
            ),
        )
```

Triggers are created after the functions they run and before the views. Each
is compared with PostgreSQL's own deparse of the declaration: the declaration
is created on a temporary copy of the table's columns (`LIKE`) and the two
`pg_get_triggerdef` texts compared. A trigger already as declared is left alone,
with no write and no lock (CREATE TRIGGER would take SHARE ROW EXCLUSIVE). Only
one that differs is dropped and created again. A model that declares
`Meta.triggers` owns its table's application triggers, so one it no longer
declares is dropped. The framework's own triggers (`Meta.change_token`,
`Meta.append_only`, counters, hierarchy guards) and FK internals are never
touched. A table whose model declares no `Meta.triggers` keeps whatever
triggers it has.

Refused when declared: a `hyper_` name (the framework's), `update_of` without
an update event, a per-row TRUNCATE, a deferrable trigger that is not `AFTER
... FOR EACH ROW`, a WHEN holding `;`, an unknown or repeated event, one name
twice in `Meta.triggers`. `scripts/test_sql_triggers.py` holds all of this.

### `Meta.comment` and `Field(description=)` — the schema documents itself

```python
class Job(TimestampMixin):
    class Meta:
        table = "jobs"
        comment = (
            "Jobs. One row per job for its whole life; retries re-queue the same row."
        )

    run_epoch: int = Field(
        default=0,
        description="Fencing token, NOT an attempt counter (that is attempts).",
    )
```

`Meta.comment` becomes `COMMENT ON TABLE` and a field's `description` its
`COMMENT ON COLUMN`. It is the same text the model's JSON schema and the
OpenAPI document show, so a column is documented once, and an operator at a
psql prompt (`\d+ jobs`) reads what the API reader reads.

`hyper setup` writes the comments in one guarded statement. It reads each
comment before writing it, so on a live table it takes no lock when the
comments are already right (COMMENT itself takes SHARE UPDATE EXCLUSIVE). The
schema repair and `makemigrations` bring a changed comment back (the
migration's reverse restores the old text), the doctor's drift checks print
it, and the migration path's CREATE TABLE writes the comments too. A table or
column whose model declares no comment keeps whatever comment it has, so
documentation an operator wrote is not erased. A comment that is not text, is
blank, or holds a NUL is refused when the class is created; a blank
`description` is no comment. `scripts/test_meta_comment.py` holds all of this.

### `Meta.storage` — a table's storage parameters

A hot-churn table needs its own tuning: a lower `fillfactor` leaves room on
each page for an updated row version, so the update is HOT (it touches no
index), and a small autovacuum scale factor reclaims dead rows after a few
thousand updates instead of after a fifth of a large table has gone dead.
Declare them on the model:

```python
from hyperdjango.table_storage import TableStorage


class Job(TimestampMixin):
    class Meta:
        table = "jobs"
        storage = TableStorage(
            fillfactor=85,
            autovacuum_vacuum_scale_factor=0.02,
            autovacuum_vacuum_threshold=1000,
        )
```

`hyper setup` creates the table `WITH (fillfactor = 85, ...)`, and so does the
migration path's CREATE TABLE. On a live table the schema repair (run by
`hyper setup`, `ensure_rbac_tables`) and `makemigrations` bring the table to
the declaration: a changed value is `SET`, and an option the model does not
declare is `RESET`. Both take a SHARE UPDATE EXCLUSIVE lock and rewrite no
row. The doctor's drift checks print the change. A model that declares no
`Meta.storage` leaves the live table's options alone, so an operator's own
tuning of such a table is not undone.

| Parameter | Type | PostgreSQL range |
| --------- | ---- | ---------------- |
| `fillfactor` | `int` | 10–100 |
| `toast_tuple_target` | `int` | 128–8160 |
| `parallel_workers` | `int` | 0–1024 |
| `autovacuum_enabled`, `vacuum_truncate` | `bool` | — |
| `autovacuum_vacuum_threshold`, `autovacuum_analyze_threshold` | `int` | ≥ 0 |
| `autovacuum_vacuum_insert_threshold` | `int` | ≥ -1 (-1 disables insert-triggered vacuum) |
| `autovacuum_vacuum_scale_factor`, `autovacuum_vacuum_insert_scale_factor`, `autovacuum_analyze_scale_factor` | `float` | 0–100 |
| `autovacuum_vacuum_cost_delay_ms` | `float` (ms) | 0–100 |
| `autovacuum_vacuum_cost_limit` | `int` | 1–10000 |

A value outside its range, of the wrong type, or not finite is a `ValueError`
when the `TableStorage` is built, at import, never a failed `hyper setup`. A
child sharing its parent's table (proxy, single-table inheritance) carries the
parent's storage and may not declare another. A hash-partitioned table may
declare none: PostgreSQL keeps no storage parameters on a partitioned table's
parent. `scripts/test_meta_storage.py` holds all of this.

### `Meta.acyclic_parent` — hierarchies the database keeps acyclic

A table whose rows name a parent row of the same table (roles, tenants,
organizations, billing accounts) is a forest only while nothing closes a loop,
and every recursive query over it assumes it is one. Declare the parent column
and the table holds the invariant, whoever writes the row:

```python
from hyperdjango.hierarchy import AcyclicParent


class Category(TimestampMixin, Model):
    class Meta:
        table = "categories"
        acyclic_parent = "parent_id"  # the parent is named by the primary key

    id: int = Field(primary_key=True, auto=True)
    parent_id: int | None = Field(
        default=None, foreign_key="categories", on_delete="SET NULL"
    )


class Account(TimestampMixin, Model):
    class Meta:
        table = "accounts"
        # the parent is named by another unique column
        acyclic_parent = AcyclicParent("parent_account_id", key="account_id")
```

`hyper setup`, `makemigrations` and the additive schema repair give the table:

- a derived CHECK that no row is its own parent, and
- a `BEFORE INSERT OR UPDATE` trigger that takes one advisory lock per table
  (`locked_key("acyclic_parent", table)` takes the same one) and walks the new
  parent's chain. A write that would make a row its own ancestor raises
  `HierarchyCycleError` (SQLSTATE `23H01`); one whose chain would pass
  `HIERARCHY_MAX_DEPTH` (32 rows) raises `HierarchyDepthError` (`23H02`). Both
  are `IntegrityError`s from `hyperdjango.hierarchy`, carry the CHECK's name as
  `constraint_name`, and map to HTTP 409.

The lock serialises every hierarchy writer to the table — ORM, `bulk_create`,
`loaddata`, a raw `UPDATE`, an admin form — so two transactions writing A→B and
B→A run one after the other and the second is refused. Under REPEATABLE READ or
SERIALIZABLE the walk reads ancestors `FOR SHARE`, so a stale snapshot gets a
serialization failure instead of committing a loop. The platform's own
recursive walks (role trees, tenant chains, metering subtrees) use `CYCLE ...
SET is_cycle` and the same depth bound, so a loop written before the guard
existed ends a query instead of holding it until the statement timeout. The
guard's trigger is named `<table>_acyclic_<digest of its body>`; a changed
declaration is a new name, installed before the old one is dropped.

### `Meta.write_authority` — a table with one writer

Some tables have exactly one correct writer: a role grant is written by
`PermissionChecker` (it audits, raises the policy generation, ends the sessions
that froze the old answer), a membership by `OrgService`, a status event by
`TimelineManager`. Declare it and every generic writer the framework ships
refuses the table instead of writing behind that service's back:

```python
class UserGroup(TimestampMixin, Model):
    class Meta:
        table = "hyper_user_groups"
        write_authority = "hyperdjango.auth.permissions.PermissionChecker"


class User(TimestampMixin, Model):
    class Meta:
        table = "hyper_users"
        # Only these columns are the authority's; they must be editable=False.
        write_authority = WriteAuthority(
            services=("hyperdjango.auth.permissions.PermissionChecker",),
            columns=frozenset({"is_staff", "is_superuser", "is_active"}),
        )
```

The value is a dotted path to a class or a module (a string, so a model never
imports the service that imports it), a tuple of them, or a
`WriteAuthority`. It is validated when the class is built and shared by
proxies and single-table children. What it does:

- `QuerySet.update()`, `delete()`, `bulk_create()` and `bulk_update()` on the
  model raise `WriteAuthorityError` naming the model, the verb and the
  authority (column-scoped: only when an owned column is written). The service
  writes through `authority_objects(Model, Service)`, a queryset of a class
  built once per model; instance `save()`/`delete()` stay open.
- `loaddata` refuses the table (for a column-scoped declarer, a record setting
  an owned column) unless `bypass_write_authority=True` /
  `hyper loaddata --bypass-write-authority` — an operator's restore.
- A REST `ModelViewSet` over a whole-table declarer is refused at class
  creation unless it overrides each `perform_*` hook it mixes in.
- HyperAdmin registers a whole-table declarer read-only, unless the
  registration passes an `AuthorityWriter` routing add/change/delete (and an
  `InlineWriter` on each inline over such a model) to the service's verbs; a
  column-scoped declarer's owned columns are routed to
  `AuthorityWriter.columns` or shown read-only.

An opt-in package that writes a core table when installed adds itself with
`extend_write_authority(Model, Service)` at its import. The framework's
declarers are listed, table by table, in `tests/test_write_authority_gate.py`.

### `Meta.append_only` — database-enforced immutability

`append_only = True` makes rows immutable **at the database tier**, not by
application convention. `hyper setup` emits a `BEFORE UPDATE OR DELETE` trigger
that raises an exception, so any `UPDATE` or `DELETE` — from the ORM, a stray
`.update()`/`.delete()`, or a hand SQL session — is rejected. `INSERT` and
`SELECT` are unaffected: the table stays writable for appends only.

```python
class LedgerEntry(Model):
    class Meta:
        table = "ledger_entries"
        append_only = True  # forensic integrity by construction

    id: int = Field(primary_key=True, auto=True, big=True)
    account_id: int = Field(big=True, index=True)
    kind: str = Field()
    payload: dict = Field(default_factory=dict)  # JSONB
    created_at: datetime = Field(db_default=DatabaseDefault("now()"))
```

Any attempt to mutate an existing row raises a database error:

```python
entry = await LedgerEntry.objects.create(account_id=1, kind="credit")
entry.kind = "debit"
await entry.save()  # raises: append-only table ledger_entries: UPDATE is not permitted
```

Ideal for audit, consent, and outcome ledgers where history must never be
rewritten. The DDL is idempotent — it creates the table's guard function and
trigger only when they are missing, so re-running `hyper setup` is a no-op that
takes no lock on a live table. `makemigrations` adds the trigger when a model
becomes append-only and drops it when it stops being so.

An append-only table may also declare `Meta.retention` (rows that expire; see [Retention](retention.md)).
Its retention rules are then written INTO the trigger: a `DELETE` of a row
passes only when the row is past a rule by the database's clock
(`old.created_at < now() - interval '...'`, and the rule's `where`) **and** the
retention sweeper's transaction-local setting is on. A session that sets the
setting itself still cannot delete a row inside its window — the whole
statement is refused — and the sweeper's own batches read only rows the
trigger lets through. The window is fixed when the trigger is installed, so
such a table's `keep` is a `timedelta` (a callable is refused at import); a
changed window is a new trigger name, which `hyper setup` and the migration
diff install in place of the old one.

### `Meta.immutable_columns` / `Meta.mutable_columns` — terms fixed at insert

`append_only` fixes a whole row. Many tables fix only part of one: a
contract's take rate never changes after signing but the contract is closed
one day; a usage record's facts are what it was rated on and only its
finality moves. Declare the fixed columns, or the changing ones — whichever is
shorter:

```python
class Contract(TimestampMixin, Model):
    class Meta:
        table = "contracts"
        immutable_columns = ("take_bps", "report_deadline")

    id: int = Field(primary_key=True, auto=True)
    take_bps: int = Field()
    report_deadline: int = Field()
    note: str = Field(default="")


class UsageRecord(TimestampMixin, Model):
    class Meta:
        table = "usage_records"
        mutable_columns = ("finality",)  # every other column is fixed

    id: int = Field(primary_key=True, auto=True)
    facts: dict = Field(default_factory=dict)
    finality: str = Field(default="provisional")
```

`mutable_columns` fixes every other column of the table, including one added
later. The columns the ORM moves on every write (`updated_at`, a
`Meta.change_token`) stay writable, and `immutable_columns` may not name them.

- **The database holds it.** `hyper setup` installs a `BEFORE UPDATE` trigger
  that refuses a change to a fixed column with SQLSTATE `23H03`
  (`ImmutableColumnError`, an `IntegrityError`), naming the table and column —
  from the ORM, `loaddata` or a raw SQL session. Writing a fixed column's own
  value is not a change and passes. DELETE is untouched (that is
  `append_only`).
- **The ORM refuses first.** `update()`, `transition()`, `bulk_update()` and
  `bulk_create(update_conflicts=True)` naming a fixed column, and `save()` of a
  stored row whose fixed column differs from the value it was read with, raise
  `ImmutableColumnError` before the statement is sent. A dict or list column
  that is still the object it was loaded as may have been changed in place; it
  is sent, and the trigger compares it.
- **Migrations understand it.** The trigger is named by its content, so the
  migration diff and `SchemaRepairer` add it, replace it when the declaration
  changes, and drop it when the declaration goes. A freeze beside
  `append_only`, both forms at once, an unknown column and a declaration on a
  proxy or single-table child are refused when the class is built.

An interval ledger freezes its terms with `LedgerConfig.frozen = True` (see
`IntervalLedgerMixin` below).

### `Meta.balanced_by` — a journal the database keeps balanced

A double-entry journal's one invariant is that every group of lines balances:
its debits equal its credits. A writer that sums its lines before committing
holds that for its own writes; `Meta.balanced_by` holds it for every writer:

```python
from decimal import Decimal

from hyperdjango.journal import JournalBalance
from hyperdjango.models import Field, Index, Model


class LedgerLine(TimestampMixin, Model):
    class Meta:
        table = "ledger_lines"
        append_only = True
        balanced_by = JournalBalance(group=("request_id", "currency"))
        indexes = [Index(fields=("request_id", "currency"))]

    id: int = Field(primary_key=True, auto=True)
    request_id: int = Field()
    currency: str = Field(max_length=3)
    side: str = Field()  # "debit" | "credit"
    amount: Decimal = Field(max_digits=20, decimal_places=6)
```

`group` names the columns of one balanced set (put the currency in it: lines
in two currencies never balance each other); `side`, `amount`, `debit` and
`credit` default to `"side"`, `"amount"`, `"debit"` and `"credit"` (for an enum
side column pass its members' `.value`s).

`hyper setup` installs a constraint trigger, `DEFERRABLE INITIALLY DEFERRED`,
on INSERT, UPDATE and DELETE. At COMMIT it sums debits minus credits for every
group the transaction touched and refuses the COMMIT with SQLSTATE `23H04`
(`UnbalancedJournalError`) naming the table, the group and the net. Because it
waits for COMMIT, a group may be written line by line over several statements;
a reversal bundle — every line of the replaced set mirrored on the other side,
then the new set — is balanced and commits. A side that is neither value, and
a NULL or negative amount, are refused.

What the check costs: it matches the group with plain `=` on each group
column, so the index leading with the group's first column (the class is
refused without one) finds the group's lines however long the journal grows —
one index scan per group per COMMIT, not one per line (the function remembers
the group it judged last in the transaction, and a statement trigger on the
table forgets it after every write, so a line written after
`SET CONSTRAINTS ALL IMMEDIATE` is judged again). Measured on a 200,000-line
journal: a 2-line group's check went from a parallel sequential scan, 17 ms,
to an index scan, 0.5 ms; a 24-line group is one index scan. Because `=`
never matches NULL, the class is refused unless every group column and the
amount are NOT NULL, and unless the amount is an exact number (`Decimal` or
`int`, never `float`). The trigger's function has its `search_path` pinned to
the schema `hyper setup` installed it in, so a session whose `search_path`
names another schema's copy of the table cannot make it sum the wrong one.

The trigger judges what is
written after it is installed: `await unbalanced_groups(LedgerLine, db)` lists
groups already out of balance, the first thing to run when the declaration is
added to a table that holds lines. Migration diff and `SchemaRepairer` manage
the trigger like every declared one.

### `Meta.constraints` — CHECK constraints

An invariant the database must hold, whoever writes the row — the ORM, a psql
session, a bulk COPY, another service — is declared as a `Check` whose
condition is a `Q` over the model's own columns:

```python
from hyperdjango.constraints import Check
from hyperdjango.models import F, Field, Model, Q


class Invitation(TimestampMixin, Model):
    class Meta:
        table = "invitations"
        constraints = [
            Check("invitations_seats_nonneg", Q(seats__gte=0)),
            Check("invitations_seats_within", Q(seats__lte=F("max_seats"))),
            Check(
                "invitations_one_outcome",
                ~(Q(accepted_at__isnull=False) & Q(revoked_at__isnull=False)),
            ),
            Check("invitations_slug", Q(slug__regex=r"^[a-z0-9]+(-[a-z0-9]+)*$")),
        ]
```

`hyper setup` creates each one as `CONSTRAINT <name> CHECK (...)` in the
`CREATE TABLE`. The condition takes the lookups, transforms and `F()`
arithmetic a `filter()` takes, restricted to what a single-row CHECK can state:
columns of this table (no relation spans), no subqueries or aggregates, `AND` /
`OR` / `NOT`. DDL cannot carry bind parameters, so every value is written into
the constraint text by `render_sql_literal`, which spells `None`, `bool`,
`int`, finite `float`/`Decimal`, `str`, enum members, aware `datetime`,
`date`, `UUID` and non-empty lists exactly and refuses anything else by name
(a naive datetime, NaN, bytes, a string with NUL). A condition that cannot be
compiled raises `ConstraintDefinitionError` when the class is defined. A raw
SQL string is not accepted: nothing could say which columns it reads or that
its values are what they appear to be.

| `Check` argument | Type   | Description                                                                                                                                  |
| ---------------- | ------ | -------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`           | `str`  | The constraint's name in the database, used as given — it is what the `IntegrityError` names. A bare identifier of at most 63 bytes.        |
| `condition`      | `Q`    | The rule, over this model's columns.                                                                                                         |
| `validate`       | `bool` | Default `True`. `False` adds the check to an existing table `NOT VALID`: new writes are held to it, rows already there are not examined.     |

**An enum column holds its members' values, in their own type.** A field
annotated with an `enum.Enum` (`state: MembershipState`, or `| None`) is
stored as each member's `.value` and read back as the member, so its column is
the values' type: a `StrEnum` (or any enum of strings) is `TEXT`; an `IntEnum`,
an `IntFlag` or a plain `Enum` of ints is `INTEGER`, or `BIGINT` when a value —
or, for a `Flag`, a combination of its members — passes 32 bits; any other
single value type takes the column its Python type maps to. An enum whose
members' values are of more than one type, or of a type no column holds, is
refused when the model class is created, naming the model, the field and the
enum. A table an earlier release created with an int-valued enum as `TEXT` is
converted to the integer column by the schema repair and by a generated
migration (the stale CHECK is dropped first); a row whose text is not a number
is refused by name, with the count, and nothing about the column changes.

**Enum columns get a CHECK automatically.** A field annotated with an
`enum.Enum` whose column is text (`TEXT`/`VARCHAR`) or integer gets
`CHECK (col = ANY (ARRAY[...]))` over the enum's values, as the column stores
them. An int-valued enum given an explicit text `db_type` is refused by name:
its text would read back as no member. It is named
`<table>_<column>_enum_<digest>`, the digest covering the accepted values, so
adding a member to the enum changes the name and the migration differ sees the
change. A NULL passes a CHECK, so a nullable enum column's NULL is governed by
its own nullability. A `Flag` enum (any combination is a value), a column of a
PostgreSQL enum type or any other explicit `db_type`, a foreign key and a
custom field's column get no derived check.

**Field bounds get a CHECK automatically.** A column whose `Field(...)`
declares `gt`/`ge`/`lt`/`le` gets `CHECK (col >= 0 AND ...)` on an integer or
`NUMERIC` column, and a `str` column whose field declares
`min_length`/`max_length` gets `CHECK (LENGTH(col) <= N ...)` — `LENGTH` counts
characters, as `len()` does. The bounds are read from the same folded
declaration the field's validator was compiled from
(`hyperdjango.validation.core.model.fold_constraints`), so the table and the
validator hold the same numbers, and a writer that never runs the validator (a
raw statement, a SQL console, an `F()` update) is refused by the database. It
is named `<table>_<column>_field_<digest>`, the digest covering the condition,
so changing a bound changes the name. A floating column (`REAL`,
`DOUBLE PRECISION`) gets its lower bounds but its upper bounds only when the
field declares `allow_inf_nan=False`: PostgreSQL orders NaN above every
number, so `col <= 1.0` refuses a NaN the Python comparison lets through. A
`pattern` or `multiple_of` gets no CHECK — PostgreSQL's regular expressions are
not Python's, and the validator is the one authority for both.

**Every writer validates.** `save()` (every column it writes, including one
assigned after construction), `QuerySet.update()` (each literal value — an
`F()` expression is the CHECK's to refuse), `bulk_create`, `bulk_update`,
`update_or_create`/`get_or_create`, `loaddata`, and the admin's add, change,
save-as-new, inline and list-editable writers all put the values they write
through `validate_write(model, values)` — the model's own compiled per-field
validators, the ones its constructor runs. A refused value raises
`ValidationErrors` naming every failing field before anything is written; at
the response boundary that is a 400 whose body carries
`{"errors": {"qty": ["Value must be >= 0, got -5"]}}`. A value the validator
normalizes (`strip_whitespace`, an enum member for its raw value) is written in
its normalized form and left on the instance in that form.

**Abstract parents** contribute their `Meta.constraints` to every concrete
subclass, as they do indexes. A proxy or single-table child cannot declare
constraints — they belong to the model that owns the table.

**Migrations and repair.** The introspector reads every CHECK back with its
definition (`pg_get_constraintdef`), and the differ matches them by name: a
declared check the table lacks becomes `AddCheckConstraint`; a CHECK on the
table the model does not declare becomes `DropConstraint`, whose reverse
re-creates it from its definition. Changing a declared condition therefore
means giving it a new name. `SchemaRepairer` (used by `ensure_rbac_tables`)
adds missing checks and drops a derived check whose enum or bounds changed; it
never drops a user's undeclared check.

Adding a validated check to a table whose rows violate it fails loudly and
adds nothing — the error names the constraint, the table and the count:

```
check constraint invitations_seats_nonneg cannot be added to table invitations: 2 existing row(s) violate it
```

Fix the rows (`SELECT ... WHERE (<condition>) IS FALSE` finds them), or
declare `validate=False` to enforce the rule on new writes only.

### `Meta.constraints` — EXCLUDE constraints and time ranges

An invariant across rows — two bookings of one room, two subscription periods
of one organization, two statuses of one user in one category must not share
an instant — is an `Exclude` in the same list:

```python
from hyperdjango.constraints import Exclude
from hyperdjango.ranges import TsTzRange


class Booking(TimestampMixin, Model):
    class Meta:
        table = "bookings"
        constraints = [
            Exclude(
                "bookings_room_free",
                expressions=[
                    ("room", "="),
                    (TsTzRange("starts_at", "ends_at"), "&&"),
                ],
                condition=Q(cancelled=False),
            )
        ]
```

becomes `CONSTRAINT bookings_room_free EXCLUDE USING gist ("room" WITH =,
(tstzrange(...)) WITH &&) WHERE ("cancelled" = FALSE)`: no two rows may match
on every element at once. An element is a column name or a `TsTzRange`, its
operator `=`, `&&` or `<>`; `condition` is an optional `Q`, compiled exactly as
a check's. A plain column compared with `=` under GiST needs the `btree_gist`
extension: the model's DDL issues `CREATE EXTENSION IF NOT EXISTS btree_gist`
ahead of its `CREATE TABLE`, `hyper setup` installs it before creating tables,
and it is in the `hyper db extensions` registry. `name=None` derives
`<table>_interval_ledger_<digest>` — what a mixin uses, since the table is not
known where the mixin is written.

`TsTzRange(start, end, bounds="[)")` spells a lifetime held in columns once.
`end` may be one column or a tuple — the range ends at the earliest one that
is set, and is open when none is — and an end before the start is an empty
range rather than an error. The same object filters: `qs.filter(span.contains(at))`
and `qs.filter(span.overlaps(a, b))` (or `exclude(...)`) render the
constraint's own expression, so its GiST index serves the query.

Exclusion constraints are introspected, diffed and repaired like checks,
matched by name. Adding one to a table whose rows already overlap is refused,
naming the overlapping rows by primary key:

```
exclusion constraint bookings_room_free cannot be added to table bookings: 1 pair(s) of existing rows violate it, e.g. (3) and (4)
```

### `Meta.constraints` — UNIQUE keys and NULLs (`Unique`)

PostgreSQL's UNIQUE treats every NULL as distinct from every other NULL, so a
key over a nullable column holds nothing for the rows where that column is
NULL: with `unique_together = [("owner_id", "code")]`, two `(NULL, "x")` rows
are both admitted. When a NULL means a real owner — "the platform", "no
tenant" — declare the key with `Unique(..., nulls_distinct=False)`, which is
`UNIQUE NULLS NOT DISTINCT` (PostgreSQL 15+):

```python
from hyperdjango.constraints import Unique
from hyperdjango.models import Field, Model
from hyperdjango.mixins import TimestampMixin


class PredicateCode(TimestampMixin, Model):
    class Meta:
        table = "predicate_codes"
        constraints = [Unique(("owner_id", "code"), nulls_distinct=False)]

    id: int = Field(primary_key=True, auto=True)
    owner_id: int | None = Field(default=None)  # None: the platform's own code
    code: str = Field(default="")
```

`hyper setup` writes `UNIQUE NULLS NOT DISTINCT ("owner_id", "code")`; a
second `(NULL, "x")` is refused like any other duplicate. `Unique(fields)`
with the default `nulls_distinct=True` is the same key a `Meta.unique_together`
entry declares. Rules:

- The key takes PostgreSQL's own name (`predicate_codes_owner_id_code_key`),
  like every UNIQUE the framework writes, so a column set is declared once:
  the same set in `unique_together` and a `Unique`, or a one-column `Unique`
  over a `Field(unique=True)` column, is refused at class creation, as is a
  column the table does not have.
- An abstract parent's `Unique` reaches its concrete subclasses; a proxy or a
  single-table child cannot declare one (the table's keys are its owner's).
- Upserts target it by its columns:
  `bulk_create(..., update_conflicts=True, unique_fields=["owner_id", "code"],
  update_fields=[...])` updates the NULL-owner row instead of adding a second,
  and `ignore_conflicts=True` skips it.
- `get_or_create(owner_id=None, code="x")` is race-safe on this key. On a key
  whose NULLs are distinct it is refused with `RaceUnsafeLookupError`: nothing
  would refuse the second of two concurrent inserts.
- The catalogue reads the NULL rule back (`pg_index.indnullsnotdistinct`).
  `makemigrations` and `SchemaRepairer` add the key, and replace a live key
  over the same columns whose NULL rule differs under its own name (drop,
  then add, in one transaction). Tightening a key to NULLS NOT DISTINCT is
  refused, naming the rows, when existing rows already share a NULL-holding
  key.

### `locked_key` — a lock on a name, for rows that do not exist yet

`SELECT … FOR UPDATE` serialises writers on a row that exists. A decision
about a row that does NOT exist yet — the first status of an entity, the first
period of a subscription, the grant inserted only when missing — needs a lock
on the name of the thing:

```python
from hyperdjango.locks import locked_key

async with db.transaction():
    now = await locked_key(db, "subscriptions", org.id)
    ...  # read, decide, write
```

It is `pg_advisory_xact_lock` on a server-side hash of an injective text
encoding of the key (`42` and `"42"`, `("a:b",)` and `("a", "b")` are different
keys), held until the transaction ends, re-entrant within it, and refused
outside a transaction. It returns the database clock at the moment the lock was
granted — the clock for a subsystem whose every reader judges on the database's
clock. A row judged on the platform clock (an interval ledger's `current()`,
a timeline's expiry) is stamped from the platform clock read once the lock is
held, through its ledger's `held_now()` (below), never from this return.

`locked_key(db, ..., shared=True)` takes the key in SHARE mode: shared holders
never wait for each other, and an exclusive taker waits until every one of
them has ended. It is the shape of "many writers append under the current
state of a thing; one decision changes that state" — a ledger writer takes the
settlement period's key shared before it reads which period is open, the
period close takes it exclusively, and no line is ever written into a period
the close has already judged:

```python
async with db.transaction():  # a writer
    await locked_key(db, "settlement_period", "USD", shared=True)
    ...  # read the open period, write lines in it

async with db.transaction():  # the close
    await locked_key(db, "settlement_period", "USD")
    ...  # every writer that read the old state has committed
```

**Never upgrade a key within one transaction.** A transaction that holds a
key shared and then asks for it exclusively waits for every other shared
holder to end — and if a second transaction does the same, each waits for the
other: PostgreSQL detects the cycle and aborts one of them with a deadlock
error. A transaction that may need the key exclusively takes it exclusively
from the start (or ends its shared transaction first and starts a new one).

### `IntervalLedgerMixin` — lifetimes as intervals

Anything with a lifetime is a row per lifetime, `[valid_from, valid_until)`,
and "current" is the interval containing the instant asked about — never a
stored flag:

```python
from hyperdjango.intervals import IntervalLedgerMixin


class Subscription(IntervalLedgerMixin, TimestampMixin, Model):
    class Meta:
        table = "subscriptions"

    class LedgerConfig:
        key = ("org_id",)

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    plan: str = Field()


await Subscription.open({"org_id": 7}, valid_until=trial_end, plan="trial")
current = await Subscription.objects.filter(org_id=7).current().first()
await Subscription.replace(
    {"org_id": 7}, valid_until=None, plan="pro", reason="converted"
)
await Subscription.close({"org_id": 7}, by=admin_id, reason="cancelled")
history = await Subscription.objects.filter(org_id=7).history().all()
```

The mixin adds `valid_from`, `valid_until` (NULL = open), `ended_at`,
`ended_by`, `reason`, a CHECK `valid_until >= valid_from`, and derives the
exclusion `(<key> WITH =, tstzrange(valid_from, valid_until) WITH &&)`.
`open` requires `valid_until` (pass `None` to leave it open on purpose) and is
refused with `IntervalConflictError` when the key already has an overlapping
interval — a 409 whose detail names only the caller's key and the span it asked
for; the interval in the way is on the exception (`existing`) and in the server
log, never in the response, since the key may be one another tenant holds.
Each refusal is counted in `hyperdjango_interval_conflicts_total{ledger}`.
`close` ends the interval containing `at` by a conditional
`transition()` and returns `None` when there was nothing open to close;
`replace` is a close and an open at one instant. All three take
`locked_key(table, *key)` before they read, so concurrent writers of one key
have one winner.

**"Now" is per key and never goes backwards.** The ledger is judged on the
platform clock (`current()` reads `utc_now()`), so its writes stamp on it — but
every app host has its own clock. When a write does not name its instant, its
"now" is `IntervalLedgerMixin.held_now(key, db=db)`, read once the key's lock is held:
`max(utc_now(), the key's latest boundary)`, the boundary being the latest
instant a write recorded on the key (a row's `created_at`, a close's
`ended_at`). The lock orders one key's writes and the boundary makes their
instants follow that order: a host whose clock is behind records up to its
skew later, instead of overlapping the interval a faster host just opened and
being refused. Only the default is clamped — an instant the caller names
(`valid_from=`, `at=`) is written as given, and an overlap it makes is refused
(`IntervalConflictError`). A `valid_from`/`valid_until` scheduled in advance is
not a boundary. A writer that takes the key's lock itself and reads before it
decides (`replace_held`) reads at, and hands off at, the same instant:

```python
async with db.transaction():
    await locked_key(db, Subscription._meta.table, org_id)
    now = await Subscription.held_now({"org_id": org_id}, db=db)
    previous = (
        await Subscription.objects.using(db).filter(org_id=org_id).current(now).first()
    )
    await Subscription.replace_held(
        {"org_id": org_id}, now=now, valid_until=..., db=db, plan="pro"
    )
```

Every interval ledger carries `TimestampMixin` (refused at class creation
otherwise): `created_at` is how a ledger knows when its opens were written.

A ledger whose rows are TERMS (an offer's price, a hold's amount) declares
`frozen = True` in its `LedgerConfig`. Every column is then fixed at insert
except the ones a close writes (`valid_until`, `ended_at`, `ended_by`,
`reason`); `valid_until` may only be brought earlier, and not before the
moment of the write — an interval can be cut short, never rewritten
retroactively. The moment is the earlier of the database's `now()` and the
instant the write carries (its `ended_at` when it closes the row, else the
`updated_at` the ORM stamps from `utc_now()`, never before the row's
`created_at`): a ledger closed at `held_now()` from a host whose clock is
behind the database's still closes "now", and one whose subsystem ends
intervals at the database's lock clock (credit, probes, the book's halts)
closes there too; an end past on both clocks is refused; once `ended_at` is set the row is sealed and nothing about it
changes again. No row is ever deleted: the trigger refuses DELETE (sealed or
open, SQLSTATE `23H03`) and `Model.delete()` / `QuerySet.delete()` refuse
before sending it — an interval that should no longer hold is closed.
`open`, `close` and `replace` work unchanged. A
`Meta.mutable_columns` beside it adds changing columns of the model's own:

```python
class Offer(IntervalLedgerMixin, TimestampMixin, Model):
    class Meta:
        table = "offers"
        mutable_columns = ("paused",)

    class LedgerConfig:
        key = ("listing_id",)
        frozen = True

    id: int = Field(primary_key=True, auto=True)
    listing_id: int = Field()
    price: int = Field()
    paused: bool = Field(default=False)
```

It is held the same way as `Meta.immutable_columns` above: a trigger with
SQLSTATE `23H03`, and the ORM refusing before it writes.

History that belongs to someone whose erasure must remove it — an
organization's configuration versions, deleted by its purge — declares
`deletable = True` beside `frozen = True`: every row's columns stay fixed as
above, but a whole row may be deleted (the trigger refuses UPDATE only).
`deletable` without `frozen` is refused when the class is built.

---

## Database Functions

Use native PostgreSQL functions via raw SQL:

```python
# COALESCE — return first non-null value
await db.query("SELECT COALESCE(bio, 'No bio') FROM users WHERE id = $1", 1)

# EXTRACT — pull date/time components
await db.query("SELECT EXTRACT(YEAR FROM created_at) as year FROM articles")

# CONCAT — string concatenation
await db.query("SELECT CONCAT(first_name, ' ', last_name) as full_name FROM users")

# CAST — type conversion
await db.query("SELECT CAST(views AS TEXT) FROM articles WHERE id = $1", 1)

# NOW — current timestamp
await db.query("SELECT * FROM articles WHERE pub_date <= NOW()")

# LOWER / UPPER
await db.query("SELECT * FROM users WHERE LOWER(username) = $1", "alice")

# LENGTH
await db.query("SELECT * FROM articles WHERE LENGTH(title) > $1", 100)

# SUBSTRING
await db.query("SELECT SUBSTRING(title FROM 1 FOR 50) as short_title FROM articles")

# ARRAY_AGG
await db.query("""
    SELECT author_id, ARRAY_AGG(title) as titles
    FROM articles
    GROUP BY author_id
""")

# JSON operators
await db.query(
    "SELECT meta->>'key' FROM articles WHERE meta @> $1::jsonb", '{"type": "tutorial"}'
)

# Window functions
await db.query("""
    SELECT title, views,
        ROW_NUMBER() OVER (ORDER BY views DESC) as rank
    FROM articles
    WHERE published = true
""")

# Common Table Expressions (CTE)
await db.query(
    """
    WITH popular AS (
        SELECT * FROM articles WHERE views > $1
    )
    SELECT a.*, u.name as author_name
    FROM popular a
    JOIN users u ON u.id = a.author_id
""",
    1000,
)
```

---

## Query Cache

Automatic caching with version-based invalidation:

```python
class Article(Model):
    class Meta:
        table = "articles"
        cache_ttl_seconds = 60  # Cache queries for 60 seconds

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
```

When `cache_ttl_seconds` is set, queries are cached automatically. The cache is invalidated when any write operation (`create`, `update`, `delete`, `bulk_create`, `bulk_update`) occurs on the model. FK dependencies are tracked so that a write to a related model also invalidates the cache.

See [Query Cache](query-cache.md) for full documentation including cache warming, statistics, and manual invalidation.

---

## Model Signals

Hook into model lifecycle events with signals:

```python
from hyperdjango.signals import pre_save, post_save, pre_delete, post_delete


@post_save.connect(sender=Article)
async def on_article_saved(sender, instance, created, **kwargs):
    if created:
        print(f"New article: {instance.title}")


@pre_delete.connect(sender=Article)
async def on_article_deleting(sender, instance, **kwargs):
    print(f"About to delete: {instance.title}")


@post_delete.connect(sender=Article)
async def on_article_deleted(sender, instance, **kwargs):
    print(f"Deleted article: {instance.title}")


@pre_save.connect(sender=Article)
async def on_article_saving(sender, instance, **kwargs):
    # Modify before save
    instance.updated_at = datetime.now()
```

Available signals:

| Signal        | When it fires                               |
| ------------- | ------------------------------------------- |
| `pre_save`    | Before `save()` (both INSERT and UPDATE)    |
| `post_save`   | After `save()` (includes `created` boolean) |
| `pre_delete`  | Before `delete()`                           |
| `post_delete` | After `delete()`                            |

See [Signals](signals.md) for the full signal API including custom signals, `pre_init`, `post_init`, and user authentication signals.

---

## Performance

The pg.zig native driver delivers:

- **SELECT by PK**: 2x faster than psycopg3
- **SELECT range**: 4x faster
- **COPY bulk import**: 43x faster (536K rows/sec)
- **Prepared statement caching**: repeated queries skip Parse phase
- **Connection pipelining**: 20 queries in 0.24ms vs 1.40ms sequential

### Performance Tips

1. **Use `select_related()`** for forward FK lookups to avoid N+1 queries.
2. **Use `prefetch_related()`** for reverse FK and M2M lookups.
3. **Use `values()` or `values_list()`** when you only need specific columns.
4. **Use `defer()`** to skip loading large text/binary columns.
5. **Use `only()`** when you need just a few fields from a wide table.
6. **Use `exists()`** instead of `count() > 0` for existence checks.
7. **Use `bulk_create()`** for batch inserts instead of individual `save()` calls.
8. **Use `bulk_update()`** for batch updates instead of individual `save()` calls.
9. **Use `update()`** for SQL-level updates that do not need model validation or signals.
10. **Use `iterator()`** for processing large result sets without loading everything into memory.
11. **Use `select_for_update(skip_locked=True)`** for job queue patterns.
12. **Use `explain(analyze=True)`** to diagnose slow queries.
13. **Use `db.copy_in()`** for truly massive inserts (100K+ rows).
14. **Set `Meta.cache_ttl_seconds`** on read-heavy models for automatic query caching.
15. **Use `F()` expressions** for atomic counter updates to avoid race conditions.

## Database-owned change tokens

For a cached row, declare `Meta.change_token = "cache_version"` and
`cache_version: str = Field(default="", editable=False)`. Model DDL installs a
BEFORE INSERT OR UPDATE trigger which replaces the token with a random UUID string.
ORM updates, bulk writes and SQL writes share this rule, and rollback restores the
prior token. Tokens are opaque equality markers, not ordered revisions or secrets.
Read the token and value from the same query; validate the current token before
serving a cached value. Transactional reads must use the transaction's own snapshot.
A loaded/saved model must be refreshed from the database to observe generated tokens.

`makemigrations` emits the trigger when a model declares `Meta.change_token`
(after the column's `AddColumn`); a hand-written migration can use
`change_token_ddl(table, column)` from `hyperdjango.models` after adding the
non-null TEXT column. Existing rows may begin
with an empty token: the first subsequent write replaces it. Identifiers are
restricted to lowercase PostgreSQL identifiers of at most 63 characters. The token
field must be non-null, non-primary-key TEXT with `editable=False`.
