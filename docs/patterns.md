# HyperDjango Patterns & Best Practices

Standard patterns for building correct, performant, secure HyperDjango applications. Follow these to avoid common pitfalls.

## Model Fields

### Use Enum types for constrained values

When a field has a fixed set of valid values, use Python `Enum` as the field type annotation. HyperAdmin auto-detects enums and renders `<select>` dropdowns. Forms auto-populate choices.

```python
from enum import Enum
from hyperdjango.models import Field, Model


class TaskState(Enum):
    TODO = "todo"
    IN_PROGRESS = "in_progress"
    DONE = "done"


class Priority(Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


class Task(Model):
    class Meta:
        table = "tasks"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    state: TaskState = Field(default=TaskState.TODO)
    priority: Priority = Field(default=Priority.NORMAL)
```

**Never do this:**

```python
# BAD: magic string sets with manual validation
VALID_STATES = frozenset({"todo", "in_progress", "done"})
state: str = Field(default="todo")
# ...later in route handler...
if state not in VALID_STATES:
    raise HTTPException(400, "Invalid state")
```

Validation for enum fields:

```python
try:
    TaskState(value)
except ValueError:
    raise HTTPException(
        400, f"Invalid state. Must be one of: {', '.join(s.value for s in TaskState)}"
    )
```

### String length bounds are domain rules, declared once

A `str` field is a `TEXT` column whatever it declares — `max_length` never
becomes `VARCHAR(n)`, and there is no storage or speed reason to add one. What
`min_length` / `max_length` ARE is a rule about the value: the field's validator
refuses a value outside them, and `hyper setup` derives a `CHECK
(char_length(col) <= n)` from the same declaration, so a write that skips
validation is refused by the table too.

Declare a bound when the domain has one — an identifier, a slug, a code, a
display name a list renders, a body a reader is expected to read — and declare
it on the model, where the row's rule lives. A request body model that feeds
the field states the same bound — the same named constant, so the two cannot
drift — and the caller is refused by the field's name before any write is
attempted (services/org_saas does this for its projects, tasks and comments):

```python
from hyperdjango import BaseModel
from hyperdjango.models import Field
from hyperdjango.validation.core.fields import Field as VField

PROJECT_NAME_MAX = 200  # what a project list can show


class Project(TimestampMixin, Model):
    name: str = Field(max_length=PROJECT_NAME_MAX)
    notes: str = Field(default="")  # free text: the request body limit bounds it


class ProjectBody(BaseModel):
    name: str = VField(min_length=1, max_length=PROJECT_NAME_MAX)
```

Never add a bound "for the database", and never write a hand `len()` check
beside a field — the declaration is the check. Free text with no domain limit
declares none: `MAX_BODY_SIZE` already bounds what a request can carry.

---

## Pagination

### Use CursorPagination for all list endpoints

Never use LIMIT/OFFSET pagination. It scans and discards N rows — O(N) cost that grows linearly with page depth.

**In ViewSets** (REST framework):

```python
from hyperdjango.rest import CursorPagination, ModelViewSet


class ReviewCursorPagination(CursorPagination):
    page_size = 20
    ordering = "-id"


class ReviewViewSet(ModelViewSet):
    pagination_class = ReviewCursorPagination
    model = Review
```

**In standalone route handlers** (non-ViewSet):

```python
from hyperdjango.rest import CursorPagination


@app.get("/api/items/")
async def list_items(request):
    paginator = CursorPagination()
    paginator.page_size = 50
    paginator.ordering = "-id"

    items = await paginator.paginate_queryset(Item.objects, request)
    data = [{"id": i.id, "name": i.name} for i in items]
    return paginator.get_paginated_response(data)
```

Response format: `{"results": [...], "next": "?cursor=...", "previous": "?cursor=..."}`

**Never do this:**

```python
# BAD: LIMIT/OFFSET pagination
page = int(request.query("page", "1"))
offset = (page - 1) * page_size
items = await Item.objects.order_by("-id").limit(page_size).offset(offset).all()

# BAD: unbounded .all()
items = await Item.objects.all()  # Returns EVERYTHING

# BAD: hard cap without pagination
items = await Item.objects.order_by("-id").limit(20).all()  # No way to get items 21+
```

**Exception:** Time-decaying computed scores (hot_score, trending) where the sort order changes between requests make keyset cursors unstable. In these rare cases, OFFSET with a comment explaining why is acceptable.

### Continuing a listing and reading a ledger

Two different things look like "the next page", and each has one spelling
everywhere — HTTP routes, `QueryParams`, Python APIs, CLIs and the JSON
they print (`tests/test_listings_continue_one_way.py` holds it):

| | Continuing a **listing** | Reading a **ledger** from a position |
| --- | --- | --- |
| What it is | rows in some order; the next page of them | an append-only, gapless or monotonic sequence the reader compares, persists and never moves backwards |
| In | `?cursor=<opaque>` (`cursor=`, `--cursor`): the previous page's `next_cursor` | `?after=<position>`, a number |
| Out | rows under `results`, `next_cursor` (null on the last page) | entries under `entries`, `next_after` (the position to ask from next); a hub's latest position is its `head` |
| The token | `hyperdjango.keyset`'s cursor — signed, bound to the listing and, with `keyset_page(scope=)`, to its owner (`"organization:7"`): a present cursor that is not this listing's (tampered, another owner's, garbage) is `CursorRefused`, a 400 naming the reason — only an absent one is the first page | the entry's own position (an id, a `seq`) — readers compare it |
| Examples | org roster/invites/keys/audit, asset events, notifications inbox, marketplace listings and statements, IRX statement pages | HyperManager replay (`/v1/events`), the IRX feed and snapshot, a job attempt's log lines |

```python
from hyperdjango.keyset import keyset_page


@app.get("/orgs/{slug}/projects")
async def projects(request, slug: str):
    org = await Organization.objects.get(slug=slug)
    page = await keyset_page(
        Project.objects.filter(org_id=org.id),
        ordering="-id",
        cursor=request.query("cursor"),
        limit=50,
        scope=f"organization:{org.id}",
    )
    return {
        "results": [project.to_dict() for project in page.items],
        "next_cursor": page.next_cursor,
    }
```

Never page a listing by a raw `?after=`/`?before=` id (a reader can build
one, and a full page reports a next page that is not there), never answer a
listing's continuation as `cursor`, and never hand a ledger reader an opaque
token it cannot compare. Page-numbered views with a total (`offset`) are a
third thing and stay as they are.

### Available pagination classes

| Class                    | Use case                           | Mechanism                              |
| ------------------------ | ---------------------------------- | -------------------------------------- |
| `CursorPagination`       | Most list endpoints                | Keyset with HMAC-signed opaque cursors |
| `PageNumberPagination`   | ViewSets with known-small datasets | COUNT + LIMIT/OFFSET                   |
| `ServerCursorPagination` | Large exports, streaming           | Real PostgreSQL DECLARE CURSOR         |

---

## Database Queries

### Single query over N+1

Fetch related data in one query using JOINs, not sequential queries:

```python
# GOOD: single JOIN query
row = await db.query_one(
    "SELECT b.*, a.name AS author_name, c.name AS category_name "
    "FROM books b "
    "JOIN authors a ON a.id = b.author_id "
    "JOIN categories c ON c.id = b.category_id "
    "WHERE b.id = $1",
    book_id,
)

# BAD: 3 sequential queries (N+1)
book = await Book.objects.filter(id=book_id).first()
author = await db.query_one("SELECT name FROM authors WHERE id = $1", book.author_id)
category = await db.query_one(
    "SELECT name FROM categories WHERE id = $1", book.category_id
)
```

### Use FILTER for multi-stat queries

```python
# GOOD: single query with FILTER
row = await db.query_one(
    "SELECT COUNT(*) AS total, "
    "COUNT(*) FILTER (WHERE published = true) AS published, "
    "COUNT(*) FILTER (WHERE featured = true) AS featured, "
    "COALESCE(AVG(pages), 0) AS avg_pages "
    "FROM books"
)

# BAD: 4 separate queries
total = await db.query_val("SELECT COUNT(*) FROM books")
published = await db.query_val("SELECT COUNT(*) FROM books WHERE published = true")
featured = await db.query_val("SELECT COUNT(*) FROM books WHERE featured = true")
avg_pages = await db.query_val("SELECT COALESCE(AVG(pages), 0) FROM books")
```

### Use SQL aggregation, not Python loops

```python
# GOOD: aggregate in SQL
row = await db.query_one(
    "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) AS total "
    "FROM usage_logs WHERE user_id = $1",
    user_id,
)

# BAD: load all rows and sum in Python
logs = await UsageLog.objects.filter(user_id=user_id).all()
total = sum(log.input_tokens + log.output_tokens for log in logs)
```

### Parameterized intervals

```python
# GOOD: parameterized interval
await db.execute(
    "DELETE FROM logs WHERE created_at < NOW() - make_interval(days => $1)", days
)

# BAD: parameter inside string literal (won't parameterize)
await db.execute("DELETE FROM logs WHERE created_at < NOW() - INTERVAL '$1 days'", days)
```

### Use `.exists()` for presence-only checks

When you only need to know whether a row exists — not its fields —
use `QuerySet.exists()` instead of `.filter(...).first()`. `.exists()`
emits `SELECT 1 ... LIMIT 1` which avoids pulling every column over
the wire and constructing a full Model instance for a row that's
never read.

```python
# GOOD: SELECT 1 ... LIMIT 1 — no row materialization
if await User.objects.filter(username=username).exists():
    raise HTTPException(409, "Username taken")

# GOOD: existence gate before an unrelated query
if not await Task.objects.filter(id=task_id).exists():
    raise HTTPException(404, "Task not found")
qs = Comment.objects.filter(task_id=task_id)

# BAD: fetches the full row just to check presence
existing = await User.objects.filter(username=username).first()
if existing:
    raise HTTPException(409, "Username taken")
```

Use `.first()` when you actually read fields from the result;
use `.exists()` when the variable is only read in an `if`/`if not`
check.

---

## F Expressions — Atomic Updates

Use `F()` in `QuerySet.update()` for race-condition-free counter updates. The operation runs as a single SQL `SET col = col + $1` — no read-modify-write cycle.

```python
from hyperdjango.expressions import F

# Atomic increment — safe under concurrency
await Post.objects.filter(id=post_id).update(score=F("score") + 1)

# Multiple F expressions in one call
await Post.objects.filter(id=post_id).update(
    score=F("score") + delta,
    upvotes=F("upvotes") + 1,
)

# Atomic decrement with F expression
await Category.objects.filter(id=cat_id).update(note_count=F("note_count") - 1)
```

### UPDATE...RETURNING — Atomic Update + Fetch

When you need the updated values back (e.g., new score after voting), use `returning=`:

```python
rows = await Post.objects.filter(id=post_id).update(
    score=F("score") + 1,
    returning=["id", "score", "author_id"],
)
# rows = [{"id": 1, "score": 42, "author_id": 7}]
```

This executes a single `UPDATE ... RETURNING` query — one roundtrip instead of UPDATE + SELECT.

---

## `time_bucket_cached` — Memoize Pure-of-Time Helpers

Functions that format timestamps into human-friendly strings
(`"5 minutes ago"`, `"2 hours ago"`, etc.) are pure within a short
time window — they only need to recompute when the clock crosses
a bucket boundary. `hyperdjango.humanize.time_bucket_cached` is a
decorator that caches the result by `(value, platform clock // bucket_seconds)`
-- the bucket is read off the platform's wall clock (the native nanosecond
reading behind `clock.unix_time`), so a test that moves it
(`testkit.clock.shifted_wall_clock`) reads a fresh answer at once.

```python
from hyperdjango.humanize import time_bucket_cached


@time_bucket_cached(bucket_seconds=30)
def deadline_label(due_at) -> str:
    """Format a deadline for a ticket row — cached for 30-second buckets."""
    # ... date math against hyperdjango.clock.utc_now() here
    return render_deadline(due_at)
```

A relative time ("5 minutes ago") is not one of these helpers to write: it is
`humanize.naturaltime` / `naturaltime_compact`, already cached this way, read
off the platform clock, with one naive rule
(`tests/test_durations_through_the_platform.py` refuses a service `time_ago`).

Under a page-render workload where the same `created_at` appears 20
times in a list, the decorated function runs once and returns the
cached string 19 times. Each thread keeps its own FIFO-bounded
`hyperdjango.boundedmap.BoundedMap` (`maxsize` entries per thread) in a
native thread slot — faster than `functools.lru_cache` under
free-threaded Python 3.15t because a call takes no lock and writes
nothing another thread reads.

Measured: 615 ns/op → 185 ns/op (3.26× faster) on the hypernews
`time_ago` call. Applied to `naturaltime` and `naturaltime_compact`, the
relative times hypernews and hyperticket render.

**When to use**: any helper where the output depends on the current
time + some small set of inputs, AND the acceptable staleness is
measured in seconds. **When NOT to use**: random tokens, nonces,
anything requiring sub-bucket precision.

---

## Cache Static Per-Process Outputs at Startup

When an expensive computation's inputs never change at runtime (app
routes, registered serializers, compile-time config), don't
recompute it per request. Build it once and serve the cached
payload.

<!-- doc-example: illustrative — an excerpt of framework source with its parameters elided -->

```python
# hyperdjango/openapi.py — the mount_docs cache
@dataclass(slots=True)
class OpenAPISpecCache:
    title: str | None
    version: str
    description: str
    cached_bytes: bytes | None = None

    def invalidate(self) -> None:
        self.cached_bytes = None


def mount_docs(app, ...):
    cache = OpenAPISpecCache(title=title, version=version, description=description)
    app._openapi_caches.append(cache)

    @app.get(openapi_path)
    async def openapi_json(request):
        if cache.cached_bytes is None:
            spec = generate_openapi(app, ...)
            cache.cached_bytes = fast_json_dumps(spec)
        return Response(body=cache.cached_bytes, content_type="application/json")
```

Measured on bookstore_api (~90 routes): `GET /openapi.json` went
from 422 rps → 6,115 rps (**+1,349 %**, 14.5×). The uncached path
spent 18 % of its time in `typing.get_type_hints`, which runs 128
times per spec build. With the cache, the entire schema-generation
machinery (and its `get_type_hints` calls) is off the request
path entirely.

Cache invalidation: when the inputs DO change (e.g. tests add
routes after `mount_docs` is called, or hot-reload replaces a
handler), expose an `invalidate_xxx_cache(app)` helper that walks
all registered caches and resets them.

---

## Lazy-init Per-Instance Primitives

If an object creates a heavy primitive (`threading.Event`,
`threading.Lock`, file handle, asyncio.Event) that most instances
won't actually use, lazy-init it.

<!-- doc-example: illustrative — a before/after excerpt with constructor parameters elided -->

```python
# BEFORE: every TaskHandle pays for Event + Condition + internal
# Lock allocation, even for fire-and-forget tasks that never wait
class TaskHandle:
    def __init__(self, ...):
        self._done_event: threading.Event = threading.Event()  # eager

# AFTER: Event is allocated on first waiter; no-op for
# fire-and-forget callers
class TaskHandle:
    def __init__(self, ...):
        self._done_event: threading.Event | None = None

    def _ensure_event(self) -> threading.Event:
        """Called under self._lock on the slow path only."""
        if self._done_event is None:
            self._done_event = threading.Event()
            # Pre-signal if already done (catches the race where
            # completion happened before anyone waited)
            if self._is_terminal():
                self._done_event.set()
        return self._done_event

    def mark_done(self) -> None:
        """Called by the producer under the shared results lock."""
        if self._done_event is not None:
            self._done_event.set()  # no-op if no waiter showed up
```

Measured on bookstore_api task_queue enqueue:
**60,478 rps → 75,351 rps (+24.6 %)** on the fire-and-forget path.
`threading.Event.__init__` + `threading.Condition.__init__` were
9.4 % of enqueue self time — eliminated for callers who never wait.

Apply this pattern when: (a) the primitive is cheap to create but
not free, (b) most instances never use it, and (c) creation can
safely be deferred behind a lock that the producer already holds.

---

## Debugging ORM-generated SQL — `QuerySet.to_sql()`

Use `to_sql()` whenever you can't tell what SQL the ORM is producing
from looking at the chained calls. Sync, read-only, no DB access —
returns a typed `CompiledQuery` dataclass with `(sql, params, kind)`.

```python
qs = (
    Forum.objects.filter(is_public=True)
    .exclude(Exists(StatusEvent.objects.filter(entity_id=OuterRef("id"))))
    .select_related("owner_id")
    .order_by("name")
)

print(qs.to_sql())
# -- SELECT (1 params)
# SELECT id, name, ... FROM hn_forums LEFT JOIN ...
#   WHERE is_public = $1 AND NOT EXISTS (...)
#   ORDER BY hn_forums.name ASC
# -- params:
# --   $1 = True

print(qs.to_sql().inlined())  # $N substituted with Python repr — READ ONLY
```

UPDATE / DELETE preview is also supported:

```python
qs.filter(id=42).to_sql(
    kind="update",
    update_values={"is_active": False},
    update_returning=["id", "name"],
)
qs.filter(is_deleted=True).to_sql(kind="delete")
```

The UPDATE preview is the statement `update()` sends, compiled by the same
method: the values are checked as the write checks them (a value the write
refuses is refused by the preview), TimestampMixin's `updated_at` stamp joins
the SET as a bound parameter, a versioned model previews its superseding
statement, and the preview shares `update()`'s compiled-SQL cache entry.

**When to use**: when ORM behavior surprises you, when verifying
`select_related` / `join_related` / `Exists` / `with_cte` SQL emission
matches your mental model, when copy-pasting a query into `psql` to
run `EXPLAIN ANALYZE`, when writing unit tests that assert on query
shape without needing a live DB.

**Never execute the `.inlined()` output.** It uses Python `repr()` for
values, which is not a safe SQL literal encoding. The inlined view is
read-only debugging only.

---

## `Exists` / `NotExists` / `OuterRef` — Correlated Subquery Filters

Use `Exists(inner_qs)` inside `filter()` or `exclude()` to express
correlated subquery conditions. `OuterRef("field")` references the
outer query's column at the inner queryset's filter position.

```python
from hyperdjango.expressions import Exists, OuterRef
from hyperdjango.timeline import StatusEvent

# "Public forums that do NOT have an active 'hidden' status event"
visible = (
    await Forum.objects.filter(is_public=True)
    .exclude(
        Exists(
            StatusEvent.objects.filter(
                entity_type="forum",
                entity_id=OuterRef("id"),  # ← hn_forums.id
                status="hidden",
                ended_at=None,
            )
        )
    )
    .all()
)
```

Compiles to:

```sql
SELECT * FROM hn_forums
WHERE is_public = $1
  AND NOT EXISTS (
      SELECT * FROM hyper_status_events
      WHERE entity_type = $2
        AND entity_id = hn_forums.id
        AND status = $3
        AND ended_at IS NULL
  )
```

`~Exists(...)` produces a `NotExists` instance — equivalent to passing
an `Exists` to `exclude()`. `OuterRef` may appear inside `Q(...)`
subexpressions on the inner queryset, not just at the top level.

**When to use**: visibility filters, "has at least one related row"
checks, "missing related row" filters. Prefer `Exists` over
`filter(id__in=Subquery(...))` for correlated cases — it's faster
because PostgreSQL can short-circuit after the first matching inner
row.

---

## `with_cte` — Common Table Expressions (incl. `WITH RECURSIVE`)

Use `QuerySet.with_cte(name, body_sql, *params, recursive=True)` to
prepend a CTE clause to an ORM query. The CTE body is raw SQL (with
`{idx}` placeholders for parameterized values) because recursive
CTE bodies with self-joining anchor + UNION ALL branches can't be
cleanly expressed via pure ORM constructs. The OUTER query stays
full ORM: filters, ordering, limits, `join_related`, etc.

```python
# Walk the tenant ancestor chain with a recursive CTE
rows = await (
    Tenant.objects.values("id")
    .with_cte(
        "ancestors",
        "SELECT id, parent_id FROM hyper_tenants WHERE id = {idx} "
        "UNION ALL "
        "SELECT t.id, t.parent_id FROM hyper_tenants t "
        "JOIN ancestors a ON t.id = a.parent_id",
        tenant_id,
        recursive=True,
        tables=("hyper_tenants",),
    )
    .where_raw("id IN (SELECT id FROM ancestors)", tables=())
    .all()
)
```

Compiles to:

```sql
WITH RECURSIVE ancestors AS (
    SELECT id, parent_id FROM hyper_tenants WHERE id = $1
    UNION ALL
    SELECT t.id, t.parent_id FROM hyper_tenants t
    JOIN ancestors a ON t.id = a.parent_id
)
SELECT id FROM hyper_tenants WHERE id IN (SELECT id FROM ancestors)
```

`tables=` names what the raw SQL reads, for the query-result cache: it
versions a cached result by every table the query reads and cannot see into
raw SQL, so a queryset holding a CTE body or a `where_raw()` fragment that
declares nothing is not result-cached.

Multiple `.with_cte()` calls accumulate into a comma-separated `WITH`
list in declaration order. Any `recursive=True` clause promotes the
entire `WITH` to `WITH RECURSIVE` (PostgreSQL semantics — recursive
is per-WITH, not per-clause).

**When to use**: hierarchical walks (RBAC role trees, tenant
ancestors, metering account rollup, org charts). **When NOT to
use**: simple JOINs that `select_related` can handle, filters that
`Exists` can handle without needing a CTE at all.

---

## `select_related` — JOIN Eager Loading

Avoid N+1 queries by loading FK relations in a single JOIN:

```python
# BAD: N+1 — one query per book to get author
books = await Book.objects.all()
for book in books:
    author = await Author.objects.filter(id=book.author_id).first()

# GOOD: single JOIN query
books = await Book.objects.select_related("author_id").all()
for book in books:
    print(book.author_id.name)  # Already loaded, no extra query
```

`select_related` replaces the FK integer with the full model instance via LEFT JOIN.

---

## DataLoader — Batch + Deduplicate Async Lookups

`select_related` handles the common FK case, but when you need to enrich a list of
parent objects with data from multiple unrelated tables (author names + category
names + review counts for 50 books), `DataLoader` collects per-key `load()` calls
into a single batched query.

```python
from hyperdjango.dataloader import DataLoader
from hyperdjango.rest import ModelViewSet, action


class BookViewSet(ModelViewSet):
    @action(methods=["GET"], detail=False, url_path="enriched")
    async def list_enriched(self, request, **kwargs):
        # Batch fns take a list of keys and must return a list in the SAME ORDER
        async def _batch_authors(keys: list[int]) -> list[Author | None]:
            authors = await Author.objects.filter(id__in=keys).all()
            by_id = {a.id: a for a in authors}
            return [by_id.get(k) for k in keys]

        async def _batch_categories(keys: list[int]) -> list[Category | None]:
            cats = await Category.objects.filter(id__in=keys).all()
            by_id = {c.id: c for c in cats}
            return [by_id.get(k) for k in keys]

        # Create per-request loaders — cache is request-scoped
        author_loader = DataLoader(batch_fn=_batch_authors)
        category_loader = DataLoader(batch_fn=_batch_categories)

        paginator = self.pagination_class()
        qs = self.filter_queryset(self.get_queryset())
        books = await paginator.paginate_queryset(qs, request)

        # load_many batches all keys into ONE call to batch_fn
        authors = await author_loader.load_many([b.author_id for b in books])
        categories = await category_loader.load_many([b.category_id for b in books])

        data = []
        for book, author, category in zip(books, authors, categories):
            d = book.to_dict()
            d["author_name"] = author.name if author else ""
            d["category_name"] = category.name if category else ""
            data.append(d)
        return paginator.get_paginated_response(data)
```

**Key rules:**

- **Create loaders per-request, not globally** — the cache is shared between
  `load()` calls, so a global loader would serve stale data across requests.
- **Batch function return order must match input key order** — map through a
  dict keyed by id so missing keys become `None` at the correct position.
- **Concurrent awaits batch into one call** — `await asyncio.gather(loader.load(1),
loader.load(2))` produces a single batch call with `[1, 2]`. Sequential
  `await` calls do NOT batch (they run in separate event loop ticks).
- **Use `load_many()` when you already have the key list** — it internally
  gathers the loads.

See `services/bookstore_api/app.py` `list_enriched` action and
`scripts/test_e2e_bookstore_api.py` for a working end-to-end example.

---

## FileField Lifecycle — Upload, Download, Cascade Delete

`FileField` and `ImageField` from `hyperdjango.models` store a file path string
while handing off the actual bytes to a `Storage` backend (`FileSystemStorage`,
`MemoryStorage`, or a custom adapter). Use `save_uploaded_file` /
`delete_uploaded_file` to keep the database row and the storage in sync.

```python
from hyperdjango.models import (
    Field,
    FileField,
    ImageField,
    Model,
    delete_uploaded_file,
    save_uploaded_file,
)
from hyperdjango.storage import default_storage
from hyperdjango.mixins import TimestampMixin

# The storage DEFAULT_FILE_STORAGE names (filesystem under MEDIA_ROOT by
# default; memory in tests).
_storage = default_storage()


class Attachment(TimestampMixin, Model):
    class Meta:
        table = "attachments"
        file_storage = _storage

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    document: str = FileField(upload_to="documents/")
    thumbnail: str = ImageField(upload_to="thumbnails/")


@app.post("/api/attachments")
async def create_attachment(request):
    files = await request.files()
    form = await request.form()

    doc = files.get("document")
    if not doc or not doc.filename:
        raise HTTPException(400, "document required")

    att = Attachment(title=form.get("title", "Untitled"))

    # save_uploaded_file: persists bytes, sets att.document to the stored path
    await save_uploaded_file(att, "document", doc.data, doc.filename, _storage)

    # Optional thumbnail — ImageField validates extensions, cleanup on failure
    thumb = files.get("thumbnail")
    if thumb and thumb.filename:
        try:
            await save_uploaded_file(
                att, "thumbnail", thumb.data, thumb.filename, _storage
            )
        except ValueError as e:
            # Cleanup the already-saved document to avoid orphans
            await delete_uploaded_file(att, "document", _storage)
            raise HTTPException(400, str(e))

    await att.save()  # Now persist the database row — files are already on disk
    return Response.json(
        {"id": att.id, "document_url": _storage.url(att.document)}, status=201
    )


@app.delete("/api/attachments/{att_id:int}")
async def delete_attachment(request, att_id: int):
    att = await Attachment.objects.filter(id=att_id).first()
    if not att:
        raise HTTPException(404, "Not found")

    # Delete files FIRST — if DB delete fails later we re-do file delete (idempotent).
    # If we deleted DB first and file delete failed, we'd have orphan files.
    if att.document:
        await delete_uploaded_file(att, "document", _storage)
    if att.thumbnail:
        await delete_uploaded_file(att, "thumbnail", _storage)

    await Attachment.objects.filter(id=att_id).delete()
    return Response.json({"deleted": True})
```

**Key rules:**

- **Save files before the database row** — if the DB save fails, you can delete
  the orphan file. The reverse leaves broken references.
- **Delete files before the database row** — if the file delete fails, you still
  have the row and can retry. The reverse leaves orphan files on disk.
- **Always clean up on validation failure** — `ImageField` raises `ValueError`
  on bad extensions; catch it and delete any already-saved files (see thumbnail
  example above).
- **Hold `default_storage()`, let the setting choose** — the application
  resolves `default_storage()` once (a module constant, `Meta.file_storage`);
  `DEFAULT_FILE_STORAGE` is `filesystem` in production (under `MEDIA_ROOT`) and
  `memory` in tests (`HYPER_DEFAULT_FILE_STORAGE=memory` for a server
  subprocess). The `Storage` interface is identical either way.

See `services/forms_demo/app.py` `Attachment` + `/api/attachments` endpoints
and `scripts/test_e2e_forms_demo.py` for the full upload/download/delete test flow.

---

## Security Audit Log — Event-Sourced Compliance Tracking

`SecurityLog` (from `hyperdjango.security`) is a PostgreSQL UNLOGGED table
tracking authentication, authorization, rate-limit, session, and suspicious
activity events. Wire it into your auth flow for compliance tracking and
real-time abuse detection.

```python
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.security import SecurityEvent, SecurityLog, set_security_log

_security_log: SecurityLog | None = None


@app.on_startup
async def _init_security_log():
    global _security_log
    # hyper_security_log is hyper setup's, from SecurityLogEntry — no DDL at boot.
    _security_log = SecurityLog(get_db())
    set_security_log(_security_log)


# Every sign-in, sign-out, lockout refusal and password change writes its own
# row: the platform's sign-in path records LOGIN_SUCCESS / LOGIN_FAILED /
# RATE_LIMIT_HIT / LOGOUT / PASSWORD_CHANGED (see "Accounts" below). A
# handler writes rows for events of its own.


# Reading the log is a staff surface: guard it like one.
@app.get("/api/security/recent")
@guard(Require.staff())
async def security_recent(request):
    events = await _security_log.get_recent(limit=50)
    return Response.json({"events": events, "count": len(events)})
```

**Query patterns:**

```python
# Recent events across all types
events = await _security_log.get_recent(limit=50)

# All LOGIN_FAILED events in the last hour
failed = await _security_log.get_by_event(SecurityEvent.LOGIN_FAILED, since_hours=1)

# Count failed logins from a single IP (brute-force detection)
count = await _security_log.count_by_ip(
    "1.2.3.4", SecurityEvent.LOGIN_FAILED, since_hours=1
)
if count > 10:
    # Lock out / alert
    ...

# All events for a specific user (compliance / audit trail)
user_events = await _security_log.get_for_user(user.id)
```

**What to log:**

- `LOGIN_SUCCESS` / `LOGIN_FAILED` on every auth attempt
- `LOGOUT` when sessions end
- `PASSWORD_CHANGED` on successful password updates
- `PERMISSION_DENIED` when a guard rejects a request
- `CSRF_VIOLATION` when CSRF middleware blocks a submission
- `RATE_LIMIT_HIT` when the rate limiter returns 429
- `SESSION_CREATED` when a session is issued, `SESSION_EXPIRED` when one ages
  out, `SESSION_DESTROYED` on logout or invalidation
- `PATH_TRAVERSAL_ATTEMPT` when a static-file request or a storage file name
  is refused for escaping its root

The table uses UNLOGGED storage (no WAL) for high-throughput writes; treat the
log as "durable for querying during the lifetime of the cluster" but not as a
permanent audit system — archive to cold storage on a schedule if regulators
require long retention.

See `services/rest_api/app.py` for a working example: `mount_account_routes`
records the sign-in events, and `/api/security/recent` and
`/api/security/failed-logins` are `@guard(Require.staff())` routes — an
anonymous caller gets 401 and a signed-in non-staff account 403. The audit
log names who tried to sign in from where; it is never public.

---

## Accounts — Sign-In, Profiles, Page Context

### Sign people in through `hyperdjango.auth.signin`

A service never writes its own login handler. `mount_account_routes` registers
register / login / logout / password over the platform's one sign-in path —
the login lockout counted BEFORE any password is checked (shared across
processes with `DatabaseLoginLockout`), exactly one constant-time password
verification whether or not the account exists, the security log, session
rotation, the configured password policy as the only password rule, and
`change_password(current_password=)` ending the account's other sessions:

```python
from hyperdjango.auth.signin import RegisterBody, mount_account_routes


async def _grant_author(user: User, tx: Database, body: RegisterBody) -> None:
    # Runs inside the account's transaction: no account without its role.
    checker = PermissionChecker(tx)
    await checker.grant_role(user.id, await checker.ensure_group("author"))


mount_account_routes(app, auth=auth, on_register=_grant_author)
```

JSON by default (bodies declared by type, so pre-validated and documented);
`templates=True` (or `AccountTemplates(login="login.html", ...)`) adds form
pages rendered from the service's own templates, or the platform's defaults,
with a 303 / `HX-Redirect` to a safe `next`. A handler that needs its own
response shape calls the verb itself:

```python
@app.post("/auth/login")
async def login(request, creds: EmailSignInBody):
    result = await sign_in(
        request, creds.email, creds.password, auth=auth, by=LoginField.EMAIL
    )
    if not result.ok:
        return result.refusal()  # 401, or 429 with Retry-After
    return result.apply(Response.json({"id": result.user.id}))
```

A sign-in INTO something — the organization a form names, with the role a
portal requires — passes `session=`: an async builder that returns the session
for the verified account, or None when it may not sign in there. None is
refused exactly as a wrong password is (401, counted, logged), so the form
never says who belongs where. `services/hyperticket` signs staff and portal
customers in this way:

```python
def _signs_in_to(org_slug: str, role: str) -> SessionBuilder:
    async def build(user: User, db) -> dict[str, object] | None:
        org = await _organization(org_slug)
        return None if org is None else await _session_in(user, db, org, role)

    return build


result = await sign_in(
    request,
    data.email,
    data.password,
    auth=auth,
    session=_signs_in_to(data.org_slug, "agent"),
)
```

Never `len(password)` or `min_length=8` on a password field, never
`authenticate` / `verify_password` / `auth.login` in a service —
`tests/test_services_sign_in_through_verb.py` refuses them.

### What a service knows about an account is a profile

```python
from hyperdjango.auth.profiles import (
    ProfileMixin,
    profile_inlines,
    profile_for,
    register_profile,
)


class AuthorProfile(ProfileMixin, Model):  # user_id: unique CASCADE FK → hyper_users
    class Meta:
        table = "blog_author_profiles"

    id: int = Field(primary_key=True, auto=True)
    display_name: str = Field(default="")


register_profile(AuthorProfile)
profile = await profile_for(
    request
)  # one query, created on first use, kept on the request
admin.register_auth_models(user_inlines=profile_inlines())  # inline on the user page
```

`OrgProfileMixin` is the per-organization form (with `TenantMixin` and a
`(tenant_id, user_id)` unique index). `AccountProfileMixin` is keyed BY the
account — its primary key is the account id — for a profile whose other links
must be in the account's id space: a `StatusTimelineMixin` records under the
model's primary key, and `Require.not_banned()` reads by account id
(hypernews's `Member`). It is created on first use and inline as one row like
`ProfileMixin`.

### Page context comes from the context processors

`app.render(template, ctx, request=request)` (and `shortcuts.render`) merges
`user` (None when nobody is signed in), `is_authenticated`, `is_staff`,
`csrf_token`, `csrf_field` and the pending `messages` under the handler's
`ctx`. A service adds its own with `@app.context_processor` (attribute reads
only — it runs on every render). Never build `"csrf_token":` into a context.

---

## Full-Text Search — ORM Expressions

Use `SearchVector`, `SearchQuery`, `SearchRank` from `postgres.py` as ORM Expression objects in `annotate()`:

```python
from hyperdjango.postgres import SearchVector, SearchQuery, SearchRank

vector = SearchVector(["title", "body"], config="english")
query = SearchQuery("python web framework", search_type="websearch")

results = (
    await Article.objects.annotate(
        rank=SearchRank(vector, query),
    )
    .order_by("-rank")
    .limit(20)
    .all()
)
```

For trigram similarity (fuzzy matching):

```python
from hyperdjango.postgres import TrigramSimilarity

results = (
    await Article.objects.annotate(
        sim=TrigramSimilarity("title", "pythn"),  # typo-tolerant
    )
    .order_by("-sim")
    .limit(10)
    .all()
)
```

For simple single-field search, use the `__search` lookup:

```python
results = await Article.objects.filter(title__search="python").all()
```

---

## Request Bodies

### Declare the body as a typed parameter

A handler names the body it accepts by typing one parameter as a validation
model. That one annotation is the whole declaration: dispatch reads the body —
JSON, or a urlencoded / multipart form post, by `Content-Type` — validates it
into the model and passes it in; OpenAPI documents the model as the operation's
`requestBody`; with `PRE_VALIDATION` on, the native server checks a JSON body
against it before the request competes for the GIL. A body that does not
validate never reaches the handler: the client gets the unified
`400 {"detail", "status", "errors"}` naming each failing field.

```python
from hyperdjango import HyperApp, Response
from hyperdjango.guard import Require, guard
from hyperdjango.validation.core import BaseModel, Field

app = HyperApp(title="Items")


class ItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=200, strip_whitespace=True)
    quantity: int = Field(default=1, ge=1)
    tags: list[str] = Field(default_factory=list)


@app.post("/api/items/")
@guard(Require.authenticated())
async def create_item(request, item: ItemIn):
    return Response.json(
        {"name": item.name, "quantity": item.quantity, "owner_id": request.user.id},
        status=201,
    )
```

A form post fills the same model: each field's text is coerced to its type, a
`list` field takes every value sent under its name, the CSRF token is dropped,
and a scalar field sent twice is refused by name. Unknown keys follow the
model's `extra` policy (ignored unless the model says `extra="forbid"`).
Uploaded files stay in `await request.files()`. A handler declares at most one
body, never on `GET`/`HEAD` and never under a path parameter's name — each of
those stops the application at boot.

The query string is declared the same way, by a model that subclasses
`hyperdjango.body.QueryParams` (`async def tickets(request, q: TicketQuery)`).
Unlike a body, a query parameter the model does not declare is always refused
— a 400 naming it and listing what the route reads, at most five names echoed
(`refuse_unknown_query`). The rule is the base's, never a subclass's: a
misspelled filter dropped in silence (`/api/dead-letters?queue=x`,
`?stat=open`) answers like a filter that matched everything. Every
parameter a route reads — `format`, `cursor`, `limit` included — is a field of
its model; a `QueryParams` subclass never sets `model_config`
(`tests/test_query_params_refuse_unknown.py`).

A handler that answers a refusal itself — an HTML form re-rendered with the
error beside the field — reads the body with `read_body` and catches the
refusal:

```python
from hyperdjango import HyperApp, Response
from hyperdjango.body import read_body
from hyperdjango.validation.core import BaseModel, Field, ValidationErrors

app = HyperApp(title="Signup")


class SignupForm(BaseModel):
    email: str = Field(min_length=3)


@app.post("/signup")
async def signup(request):
    try:
        form = await read_body(request, SignupForm)
    except ValidationErrors as exc:
        errors = {e.field: e.message for e in exc.errors}
        return app.render("signup.html", {"errors": errors}, status=400)
    return Response.json({"email": form.email}, status=201)
```

A REST serializer keeps its own declaration: `@api_input(Serializer)` for a
function route, `input_serializer=` on a ViewSet `@action`. A serializer that
refuses under `is_valid(raise_exception=True)` raises the same unified 400.

```python
# BAD: a hand-written reader per service — keeps one of two values sent for a
# scalar, feeds neither OpenAPI nor the native pre-validation
async def validate_form(request, schema_cls):
    raw = await request.form()
    flat = {k: v[0] for k, v in raw.items() if k != "_csrf_token"}
    return schema_cls.model_validate_strings(flat)
```

---

## Security

### Auth enforcement on write routes

Every route that creates, updates, or deletes data declares who may call it
with `@guard`. `Require.authenticated()` answers an anonymous caller 401
before the handler runs; inside, `request.user` is a `SessionUser` whose
properties are read directly — `.id`, `.username`, `.is_authenticated`,
`.in_group()`, `.has_perm()` — never a dict and never type-branched.

```python
from hyperdjango import HyperApp, Response
from hyperdjango.guard import Require, guard
from hyperdjango.validation.core import BaseModel

app = HyperApp(title="Items")


class ItemIn(BaseModel):
    name: str


@app.post("/api/items/")
@guard(Require.authenticated())
async def create_item(request, item: ItemIn):
    return Response.json({"name": item.name, "owner_id": request.user.id}, status=201)
```

```python
# BAD: a hand-rolled check that branches on the user's type
def require_auth(request):
    user = request.user
    if user is None or not isinstance(user, dict) or "id" not in user:
        raise HTTPException(401, "Authentication required")
    return user
```

### Membership before tenancy

A tenant claim a client can influence — a header, a URL segment — must be checked
against something the client does not control. Rather than each application
writing that check, the [Organizations](organizations.md) layer materializes
membership into the session at login and resolves every claim against it, with no
database read per request: `install_organizations(app)` after `SessionAuth`
replaces a hand-rolled membership table, a hand-rolled "does this caller belong
here" check and a hand-rolled plan-limits table at once.

### Tenant isolation in raw SQL

When using raw SQL in a multi-tenant app, always include `tenant_id` in WHERE clauses — especially on UPDATE and DELETE:

```python
# GOOD: tenant_id in WHERE prevents cross-tenant writes
await db.query_one(
    "UPDATE tasks SET state = $1 WHERE id = $2 AND tenant_id = $3 RETURNING *",
    new_state,
    task_id,
    tenant.tenant_id,
)

# BAD: no tenant_id — any tenant's task can be modified
await db.query_one(
    "UPDATE tasks SET state = $1 WHERE id = $2 RETURNING *",
    new_state,
    task_id,
)
```

### Use REST framework exceptions in ViewSets

ViewSets catch `APIException` subclasses, not `HTTPException`:

```python
from hyperdjango.rest import NotFound, ValidationError

# GOOD: ViewSet handles these correctly
raise NotFound("Book not found")
raise ValidationError("Invalid data", errors={"field": ["error msg"]})

# BAD: ViewSet catches this as unhandled → 500
raise HTTPException(404, "Not found")
```

### Staff checks on privileged actions

A privileged action requires the permission it needs, not a staff flag:
permissions are granted through RBAC groups and materialized into the session
at login, so `Require.permission(...)` is an O(1) check with no query.
`Require.staff()` is for surfaces that genuinely mean "staff" (an operator
console); `Require.role("editor")` checks group membership.

```python
from hyperdjango import HyperApp, Response
from hyperdjango.guard import Require, guard

app = HyperApp(title="Blog")


@app.post("/api/posts/{post_id:int}/publish")
@guard(Require.authenticated(), Require.permission("blog.publish_post"))
async def publish_post(request, post_id: int):
    return Response.json({"id": post_id, "published_by": request.user.username})


@app.get("/ops/queues")
@guard(Require.staff())
async def queue_console(request):
    return Response.json({"viewer": request.user.username})
```

On a ViewSet, the same question is a permission class — the viewset's
`permission_classes` run before every action:

```python
from hyperdjango.rest import BasePermission, IsAuthenticated, ModelViewSet, action


class CanPublish(BasePermission):
    async def has_permission(self, request, view):
        return view.action != "publish" or request.user.has_perm("blog.publish_post")


class PostViewSet(ModelViewSet):
    permission_classes = (IsAuthenticated, CanPublish)

    @action(methods=["POST"], detail=True, url_path="publish")
    async def publish(self, request, **kwargs): ...
```

```python
# BAD: a boolean flag read off a user treated as a dict
if not isinstance(user, dict) or not user.get("is_staff"):
    return Response.json({"detail": "Staff access required"}, status=403)
```

---

## Async Patterns

### Never block async handlers

Use `run_in_executor` for blocking operations in async route handlers:

```python
# GOOD: non-blocking wait
loop = asyncio.get_event_loop()
result = await loop.run_in_executor(None, handle.result, 10.0)

# BAD: blocks a server thread for up to 10 seconds
result = handle.result(timeout=10.0)
```

---

## Task Queue

### Wire lifecycle hooks to tasks

```python
def _on_success(result):
    logger.info("Task succeeded: {result}", result=result)


def _on_retry(exc, attempt):
    logger.warning("Retry attempt {attempt}: {err}", attempt=attempt, err=str(exc))


@app.task(
    max_attempts=4,
    retry_delay_seconds=1.0,
    retry_on=(ConnectionError,),
    on_success=_on_success,
    on_retry=_on_retry,
)
async def fetch_data(url): ...
```

### Use TaskGroup.run() for parallel batch execution

```python
group = TaskGroup()
for item in items:
    group.add(process_task, item)

# Wait for all tasks to complete with timeout
results = group.run(timeout=30.0)
```

---

## Adding a Bundled Service

A service under `services/` is the code a new project copies, so each is built
from the same skeleton, and the `tests/test_services_*.py` gates hold every one
of them to it — a new service that skips a piece fails a gate naming it.

**1. The package.** `services/<name>/` with an `__init__.py`, an `app.py` and,
when it owns tables, a `seed.py`. No `setup.py` (`hyper setup` reads the
models), no empty modules, no `templates=` unless it renders templates
(`test_services_skeleton.py`).

**2. The app module.**

```python
from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.openapi import mount_docs
from hyperdjango.services_runner import app_database_url
from hyperdjango.web_stack import WebProfile, use_web_stack

DEFAULTS["DATABASE_URL"] = app_database_url("<name>")  # its own database

app = HyperApp(title="<Name>", database=get_setting("DATABASE_URL"))
auth = SessionAuth.from_settings()
use_web_stack(app, WebProfile.BROWSER, session=auth, rate_limit=True)
mount_account_routes(app, auth=auth)
app.mount_health()
mount_docs(app)
```

- **Accounts** are platform users (`hyper_users`); data about an account is a
  `ProfileMixin` profile; sign-in is `mount_account_routes` / `sign_in`, never
  a handler of its own (`test_services_use_the_platform_user.py`,
  `test_services_sign_in_through_verb.py`).
- **Routes** declare who may call them with `@guard(Require…)`; no handler
  checks the session itself (`test_services_guard_their_routes.py`).
- **Bodies** are typed handler parameters, or `read_body(request, Model)` where
  the handler answers or audits its own refusal
  (`test_no_service_body_readers.py`).
- **Health and docs**: `app.mount_health()` and `mount_docs(app)` — no health
  route of the service's own (`test_services_mount_health.py`).
- **No startup schema work**: tables, indexes and extensions come from
  `hyper setup` reading the models (`test_services_no_startup_schema_work.py`);
  `hyper doctor --app` reports a missing table.

**3. The seed.** `async def run(db=None) -> None`, idempotent — a second and a
third seed leave the same rows (`scripts/test_service_seeds_are_idempotent.py`)
— writing through the ORM, with `ensure_admin_user()` when the service mounts
HyperAdmin (`test_services_seed_the_platform_admin.py`) and `seed_password(...)`
for every seeded account. A seed that mints tokens hands them out in a
`tokens.json` through `hyperdjango.auth.seed_utils.hand_out_credentials` --
service identities through `ServiceIdentityMixin.seed_identities(...)` -- which
never hands out a token it has not verified against the seeded database: a
token on file that no longer verifies (a recreated database, a changed signing
secret, a rotated key) is re-minted through the platform's mint/rotate verb and
logged by name, a rerun over a valid file writes nothing, and a revoked
identity is withheld (`scripts/test_seed_credentials_verify.py`).

**4. The registry entry.** One `Service(...)` in
`hyperdjango/services_registry.py`: app and seed paths, a description, a port
in the 8600-8699 block, the secrets it needs, and any `processes` it runs beside
its app (`ServiceProcess(name, command, args)`: a console script this environment
installs -- PyJobby's worker, scheduler and monitor). `hyper service run <name>` reads
it; regenerate the table in `docs/running-services.md` with
`uv run python scripts/gen_services_table.py --write`
(`test_services_table_is_generated.py`).

**5. The e2e file.** `scripts/test_e2e_<name>.py`: its port from
`TEST_PORTS` in `scripts/e2e_helper.py` (18100-19999), `hyper_setup(...)` with
the seed against `isolated_database_url()`, then `AppRunner` — never a shared
database (`scripts/test_services_registry.py` requires the file and the port).
Responses are read strictly through `hyperdjango.testkit.reads`
(`test_e2e_reads_are_strict.py`).

---

## General

### No dead code

Remove unused imports, unused models, unused functions. If something isn't called, delete it.

### Read the platform before implementing

Before building any feature, audit existing platform code for existing solutions. HyperDjango has 5,000+ lines of REST framework, 1,000+ lines of tenancy, 800+ lines of task queue, etc. The pattern you need probably already exists.

### Shared utilities have one owner each

A small algorithm written twice drifts: each copy gets its own overflow
guard, its own edge cases, its own idea of what the result means. These are
written once, and a gate refuses a copy:

| Need                                         | Owner                                                                                                                                                                                                                            | Gate                                |
| -------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------- |
| Wait before trying again                     | `hyperdjango.backoff`: `exponential(failures, first=, cap=)` (saturating), `spread(seconds, fraction, at_most=)` (THE jitter: additive above the nominal, so a configured or instructed wait is a floor), `jitter(width)` | `tests/test_backoff_one_owner.py`   |
| A value's canonical JSON, and its digest     | `hyperdjango.canonical`: `jcs(value)` (RFC 8785; a value with no canonical form is `NotCanonical`), `content_digest(value, length=)`                                                                                             | `tests/test_canonical_json_one_owner.py` |
| Escape text for HTML                         | `hyperdjango.native.html_escape` (SIMD; equal to `html.escape` for every string, a lone surrogate included)                                                                                                                      | `tests/test_html_escape_one_owner.py` |
| A "p50"/"p99" of a sample                    | `hyperdjango.sketch`: `sample_quantile(values, q)` / `quantile_rank(q, count)` -- the nearest rank, what every histogram (`ExpHistogram.quantile`) answers; `q` an exact `Fraction`                                   | `tests/test_quantile_one_definition.py` |
| Which database a URL reaches; a URL without its password | `hyperdjango.connparams.database_identity` (the native parser's answer); `hyperdjango.urlsafe.redact_url_password`                                                                                                 | `tests/test_url_identity_one_owner.py` |
| A memo that must not grow without bound      | `hyperdjango.boundedmap`: `BoundedMap(capacity=, max_bytes=, eviction=Eviction.FIFO \| LRU)` (one writer, lock-free readers; `get` reads, `lookup` is the LRU read, `put(key, value, size)` for a byte budget). Held per thread — `ThreadBoundedMap` (a memo whose value is a pure function of its key) — behind its own lock — `LockedBoundedMap` (a process-wide budget) — or under the caller's lock | `tests/test_bounded_maps_one_primitive.py` |

### Every change must be tested

Build → test → verify. Never guess at a fix and move on. Save output to files, read the full output, fix what actually failed.

### Profile before you optimize — always

**Rule**: Every performance change must be preceded by a profile that
identifies the hotspot and followed by a re-profile that proves the fix
worked. No "I think this will be faster" commits.

This is a **hard rule** because intuition about bottlenecks is wrong most of
the time. A function can look hot in a micro-benchmark and contribute nothing
at production load because it's never in the top 30 by self-time. Meanwhile
the real hotspot is often a small Python method (MRO walks, repeated dict
construction, dynamic attribute lookup) sitting unnoticed in a hot loop —
fixable with a metaclass cache for a double-digit-percent throughput win.

#### The Stability Rule

Before quoting **any** performance number, enforce these four
conditions. Unstable measurements lie.

1. **Each run is ≥ 5 seconds wall-clock.** Short runs are dominated
   by CPU frequency scaling, scheduler noise, and prepared-statement
   cache warmup. At e.g. 1500 rps, `ITERATIONS` must be ≥ 7500.
2. **Multi-run median, not single-run.** Run N = 3 (minimum) and
   take the median. Single-run numbers are unreliable.
3. **Jitter budget 5 %.** Compute
   `(max_rps - min_rps) / median_rps * 100 / 2`. If it's above 5 %,
   something is off — re-run, or investigate environmental noise.
   Never quote a number with jitter > 5 %.
4. **Release Zig build.** `uv run hyper-build --install`
   before profiling. Debug builds emit MB of trace output per
   request that dominates everything else.

`scripts/profile_list_cprofile.py` and all its siblings encode these
rules directly. When adding a new profile script, copy the existing
harness — don't reinvent the stability discipline.

Beware: **matched-state baselines matter**. If the machine's thermal
state, background process load, or PostgreSQL autovacuum state
drifts between your "before" run and your "after" run, the delta is
noise. Take a fresh baseline immediately before the change and
re-run the baseline immediately after to control for environment.
At the wire-speed benchmark level, variance within the same code
state can exceed ±20 %; per-call cProfile self-time numbers are
much more stable because they exclude DB I/O.

#### The six-phase workflow

1. **Release build**: `uv run hyper-build --install` — never profile a Debug build
2. **Baseline**: `uv run python scripts/bench_load_orm.py --save-baseline`, which records `benchmarks/baselines/load_orm.json`
3. **cProfile the target endpoint**: copy `scripts/profile_list_cprofile.py`,
   change the URL, run it. Read top-15 by **self-time**, not cumulative
4. **Identify target**: look for high `tottime × call_count` in pure Python
   code. If your assumed hotspot is not in the top 30, **stop working on it**
5. **Fix**: favor class-level caches, eliminate MRO walks in hot loops, avoid
   allocations in per-field code paths. Do NOT rewrite in Zig unless cProfile
   proves Python overhead is the bottleneck AND FFI overhead < savings
6. **Verify**: re-run cProfile + bench*load_orm. Both must show improvement.
   Record before/after numbers in `logs/profile*<target>\_report.md`

#### Tools (ranked by cost/value)

| Tool                                          | Use it for                                       |
| --------------------------------------------- | ------------------------------------------------ |
| `scripts/profile_list_cprofile.py` (template) | In-process cProfile, fastest path to top-15      |
| `scripts/profile_hypernews_cprofile.py`       | Multi-endpoint platform hotspots                 |
| `scripts/profile_admin_cprofile.py`           | HyperAdmin changelist / CRUD path                |
| `scripts/profile_openapi_cprofile.py`         | OpenAPI spec generation                          |
| `scripts/profile_queue_channel_cprofile.py`   | task_queue enqueue/execute + channel.publish     |
| `scripts/bench_bookstore_wrk.py`              | Wire-speed bookstore REST framework              |
| `scripts/bench_hypernews_wrk.py`              | Wire-speed hypernews (templates + N-query pages) |
| `scripts/bench_pool_queue_depth.py`           | pg.zig pool acquire contention under wrk fanout  |
| `scripts/bench_db_query_dicts.py`             | Row-shape microbench: tuples vs dicts            |
| `scripts/bench_load_orm.py`                   | Production load baseline                         |
| `scripts/_wrk_bench.py`                       | Shared wrk harness — import to build new ones    |

All wrk scripts respect `HYPER_POOL_SIZE` (forwarded to the
AppRunner subprocess via env var). All cProfile scripts use
per-endpoint iteration counts tuned for the ≥ 5 s stability rule.

Full methodology, rationale, worked example, and anti-patterns in
`docs/profiling.md` "Profile-Driven Optimization Workflow" section.

Anti-patterns:

- **Profiling a Debug build** — Zig trace output is megabytes of stderr that
  dominate wall time. `uv run hyper-build` first, always
- **Measuring one endpoint, optimizing another** — hotspots are endpoint-specific
- **Chasing microseconds on a millisecond call** — a 2μs function in a
  5ms request is 0.04% of total time. Fix the big numbers first
- **Optimizing without a re-profile** — you must prove the fix worked or
  you're guessing about the guess
- **Single-run before/after claims** — wire-speed wrk variance alone can be
  ±20 % between back-to-back runs. Take multi-run medians and demand
  jitter < 5 % before quoting a delta
- **Trusting wire-speed for small wins** — a 5 % wrk delta is almost
  certainly in the noise. For small structural wins, report the cProfile
  per-call self-time delta instead — it excludes DB variance and is much
  more stable
- **Profiling frames dominated by native FFI calls** — if `_db_query_dicts`
  is at the top of your self-time report, the time is mostly native DB
  roundtrip, not Python dict construction. Chase the caller pattern
  (query count, select_related, caching) instead of trying to shave the
  frame itself

## Q Objects — Composable Query Conditions

Use Q objects for OR, AND, and NOT conditions that can't be expressed with keyword filters:

```python
from hyperdjango.expressions import Q

# OR: match either condition
users = await User.objects.filter(Q(role="admin") | Q(role="moderator")).all()

# AND with NOT: active non-banned users
users = await User.objects.filter(Q(is_active=True) & ~Q(is_banned=True)).all()

# Nested: (OR) AND single
posts = await Post.objects.filter(
    (Q(category="python") | Q(category="web")) & Q(published=True)
).all()

# Mixed: Q + kwargs (kwargs are ANDed)
posts = await Post.objects.filter(
    Q(title__icontains="guide") | Q(title__icontains="tutorial"), published=True
).all()

# Q in exclude()
active = await User.objects.exclude(Q(status="banned") | Q(status="suspended")).all()
```

Q works with all lookups (`__gt`, `__icontains`, `__in`, etc.) and FK-spanning (`author__name="alice"`).

## Foreign Keys — Type-Safe Class References

Use Model classes directly in `foreign_key=` instead of raw table name strings:

```python
class User(Model):
    class Meta:
        table = "users"

    id: int = Field(primary_key=True, auto=True)
    username: str = Field()


class Post(Model):
    class Meta:
        table = "posts"

    id: int = Field(primary_key=True, auto=True)
    author_id: int = Field(foreign_key=User)  # Class ref — resolved at metaclass time
    title: str = Field()
```

For **forward references** (model defined later), use a PascalCase string:

```python
class Comment(Model):
    class Meta:
        table = "comments"

    id: int = Field(primary_key=True, auto=True)
    post_id: int = Field(foreign_key=Post)
    parent_id: int | None = Field(default=None, foreign_key="Comment")  # Self-ref
```

Forward refs are automatically resolved when the referenced model class is registered.

## OneToOneField — Unique Foreign Keys

For one-to-one relationships (e.g., user ↔ profile), use `OneToOneField`:

```python
from hyperdjango.models import Field, Model, OneToOneField


class UserProfile(Model):
    class Meta:
        table = "profiles"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = OneToOneField(User, related_name="profile")
    bio: str = Field(default="")
```

This creates a FK column with a UNIQUE constraint. Query via standard filter/select_related.

## Single-Table Inheritance (STI)

When multiple model types share the same table, use STI with a discriminator column:

```python
class Vehicle(Model):
    class Meta:
        table = "vehicles"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    type: str = Field(default="vehicle")  # discriminator


class Car(Vehicle):
    class Meta:
        sti = True
        sti_type = "car"

    doors: int = Field(default=4)


class Truck(Vehicle):
    class Meta:
        sti = True
        sti_type = "truck"

    payload_tons: int = Field(default=0)
```

- `Car.objects.all()` auto-filters to `WHERE type = 'car'`
- `Vehicle.objects.all()` returns all rows (cars + trucks + base vehicles)
- `car.save()` auto-sets `type = 'car'`
- All child columns are nullable on the shared table

## Intent-Driven Access Control

When a resource requires different levels of access for different operations (read vs write vs admin), use a purpose-based resolver with an intent enum. This centralizes scattered manual checks (null check, membership, archived, locked, role) into one call.

### Pattern: resolve_resource with Intent Enum

```python
from enum import Enum
from dataclasses import dataclass


class ForumIntent(Enum):
    READ = "read"  # View forum, list posts
    WRITE_POST = "write_post"  # Submit post (rejects archived+locked)
    WRITE_COMMENT = "write_comment"  # Add comment (rejects archived+locked)
    MODERATE = "moderate"  # Pin, flair, etc. (requires mod/admin)
    ADMIN = "admin"  # Settings, automod, member management


@dataclass
class ForumAccess:
    forum: Forum
    is_member: bool
    is_mod: bool
    membership: ForumMember | None


async def resolve_forum(request, forum_name: str, intent: ForumIntent) -> ForumAccess:
    """Fetch forum and enforce intent-specific access control in ONE call."""
    forum = await get_forum_by_name(forum_name)
    if not forum:
        raise HTTPException(404, "Forum not found")

    user = request.user  # SessionUser or AnonymousUser: read its properties
    membership = None
    if user.is_authenticated:
        membership = await ForumMember.objects.filter(
            forum_id=forum.id, user_id=user.id
        ).first()
    is_member = membership is not None
    is_mod = user.has_perm("forum.moderate")

    if not forum.is_public and not is_member:
        raise HTTPException(403, "This forum is private")

    if intent in _WRITE_INTENTS:
        if forum.is_archived:
            raise HTTPException(403, "This forum is archived")

    if intent == ForumIntent.MODERATE:
        if not is_mod:
            raise HTTPException(403, "Moderator access required")

    return ForumAccess(forum, is_member, is_mod, membership)
```

Usage in route handlers — the resolver runs in the guard chain, after
authentication, and its result is `request.guard.forum`:

```python
from hyperdjango.guard import Require, guard


def forum_for(intent: ForumIntent):
    async def resolver(request, ctx, forum_name: str) -> ForumAccess:
        return await resolve_forum(request, forum_name, intent)

    return resolver


@app.post("/f/{forum_name}/submit")
@guard(
    Require.authenticated(),
    Require.resource(
        "forum", resolver=forum_for(ForumIntent.WRITE_POST), from_path="forum_name"
    ),
)
async def submit_post(request, forum_name: str, post: PostIn):
    access = request.guard.forum
    # All checks passed — access.forum is guaranteed writable
    # access.membership is available for further logic
    ...


@app.post("/f/{forum_name}/settings")
@guard(
    Require.authenticated(),
    Require.resource(
        "forum", resolver=forum_for(ForumIntent.ADMIN), from_path="forum_name"
    ),
)
async def forum_settings(request, forum_name: str, settings: ForumSettingsIn):
    access = request.guard.forum
    # Only forum admins and site staff reach this point
    ...
```

**Why this matters:**

- **One call, all checks.** No scattered `if forum.is_archived`, `if not is_member`, `if not is_mod` across 30+ routes
- **Intent documents purpose.** Reading the route handler immediately tells you what access level is required
- **Returns context.** The `ForumAccess` result carries the membership and role info, avoiding redundant queries downstream
- **Never forget a check.** Adding a new constraint (e.g., rate-limited forums) only changes the resolver, not every route

**Never do this:**

```python
# BAD: scattered checks duplicated across routes
@app.post("/f/{forum_name}/submit")
async def submit_post(request, forum_name: str):
    forum = await get_forum_by_name(forum_name)
    if not forum:
        raise HTTPException(404, "Forum not found")
    if not forum.is_public:
        member = await ForumMember.objects.filter(...).first()
        if not member:
            raise HTTPException(403, "Private")
    if forum.is_archived:
        raise HTTPException(403, "Archived")
    if forum.is_locked:
        raise HTTPException(403, "Locked")
    # ... 10 more lines before any business logic
```

## Token Signing — Sessions & API Keys

Sessions are signed by the `TokenEngine` `SessionAuth.from_settings()` builds;
database-backed API keys are `UserAPIKeyMixin` (owned by an account) or
`OrgAPIKeyMixin` (owned by an organization) models — both built on
`SignedAPIKeyMixin`. An application never constructs a `TokenEngine`,
`SigningKey` or `SessionAuth` itself
(`tests/test_services_bootstrap_through_the_platform.py`).

### Session Cookies

Every app builds its `SessionAuth` with `from_settings()`, which configures the
`TokenEngine` itself, and hands it to the web stack:

```python
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.web_stack import WebProfile, use_web_stack

# Keys come from the settings (HYPER_SESSION_SIGNING_KEYS, else HYPER_SECRET_KEY
# — `hyper service run` persists them per service), never from a literal.
auth = SessionAuth.from_settings()
use_web_stack(app, WebProfile.BROWSER, session=auth)
```

This signs session cookies with HMAC + per-token salt + XOR obfuscation. Forged cookies are rejected without touching the database. Rotation is a settings change: prepend a secret to `SESSION_SIGNING_KEYS`, and cookies signed under the previous one keep verifying while it stays listed.

### API Keys Owned by a User — UserAPIKeyMixin + UserAPIKeyAuth

A key that belongs to a platform account is a `UserAPIKeyMixin` model (a
`SignedAPIKeyMixin` with the owner's `user_id`), and `UserAPIKeyAuth` makes a
presented key its owner: `request.user` is a `UserKeyPrincipal` with the
owner's groups and permissions as they stand now, narrowed by the key's scopes.
The guard then asks a key caller exactly what it asks the owner's session — no
`validate_func`, no per-request account lookup in application code:

```python
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.user_api_keys import UserAPIKeyAuth, UserAPIKeyMixin
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.signing import api_key_signing_keys
from hyperdjango.web_stack import WebProfile, use_web_stack


class APIKey(UserAPIKeyMixin, TimestampMixin, Model):
    class Meta:
        table = "api_keys"

    class TokenConfig:
        # Derived from API_KEY_SECRETS (else SECRET_KEY), never a literal.
        keys = api_key_signing_keys("api_keys")
        key_display_prefix = "sk_myapp_"

    id: int = Field(primary_key=True, auto=True)


# The session first (a signed-in human stays the identity), then the key
# reader (Authorization: Bearer … or X-API-Key); CSRF checks only the writes
# that carry the session cookie.
use_web_stack(
    app,
    WebProfile.API,
    session=SessionAuth.from_settings(),
    identities=(UserAPIKeyAuth(model=APIKey),),
)


@app.get("/api/admin/stats")
@guard(Require.api_key(), Require.staff())
async def admin_stats(request): ...
```

Mint, list and revoke through the platform's routes — never a hand-written
`APIKey.generate(...)` handler (`tests/test_no_service_user_key_minting.py`
refuses one under `services/`). The key model also takes `IDMixin`, because a
revocation names the key by its public id:

```python
from hyperdjango.auth.key_routes import mount_user_api_key_routes

mount_user_api_key_routes(
    app,
    model=APIKey,  # UserAPIKeyMixin + IDMixin
    prefix="/api/keys",
    guard=Require.authenticated(),  # every route's requirement
    scopes=("*", "reports.read"),  # what a key may be minted with
    staff_manage_others=False,  # True: staff list/revoke anyone's
)
# POST   /api/keys          {"name", "scopes", "expires_in_seconds"} → 201 with the key, once
# GET    /api/keys          {"keys": [{id, name, key_prefix, scopes, expires_at, ...}]}
# DELETE /api/keys/{kid}    204; 404 for a key that is not yours
```

Every key expires (`USER_API_KEY_MAX_LIFETIME_SECONDS`, the lifetime a mint gets when
it names none); an account holds at most `USER_API_KEY_MAX_ACTIVE` live keys;
a key cannot mint or revoke a key (a session does both); each minting and revocation is an `API_KEY_CREATED` /
`API_KEY_REVOKED` security event naming the key's public id. Code that mints
outside a route calls the same verb, `mint_user_api_key(model, user_id, ...)`.
Revoking through `APIKey.deactivate` (what the route calls) drops every cached
verification at commit, so the key is refused on its very next request.

Deactivating the account (`PermissionChecker.set_active`) or revoking a role
reaches an already-cached key on its next request too. An organization's keys
are `OrgAPIKeyMixin` + `OrgAPIKeyAuth` (see `docs/organizations.md`) — the same
verification machinery, acting inside one organization.

**Never do this:**

```python
# BAD: manual hashing, no HMAC verification, DB hit on every request
raw_key = f"sk-{secrets.token_hex(32)}"
key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

# BAD: forged keys hit the database before being rejected
api_key = await APIKey.objects.filter(
    key_hash=hashlib.sha256(incoming.encode()).hexdigest()
).first()
```

### Key Rotation

Rotation is a settings change, never a code edit: prepend the new secret to
the family's list setting — `SESSION_SIGNING_KEYS` for sessions,
`API_KEY_SECRETS` for signed API keys. The first secret signs, every listed
one verifies, so values signed under the previous secret keep working until
it is removed from the list:

```bash
HYPER_SESSION_SIGNING_KEYS="new-secret-2026-q4,old-secret-2026-q3"
```

Each key is derived from its secret for one purpose (`derive_signing_keys`),
so one secret never signs two families' values alike.

### Stateless Data Tokens

For a value the application signs itself — a one-time link, a price lock —
build the engine once per process from the deployment's secrets with
`derived_token_engine`, naming the purpose; no key is written in the
application:

```python
from hyperdjango.signing import SESSION_SECRETS, derived_token_engine

_LINKS = derived_token_engine(SESSION_SECRETS, "verify_email")

# Encode data with 1-hour TTL
token = _LINKS.encode_data({"user_id": 42, "action": "verify_email"}, ttl_seconds=3600)

# Any server holding the same settings verifies + decodes without a database
data = _LINKS.decode_data(token)
# {"user_id": 42, "action": "verify_email"} or None if expired/tampered
```

(services/marketplace's price locks are built this way.)
