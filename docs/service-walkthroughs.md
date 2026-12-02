# Service Walkthroughs

Annotated tours of HyperDjango's services — not just what the code does, but **why** each design choice was made. Every pattern shown here is a production best practice.

Every bundled service is self-contained in `services/` with `app.py`, `seed.py`, and E2E tests in `scripts/test_e2e_*.py`.

---

## Which Example for My Use Case?

| I want to build...                            | Start with                      | Key patterns                                                                               |
| --------------------------------------------- | ------------------------------- | ------------------------------------------------------------------------------------------ |
| A REST API                                    | [bookstore_api](#bookstore-api) | ViewSets, serializers, cursor pagination, ETag caching                                     |
| A full-stack web app                          | [full_stack](#full-stack)       | Templates, forms, admin panel, auth                                                        |
| A real-time chat/notification system          | `websocket_chat`                | Zig WebSocket, rooms, presence, pub/sub channels                                           |
| A multi-tenant SaaS                           | [multi_tenant](#multi-tenant)   | Organizations as tenants, per-org roles, plans and seats                                   |
| A product with organizations, plans and seats | [org_saas](#orgsaas)            | `OrgPolicy`, memberships, per-org roles, invites, org API keys, entitlements, usage rollup |
| An API with usage metering and quotas         | [metering_api](#metering-api)   | MeterEngine, quota enforcement, IETF rate limit headers                                    |
| A content platform with search                | `hypernews`                     | Full-text search, voting, eigenvector ranking, keyset pagination                           |
| An AI/LLM-powered app                         | `hyperai`                       | SSE streaming, tiered rate limits, signed API keys                                         |
| A ticket/support system                       | `hyperticket`                   | Multi-tenant, guard access control, 27+ models, StatusTimeline                             |
| On-call and incident response                 | [hyperpager](hyperpager.md)     | Schedules, escalation on the deadline ledger, live dashboard, integrations in and out     |
| Something minimal to learn from               | [hello](#hello-world)           | The simplest possible HyperDjango app                                                      |

---

## Hello World

**Directory:** `services/hello/` | **Lines:** ~35 | **Concepts:** App lifecycle, routing, health checks

```python
from hyperdjango import HyperApp, Response

app = HyperApp(title="Hello")


@app.get("/")
async def index(request):
    return {"message": "Hello from HyperDjango!"}


@app.get("/greet/{name}")
async def greet(request, name):
    return {"greeting": f"Hello, {name}!"}


app.mount_health()  # GET /health → {"status": "ok"}
```

**Key patterns:**

- **Return a dict from a handler** and HyperDjango auto-serializes to JSON with `Content-Type: application/json`. No need for `Response.json()` for simple cases.
- **`{name}` in the route** captures a path parameter. Type hints work too: `{id:int}` validates the parameter is an integer before your handler runs.
- **`app.mount_health()`** adds a `/health` endpoint for load balancer and monitoring integration. Always include this in production apps.
- **No database required.** The hello app demonstrates that HyperDjango works without PostgreSQL for simple services.

**Run it:**

```bash
uv run hyper service run hello
# http://localhost:8609/ → {"message": "Hello from HyperDjango!"}
```

---

## Bookstore API

**Directory:** `services/bookstore_api/` | **Concepts:** REST framework, serializers, pagination, filtering, auth, rate limiting, OpenAPI, ETag caching, admin panel

This is the flagship REST API example — a complete bookstore with authors, books, reviews, and categories.

### Model Design

```python
class Book(TimestampMixin, Model):
    class Meta:
        table = "bk_books"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    isbn: str = Field(unique=True)
    description: str = Field(default="")
    price: str = Field(default="0.00")
    pages: int = Field(default=0)
    published: bool = Field(default=False)
    featured: bool = Field(default=False)
    author_id: int = Field(foreign_key=Author)
    category_id: int = Field(foreign_key=Category)
```

**Why `TimestampMixin`:** Every model inherits `created_at` and `updated_at` fields. These are auto-managed by `save()` — no manual datetime handling needed. This is a project-wide convention: all models must use TimestampMixin.

**Why `foreign_key=`:** the column is an `int` in Python and a real foreign key
in the table `hyper setup` creates, so a book can never name an author that
does not exist, and the admin and `select_related` follow it.

### REST API with ViewSets

```python
class BookViewSet(CacheableMixin, BulkModelViewSet):
    serializer_class = BookListSerializer
    model = Book
    permission_classes = (IsAuthenticatedOrReadOnly,)
    pagination_class = BookPagination
    filter_backends = (FieldFilter, FullTextSearchFilter, OrderingFilter)
    filterset_fields = ("published", "featured", "category_id", "author_id")
    search_fields = ("title", "description")
    ordering_fields = ("id", "title", "price", "pages", "created_at")
    ordering = ("-id",)

    # ETag caching
    cache_max_age = 30
    cache_private = True
```

**Why the filter backends compose:** `FieldFilter` handles exact-match filters
(`?published=true`), `FullTextSearchFilter` a PostgreSQL `tsvector`/`tsquery`
search over `search_fields` (`?search=django`), `OrderingFilter` the sort
(`?ordering=-created_at`, only over `ordering_fields`). Each is a separate
concern — add or remove one without touching the others.

**Why `CacheableMixin`:** a retrieve answers with an ETag and `Cache-Control`,
and a matching `If-None-Match` gets a 304 without the body.
`get_serializer_class` picks a detail serializer for `retrieve` and the write
serializer for every create, update and bulk write, so the list stays lean.
For keyset pagination over an unbounded collection, see
`CursorPagination` in [REST](rest.md).

### The web stack: auth, rate limiting, OpenAPI

```python
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.API,
    session=auth,
    identities=(UserAPIKeyAuth(model=ApiKey),),
    cors=CORSMiddleware(
        origins=["*"],
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        headers=["Content-Type", "Authorization", "X-API-Key"],
    ),
    rate_limit=not get_setting("LOAD_TEST"),
)
```

**Why one call:** `use_web_stack` installs timing, security headers, CORS, the
session, the API-key reader (a presented key becomes the request's identity —
its owner, with the owner's roles), CSRF for the session's writes (an API
caller carrying no session cookie is not checked — `ambient_only`) and the
rate limiter, in the one order the platform requires. **Rate limiting runs
inside both identity establishers**, because the limiter's key names the
caller: a limiter outside `SessionAuth` would see no `request.user` and put
every signed-in caller in one anonymous bucket. `RateLimitMiddleware` declares
that ordering, so an application assembled the other way round refuses to
boot. `mount_docs(app)` serves `/openapi.json` and the Swagger UI at `/docs`.

**Run it:**

```bash
uv run hyper service run bookstore_api
# http://localhost:8603/docs → Swagger UI with all endpoints
```

---

## Full Stack

**Directory:** `services/full_stack/` | **Concepts:** Templates, forms, admin panel, session auth, static files

A traditional server-rendered web app with projects and tasks — demonstrates the same patterns you'd use in Django.

### Template Rendering

```python
SIGNED_IN_PAGE = Require.authenticated(redirect_url="/login")


@app.get("/projects/{id:int}")
@guard(SIGNED_IN_PAGE)
async def project_detail(request, id: int):
    user = request.user
    project = await Project.objects.filter(id=id, owner_id=user.id).first()
    if not project:
        raise HTTPException(404, "Project not found")
    tasks = await Task.objects.filter(project_id=id).order_by("-id").all()
    return app.render(
        "project_detail.html",
        {"user": user, "project": project, "tasks": tasks},
        request=request,
    )
```

**Why `@guard(Require.authenticated(redirect_url=...))`:** a page sends a
signed-out visitor to the sign-in page; the JSON routes use the same
requirement without a redirect and answer 401. No handler checks the session
itself. Filtering on `owner_id` makes another account's project a 404, not a
403 — it does not reveal that the id exists.

**Why `app.render(..., request=request)`:** the platform's context processors
add the signed-in user, the CSRF token the page's forms echo and the flash
messages, so the handler passes only its own context. The native template
engine compiles Jinja2-compatible syntax (extends, includes, macros, filters,
scoped for-loops) and caches the compiled tree.

### A typed body with an HTML refusal

```python
class ProjectSchema(ValidatedModel):
    name: str = VField(min_length=1, max_length=200, strip_whitespace=True)
    description: str = VField(default="", max_length=2000, strip_whitespace=True)


@app.post("/projects/new")
@guard(SIGNED_IN)
async def project_create(request):
    try:
        data = await read_body(request, ProjectSchema)
    except (ValidationError, ValidationErrors) as exc:
        return _render(request, "project_form.html", {"error": str(exc)})
    project = Project(
        name=data.name, description=data.description, owner_id=request.user.id
    )
    await project.save()
    return Response.redirect(f"/projects/{project.id}")
```

**Why `read_body` here:** a JSON endpoint declares the body as a typed
parameter (`async def h(request, body: ProjectSchema)`), and a refusal is the
unified 400 naming the field before the handler runs. A form page answers its
own refusal — the form again, with the error — so it reads the same model with
`read_body`, which parses the form or JSON body by content type and validates
it the same way. Never read `request.form()` by hand.

---

## Multi-Tenant

**Directory:** `services/multi_tenant/` | **Concepts:** `install_organizations`, organizations as tenants, per-organization RBAC roles, plans and seats, organization-owned API keys, cross-organization operator routes

A project-management SaaS where the **organization is the tenant**. Membership,
the roles inside each organization, the plans, the seats, the API keys and the
membership-verified tenant resolver all come from
[`hyperdjango.orgs`](organizations.md); the service adds only its own product —
projects, tasks, comments, an audit trail and per-organization statistics.

### One call installs the tenancy

```python
auth = SessionAuth.from_settings()
use_web_stack(app, WebProfile.API, session=auth, cors=CORSMiddleware(...))

meter_engine = MeterEngine(app.db)
set_meter_engine(meter_engine)

orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=meter_engine,
    admin=admin,
    routes_prefix="/api",
)
```

**What that one call is doing:** it puts the organization API-key middleware,
the membership-verified tenant resolver and the metering middleware on the
stack in the order the layer requires, registers the login-time session
enricher and the `Require.org_*` requirements, creates the organization tables
and seeds the role templates at startup, mounts the membership/invite/key/plan
JSON API under `/api/orgs/`, and registers the organization models on the admin
site. The resolver is the security boundary: an `X-Org-ID` naming an
organization the caller does not belong to is **refused**, never quietly served
as the caller's own.

### Product models are tenant-scoped

```python
class Project(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "mt_projects"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    description: str = Field(default="")
    state: ProjectState = Field(default=ProjectState.ACTIVE)
```

**Why `TenantMixin`:** `tenant_id` is filled from the resolved organization and
every query grows a `WHERE tenant_id = $n` for free — `Project.objects.all()`
in a view returns that organization's projects and nothing else. It fails
closed: a request that resolved no organization matches zero rows rather than
every row.

### Roles are per-organization, not per-account

```python
WRITER_ROLES = ("owner", "admin", "member")
ADMIN_ROLES = ("owner", "admin")

REQUIRE_MEMBER = (Require.org_member(),)
REQUIRE_WRITER = (Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),)
REQUIRE_ORG_ADMIN = (Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES)),)


@app.post("/api/projects/")
@guard(*REQUIRE_WRITER)
async def create_project(request): ...
```

**Why a set of roles, not a rank:** the seeded templates (`owner`, `admin`,
`member`, `billing`) are flat, so "may write" is spelled as the roles that may
write — a `billing` member reads and never writes, with no hierarchy to keep in
sync. The grants are RBAC groups scoped to the organization, so the same
account can be an owner in one and a read-only member in another, and
`Require.org_member()` accepts an organization API key as readily as a session:
one chain covers human and machine callers.

### Login materializes memberships; the header only selects among them

```python
mount_account_routes(app, auth=auth, allow_register=False)
```

**Why the organization is not chosen at login:** sign-in is the platform's
(`mount_account_routes` serves `/login` and `/logout` for platform accounts),
and it builds the session with `build_session_data`, which writes
every membership the account holds, the roles it carries in each, and the
organization the session acts in by default. A later `X-Org-ID` header picks
one of _those_ — it can never authenticate a caller into an organization they
do not belong to, and resolution costs no database query because the membership
set is already in the session.

### Plans, seats and usage

```python
PLANS.register(
    Plan(
        name="pro",
        seats=10,
        entitlements=frozenset({"projects", "audit_log"}),
        limits=(
            Limit(
                "http_requests", 500_000, meter="http_requests", dimension="requests"
            ),
        ),
    )
)

plan = await current_plan(org_id, PLANS, db=app.db)
has_seat = await seats_available(org_id, PLANS, members, db=app.db)
```

**Why the cap is a meter quota:** the metered `Limit` is projected onto the
organization's meter account by `set_plan`, so metering enforces it on every
request the installed middleware records — and hierarchically, so a member's
usage counts against the organization's cap. Seats are enforced by `OrgService`
on every path that adds an active member, so no route has to remember to check.

### Suspension, and cross-organization operator routes

```python
@app.get("/api/operator/stats")
@guard(Require.superuser())
async def operator_stats(request):
    return Response.json(
        {
            "total_orgs": await Organization.objects.count(),
            "total_projects": await Project.objects.unscoped().count(),
        }
    )
```

```python
if suspended:
    return await orgs.suspend_org(actor, org_id, reason=reason)
return await orgs.unsuspend_org(actor, org_id, reason=reason)
```

**Why `.unscoped()` is explicit:** the operator is a superuser belonging to no
organization, so tenant-scoped queries would correctly match nothing. Opting
out of the filter is a visible act at the one call site that means it, never a
default.

**Why suspension goes through `OrgService`:** taking an organization out of
service is what suspension means to every consumer at once — the session
enricher omits it, `OrgAPIKeyAuth` refuses its keys, and the switch path
refuses to make it active. `suspend_org` records a `suspended` event on the
organization's status timeline (the operator, the reason; `unsuspend_org` ends
it and records who lifted it) and raises the organization's generation in the
same transaction — one write however many members it has — so every member's
next request re-materializes the session without the suspended organization
rather than carrying it until the session expires. They stay signed in; it is
the organization that was suspended, not them. There is no `is_active` flag to
flip: whether an organization is in service is read from its timeline
(`in_service(db, org_id)`).

### Running it

```bash
uv run hyper setup --app services.multi_tenant.app:app --seed services.multi_tenant.seed:run
uv run hyper run --app services.multi_tenant.app:app --port 8617
```

The seed creates three organizations (`acme`, `globex`, `initech`) each with an
owner, a member and a billing account named after the slug. Signup is
invite-only and one account belongs to one organization by default; set
`MULTI_TENANT_MEMBERSHIP_MODE=multi` for the multi-organization shape, where the
seeded `roamer` account belongs to two and `X-Org-ID` switches between them.

---

## OrgSaaS

**Directory:** `services/org_saas/` | **Concepts:** Organizational users, `OrgPolicy`, memberships, per-organization roles, invitations, organization-owned API keys, plans and seats, usage rollup, plan-driven rate tiers

The canonical consumer of [`hyperdjango.orgs`](organizations.md): a workspace
product — projects, tasks and comments — where the rows, the roles, the keys,
the quotas and the rate limits all belong to an _organization_ rather than to a
user. Its point is that **one codebase runs as two products**, and the only
difference is a policy object.

### One flag, two products

```python
def build_policy(config: OrgSaasSiteConfig) -> OrgPolicy:
    if config.is_single:
        return OrgPolicy.preset(OrgShape.ORG_FIRST, exempt_paths=ONBOARDING_PATHS)
    return OrgPolicy.preset(OrgShape.WORKSPACES)


orgs = install_organizations(
    app,
    policy=build_policy(CONFIG),
    plans=PLANS,
    api_key_model=OrgAPIKey,
    meter_engine=MeterEngine(app.db),
    admin=admin,
)
```

`ORG_SAAS_MEMBERSHIP=multi` is GitHub-shaped: open signup, a personal
organization per account, membership in many, free switching.
`ORG_SAAS_MEMBERSHIP=single` is an invitation-only B2B SaaS: one organization
per user, no switching. Nothing else in the service branches on it.

**Why an explicit policy instead of `OrgPolicy.from_settings()`:** the service
already owns one configuration surface (`ORG_SAAS_*`), and the mapping from
"which product is this" to the seven policy knobs is the interesting part.
Written out, it is one function to read and one function to test.

### A policy-agnostic data model

```python
class Project(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "org_saas_projects"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=200)
    created_by_user_id: int = Field(foreign_key=User, on_delete="CASCADE")
```

```python
@app.get("/api/projects")
@guard(Require.org_member())
async def api_projects(request):
    projects = await Project.objects.order_by("-id").all()
    ...
```

**Why there is no organization filter anywhere:** the resolver
`install_organizations` installed has already scoped the request to an
organization the caller is _verified_ to belong to, and `TenantMixin` applies
that scope to every query. A request that resolves to nothing is unscoped, and
an unscoped tenant query under `TENANT_STRICT` returns no rows — so the failure
mode of forgetting something is an empty list, never another organization's
data.

### Roles gate routes; plans gate features

```python
@app.delete("/api/projects/{project_id:int}")
@guard(Require.org_role("admin"))
async def api_project_delete(request, project_id: int): ...


@app.get("/api/support")
@guard(Require.org_member())
async def api_support(request):
    plan = await _require_entitlement(_org_id(), "priority_support")
    ...
```

**Why both:** a _role_ is who you are inside this organization (`admin` in
Acme, plain `member` in Globex — the same account), and it is checked with no
database read because login materialized it into the session. An _entitlement_
is what the organization bought; it changes the moment the subscription does,
for everyone in it. Mixing the two — an "admin" who can use a feature the
organization has not paid for — is the bug this separation prevents.

### Seats, upgrades and rate tiers move together

```python
PLANS.register(
    Plan(
        name="team",
        seats=5,
        entitlements=frozenset({"api_keys", "priority_support"}),
        limits=(Limit("projects", 50, enforcement=Enforcement.REJECT),),
        rate_tier="team",
    )
)

app.use(
    TieredRateLimitMiddleware(
        tiers={...}, default_tier="free", tier_resolver=make_plan_tier_resolver(PLANS)
    )
)
```

One `PUT /api/orgs/acme/plan` raises the seat count, unlocks the entitlement,
reprojects the metered quota onto the organization's meter account and changes
the `x-ratelimit-tier` on the next response. **Why `make_plan_tier_resolver`:**
the alternative is a group whose name means "pro", which cannot be
organization-scoped — a role granted in one organization would raise the
caller's limits everywhere.

### Usage that rolls up

Every request is metered against `user:{id}:org:{org}`, whose parent account is
`org:{org}`. `/usage` therefore shows the organization's total as one query over
the subtree, and the same total split per member — with no per-request work
beyond the one insert the middleware already does.

**Run it:**

```bash
uv run hyper service run org_saas                              # multi
ORG_SAAS_MEMBERSHIP=single uv run hyper service run org_saas   # single
uv run hyper-test e2e_org_saas                                 # both, both dispatch paths
```

---

## Metering API

**Directory:** `services/metering_api/` | **Concepts:** Usage metering, quota enforcement, IETF rate limit headers, tiered accounts

An API that tracks per-account usage (API calls, storage, compute) and enforces quotas.

### Recording Usage Events

```python
meter = MeterEngine(db)


@app.post("/api/compute")
@guard(Require.authenticated())
async def run_compute(request):
    # Record usage event (idempotent — deduped by idempotency_key)
    await meter.record(
        meter_name="api_calls",
        account_id=request.user.id,
        dimensions={"endpoint": "/api/compute", "tier": request.user.tier},
        quantity=1,
        idempotency_key=request.headers.get("Idempotency-Key"),
    )
    # ... do the work ...
```

**Why MeterEngine:** Metering is separate from rate limiting. Rate limiting says "stop after N requests per minute." Metering says "track total usage for billing." MeterEngine provides multi-dimensional aggregation (by endpoint, tier, time bucket), idempotent recording (safe retries), and quota hooks (enforce monthly limits).

### IETF Rate Limit Headers

```python
app.use(
    RateLimitMiddleware(
        max_requests=60,
        window_seconds=60,
        policy_name="api-minute",
    )
)
```

All rate-limited responses include IETF-standard headers ([draft-ietf-httpapi-ratelimit-headers-10](https://www.ietf.org/archive/id/draft-ietf-httpapi-ratelimit-headers-10.txt)):

```
RateLimit-Policy: "api-minute";q=60;w=60
RateLimit: "api-minute";r=45;t=30
```

On 429 responses, the body is RFC 9457 Problem Details JSON:

```json
{
  "type": "urn:ietf:params:ratelimit:problem-type:quota-exceeded",
  "title": "Rate limit exceeded",
  "status": 429,
  "detail": "Quota exceeded for policy api-minute",
  "retry_after": 30
}
```

**Why IETF headers:** Standard headers let any HTTP client (including HyperDjango's own `RateLimitState` client) automatically respect rate limits with jittered backoff. No custom header parsing needed.

---

## Running Any Example

Every service runs the same way, from the repository root:

```bash
# Its own database, generated secrets, tables, seed data, then the server
# (and any companion service it needs), printing every URL worth opening.
uv run hyper service run <name>

# The same, recreating the tables first (DESTRUCTIVE)
uv run hyper service run <name> --fresh

# Its E2E tests, each against an isolated database
uv run hyper-test e2e_<name>
```

`uv run hyper service info <name>` prints the equivalent manual
`hyper setup` / `hyper run` commands; they take the dotted module paths
(`--app services.<name>.app:app --seed services.<name>.seed:run`), because a
service's modules import each other as `services.<name>.…`.

Every service is a working, tested application — not a toy snippet. Copy one as a starting point for your own project.

---

## Further Reading

- [Examples Catalog](services.md) — every bundled service with its feature map
- [HyperPager](hyperpager.md) — the on-call and incident-response service, end to end
- [Production Scaling Guide](production-scaling.md) — caching, replicas, and deployment at scale
- [Patterns Reference](patterns.md) — coding patterns used across all services
- [REST Framework](rest.md) — complete ViewSet, serializer, and pagination API
- [Auth & RBAC](auth.md) — sessions, API keys, role hierarchy, field permissions
