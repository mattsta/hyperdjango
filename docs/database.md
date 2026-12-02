# Database

pg.zig native PostgreSQL driver -- 2-5x faster than psycopg3. Binary protocol, prepared statement caching, connection pooling, COPY protocol, pipelined queries.

HyperDjango uses a single database backend: the pg.zig native Zig extension compiled into `_hyperdjango_native.so`. There are no fallbacks to asyncpg, psycopg2, or any other Python driver. If the native extension is not built, database operations fail immediately with a clear build instruction.

## Connection

### Database URL Format

Connections use standard PostgreSQL connection URLs:

```
postgres://user:password@host:port/dbname
```

All components are optional with sensible defaults:

| Component  | Default               | Description           |
| ---------- | --------------------- | --------------------- |
| `user`     | OS username (`$USER`) | PostgreSQL role       |
| `password` | (none)                | Role password         |
| `host`     | `localhost`           | Server hostname or IP |
| `port`     | `5432`                | Server port           |
| `dbname`   | (required)            | Database name         |

Examples:

```python
# Full URL
db = Database("postgres://myuser:secret@db.example.com:5432/myapp")

# Minimal — uses OS username, localhost, default port
db = Database("postgres://localhost/myapp")

# With password, default host
db = Database("postgres://admin:hunter2@localhost/myapp")

# TLS, verifying the server against a CA file
db = Database(
    "postgres://app@db.internal/myapp?sslmode=verify-full&sslrootcert=/etc/ssl/db-ca.crt"
)

# A Unix-domain socket directory
db = Database("postgres://app@%2Fvar%2Frun%2Fpostgresql/myapp")

# A primary and a standby: whichever accepts writes
db = Database("postgres://app@db1:5432,db2:5432/myapp?target_session_attrs=read-write")

# A connection service section (~/.pg_service.conf) and a password file
db = Database("postgres:///?service=myapp&passfile=/etc/myapp/pgpass")
```

Every URL parameter — TLS, Unix sockets, host lists with
`target_session_attrs`, Kerberos, the `passfile` / `service` files — and the
one rule for the `PG*` environment variables are on
**[Connecting to PostgreSQL](connecting.md)**, with the timeouts, cancellation
and the driver's metrics.

### Choosing the database — one resolver

"Which database" is resolved by a single authority, `hyperdjango.conf.resolve_database_url()`, so you set **one** variable in whichever convention you prefer and every component agrees — the server / `get_db()`, the production-config guard, the native driver, and every `hyper` CLI command (`setup`, `seed`, `migrate`, `makemigrations`, `shell`, `dbshell`, `inspectdb`, `dumpdata`, `loaddata`). The precedence, first non-empty wins:

| #   | Source                                                                            | Convention                                   |
| --- | --------------------------------------------------------------------------------- | -------------------------------------------- |
| 1   | `HyperApp(database=...)` constructor / Django `HYPERDJANGO_DATABASE_URL`          | explicit override (beats every env var)      |
| 2   | `HYPER_DATABASE_URL` env var / `.env`                                             | framework prefix                             |
| 3   | `DATABASE_URL` env var / `.env`                                                   | 12-factor / libpq URI                        |
| 4   | libpq `PG*` set (`PGDATABASE` + optional `PGHOST`/`PGPORT`/`PGUSER`/`PGPASSWORD`) | assembled when `PGDATABASE` is set           |
| 5   | (none)                                                                            | not configured — callers raise a clear error |

`get_setting("DATABASE_URL")` delegates to this resolver, so setting a single `DATABASE_URL` (or `HYPER_DATABASE_URL`, or the `PG*` set) is enough for both the CLI (`hyper setup`/`seed`) and the running server to use the exact same database — no need to set several variables to the same value.

### Creating a Connection

```python
from hyperdjango.database import Database

db = Database("postgres://user:pass@localhost/mydb")
await db.connect()
```

Leave `max_size` unset: the pool is then sized to the worker count it serves
(see below), and a smaller explicit size is the one way to make statements
wait or fail for a connection.

### Automatic Connection (Recommended)

When using `HyperApp`, database connections are managed automatically. Pass `database=` to the constructor and the pool is created lazily on first query:

```python
from hyperdjango import HyperApp

app = HyperApp(
    title="My App",
    database="postgres://localhost/mydb",  # Auto-connect on first query
)


@app.get("/users")
async def list_users(request):
    # get_db() is called automatically — pool created on first use
    users = await User.objects.all()
    return [u.model_dump() for u in users]
```

The `DATABASE_URL` is stored in the settings system. `get_db()` lazily creates the pool the first time any model query runs. There is no need to manually call `connect()` or `set_db()`.

### Unified Connection Pool

HyperDjango uses a **single shared connection pool** for both the Zig HTTP server and the Python ORM. When `app.run()` starts the Zig server:

1. `get_db()` creates the pool (the pg.zig native pool, sized from the worker count — at least 32)
2. The pool handle is shared with the Zig server via `configure_db_handle()`
3. All database operations — Zig-native model routes and Python ORM queries — use the same pool

Each native worker thread keeps one connection for its life, so the pool must be larger than the worker count; the derived size always is.

### Database Class API

```python
class Database:
    def __init__(
        self,
        url: str,
        min_size: int | None = None,
        max_size: int | None = None,
        search_path: str = "",
    ): ...
```

**Constructor parameters:**

| Parameter     | Type          | Default    | Description |
| ------------- | ------------- | ---------- | ----------- |
| `url`         | `str`         | (required) | PostgreSQL connection URL ([every parameter](connecting.md#the-connection-url)) |
| `min_size`    | `int \| None` | `None`     | Connections opened by `connect()`; the rest open on demand. `None`: the `POOL_MIN_SIZE` setting, else 2 |
| `max_size`    | `int \| None` | `None`     | The pool's size. `None`: the `POOL_SIZE` setting, else derived — the worker threads the native server starts + 8 headroom + the off-loop executor's slots, never below 32 ([Pool](pool.md#how-the-pool-is-sized)). An explicit size below the worker count makes statements fail with `Pool undersized` |
| `search_path` | `str`         | `""`       | Schema search path for every connection (see below) |

`db.capacity` carries the resolved size and the rule that produced it
(`db.capacity.reason`).

### Schema search path

`search_path` names the schema (or comma-separated list of schemas) in which
every connection of the pool resolves unqualified table names. It is sent as a
PostgreSQL **startup parameter**, beside the session timezone — not as a `SET`
after connect:

```python
db = Database("postgres://localhost/app", search_path="tenant_acme")
await db.connect()

# Resolves to tenant_acme.invoices, on every connection of the pool.
rows = await db.query("SELECT * FROM invoices")
```

The distinction matters. The pool opens connections on demand, pins one
permanently to each native worker thread, pins a separate connection for the
length of a transaction, and reopens connections it loses. A `SET search_path`
issued once after `connect()` reaches exactly ONE of those; every other
connection keeps resolving names somewhere else, so the same query answers from
a different table depending on which thread ran it. A startup parameter is part
of every connection the pool will ever open.

The path can also ride on the locator, which is how it survives being handed to
a subprocess through the environment (`hyper setup`, an app server started under
a test, anything reading `DATABASE_URL`):

```bash
export DATABASE_URL='postgres://localhost/app?search_path=tenant_acme'
```

The parameter is taken off the URL before the driver connects and applied as a
connection setting; every other query parameter is left alone. An explicit
`search_path=` argument wins over one on the URL.

Two pools on the SAME database with different search paths are two pools — the
path is part of the pool-deduplication key, because sharing one handle between
them would serve one caller the other's rows. Read back what a live pool holds
with `db.pool_stats()["search_path"]` (empty means the server default); the
value comes from the native pool's own startup parameters, not from what Python
remembers passing.

Values are validated before any connection is attempted: a comma-separated list
of bare schema identifiers (letters, digits, underscore, dollar; not starting
with a digit; `$user` accepted), each within PostgreSQL's 63-byte identifier
limit and the list within 512 bytes. Anything else raises `ValueError` naming
the element at fault, rather than becoming a failed handshake that reads like a
database outage.

Schema-per-tenant deployments use this directly. So does the test runner, which
gives each test file a schema instead of a database (see `docs/testing.md`).

**Connection methods:**

| Method       | Signature                            | Description                                                                                        |
| ------------ | ------------------------------------ | -------------------------------------------------------------------------------------------------- |
| `connect`    | `async def connect(self) -> None`    | Create the connection pool. Calls `_db_configure` in pg.zig. Idempotent -- second call is a no-op. |
| `disconnect` | `async def disconnect(self) -> None` | Close all connections and release the pool. Safe to call multiple times.                           |

**Properties:**

| Property       | Type   | Description                                          |
| -------------- | ------ | ---------------------------------------------------- |
| `is_connected` | `bool` | `True` if pool is active                             |
| `backend`      | `str`  | Returns `"pgzig"` when connected, `"none"` otherwise |
| `url`          | `str`  | Connection URL passed to constructor                 |
| `min_size`     | `int`  | Connections opened at `connect()` (resolved)         |
| `max_size`     | `int`  | The pool's size (resolved)                           |
| `search_path`  | `str`  | Schema path in effect; `""` is the server default    |

### Global Database Instance

HyperDjango maintains a single global database instance via `get_db()`:

```python
from hyperdjango.database import get_db

db = get_db()  # Auto-creates from DATABASE_URL on first call
```

`get_db()` behavior:

- **First call**: reads `DATABASE_URL` from settings, creates a `Database` instance, connects the pool, returns it
- **Subsequent calls**: returns the cached instance (thread-safe, double-check locking)
- **No DATABASE_URL**: raises `RuntimeError` with a clear message

The `HyperApp` class pushes `database=` into `DATABASE_URL` automatically:

```python
from hyperdjango import HyperApp

app = HyperApp(database="postgres://localhost/myapp")
# db is connected and set_db() called during app startup
```

## Queries

### query -- Multiple Rows

```python
async def query(self, sql: str, *args) -> list[dict[str, Any]]
```

Execute a SQL query and return all rows as a list of dictionaries. Column names come from `_db_get_last_columns()` which returns `list[tuple[str, int]]` (name, OID pairs).

```python
# All users over 18
rows = await db.query("SELECT * FROM users WHERE age > $1", 18)
# [{"id": 1, "name": "Alice", "age": 30}, {"id": 2, "name": "Bob", "age": 25}]

# With multiple parameters
rows = await db.query(
    "SELECT * FROM orders WHERE user_id = $1 AND status = $2", user_id, "shipped"
)

# Empty result returns empty list
rows = await db.query("SELECT * FROM users WHERE id = $1", 999999)
# []
```

**Parameters use `$1`, `$2`, ... positional placeholders** (PostgreSQL native protocol), not `%s` or `?`.

### query_one -- Single Row

```python
async def query_one(self, sql: str, *args) -> dict[str, Any] | None
```

Execute a query and return the first row as a dictionary, or `None` if no rows match.

```python
user = await db.query_one("SELECT * FROM users WHERE id = $1", 1)
if user:
    print(user["name"])  # "Alice"

# Returns None for no match
missing = await db.query_one("SELECT * FROM users WHERE id = $1", 999999)
assert missing is None
```

### query_val -- Single Scalar

```python
async def query_val(self, sql: str, *args) -> Any | None
```

Execute a query and return the first column of the first row. Ideal for aggregates and existence checks.

```python
count = await db.query_val("SELECT COUNT(*) FROM users")
# 42

exists = await db.query_val(
    "SELECT EXISTS(SELECT 1 FROM users WHERE email = $1)", email
)
# True or False

max_age = await db.query_val("SELECT MAX(age) FROM users")
# 98
```

### execute -- INSERT/UPDATE/DELETE

```python
async def execute(self, sql: str, *args) -> int
```

Execute a statement that modifies data and return the **affected-row count** as a
plain `int` — `1` for a single-row insert, `5` for an update that touched five
rows, `0` when nothing matched.

```python
# Insert
rows = await db.execute(
    "INSERT INTO users (name, email) VALUES ($1, $2)", "Alice", "alice@example.com"
)
# 1

# Update — how many rows changed?
changed = await db.execute(
    "UPDATE users SET active = $1 WHERE last_login < $2", False, cutoff_date
)
# 15

# Delete — act on the count directly, no parsing
deleted = await db.execute("DELETE FROM sessions WHERE expires_at < NOW()")
if deleted:
    logger.info("purged %d expired sessions", deleted)
# 203
```

The count comes straight from PostgreSQL's command tag. Use it directly — there
is no status string to `.split()` or pattern-match. `QuerySet.update()` and
`QuerySet.delete()` return this same integer.

### execute_many -- Batch Execution

```python
async def execute_many(self, sql: str, args_list: list[tuple]) -> None
```

Execute the same statement with multiple parameter sets. Each set is executed sequentially.

```python
await db.execute_many(
    "INSERT INTO tags (name) VALUES ($1)", [("python",), ("zig",), ("postgresql",)]
)
```

### Parameter Types

Parameters are converted to PostgreSQL wire types automatically:

| Python Type | PostgreSQL Type | Example            |
| ----------- | --------------- | ------------------ |
| `int`       | `int4` / `int8` | `42`               |
| `float`     | `float8`        | `3.14`             |
| `str`       | `text`          | `"hello"`          |
| `bool`      | `bool`          | `True`             |
| `None`      | `NULL`          | `None`             |
| `bytes`     | `bytea`         | `b"\x00\x01"`      |
| `datetime`  | `timestamptz`   | `datetime.now()`   |
| `date`      | `date`          | `date.today()`     |
| `UUID`      | `uuid`          | `uuid.uuid4()`     |
| `Decimal`   | `numeric`       | `Decimal("19.99")` |
| `list[int]` | `int4[]`        | `[1, 2, 3]`        |
| `list[str]` | `text[]`        | `["a", "b"]`       |
| `dict`      | `jsonb`         | `{"key": "val"}`   |

#### Lists and dicts bind to both JSONB and native array columns

A Python `list` or `dict` binds correctly whether the target column is `JSONB`
**or** a native PostgreSQL array (`int[]`, `text[]`, `timestamptz[]`, …) — the
driver coerces to whichever the column expects:

- Into a **`JSONB`** column, values are stored as canonical JSON. An empty list
  becomes `[]` and an empty dict becomes `{}` (not the ambiguous `{}` that a
  text-only encoding produced for both).
- Into a **native array** column, a `list` is encoded as a PostgreSQL array
  literal — including the empty list as an empty array (`{}`) — for the
  `int`/`text`/`bool`/`float`/`numeric`/`timestamp[]` element types.

```python
# JSONB column — stored as JSON, empty containers disambiguated
await db.execute("INSERT INTO docs (meta) VALUES ($1)", {"k": "v"})
await db.execute("INSERT INTO docs (meta) VALUES ($1)", [])  # -> []
await db.execute("INSERT INTO docs (meta) VALUES ($1)", {})  # -> {}

# Native int[] column — same Python list, encoded as a PG array
await db.execute("INSERT INTO points (coords) VALUES ($1)", [10, 20, 30])
```

You can bind a Python list or dict directly; there is no need to pre-encode it to a JSON string.

#### Any JSON value: `jsonb_param`

A dict or a list binds as its document, but a scalar is sent as its text, so a
`str` bound to a jsonb parameter reaches the server as `abc` (not JSON) and
`"5"` reads back as the number 5. `jsonb_param(value)` binds any JSON value —
an object, an array, a string, a number, a boolean, `None` as JSON `null` — as
itself:

```python
from hyperdjango.database import jsonb_param

await db.execute(
    "INSERT INTO events (value) VALUES ($1)", jsonb_param("5")
)  # the string "5"
await db.query_val("SELECT jsonb_typeof($1)", jsonb_param(None))  # 'null'
await db.query_val("SELECT $1::jsonb[]", [jsonb_param(1), jsonb_param("a")])  # [1, 'a']
```

It returns a `Jsonb` (`from hyperdjango.database import Jsonb`), the
platform's one jsonb parameter type: the native bind path declares the
parameter jsonb, so it is jsonb in every SQL context — `SELECT $1`,
`jsonb_typeof($1)`, `$1 -> 'k'` — not only where a column coerces it, and an
array of them binds as `jsonb[]`. The Django backend writes the same type as a
`'…'::jsonb` literal. `str()` of one is its document. For SQL `NULL`, bind
`None` itself; a value with no JSON form (NaN, bytes, a datetime, a non-str
key) is a `ValueError` naming it.

#### What the JSON a parameter carries is built from

The document is written by the extension's own serializer, in Zig, straight
into the parameter buffer — no `json.dumps`, and nothing shared touched per
value. Two consequences are visible if you look at the bytes rather than at
the value: the document is compact (no space after `:` or `,`), and non-ASCII
is written as its own UTF-8 rather than as `\uXXXX` escapes. A `jsonb` column
normalises both away; a `json` column keeps the text it is given, so its
`::text` differs while the value it parses to does not.

A value JSON has no form for is refused by name, with the parameter's index,
before the statement is sent — rather than stored as something else, or left
for the server to reject with a message that names neither:

| Value inside a bound dict or list                   | Result                                                            |
| --------------------------------------------------- | ----------------------------------------------------------------- |
| `float("nan")`, `float("inf")`, `float("-inf")`     | `ValueError` naming the float — no JSON column can hold it        |
| `bytes` / `bytearray`                               | `ValueError` — decode them first                                  |
| a key that is not `str`/`int`/`float`/`bool`/`None` | `ValueError` naming the key's type                                |
| an object with no JSON form                         | `ValueError` carrying "Object of type X is not JSON serializable" |
| nesting deeper than 512 levels                      | `ValueError` naming the depth                                     |

A value with one obvious JSON form is written as it, the same way every other
JSON surface in the platform writes it: an `Enum` member as its value, a
`datetime`/`date`/`time` as its `isoformat()`, a `Decimal` or `UUID` as its
canonical text, and a `set` as an array.

### Result serialization to JSON

The native fast path (`db.query_json`, and REST list/retrieve when
`use_native_json=True`) renders PostgreSQL rows straight from the binary wire
protocol into JSON bytes — no intermediate Python objects. To stay lossless and
always emit **valid** JSON, a few types map to a JSON form that is not the
"obvious" one. These transformations are stable and intentional:

| PostgreSQL type               | JSON form           | Notes                                                                                                                                                                                                          |
| ----------------------------- | ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `int2/4/8`                    | number              | —                                                                                                                                                                                                              |
| `float4/8` (finite)           | number              | Shortest round-trip decimal at the value's own width, in `repr(float)` notation (`1.0`, `1e-05`); `0.1::float4` is `0.1`.                                                                                      |
| `float4/8` (`NaN`/`±Inf`)     | bare token          | `NaN` / `Infinity` / `-Infinity`, as `fast_json_dumps` and `json.dumps` write them; `json.loads` and the platform parser read them back as the float.                                                          |
| `numeric` / `decimal`         | **string**          | Exact decimal, e.g. `"19.99"`. A JSON _number_ is an IEEE-754 double and would silently lose precision past ~15–17 digits — so NUMERIC is a string. `NaN`/`Infinity`/`-Infinity` too. Parse with `Decimal()`.  |
| `money`                       | **string**          | Sign-correct decimal, e.g. `"-0.50"` (matches `str(Decimal)`).                                                                                                                                                 |
| `bool`                        | `true` / `false`    | —                                                                                                                                                                                                              |
| `text`/`varchar`/`char`/enum  | string              | —                                                                                                                                                                                                              |
| `json` / `jsonb`              | embedded JSON       | Embedded compact: whitespace outside strings removed, as `fast_json_dumps` writes the parsed value.                                                                                                            |
| `timestamp`                   | string              | ISO-8601 `YYYY-MM-DDTHH:MM:SS[.ffffff]` with no zone — the column states none. Sub-second preserved.                                                                                                           |
| `timestamptz`                 | string              | The same civil part carrying the `+00:00` offset its type calls for. Byte-identical to `isoformat()` on the aware datetime the object path decodes from the same bytes, so the two paths stay interchangeable. |
| `date`                        | string              | `YYYY-MM-DD`. A BC/out-of-range date → `null` (not representable).                                                                                                                                             |
| `time`                        | string              | `HH:MM:SS[.ffffff]`; PostgreSQL's `24:00:00` is preserved verbatim.                                                                                                                                            |
| `uuid`                        | string              | Canonical lowercase hyphenated.                                                                                                                                                                                |
| `bytea`                       | **string**          | PostgreSQL `\xDEADBEEF` hex (never raw bytes — those aren't valid JSON/UTF-8).                                                                                                                                 |
| `macaddr`/`macaddr8`          | string              | Colon-hex, e.g. `"08:00:2b:01:02:03"`.                                                                                                                                                                         |
| `oid`/`xid`/`cid`/`xid8`      | number              | The unsigned number PostgreSQL's `::text` prints.                                                                                                                                                              |
| `regclass`/`regtype`/… `reg*` | number              | The OID. The server's `::text` prints a name, but the binary form carries only the OID; select `x::text` for the name.                                                                                         |
| `tid`                         | string              | `"(block,offset)"`, its `::text` form.                                                                                                                                                                         |
| arrays (incl. multi-dim)      | JSON array          | Element type mapped per this table; nesting preserved.                                                                                                                                                         |
| range types                   | `null`              | Not yet binary-decoded — emitted as `null` rather than a mangled value.                                                                                                                                        |
| other binary types            | **`\x`-hex string** | Any type without a dedicated decoder is emitted as a lossless hex string, never raw.                                                                                                                           |
| `NULL`                        | `null`              | —                                                                                                                                                                                                              |

The key rule: **a value is never silently dropped**. Types with no JSON literal
(arbitrary-precision decimals, binary blobs) become strings that round-trip and
non-finite floats become the bare tokens that read back as the float — never
`null`. Only genuinely undecodable inputs (a BC date, an
unsupported range) become `null`, and never poison the connection.

The object path (`db.query` / `db.query_one`) instead returns native Python
objects — `Decimal`, `datetime`, `bytes`, `float('inf')`, `uuid.UUID` — so use
it when you want typed values rather than JSON text.

### Native auto-CRUD routes

`app.add_db_route(...)` registers a route the Zig server answers **entirely in
native code** — HTTP request → native router → row → JSON bytes → socket, never
entering Python. It writes every value through the same renderer per type
as `db.query_json` (the Zig layer's `pg.types.render` owns them), so a row
reads the same through a native route as through `query_json`.

```python
# GET /articles/{id}  →  SELECT * FROM articles WHERE id = $1, served natively
app.add_db_route(
    "GET",
    "/articles/{id}",
    table="articles",
    op="select_one",
    pk_column="id",
    pk_param="id",
)
```

> ⚠️ **Security — this bypasses the entire Python request cycle.** No middleware
> runs, which means **no authentication, no tenancy scoping, no rate limiting, and
> no per-object permission checks**. A `select_one` route is a raw
> `SELECT … WHERE {pk} = $1` — anyone who can reach the URL can read any row by
> primary key. Use it **only** for data that is already fully public and
> non-tenant-scoped (a published article, a public product catalog). For anything
> user-owned, tenant-scoped, or access-controlled, use a normal `@app.get` view or
> a `ModelViewSet` so auth/tenancy middleware applies. `table` must be a fixed
> string — never interpolate request input into it.

Ops: `select_one`, `select_list`, `insert`, `delete`, `custom_query`,
`custom_query_single`.

#### Which database a native route reads

`using=` names a connection alias — the same vocabulary `QuerySet.using()` and
`get_connections()` take — and binds the route to that pool:

```python
app.add_db_route(
    "GET", "/articles/{id}", table="articles", op="select_one", using="replica"
)
```

Omit it and the route reads the app's own database. The alias is resolved to its
pool ONCE, while the route is registered with the native server at startup, and
the route answers from that pool for the life of the process; the connection has
to be open by then, so configure it before `app.run()`. An alias nothing
configured is a startup error naming the route — a native route cannot pick up a
pool later, and refusing to start is recoverable in a way that serving the wrong
database is not.

Before a route carried a handle, one in a multi-database app read whichever pool
the process had configured most recently, which is not a property of the route at
all. Cached answers are keyed by pool as well, so two routes naming the same
table in two databases never serve each other's rows.

#### The connection these routes borrow

A native route takes the same pooled connection the ORM uses — a Zig HTTP worker
thread owns one connection for its whole life, and both an auto-CRUD request and
a `db.query_json` on that thread get that one. It is handed back in the state it
was borrowed in: every result the responder stops reading (the single row of a
`select_one`, a list that filled the 64 KiB response buffer, an `INSERT …
RETURNING`) is drained to `ReadyForQuery` before the connection is released, so
nothing the route did is visible to whatever queries next.

That matters because the alternative is not a slow query, it is a dead process.
A connection left mid-result fails pg.zig's `canQuery()` on its next use and
comes back `ConnectionBusy` — reported as `Query failed` with no PostgreSQL error
behind it, permanently, on that thread. If you write a native responder of your
own, this is the invariant to keep: a result you stop reading early must be
drained, not just deinitialised.

#### When one fails

An auto-CRUD route refuses in the platform's unified shape, like every other
error the native server originates:

```json
{ "detail": "Not found", "status": 404 }
```

A row that is not there is 404, a request the route cannot read is 400, a query
that fails is 500 (whose `detail` names the underlying error), and a pool with
nothing to give is 503. No `error` key, no bespoke structure — a client parses a
failure from these paths exactly as it parses one from anywhere else.

#### What a browser gets

The data these routes are for — a published article, a product catalogue — is
exactly the data a browser client fetches cross-origin, so the CORS policy has
to reach a response the middleware chain never sees. It does, without any of the
rest of the chain coming with it:

- the **preflight** (`OPTIONS` carrying `Access-Control-Request-Method`) is
  dispatched into the middleware chain like every other preflight, and
  `CORSMiddleware` answers it;
- the **actual** request is answered natively and carries the CORS headers
  `CORSMiddleware` itself rendered for the request's `Origin` at startup — plus
  the static `SecurityHeadersMiddleware` block, if that is installed;
- **nothing else runs.** A `RateLimitMiddleware` on the app does not count these
  requests; no `@app.middleware` of yours observes one.

See [docs/middleware.md](middleware.md#cors-on-a-native-auto-crud-route) for the
statement in full and the measurement behind it. These routes exist only on the
native server: served through ASGI the app has no such route and the path 404s.

## Query Plan Analysis (EXPLAIN)

Analyze query performance with the native `db.explain()` API. Returns structured results with plan tree parsing, index usage detection, and execution timing.

### Basic Usage

```python
# Plan without executing
result = await db.explain("SELECT * FROM users WHERE id = $1", 1)
print(result.plan.node_type)  # "Index Scan"
print(result.text)  # Full text plan

# With execution timing
result = await db.explain("SELECT * FROM users", analyze=True)
print(result.execution_time)  # 0.042 ms

# With buffer stats
result = await db.explain(
    "SELECT * FROM posts ORDER BY hot_score DESC LIMIT 30", analyze=True, buffers=True
)
print(result.execution_time)  # 0.07 ms
```

### ExplainResult API

```python
result = await db.explain(sql, *args, analyze=True)

result.text  # Full text plan output
result.plan  # Root ExplainNode (structured tree)
result.execution_time  # Execution time in ms (analyze only)
result.planning_time  # Planning time in ms (analyze only)
result.analyzed  # Whether ANALYZE was used

# Convenience properties
result.has_seq_scan  # True if any sequential scan on tables
result.seq_scan_tables  # ["users", "posts"] — tables using seq scan
result.index_scans  # [ExplainNode(...)] — all index scan nodes
result.all_nodes  # Flat list of all plan tree nodes
```

### ExplainNode Properties

```python
node = result.plan
node.node_type  # "Index Scan", "Seq Scan", "Limit", etc.
node.relation  # Table name ("users")
node.index_name  # Index used ("idx_users_email")
node.actual_rows  # Rows returned (analyze only)
node.actual_total_time  # Time in ms (analyze only)
node.shared_hit_blocks  # Buffer cache hits
node.shared_read_blocks  # Disk reads
node.children  # Child nodes in plan tree
node.is_seq_scan  # True if Seq Scan
node.is_index_scan  # True if Index Scan / Index Only Scan
```

### Performance Testing

```python
# Assert index usage in tests
result = await db.explain(
    "SELECT * FROM posts WHERE is_deleted = false ORDER BY hot_score DESC LIMIT 30",
    analyze=True,
)
assert not result.has_seq_scan, f"Seq scan on: {result.seq_scan_tables}"
assert result.execution_time < 5.0, f"Too slow: {result.execution_time}ms"
```

## Transactions

### Basic Transaction

```python
async with db.transaction():
    await db.execute("INSERT INTO orders (user_id) VALUES ($1)", user_id)
    await db.execute("UPDATE inventory SET stock = stock - 1 WHERE id = $1", item_id)
    # Auto-commits on success, rolls back on exception
```

### Nested Transactions (Savepoints)

Nested `transaction()` calls use PostgreSQL savepoints. Inner failures only roll back to the savepoint, not the outer transaction:

```python
async with db.transaction():  # BEGIN
    await db.execute("INSERT INTO users ...")
    try:
        async with db.transaction():  # SAVEPOINT sp_2
            await db.execute("INSERT INTO audit ...")
            raise ValueError("oops")
    except ValueError:
        pass  # ROLLBACK TO SAVEPOINT sp_2
    # Outer transaction continues
    await db.execute("INSERT INTO logs ...")
# COMMIT (users + logs committed, audit rolled back)
```

### Named Savepoints

```python
async with db.transaction(savepoint_name="my_save"):
    await db.execute("INSERT INTO users ...")
    # Uses SAVEPOINT my_save / RELEASE SAVEPOINT my_save
```

### atomic() Alias

`db.atomic()` is a Django-compatible alias for `db.transaction()`:

```python
async with db.atomic():
    await db.execute("INSERT INTO orders ...")
```

### Transaction Nesting Depth

Transaction depth is tracked per thread (and per task on a multiplexing loop). The outermost call issues `BEGIN`/`COMMIT`, inner calls issue `SAVEPOINT`/`RELEASE SAVEPOINT`. This is fully safe under free-threaded Python 3.15t.

## Connection Pooling

pg.zig manages a connection pool internally with the following behavior:

- **Pool sizing**: `min_size` connections at `connect()`, growing on demand to `max_size` — both resolved from settings when not passed ([above](#database-class-api))
- **Thread-owned connections**: each native worker thread keeps its own connection for life, eliminating contention on the hot path
- **Checked before use**: every idle connection is checked with a non-blocking peek before it is handed out, and one the server dropped is replaced first; connections rotate under `POOL_MAX_LIFETIME_SECONDS` / `POOL_MAX_QUERIES` ([Connecting → The pool's connections](connecting.md#the-pools-connections))
- **Graceful shutdown**: `disconnect()` closes the pool; a thread waiting for a connection is woken with `PoolClosed`

### Holding one connection for a block

A thread the platform starts (a task worker, an executor thread, a job
fleet's database thread — anything from `hyperdjango.threadstart`) does not
keep a connection: each statement takes one from the pool and gives it back,
and the pool resets the session on the give-back (`RESET ALL; CLOSE ALL;
UNLISTEN *`, one round trip). A loop of short statements on such a thread
therefore pays two round trips per statement. `hold_connection()` holds one
connection for the block instead:

```python
async with db.hold_connection():
    while (row := await db.query_one(CLAIM_SQL, queue)) is not None:
        await db.execute(FINISH_SQL, row["id"])
```

Every statement in the block still commits on its own — no transaction is
open (`db.in_transaction()` is False, `on_commit` runs at once) — and the
session is reset once, when the connection goes back. A `transaction()`
opened inside the block runs BEGIN … COMMIT on the held connection and leaves
it held. Inside a transaction, inside another held block, and on a thread
that already owns a connection for its life (a native request worker on its
own loop) the block changes nothing. `hyper jobs bench` runs each concurrent
flow inside one (`hyperdjango.jobs.bench.timed_flows`).

### Pool Statistics

```python
stats = db.pool_stats()
stats["total"], stats["available"], stats["in_use"]  # size, free, checked out
stats["waiters"], stats["timeout_count"]  # waiting now, waits that ran out
stats["host"], stats["tls_version"]  # where the newest connection went, how
```

Every key is listed in
[Connecting → Observing the driver](connecting.md#observing-the-driver); the
same counters are the `hyperdjango_pool_*` gauges with telemetry on.

### Pool Sizing

The derived size is right for the serving pool: one connection per native
worker thread, 8 of headroom and the off-loop executor's slots, never below 32
([Pool → How the pool is sized](pool.md#how-the-pool-is-sized)). Size a pool
yourself only when it is not the serving pool — a reporting pool can be small:

```python
reports = Database("postgres://localhost/analytics", max_size=4)
```

Across every process, the pools' sizes must fit PostgreSQL's
`max_connections`. When they do not, lower `THREAD_POOL_SIZE` (the pool
follows it down) rather than the pool below the worker count.

## Prepared Statement Caching

pg.zig automatically caches prepared statements. When you execute the same SQL string repeatedly, the Parse phase is skipped on subsequent calls:

```python
# First call: Parse + Bind + Execute
user = await db.query_one("SELECT * FROM users WHERE id = $1", 1)

# Second call: Bind + Execute only (Parse skipped)
user = await db.query_one("SELECT * FROM users WHERE id = $1", 2)
```

**Performance impact**: 33% faster on repeated queries. First-query warmup is 7.7x faster (494us to 65us) when the statement is already cached.

The cache is thread-safe, protected by mutexes in the Zig layer. `hyperdjango.db.pgzig_connection.stmt_cache_stats()` reports its hits, misses, evictions and entries, and `hyper doctor`'s `database/stmt_cache` grades the hit rate.

## Connection Pipelining

Execute multiple independent queries in a single network round-trip:

```python
async def pipeline(self, queries: list[str]) -> list[list[tuple]]
```

```python
results = await db.pipeline(
    [
        "SELECT COUNT(*) FROM users",
        "SELECT COUNT(*) FROM orders",
        "SELECT COUNT(*) FROM products",
    ]
)
# [[( 1542,)], [(8923,)], [(456,)]]
```

**Performance**: 20 queries in 0.24ms vs 1.40ms sequential (5.74x faster). Pipeline sends all queries in one TCP write and reads all responses in one TCP read.

**Note**: Pipeline returns raw tuples, not dicts. Each result is a `list[tuple]` matching the query's columns. The strings take no bind parameters (each is a simple-protocol query); a query the server refuses raises its typed error naming which query failed — outside a transaction the others still ran.

## COPY Protocol

PostgreSQL's COPY protocol for bulk data loading. 42.8x faster than row-by-row INSERT:

```python
count = await db.copy_from(
    "users",
    ["name", "age"],
    [("Alice", 30), ("Bob", 25), ("Charlie", 35)],
)
lines = await db.copy_to("COPY users TO STDOUT")  # read each with decode_copy_row
```

**Benchmark**: 536K rows/sec via COPY vs 12K rows/sec via INSERT. Use COPY for any bulk import of 1,000+ rows.

## Supported Types

30+ PostgreSQL types with native binary decoding in the Zig layer. No Python-side type conversion overhead.

| Category    | PostgreSQL Types                  | Python Type              |
| ----------- | --------------------------------- | ------------------------ |
| Integer     | `int2` (smallint)                 | `int`                    |
|             | `int4` (integer)                  | `int`                    |
|             | `int8` (bigint)                   | `int`                    |
| Float       | `float4` (real)                   | `float`                  |
|             | `float8` (double)                 | `float`                  |
| Text        | `text`, `varchar`, `char`, `name` | `str`                    |
| Boolean     | `bool`                            | `bool`                   |
| Date/Time   | `timestamp`                       | `datetime` (naive)       |
|             | `timestamptz`                     | `datetime` (aware, UTC)  |
|             | `date`                            | `date`                   |
|             | `time`                            | `time`                   |
|             | `timetz`                          | `time` (with tzinfo)     |
|             | `interval`                        | `timedelta`              |
| Binary      | `bytea`                           | `bytes`                  |
| JSON        | `json`, `jsonb`                   | `dict` / `list` / scalar |
| UUID        | `uuid`                            | `UUID`                   |
| Numeric     | `numeric` / `decimal`             | `Decimal`                |
| Money       | `money`                           | `str` (formatted)        |
| Network     | `inet`                            | `str`                    |
|             | `cidr`                            | `str`                    |
| Bit         | `bit`, `varbit`                   | `str`                    |
| XML         | `xml`                             | `str`                    |
| Replication | `pg_lsn`                          | `str`                    |
| System      | `oid`, `xid`, `cid`, `xid8`       | `int`                    |
|             | `regclass`, `regtype`, … `reg*`   | `int` (the OID)          |
|             | `tid`                             | `str` `(block,offset)`   |
| Key-Value   | `hstore`                          | `dict[str, str]`         |
| Arrays      | `int4[]`, `int8[]`                | `list[int]`              |
|             | `text[]`, `varchar[]`, `name[]`   | `list[str]`              |
|             | `bool[]`                          | `list[bool]`             |
|             | `float4[]`, `float8[]`            | `list[float]`            |
|             | `timestamp[]`, `timestamptz[]`    | `list[datetime]`         |
| Custom      | enum types                        | `str`                    |

### Custom Enum Types

PostgreSQL custom enum types are supported via dynamic OID registration:

```python
# Auto-discover all enum types in the database
await db.execute("CREATE TYPE mood AS ENUM ('happy', 'sad', 'neutral')")

# pg.zig registers the OID automatically when it encounters the type
row = await db.query_one("SELECT 'happy'::mood AS current_mood")
# {"current_mood": "happy"}  -- returned as str
```

No registration call is needed: the first time a pool meets a result type it has not seen, it reads the type from the catalogue once and decodes it from then on.

## Connection Lifecycle

```
Database("postgres://...")      # 1. Create instance (no connection)
    |
await db.connect()              # 2. Call _db_configure() in pg.zig
    |                           #    - Parse URL, resolve host
    |                           #    - TCP connect (non-blocking + poll)
    |                           #    - PostgreSQL startup handshake
    |                           #    - Allocate connection pool
    |                           #    - Returns pool handle (int)
    |
await db.query(...)             # 3. Acquire connection from pool
    |                           #    - Check prepared statement cache
    |                           #    - Send Parse/Bind/Execute (binary protocol)
    |                           #    - Decode response tuples
    |                           #    - Return connection to pool
    |
await db.disconnect()           # 4. Call _db_close_pool()
                                #    - Drain active connections
                                #    - Free pool memory
```

### Connection Timeouts

`CONNECT_TIMEOUT_MS` (10 s) bounds one whole connect — name lookup, TCP,
TLS or GSS, authentication and the `target_session_attrs` probe, shared across
a host list. `QUERY_TIMEOUT_MS` sets PostgreSQL's `statement_timeout` on every
connection; `db.transaction(statement_timeout_seconds=)` bounds one
transaction. All of them, and the acquire and keepalive bounds:
[Connecting → Timeouts](connecting.md#timeouts).

### Timing out a query from Python

`asyncio.timeout()` / `task.cancel()` around a query cancels it on the server
only where the query was offloaded — on a multiplexing loop (the shared
WebSocket loops, a job fleet). On every native HTTP handler, a script or a
test the query runs inline: it runs to its end (an autocommit statement
commits) and the cancellation lands afterwards. Bound a query there with the
server's timeout:

```python
async with db.transaction(statement_timeout_seconds=2.0):
    rows = await db.query("SELECT * FROM report_rows")
```

[Connecting → What the caller sees](connecting.md#what-the-caller-sees) has
the full table.

## Error Handling

### Typed exception hierarchy — one contract for both paths

Every database failure — from the direct-SQL interface (`query`, `query_one`,
`query_val`, `execute`, `execute_many`, `pipeline`, `copy_*`, `explain`) **and**
from the ORM (`Model` / `QuerySet`) built on top of it — raises **one** typed
exception hierarchy. A given PostgreSQL error surfaces as the **identical** class
whichever path reached it, because both classify at the same native FFI boundary
(the same classifier the Django backend's cursor path uses). A raw `RuntimeError`
carrying PostgreSQL error text never reaches a caller.

The class is chosen by the error's **SQLSTATE**, never by its message: each
SQLSTATE class goes to the DB-API 2.0 category its SQL-standard meaning belongs
to — so a division by zero (`22012`) is a
`DataError`, and a `RAISE EXCEPTION 'duplicate key ...'` is not mistaken for a
unique violation. Every error carries `.sqlstate` (a five-character `str`) and
`.constraint_name` (the constraint the server named, `""` when none) and
`.server_message` (the server's own words — or the driver's explanation —
without the driver's prefix and SQL excerpt). `exc.operator_message(what)` is
what to show an operator: `"claiming jobs: relation \"jorb\" does not exist
(SQLSTATE 42P01)"` — what failed, the server's words and the code, never the
driver's bookkeeping or the SQL. A failure
the server never answered carries the SQL standard's client code: `08001`
could not connect and no server answered (a connection the server REFUSED is
an `OperationalError` carrying the server's code, `3D000`, `28P01`, ...),
`08003` no connection to run on, `08006` the connection
failed mid-statement, `22000` a parameter the encoder refused, `53300` the pool
could not hand this thread a connection.

The classes are importable from `hyperdjango.db`:

```python
from hyperdjango.db import IntegrityError, is_unique_violation
```

The full hierarchy lives in `hyperdjango.db.pgzig_connection`. It is the
framework's own; the Django backend exposes it as its DB-API module
(`hyperdjango.db.dbapi`, the wrapper's `Database`), so Django's
`DatabaseErrorWrapper` re-raises each class as the Django class of the same
name, with the original as its `__cause__`:

| Exception                                     | SQLSTATE                         | Raised for                                                                                 |
| --------------------------------------------- | -------------------------------- | ------------------------------------------------------------------------------------------ |
| `DataError`                                   | class `22`                       | division by zero, invalid input syntax, value out of range                                 |
| `InvalidParameterValue` (a `DataError`)       | `22023`                          | bad parameter value, `SET ROLE` to a nonexistent role                                      |
| `IntegrityError`                              | class `23`                       | unique (`23505`), foreign-key, not-null, check violations                                  |
| `ProgrammingError`                            | classes `42`, `3D`, `3F`, `P` …  | syntax error, undefined table/column/function, insufficient privilege                      |
| `DuplicateTable`                              | `42P07`                          | relation `... already exists`                                                              |
| `DuplicateDatabase`                           | `42P04`                          | `CREATE DATABASE ... already exists`                                                       |
| `OperationalError`                            | classes `08`, `53`, `55`, `57` … | connection loss, no connection, resource exhaustion, object in use                         |
| `TransactionRollback` (an `OperationalError`) | class `40`                       | serialization failure, deadlock — retry the whole transaction                              |
| `QueryCanceled` (an `OperationalError`)       | `57014`                          | `statement_timeout` passed (`transaction(statement_timeout_seconds=)`), or cancelled — an HTTP 503 |
| `TransactionConnectionLost` (an `OperationalError`) | `08H01`             | the connection a transaction was open on failed or was ended by the server; every statement refused unsent until ROLLBACK (see transactions.md "Lost Connections") — an HTTP 503 |
| `InternalError`                               | classes `24`, `25`, `XX`         | invalid cursor/transaction state, internal error                                           |
| `NotSupportedError`                           | class `0A`                       | feature not supported                                                                      |
| `DatabaseError`                               | —                                | base; a failure that carries no code (a result that could not decode)                      |

The shape is DB-API 2.0's: `except DatabaseError` catches every database error
the driver raises, and a specific class narrows by code.

```
Error
├── InterfaceError
└── DatabaseError
    ├── DataError ── InvalidParameterValue
    ├── OperationalError ── TransactionRollback, QueryCanceled, TransactionConnectionLost
    ├── IntegrityError
    ├── InternalError
    ├── NotSupportedError
    └── ProgrammingError
        ├── DuplicateTable
        └── DuplicateDatabase
```

So a broad `except DatabaseError:` catches every classified server error while
narrower classes catch a specific cause — and `except OperationalError:` never
catches a constraint violation. `Error` is the root; `InterfaceError` (a fault
in the driver rather than in the database) is deliberately outside
`DatabaseError`.

```python
from hyperdjango.db import IntegrityError

try:
    await User.objects.create(email="alice@example.com")
except IntegrityError:
    # Any constraint violation — unique, FK, not-null, or check.
    ...
```

#### Narrowing a unique violation — `is_unique_violation`

Because a single `IntegrityError` covers unique, foreign-key, not-null, and
check violations, `isinstance(exc, IntegrityError)` does not single out a
duplicate key. `is_unique_violation(exc)` narrows to exactly the
unique/duplicate-key case (the distinction `get_or_create` /
`update_or_create` rely on to turn a lost insert race into a clean re-read):

```python
from hyperdjango.db import IntegrityError, is_unique_violation

try:
    await Account.objects.create(email=email)
except IntegrityError as exc:
    if is_unique_violation(exc):
        account = await Account.objects.filter(email=email).get()  # already exists
    else:
        raise  # FK/not-null/check — real error
```

#### `RuntimeError` is reserved for framework preconditions

A failure that is **not** a PostgreSQL result — calling a query method before
`connect()`, or the native extension not being built — is a framework
precondition and keeps raising a plain `RuntimeError`. It has no place in the
Postgres error hierarchy, so `except DatabaseError:` never masks a "not
connected" bug.

### Connection Errors

A connect ends in one of three ways besides success:

```python
from hyperdjango.database import Database
from hyperdjango.db import OperationalError

db = Database("postgres://localhost/nonexistent_db")
try:
    await db.connect()
except ValueError as e:
    # The URL or a parameter was refused before anything was sent:
    # "connection URL parameter 'sslmode' is not one of disable, allow, ..."
    print(e)
except OperationalError as e:
    # The connect failed. When PostgreSQL refused the session, e.sqlstate is
    # the server's code -- here "3D000" -- and the message its own words:
    # 'Failed to connect to database: the server refused it: database
    #  "nonexistent_db" does not exist (SQLSTATE 3D000) ...'
    # When no server answered (refused port, DNS, TLS, timeout) it is
    # "08001" and the message names each host's outcome.
    print(e.sqlstate, e)
# RuntimeError: the native extension is not built (a framework precondition).
```

Connection loss during a query surfaces as `OperationalError` too (SQLSTATE
`08006`); the statement is not re-sent.

### Query Errors

Query failures raise the [typed hierarchy](#typed-exception-hierarchy-one-contract-for-both-paths)
above — catch the specific class rather than a bare `Exception`:

```python
from hyperdjango.db import IntegrityError, is_unique_violation
from hyperdjango.db.pgzig_connection import DataError, ProgrammingError

# SQL syntax / undefined object -> ProgrammingError
try:
    await db.query("SELEC * FROM users")  # typo
except ProgrammingError as e:
    print(e)  # syntax error at or near "SELEC"

# Constraint violation -> IntegrityError (narrow with is_unique_violation)
try:
    await db.execute("INSERT INTO users (email) VALUES ($1)", "duplicate@example.com")
except IntegrityError as e:
    if is_unique_violation(e):
        print("email already exists")

# A data exception (SQLSTATE class 22) -> DataError
try:
    await db.query("SELECT 1 / 0")
except DataError as e:
    print(e.sqlstate)  # 22012
```

### Pool Exhaustion

When every connection is checked out, a statement waits up to
`DB_POOL_ACQUIRE_TIMEOUT_MS` (10 s) for one to come free, then raises
`OperationalError` with SQLSTATE `53300` and a message beginning
`PoolAcquireTimeout`. A pool smaller than the threads that pin a connection
for life fails at once instead — SQLSTATE `53300`, `Pool undersized` — because
no wait could end; leave `max_size` to the derived default.

```python
stats = db.pool_stats()
if stats["available"] == 0 and stats["missing"] == 0:
    logger.warning("All connections checked out; statements now wait")
```

### Disconnected State

All query methods check pool state and raise immediately if not connected:

```python
db = Database("postgres://localhost/mydb")
# Forgot to call connect()
await db.query("SELECT 1")
# RuntimeError: Database not connected. Call await db.connect() first.
```

## DataLoader -- N+1 Prevention

The `DataLoader` batches and deduplicates async database lookups within a single event loop tick:

```python
from hyperdjango.dataloader import DataLoader


async def batch_load_users(keys: list[int]) -> list[dict | None]:
    """Load users by ID in a single query."""
    rows = await db.query("SELECT * FROM users WHERE id = ANY($1)", list(keys))
    by_id = {r["id"]: r for r in rows}
    return [by_id.get(k) for k in keys]


loader = DataLoader(batch_fn=batch_load_users, max_batch_size=100)

# These three calls are batched into ONE query:
user1, user2, user3 = await asyncio.gather(
    loader.load(1),
    loader.load(2),
    loader.load(3),
)
```

### DataLoader API

```python
@dataclass
class DataLoader:
    batch_fn: Callable[[list[K]], Awaitable[list[V]]]
    max_batch_size: int = 100
    cache_enabled: bool = True
```

| Method      | Signature                                             | Description                                              |
| ----------- | ----------------------------------------------------- | -------------------------------------------------------- |
| `load`      | `async def load(self, key: K) -> V`                   | Load single value, batched with other calls in same tick |
| `load_many` | `async def load_many(self, keys: list[K]) -> list[V]` | Load multiple values, all batched together               |
| `prime`     | `def prime(self, key: K, value: V) -> None`           | Pre-populate cache with a known value                    |
| `clear`     | `def clear(self, key: K = None) -> None`              | Clear cache (single key or all)                          |

### DataLoader with Pipeline

For maximum performance, combine DataLoader with connection pipelining:

```python
async def batch_load_with_pipeline(keys: list[int]) -> list[dict | None]:
    queries = [f"SELECT * FROM users WHERE id = {k}" for k in keys]
    results = await db.pipeline(queries)
    return [r[0] if r else None for r in results]


loader = DataLoader(batch_fn=batch_load_with_pipeline)
```

## Multi-Database

### ConnectionManager

Manage multiple named database connections with automatic routing:

```python
from hyperdjango.multi_db import ConnectionManager, PrimaryReplicaRouter

connections = ConnectionManager()
await connections.configure(
    {
        "default": "postgres://primary/myapp",
        "replica": "postgres://replica/myapp",
        "analytics": {
            "url": "postgres://analytics-host/warehouse",
            "min_size": 2,
            "max_size": 20,
        },
    }
)
```

### Database Routing

Route reads to replicas and writes to the primary:

```python
from hyperdjango.multi_db import DatabaseRouter, PrimaryReplicaRouter

# Built-in router: reads to "replica", writes to "default"
connections.router = PrimaryReplicaRouter()


# Custom router
class MyRouter(DatabaseRouter):
    def db_for_read(self, model):
        if model.__name__ == "AnalyticsEvent":
            return "analytics"
        return "replica"

    def db_for_write(self, model):
        return "default"


connections.router = MyRouter()
```

### Explicit Database Selection

Override routing for specific queries:

```python
# Reads go to replica by default
users = await User.objects.all()  # replica

# Writes go to primary by default
await User.objects.create(name="Alice")  # primary

# Explicit selection
users = await User.objects.using("replica").all()  # forced replica
events = await Event.objects.using("analytics").all()  # analytics DB
```

### Per-Model Database Binding

Bind a model to a specific database in its `Meta` class:

```python
class AnalyticsEvent(Model):
    class Meta:
        table = "events"
        database = "analytics"  # Always uses "analytics" connection
```

## Fixed hash partitions

Declare `Meta.hash_partition = HashPartition("tenant_id", 16)` using
`from hyperdjango.models import HashPartition`. Mark both `tenant_id` and the row
identifier with `Field(primary_key=True)` for a composite primary key. Every
unique constraint/index must include the partition field; expression unique
indexes are rejected. Layouts use 2–128 power-of-two leaves, with deterministic
`<table>_p00` names. Lowercase table identifiers are limited to 58 ASCII bytes so
PostgreSQL cannot truncate child names into collisions. Partition roots are logged.

`generate_ddl_for_model` creates the parent, its indexes/triggers, then the child
tables, which inherit that contract. All DDL consumers share this implementation.
This is a fixed physical layout, not automatic resharding: changing an existing
table requires an explicit migration. `IF NOT EXISTS` does not verify an existing
layout. Operators must inspect the catalog when checking readiness. PostgreSQL's
[partitioning constraints](https://www.postgresql.org/docs/current/ddl-partitioning.html#DDL-PARTITIONING-DECLARATIVE-LIMITATIONS)
explain why primary and unique keys must contain the partition key.

Validation: `test_hash_partition_ddl` covers invalid declarations,
real routing, inherited indexes and triggers, composite ORM writes, database
uniqueness/FKs/cascades, idempotent DDL and equality-query partition pruning.

## Performance Reference

| Operation              | pg.zig       | psycopg3            | Speedup |
| ---------------------- | ------------ | ------------------- | ------- |
| SELECT by PK           | 21K ops/s    | 10K ops/s           | 2.06x   |
| SELECT range           | 4.18x faster | baseline            | 4.18x   |
| UPDATE                 | 1.52x faster | baseline            | 1.52x   |
| COPY bulk import       | 536K rows/s  | 12K rows/s (INSERT) | 42.8x   |
| SELECT 50 rows (micro) | 69us         | 25ms                | 365x    |
| Pipeline 20 queries    | 0.24ms       | 1.40ms (sequential) | 5.74x   |
| Prepared stmt warmup   | 65us         | 494us               | 7.7x    |
| Prepared stmt repeat   | 33% faster   | baseline            | 1.33x   |

All benchmarks on PostgreSQL 16, Apple M-series, single connection.
