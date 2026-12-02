# Multi-Tenant & Hierarchical Ownership

Zero-intrusion multi-tenant data isolation. Add one mixin to your model, one middleware to your app — queries auto-filter, admin auto-scopes, permissions auto-bound.

## Quick Start

```python
from hyperdjango import HyperApp
from hyperdjango.models import Field, Model
from hyperdjango.tenancy import TenantMixin, TenantMiddleware, make_user_resolver


# 1. Add TenantMixin to your model
class Post(TenantMixin, Model):
    class Meta:
        table = "posts"

    title: str = Field()
    body: str = Field()


# 2. Add TenantMiddleware to your app
app = HyperApp(database="postgres://localhost/mydb")
app.use(TenantMiddleware(resolve_tenant=make_user_resolver()))

# That's it. Every Post query now auto-filters by tenant.
```

## How It Works

When a request arrives:

1. **TenantMiddleware** calls your resolver to extract the tenant from the request
2. The tenant identity is stored in a **`contextvars.ContextVar`** (async-safe, per-request)
3. Every **QuerySet** on a `TenantMixin` model auto-injects `WHERE tenant_id = $N`
4. On **every write** the ORM enforces ownership — not a signal, so no writer goes
   around it: inserts (`save()`, `create()`, `bulk_create()`) are stamped with the
   context tenant, and a row naming another tenant is **refused**; every instance
   UPDATE/DELETE matches `tenant_id` in its WHERE; `tenant_id` is never updatable.
   A refused write raises `TenantWriteRefused`, a subclass of the ORM's
   `RowScopeWriteRefused` (`hyperdjango.query`), which `update()`,
   `bulk_update()` and `bulk_create(update_conflicts=...)` raise when they name
   the scope column. Both are `PermissionError`s, so one that escapes a handler
   answers 403. A by-key read of another tenant's row (`refresh_from_db()`)
   raises `TenantReadRefused`, also a 403.
5. **Admin** views auto-scope list, search, filter, and autocomplete queries

**Fail closed (`TENANT_STRICT`, default `True`).** A `TenantMixin` query with **no
active tenant context** returns **zero rows** (not every tenant's data), and a
create with no context is refused. Cross-tenant / no-context access (CLI,
migrations, admin, services) must be explicit via `.unscoped()` or by
establishing `tenant_context(...)`. Set `TENANT_STRICT=False` to allow the "no
context → global" behaviour for non-security apps.

## Models

### TenantMixin — Single Tenant

```python
from hyperdjango.tenancy import TenantMixin


class Post(TenantMixin, Model):
    class Meta:
        table = "posts"

    title: str = Field()
    author_id: int = Field()


class Comment(TenantMixin, Model):
    class Meta:
        table = "comments"

    post_id: int = Field(foreign_key=Post)
    body: str = Field()
```

`TenantMixin` adds:

- `tenant_id: int` field (indexed)
- Auto-scoped `TenantQuerySet` via `_queryset_class`
- `UNIQUE (tenant_id, id)` on a table keyed by one column — what a scoped
  child's foreign key references

### Foreign keys between tenant-scoped tables

A foreign key from one `TenantMixin` model to another is keyed with the
organization: `Comment.post_id` above is

```sql
FOREIGN KEY ("tenant_id", "post_id") REFERENCES "posts" ("tenant_id", "id")
```

so the database itself refuses a comment of one tenant naming another
tenant's post — from a raw statement, a fixture or a migration as much as from
the ORM. `on_delete="SET NULL"` writes the column alone (`ON DELETE SET NULL
("post_id")`); nulling the row's `tenant_id` would break its NOT NULL. A key
to an unscoped table (`foreign_key=User`), to a named column
(`foreign_key="posts.slug"`), or from an unscoped table stays single-column
(`hyperdjango.models.foreign_key_scope` says which a key is).

`hyper setup` repairs a database an older release created: it adds `UNIQUE
(tenant_id, id)` and replaces the single-column key with the scoped one in
one transaction — and refuses, naming the table, the column and the row
count, while any row names another tenant's parent.

### Composing with Other Mixins

```python
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin, OwnershipMixin


class Post(TenantMixin, SoftDeleteMixin, TimestampMixin, OwnershipMixin, Model):
    class Meta:
        table = "posts"

    title: str = Field()
```

All mixins compose via MRO. The QuerySet inherits from all custom QuerySets:

- `TenantQuerySet._build_where_tree()` adds `tenant_id = {}` WhereNode child
- `SoftDeleteQuerySet._build_where_tree()` adds `is_deleted = FALSE` WhereNode child
- Each calls `super()._build_where_tree()` so they chain correctly via MRO
- Cache fast-path: `_mixin_cache_key()` + `_collect_mixin_params()` skip tree on cache hit

### HierarchicalTenantMixin — Org/Team/Project Trees

```python
from hyperdjango.tenancy import HierarchicalTenantMixin


class Team(HierarchicalTenantMixin, Model):
    class Meta:
        table = "teams"

    name: str = Field()
    # parent_tenant_id automatically added — points to parent org
```

## Tenant Resolution

### Built-in Resolvers

| Resolver                                    | Source                           | Usage                                                                                                        |
| ------------------------------------------- | -------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| `make_user_resolver()`                      | The caller's own tenant          | Most common. Requires SessionAuth first.                                                                     |
| `make_header_resolver(verifier)`            | `X-Tenant-ID` header             | Clients that pick among the tenants they belong to; API gateways (`trusted_proxy=True`).                     |
| `make_url_resolver(verifier)`               | `/t/{tenant_id}/...` path        | Multi-tenant URL routing.                                                                                    |
| `make_subdomain_resolver(lookup, verifier)` | Subdomain → slug lookup          | `acme.app.com` → the tenant whose slug is `acme`. `verifier.kind` says what the ids name.                    |
| `make_org_resolver(policy)`                 | Verified organization membership | Products where users belong to organizations and switch between them. See [Organizations](organizations.md). |

### Every claim is verified

A tenant the request names — in a header, a path, a host, or the session — is a
**claim**. Every built-in resolver returns its tenant through one gate,
`verified_tenant(request, claimed, verifier)`, which checks, in order:

1. **membership** — may this caller act in the tenant? `verifier.membership`
   answers synchronously from what the request already carries (the session
   materialized at login), so a caller naming a tenant they are not in is
   refused before anything touches the database;
2. **existence and suspension** — `verifier.status` (by default
   `tenant_table_status`: the `hyper_tenants` row, and a suspension on the
   status timeline). Each thread caches the answer for `TENANT_STATUS_TTL_SECONDS`
   seconds (default 5), so the common case reads no database; a suspension
   reaches every thread within the TTL, and at once on the thread that wrote it.

A claim that fails any check — not a member, no such tenant, suspended, or not a
canonical id (`"+1"`, `"007"`, `" 1"`, digits from other scripts) — is a
**403** with the unified error body. It is the same answer whatever failed, so
the refusal does not reveal which tenant ids exist, and nothing falls back to
another tenant or to no tenant.

```python
from hyperdjango.tenancy import (
    TenantMiddleware,
    TenantVerifier,
    make_header_resolver,
    session_tenant_membership,
    tenant_session_fields,
)

# At login: materialize the tenants this user may act in.
session = await build_session_data(
    user.id,
    db,
    id=user.id,
    username=user.username,
    **tenant_session_fields(tenant_ids_for(user), own=user.home_tenant_id),
)

# Per request: the claim is checked against that list.
verifier = TenantVerifier(membership=session_tenant_membership)
app.use(TenantMiddleware(resolve_tenant=make_header_resolver(verifier)))
# Client sends: X-Tenant-ID: 42 — served only when 42 is in the caller's session.
```

`membership` is any plain function `(request, tenant_id) -> bool`; an async one is
refused at construction, because the check runs on every request that claims a
tenant and must not query. `any_visitor` is the explicit answer for a deployment
where the tenant is the SITE being visited (a shop on its own subdomain) rather
than an authority the caller holds.

A verifier with no membership check is **refused at construction**
(`TenantConfigurationError`) — unless it says, by name, that a proxy it controls
authenticates the caller and sets the claim:

```python
# Only when clients cannot reach the application except through the proxy.
verifier = TenantVerifier(trusted_proxy=True)
```

A trusted proxy's claim is believed; existence and suspension are still checked.

### make_user_resolver (recommended)

```python
from hyperdjango.tenancy import TenantMiddleware, make_user_resolver

app.use(SessionAuth.from_settings(store=store, db=app.db))  # Must run first
app.use(TenantMiddleware(resolve_tenant=make_user_resolver()))
```

The tenant is the session's `tenant_id` field (`tenant_session_fields(..., own=)`),
or the `tenant_id` column of a `User` model that is itself a `TenantMixin`. A
suspended tenant's users are refused, not served. An application whose tenant
ids name rows of its own passes its own `status=` source.

### make_subdomain_resolver

```python
from hyperdjango.tenancy import (
    Tenant,
    TenantMiddleware,
    TenantVerifier,
    make_subdomain_resolver,
    session_tenant_membership,
)


async def lookup_tenant_by_slug(slug: str) -> int | None:
    tenant = await Tenant.objects.filter(slug=slug).first()
    return None if tenant is None else tenant.id


resolver = make_subdomain_resolver(
    lookup_tenant_by_slug, TenantVerifier(membership=session_tenant_membership)
)
app.use(TenantMiddleware(resolve_tenant=resolver))
# ACME.app.com → lookup("acme") → TenantRef(tenant_id=42, kind=TENANT, slug="acme")
```

The host label is lower-cased before the lookup — hosts are case-insensitive and
slugs are stored lower-case. A host with no subdomain, or one of
`RESERVED_TENANT_SLUGS` (`www`, `api`, `admin`, …), claims no tenant; an unknown
slug is refused like any failed claim. The subdomain lands in `TenantRef.slug`.
What the resolved ids NAME is the deployment's statement, made once on the
verifier, not something a request can influence:

```python
# This lookup returns organization ids, so say so.
resolver = make_subdomain_resolver(
    lookup_org_by_slug,
    TenantVerifier(membership=..., kind=TenantKind.ORGANIZATION),
)
```

Without the parameter the ids are plain tenants. The slug never decides the
kind — when it did, a customer who registered the subdomain `org` got a tenant
that `current_org()`, `request_org_id()`, the rate limiter and every
organization guard read as an organization id from a different table.

### make_org_resolver — membership-verified

A resolver that a client may influence has to answer "does this caller belong to
the tenant they named?". Rather than each application answering it, the
[Organizations](organizations.md) layer answers it once: memberships are
materialized into the session at login, and `make_org_resolver(policy)` honors a
header or path claim only when it names one of the caller's own memberships,
refusing anything else with a 403. It reads no database on any path.

```python
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.orgs import install_organizations

app.use(SessionAuth.from_settings())
orgs = install_organizations(app)  # installs TenantMiddleware with the resolver
```

The tenancy primitives below stay exactly as they are: an `Organization` **is** a
tenant, so `TenantMixin`, `tenant_context()`, `.unscoped()` and tenant-scoped
permissions all behave identically whether the tenant came from this resolver or
another one.

### Custom Resolver

```python
from hyperdjango.tenancy import TenantMiddleware, TenantRef


def my_resolver(request) -> TenantRef | None:
    # Your custom logic — API key lookup, JWT claim, cookie, etc.
    api_key = request.headers.get("authorization", "")
    tenant_id = lookup_tenant_from_api_key(api_key)
    if tenant_id is None:
        return None
    return TenantRef(tenant_id=tenant_id)


app.use(TenantMiddleware(resolve_tenant=my_resolver))
```

## Query Scoping

### Automatic (default)

```python
# With tenant context active (tenant_id=42):
posts = await Post.objects.filter(status="published").all()
# SQL: SELECT ... FROM posts WHERE tenant_id = 42 AND status = 'published'

count = await Post.objects.filter(status="draft").count()
# SQL: SELECT COUNT(*) FROM posts WHERE tenant_id = 42 AND status = 'draft'
```

### Escape Hatch — .unscoped()

```python
# Cross-tenant query (admin dashboard, migration, analytics):
all_posts = await Post.objects.unscoped().all()
# SQL: SELECT ... FROM posts (no tenant filter)

# Unscoped + other filters still work:
recent = (
    await Post.objects.unscoped()
    .filter(status="published")
    .order_by("-created_at")
    .limit(100)
)
```

### Background Tasks — tenant_context()

```python
from hyperdjango.tenancy import tenant_context


# Background task with explicit tenant:
async def send_digest(tenant_id: int):
    with tenant_context(tenant_id=tenant_id):
        posts = await Post.objects.filter(status="published").all()
        # Scoped to this tenant
        await send_email(posts)
```

### Work queued for later carries its tenant

Work that runs later in a flow of its own — a job, an in-process task —
runs inside the tenant it was ENQUEUED under, decided at the enqueue (by
default `get_tenant()` there; an explicit unscoped (None) or a `TenantRef`
when the enqueue names one — `tenant=`, the same option on a job and on an
in-process task, the default `InheritTenant.INHERIT`). The queue stores the reference as a row and the worker runs the
work in a context with it active; both halves are platform primitives, for
any carrier of your own:

```python
from hyperdjango.tenancy import TenantRef, context_in_tenant, get_tenant

row = get_tenant().as_row()  # stored with the work (JSON-safe)
...
ref = TenantRef.from_row(row)  # strict: a row that is not a reference is a ValueError
ctx = context_in_tenant(ref)  # a COPY of the context with ref active (None: unscoped)
ctx.run(do_the_work)  # or asyncio.create_task(coro, context=ctx)
```

`from_row` refuses a missing or extra key, a non-integer id (a bool is not
one), a hierarchy that is not a list of integers and an unknown kind, by
name: the answer decides which rows the work reads, so it is never guessed.

When the database itself has to read the tenant -- filter on it, index it,
hold it to a CHECK -- store it as typed columns instead of a JSON row.
`TenantColumns` is that codec: `kind` (TEXT, a `TenantKind` value, NULL for
unscoped work), `tenant_id` (BIGINT, NULL exactly when `kind` is),
`hierarchy` (BIGINT[]) and `slug` (TEXT). The job engine stores a job's
tenant this way (`jorb.tenant_kind`, `tenant_id`, `tenant_hierarchy`,
`tenant_slug`, with a CHECK that kind and id are NULL together):

```python
from hyperdjango.tenancy import TenantColumns

kind, tenant_id, hierarchy, slug = TenantColumns.of(get_tenant()).as_params()
...
ref = TenantColumns.stored(kind, tenant_id, hierarchy, slug).ref()  # None: unscoped
```

`TenantColumns.of(None)` is `UNSCOPED_COLUMNS`; `stored` refuses a mistyped
value (an unknown kind, a bool id, a hierarchy that is not integers) and
`ref()` refuses a kind without an id, an id without a kind, or an unscoped
row carrying a hierarchy or slug -- all by name.

An id alone names no id space: organization 7 and plain tenant 7 are
different parties. So every platform table that records the tenant a row
was written in stores its kind beside the id, and every filter and purge
matches kind AND id. The four `TenantColumns` where the tenant is read back
to run work inside it (`jorb`, `hyper_deadlines`, `hyper_outbound_calls` —
a re-armed call is sent in the tenant it was placed in — and
`hyper_onetime_links`, whose `Link.tenant` the handler acts in);
`tenant_kind` + `tenant_id` where it only scopes reads
(`hyper_activity_events`, `hyper_notifications` and
`hyper_notification_preferences` — whose realtime channel name carries the
kind too — `hyper_message_deliveries`, and the metering events, aggregates
and corrections). The purge verbs take the `TenantRef`
(`delete_tenant_calls(tenant)`, `delete_tenant_deadlines(tenant)`), and so
do the writers that accept an explicit tenant (`notify(tenant=)`,
`MeterEngine.record(tenant=)`); `record_activity(tenant=)` takes the
`TenantKey` (kind and id, `None` for outside every tenant). A column that holds one
kind by construction (the organizations layer's metering accounts, a
status event's copy of its entity's tenant) says so where it is declared;
`tests/test_platform_tenant_columns_carry_kind.py` holds the rule for every
model under `hyperdjango/` and names the RBAC tables still pending.

### Work for every tenant — for_each_tenant()

A scheduled job, a queued job or a management command that concerns every
tenant runs its work once per tenant, inside that tenant's context:

```python
from hyperdjango.orgs import ORG_TENANT_TYPE
from hyperdjango.tenancy import TenantRef, for_each_tenant


async def close_stale(org: TenantRef) -> int:
    # Scoped to this organization: reads see only its rows, creates are
    # stamped with it, and a write into another tenant is refused.
    return await Ticket.objects.filter(stale=True).update(closed=True)


sweep = await for_each_tenant(close_stale, kind=ORG_TENANT_TYPE)
closed = sum(sweep.results.values())
```

- Tenants are read `page_size` at a time (default 100, at most 1000) by keyset
  paging over the rows of the kind's `TenantSource` (`keyset_batches`), so any number of tenants is swept with
  one page held at a time.
- A tenant whose work raises is logged, counted in
  `hyperdjango_tenant_sweep_total{result="failed"}` and returned in
  `sweep.failures`; the other tenants still run. `sweep.results` holds what the
  work returned per tenant.
- Tenants out of service are skipped (`sweep.skipped`): a suspended
  `hyper_tenants` row, a deactivated or suspended organization. Pass
  `include_out_of_service=True` for work that must reach them too.
- It is refused inside a tenant context (`TenantSweepError`): work for every
  tenant, reached from inside one tenant's request or task, would act on the
  others from that tenant's authority. Schedule or enqueue the sweep with
  `tenant=None`. To fan the work out, enqueue one task per tenant from the
  work — the enqueue inherits the tenant the work runs in.

`TenantKind.TENANT` enumerates `hyper_tenants`; `TenantKind.ORGANIZATION`
enumerates `hyper_organizations` (registered by the organizations layer). An
application whose tenants are rows of its own registers where they are listed:

```python
from hyperdjango.tenancy import TenantKind, TenantSource, register_tenant_source


def rows():
    return Shop.objects


async def held(ids: list[int]) -> set[int]:
    return set(
        await Shop.objects.filter(id__in=ids, closed=True)
        .values_list("id", flat=True)
        .all()
    )


register_tenant_source(
    TenantKind.TENANT, TenantSource(rows=rows, held=held), replace=True
)
```

### Streamed and SSE bodies

A streaming handler returns its response before a single chunk is produced, so
the chunks are pulled after the request's tenant context would otherwise be
gone. `Response.stream` and `Response.sse` capture the tenant that was active
when the response was created and re-enter it around every chunk — on the
native path and the ASGI path alike — so a tenant-scoped query inside the
generator is scoped like any other query in the handler:

```python
@app.get("/events")
async def events(request):
    async def ticker():
        while True:
            # Scoped to the request's tenant, chunk after chunk.
            unread = await Notification.objects.filter(seen=False).count()
            yield {"event": "unread", "data": unread}
            await asyncio.sleep(5)

    return Response.sse(ticker())
```

A generator that is NOT created inside a request — a background task, a job —
enters `tenant_context` itself, as everything outside a request does.

### No Context (CLI, migrations, services, background jobs)

With `TENANT_STRICT` (default), a tenant model queried with no active context
fails **closed** — you must be explicit about crossing tenants:

```python
# Cross-tenant / global (admin, migration, analytics): opt out explicitly.
posts = await Post.objects.unscoped().all()  # sees all tenants

# Scope a service/job to one tenant: establish the context.
with tenant_context(tenant_id=42):
    posts = await Post.objects.all()  # WHERE tenant_id = 42

# Neither of the above, no context → fails closed (returns nothing), so a
# forgotten scope can never leak another tenant's rows:
posts = await Post.objects.all()  # SQL: ... WHERE 1 = 0
```

## Ownership Enforcement on Every Write

Ownership is enforced by the ORM compiler on every writer, so there is no path
around it — `bulk_create` included, which fires no signals. A refusal raises
`TenantWriteRefused`, a `PermissionError` (403 when it escapes a handler).

**Inserts** (`save()` of a new row, `create()`, `get_or_create()`,
`bulk_create()`, a versioned model's first version) are stamped with the context
tenant:

```python
with tenant_context(tenant_id=42):
    post = Post(title="Hello")
    await post.save()
    assert post.tenant_id == 42  # set from context
```

A row that names ANOTHER tenant is **refused by name**, never written and never
silently rewritten — the mass-assignment defense against a create bound from a
request body (`Post(**request.json())` with a forged `tenant_id`):

```python
with tenant_context(tenant_id=42):
    await Post(title="Hello", tenant_id=99).save()  # raises TenantWriteRefused
```

With **no context**, a row may name its tenant only through the explicit
cross-tenant verb, and must name one:

```python
await Post.objects.unscoped().create(title="Seeded", tenant_id=7)
await Post.objects.unscoped().bulk_create([Post(title="A", tenant_id=7)])
await Post(title="x", tenant_id=7).save()  # refused under TENANT_STRICT
with tenant_context(tenant_id=7):  # the other way to write into tenant 7
    await Post(title="x").save()
```

**Updates and deletes.** Every instance write — `save()`, `delete()`, a soft
delete or restore, a versioned save — carries `tenant_id` in its WHERE, beside
the key, as part of the compiled statement. Inside a context that is the active
tenant: an object read through `unscoped()` from another tenant cannot be saved
or deleted from this one (refused by name). With no context it is the tenant
the row was read in, so an operator's write lands on that row and nowhere else.
Set-based `update()`, `delete()`, `transition()` and `bulk_update()` go through
the tenant queryset's WHERE as reads do.

**`tenant_id` is not updatable.** `update(tenant_id=...)`,
`bulk_update(..., ["tenant_id"])`, `transition(set={"tenant_id": ...})` and a
`save()` of an instance whose `tenant_id` differs from the row it was read as
are refused; an instance UPDATE never SETs the column. Moving a row between
tenants is a copy into the new tenant and a delete from the old one.

**Reads by key.** `refresh_from_db()` and `VersionedMixin.get_history()` name
the row by its key, and match `tenant_id` beside it like the instance writes
do: the tenant the row was read in, which inside a context must be the active
one. Refreshing, or reading the history of, an object carried in from another
tenant raises `TenantReadRefused` (a `PermissionError`); an instance built with
another tenant's key reads nothing of that tenant's row.

**Fixtures.** `loaddata` writes tenant rows through the same insert rule: each
record names its `tenant_id` (inside a tenant context a record naming none is
stamped with it, and one naming another is refused; with no context one naming
none is refused), a natural-key match looks only in the record's tenant, and a
record whose primary key is already another tenant's row is refused by name
rather than rewriting or moving that row. `dumpdata` with no context dumps every
tenant's rows, each with its `tenant_id`; inside a context, that tenant's.

### Why there is no row-level-security backstop

PostgreSQL row-level security would add a policy such as
`tenant_id = current_setting('app.tenant_id')::int` to every statement. It does
not compose with the native driver's pooled connections: each server worker
thread owns one connection for its life (pg.zig's thread-owned slots), and the
requests that worker runs — interleaved on its event loop — share it. A
session-level `SET app.tenant_id` made by one request is read by another
request's statement between two awaits, which is a cross-tenant read by
construction, not a backstop. The only correct form is `SET LOCAL` inside a
transaction per tenant-scoped unit of work, which would open a transaction (and
pin a connection) around every scoped read and add a round trip to each; the
compiler's predicate costs one bound value in a cached statement. The
enforcement above is therefore the authority, and the raw-SQL helpers
(`inject_tenant_condition`, `tenant_where_suffix`) fail closed the same way.

## Admin Integration

Admin list views, search, autocomplete, and filter queries are automatically tenant-scoped when the model uses `TenantMixin`. No admin code changes needed.

```python
from hyperdjango.admin import HyperAdmin

admin = HyperAdmin(app)
admin.register(Post, search_fields=["title"], list_filter=["status"])
# List view auto-filters by current tenant
# Autocomplete auto-filters FK targets that use TenantMixin
```

## Tenant-Scoped Permissions

The RBAC system supports tenant-scoped permissions. A grant is global
(`tenant_kind` and `tenant_id` both NULL) or scoped to one tenant — its kind AND
its id, a `TenantKey`. Every RBAC row (`Group`, `UserGroup`, `UserPermission`,
`GroupPermission`, and the activity trail's `ActivityEvent`) stores the pair with the CHECK that they
are NULL together, and every read matches both: a grant made in organization 42
is not held in plain tenant 42, and the permission memo is keyed the same way.

```python
from hyperdjango.auth.permissions import PermissionChecker

checker = PermissionChecker(db)

# Grant a permission within a specific tenant
await checker.grant_tenant_perm(
    user_id=5, codename="add_post", model_name="post", tenant=TenantKey.plain(42)
)

# Check — uses current tenant context by default
with tenant_context(tenant_id=42):
    can_add = await checker.has_tenant_perm(user, "add_post", "post")
    # True — user has add_post in tenant 42

with tenant_context(tenant_id=99):
    can_add = await checker.has_tenant_perm(user, "add_post", "post")
    # False — user does NOT have add_post in tenant 99

with tenant_context(tenant_id=42, kind=TenantKind.ORGANIZATION):
    can_add = await checker.has_tenant_perm(user, "add_post", "post")
    # False — organization 42 is not plain tenant 42
```

Global permissions (no scope) always apply regardless of tenant context.

## Optional Tenant Model

For apps that need a tenant table with hierarchical support:

The `Tenant` model is the single source of truth for the `hyper_tenants`
schema; `ensure_tenant_table()` derives the DDL from it.

```python
from hyperdjango.tenancy import Tenant, ensure_tenant_table, get_tenant_hierarchy

# Create the table (idempotent)
await ensure_tenant_table()

# Insert hierarchy: Org → Team → Project
acme = await Tenant.objects.create(name="Acme Corp", slug="acme")
eng = await Tenant.objects.create(name="Engineering", slug="eng", parent_id=acme.id)
backend = await Tenant.objects.create(name="Backend", slug="backend", parent_id=eng.id)

# Get ancestor chain
hierarchy = await get_tenant_hierarchy(db, backend.id)
# [3, 2, 1] — Backend → Engineering → Acme Corp
```

| Field       | Type          | Notes                                                                                  |
| ----------- | ------------- | -------------------------------------------------------------------------------------- |
| `id`        | `int`         | Auto-increment primary key.                                                            |
| `name`      | `str`         | Display name.                                                                          |
| `slug`      | `str`         | Unique, lower-case DNS label, not a reserved name (`TENANT_SLUG_PATTERN`, CHECK too).  |
| `parent_id` | `int \| None` | Self-FK, indexed, `ON DELETE SET NULL`; never the row itself (CHECK), never a cycle.    |
| `settings`  | `dict`        | JSONB, defaults to `{}`.                                                               |

Deleting a parent clears its children's `parent_id` rather than removing them,
so a tenant subtree survives the loss of its root.

**Slugs.** The validation engine strips and lower-cases `slug` on construction,
then matches `TENANT_SLUG_PATTERN`: a lower-case DNS label (letters, digits, inner
hyphens, at most 63 characters) that is not one of `RESERVED_TENANT_SLUGS`. The
table's CHECK holds the same pattern against every other writer. Because every
stored slug is its own `lower()`, the UNIQUE index refuses `Acme` beside `acme`.

**Suspension** is not a column. It is a status on the timeline
(`TENANT_LIFECYCLE` / `TENANT_SUSPENDED`) with a start, an optional end, the
actor and the reason — the one authority every verified resolver reads:

```python
from hyperdjango.tenancy import reactivate_tenant, suspend_tenant

await suspend_tenant(acme.id, actor_id=operator.id, reason="unpaid invoice")
await reactivate_tenant(acme.id, actor_id=operator.id, reason="paid")
history = await acme.get_status_history("lifecycle")
```

**Re-parenting.** `hyper_tenants` declares `Meta.acyclic_parent =
"parent_id"`, so the table refuses a write that would make a tenant its own
ancestor (`HierarchyCycleError`) or hang it below a chain already at the depth
bound (`HierarchyDepthError`), both 409 — whoever writes: `tenant.save()`,
`set_tenant_parent(tenant_id, parent_id)`, `QuerySet.update(parent_id=...)`,
bulk writes, raw SQL (see `docs/models.md`, "Meta.acyclic_parent"). Its
trigger serialises every hierarchy write to the table on one advisory lock
held to COMMIT, so two concurrent re-parentings (A under B, B under A) run one
after the other and the second is refused, in a transaction or not. A tenant
as its own parent is refused by the table's CHECK. There is no second check
in Python: one guard, one lock, one exception type per refusal. The reader
below stays bounded for a loop written before the guard existed.

## API Reference

### Context Functions

| Function                                                                 | Description                              |
| ------------------------------------------------------------------------ | ---------------------------------------- |
| `set_tenant(tenant_id, hierarchy=None, kind=TenantKind.TENANT, slug="")` | Set current tenant. Returns reset token. |
| `get_tenant() -> TenantRef \| None`                                      | Get current tenant, or None.             |
| `clear_tenant()`                                                         | Clear tenant context.                    |
| `tenant_context(tenant_id, ...)`                                         | Context manager for scoped tenant.       |
| `for_each_tenant(work, kind=..., page_size=100)`                         | Run `work` in every tenant of a kind.    |
| `register_tenant_source(kind, TenantSource(rows=, held=))`               | Where a kind's tenants are enumerated.   |

### TenantRef

| Field       | Type              | Description                                                    |
| ----------- | ----------------- | -------------------------------------------------------------- |
| `tenant_id` | `int`             | Primary key of the active tenant                               |
| `hierarchy` | `tuple[int, ...]` | Ancestor chain (leaf to root)                                  |
| `kind`      | `TenantKind`      | What the id NAMES: `TENANT`, `ORGANIZATION`, `TEAM`, `PROJECT` |
| `slug`      | `str`             | The name the request reached this tenant by, when it used one  |

Frozen dataclass — immutable after creation.

`kind` is a closed enum, not a label, because it decides WHICH TABLE the id came
from: a plain tenant id names a `hyper_tenants` row, an organization id names an
`organizations` row, and reading one as the other serves another party's data.
Every reader of the active tenant — the ORM's filter, `current_org_ref()`,
`request_org_id()`, the rate limiter, the meter — reads this one field, so two
of them cannot answer the same request with ids from different tables. An
unrecognised value raises at the call site that invented it.

The name a request used to reach a tenant goes in `slug`. It used to go in the
kind field, so a customer registering the subdomain `org` produced a tenant that
every organization reader accepted as an organization.

### TenantKind

| Member                    | Value     | Means                                                   |
| ------------------------- | --------- | ------------------------------------------------------- |
| `TenantKind.TENANT`       | `tenant`  | A tenant with no further classification (default)       |
| `TenantKind.ORGANIZATION` | `org`     | An organization — see [Organizations](organizations.md) |
| `TenantKind.TEAM`         | `team`    | A team                                                  |
| `TenantKind.PROJECT`      | `project` | A project                                               |

### TenantKindMismatch

Raised when a caller asks for one kind of scope and the request is operating
inside another: an organization id asked of a request scoped to a team, or a
query on a model that declared `tenant_kind` run under a context of a different
kind. It reaches the wire as a **409** in the unified error body, naming both
kinds.

It is an error rather than a fallback because both available answers are wrong.
Handing back the other kind's id filters one table by another table's ids;
falling back to the session's organization attributes the work to a scope the
rows did not come from. When there is nothing to disagree with — a caller with
no organization at all — the answer is simply `None`.

### Declaring the kind a model is scoped by

A model whose `tenant_id` only ever holds one kind of id can say so, and is then
refused rather than mis-filtered under a context of another kind:

```python
class Invoice(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "invoices"

    tenant_kind = TenantKind.ORGANIZATION  # no type annotation

    amount: int = Field(default=0)
```

Write it without an annotation: the model metaclass builds a column from every
annotated class attribute, and this is a statement about the rows rather than
one of them. Left undeclared (the default), a model is scoped by whichever
tenant is active and makes no claim about what that id names — which is what
every existing `TenantMixin` model does.

### TenantMiddleware

```python
TenantMiddleware(resolve_tenant=resolver)
```

`resolve_tenant` is a `TenantResolver` (the built-ins above — the middleware
awaits its `resolve`) or a callable, sync or async, that receives a `Request` and
returns `TenantRef | None`. A callable of your own takes on the verification the
built-ins do: return your tenant through `verified_tenant(request, claimed, verifier)`.

### inject_tenant_condition / tenant_where_suffix

```python
inject_tenant_condition(model_class, conditions, params, table_alias=None)
tenant_where_suffix(model_class, params, table_alias=None)
```

For custom admin views or raw SQL: injects `tenant_id = $N` into conditions/params
lists (or returns `" AND tenant_id = $N"`). No-op if the model doesn't use
`TenantMixin`. With no tenant context active they follow `TENANT_STRICT` exactly as
`TenantQuerySet` does: strict (the default) injects a never-matching `1 = 0`, so the
raw query returns nothing rather than every tenant's rows. Pass `table_alias`
whenever the statement joins another table that may also have a `tenant_id`.

## Configuration Table

| Setting                                    | Default  | Description                                                    |
| ------------------------------------------ | -------- | -------------------------------------------------------------- |
| `TenantMixin.tenant_id`                    | Required | Integer FK to tenant table (indexed)                           |
| `TenantMiddleware.resolve_tenant`          | Required | Resolver (or callable) extracting the tenant from the request  |
| `HierarchicalTenantMixin.parent_tenant_id` | `None`   | Optional parent for hierarchy                                  |
| `Tenant.slug`                              | Required | Lower-case DNS label for subdomain routing                     |
| `TENANT_STRICT`                            | `True`   | No tenant context → tenant queries and raw helpers match none  |
| `TENANT_STATUS_TTL_SECONDS`                        | `5.0`    | Seconds a thread reuses a tenant's existence/suspension answer |

## Non-Tenant Models

Models without `TenantMixin` are completely unaffected:

```python
class GlobalConfig(Model):
    class Meta:
        table = "global_config"

    key: str = Field()
    value: str = Field()


# No tenant filtering, no overhead, works exactly as before
config = await GlobalConfig.objects.filter(key="site_name").first()
```

## Security Considerations

### Resolver Trust Model

Every built-in resolver verifies what it returns (see
[Every claim is verified](#every-claim-is-verified)); what differs is where the
membership answer comes from.

| Resolver                                         | Membership answered by                                     | Use Case                               |
| ------------------------------------------------ | ---------------------------------------------------------- | -------------------------------------- |
| `make_user_resolver()`                           | The caller's own identity                                  | Default for most apps                  |
| `make_header_resolver` / `make_url_resolver`     | `verifier.membership`, e.g. the session's tenant list      | Callers who act in several tenants     |
| `make_subdomain_resolver`                        | `verifier.membership` (`any_visitor` for a public site)    | Multi-domain SaaS                      |
| any resolver with `TenantVerifier(trusted_proxy=True)` | Nothing — the proxy you control vouches              | Only behind an authenticating gateway  |
| `make_org_resolver`                              | The caller's organization memberships                      | Products where users pick their tenant |

**A client-supplied tenant is never believed on its own.** A verifier without a
membership check is refused at construction; `trusted_proxy=True` is the one way
to skip it, and it states that clients cannot reach the application except
through a proxy that authenticates them and sets the claim itself.

For organization-shaped products the [Organizations](organizations.md) layer
provides the membership check already: memberships are materialized into the
session at login, and `make_org_resolver(policy)` honors a header or path claim
only when it names one of the caller's own memberships — refusing anything else
with a 403.

```python
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.orgs import install_organizations

app.use(SessionAuth.from_settings())
orgs = install_organizations(app)
```

### What Tenant Filtering Does NOT Cover

- **JOINs via `select_related`**: The tenant filter is applied to the root table's WHERE clause only. FK JOINs to other tenant-aware tables do NOT automatically add `AND joined_table.tenant_id = $N`. If both tables have TenantMixin and share the same tenant_id, the FK relationship naturally scopes correctly. If they could have different tenant_ids, add explicit filters.

- **Raw SQL**: `db.query()` and `db.execute()` bypass QuerySet entirely. Use `inject_tenant_condition()` or `tenant_where_suffix()` for raw queries against tenant-aware tables.

- **SoftDeleteMixin raw operations**: `.delete()`, `.hard_delete()`, `.restore()` on individual instances use `WHERE pk = $1` without tenant filtering. This is safe when instances were loaded through the tenant-scoped QuerySet (the PK already belongs to the correct tenant).

## Migration Guide — Adding TenantMixin to Existing Models

### Step 1: Add the mixin and column

```python
# Before
class Post(Model):
    class Meta:
        table = "posts"

    title: str = Field()


# After
class Post(TenantMixin, Model):
    class Meta:
        table = "posts"

    title: str = Field()
```

### Step 2: Add the column with a default

```sql
-- Migration: add tenant_id column with a default for existing rows
ALTER TABLE posts ADD COLUMN tenant_id INTEGER NOT NULL DEFAULT 1;
CREATE INDEX idx_posts_tenant_id ON posts (tenant_id);
```

### Step 3: Backfill tenant_id from existing ownership data

```python
# Backfill script — assign rows to tenants based on your business logic
async def backfill_tenants(db):
    # Example: assign posts to tenants based on author's tenant
    await db.execute("""
        UPDATE posts SET tenant_id = (
            SELECT u.tenant_id FROM users u WHERE u.id = posts.author_id
        )
        WHERE tenant_id = 1
    """)
```

### Step 4: Remove the default

```sql
ALTER TABLE posts ALTER COLUMN tenant_id DROP DEFAULT;
```

### Step 5: Add middleware

```python
app.use(TenantMiddleware(resolve_tenant=make_user_resolver()))
```

## Bulk Operations

### bulk_create

`bulk_create` stamps the context tenant on every row, exactly as `save()` does;
a row naming another tenant refuses the whole batch before anything is written:

```python
with tenant_context(tenant_id=42):
    posts = [Post(title="A"), Post(title="B")]
    await Post.objects.bulk_create(posts)  # both rows are tenant 42's
```

With no context, `Post.objects.unscoped().bulk_create(rows)` writes each row
into the tenant it names (and refuses a row that names none).

### QuerySet.update() and .delete()

These DO respect tenant filtering via `_build_where_tree()`:

```python
with tenant_context(tenant_id=42):
    # Only updates tenant 42's drafts
    await Post.objects.filter(status="draft").update(status="published")

    # Only deletes tenant 42's archived posts
    await Post.objects.filter(status="archived").delete()
```

### get_tenant_hierarchy

```python
async def get_tenant_hierarchy(db, tenant_id: int) -> list[int]
```

Returns ancestor chain from leaf to root using recursive CTE on `hyper_tenants`
table (`[]` for a tenant that does not exist). The query carries a `CYCLE` clause
and a depth bound (`TENANT_HIERARCHY_MAX_DEPTH`, the platform's `HIERARCHY_MAX_DEPTH`,
32), so a chain that is a cycle — written before the table's guard existed, or with
its trigger disabled — or one deeper than the
bound ends at once with `TenantHierarchyError`, never a truncated chain and never a
connection held until the statement timeout.

## Hierarchical Tenancy

For org → team → project structures:

```python
from hyperdjango.tenancy import HierarchicalTenantMixin, Tenant, get_tenant_hierarchy


class Project(HierarchicalTenantMixin, Model):
    class Meta:
        table = "projects"

    name: str = Field()
    # Inherits: tenant_id (int), parent_tenant_id (int | None)


# Create hierarchy
# Org (id=1) → Team (id=2) → Project (id=3)
hierarchy = await get_tenant_hierarchy(db, 3)
# Returns [3, 2, 1]

# Set context with hierarchy for future cross-level queries
with tenant_context(tenant_id=3, hierarchy=tuple(hierarchy)):
    projects = await Project.objects.all()  # Scoped to tenant 3
```

`hierarchy` is stored on `TenantRef` for application code that needs to check parent/child relationships. The automatic query filter uses only `tenant_id` — hierarchical cross-level queries require explicit `.unscoped()` with manual filtering.
